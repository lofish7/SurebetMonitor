#!/usr/bin/env python3
"""Agent local lleuger multidispositiu per controlar SurebetMonitor des de la web via Supabase.

Característiques:
- Identificador únic persistent per dispositiu (`data/device_id.txt` o `SUREBET_DEVICE_ID`),
  nom personalitzable (`SUREBET_DEVICE_NAME`), i interruptors locals:
  - `SUREBET_REMOTE_CONTROL` (`true`/`false`) per desactivar el control remot localment.
  - `SUREBET_ALLOW_CONTINUOUS` (`true`/`false`) per consentir execucions contínues fins aturada manual.
- Reutilitza `register_agent_device`, `claim_next_pending_session` (reserva atòmica
  `FOR UPDATE SKIP LOCKED`) i `send_session_heartbeat` de Supabase.
- Només accepta ordres fixes d'inici/aturada amb durada validada (0 = continu si consentit,
  o 60..86400 s); mai executa comandes arbitràries rebudes des de la web.
- Aturada local neta via Ctrl+C o fitxer sentinella `data/agent.stop` (`aturar_agent.bat`).
"""
from __future__ import annotations

import argparse
import logging
import os
import signal
import socket
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Dict, Optional

import httpx

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from core.config import get_env_secret, load_config  # noqa: E402
from core.logging_setup import setup_logging         # noqa: E402

logger = logging.getLogger("agent_runner")

_MONITOR_VERSION = "2.1"
_STOP_SENTINEL = ROOT / "data" / "agent.stop"
_DEVICE_ID_FILE = ROOT / "data" / "device_id.txt"
_PID_FILE = ROOT / "data" / "agent_runner.pid"


def _claim_single_instance_pid() -> None:
    """Atura qualsevol instància prèvia de agent_runner registrada a agent_runner.pid i desa el PID actual."""
    my_pid = os.getpid()
    if _PID_FILE.exists():
        try:
            old_pid = int(_PID_FILE.read_text(encoding="utf-8").strip())
            if old_pid > 0 and old_pid != my_pid:
                if os.name == "nt":
                    subprocess.run(
                        ["taskkill", "/PID", str(old_pid), "/T", "/F"],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        check=False,
                    )
                else:
                    os.kill(old_pid, signal.SIGTERM)
        except Exception:
            pass
    try:
        _PID_FILE.parent.mkdir(parents=True, exist_ok=True)
        _PID_FILE.write_text(str(my_pid), encoding="utf-8")
    except OSError:
        pass


def _parse_bool(raw: Optional[str], default: bool) -> bool:
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in ("1", "true", "yes", "si", "sí", "on")


def get_or_create_device_id() -> str:
    env_id = get_env_secret("SUREBET_DEVICE_ID")
    if env_id:
        return env_id
    if _DEVICE_ID_FILE.exists():
        val = _DEVICE_ID_FILE.read_text(encoding="utf-8").strip()
        if val:
            return val
    _DEVICE_ID_FILE.parent.mkdir(parents=True, exist_ok=True)
    new_id = f"dev-{uuid.uuid4().hex[:12]}"
    _DEVICE_ID_FILE.write_text(new_id, encoding="utf-8")
    return new_id


class LocalMonitorAgent:
    """Gestiona el cicle de vida de SurebetMonitor controlat per `surebet_sessions`."""

    def __init__(
        self,
        *,
        url: Optional[str] = None,
        publishable_key: Optional[str] = None,
        agent_email: Optional[str] = None,
        agent_password: Optional[str] = None,
        device_id: Optional[str] = None,
        display_name: Optional[str] = None,
        remote_control_enabled: Optional[bool] = None,
        allow_continuous: Optional[bool] = None,
        poll_interval_seconds: float = 20.0,
        heartbeat_interval_seconds: float = 20.0,
    ):
        self.url = (url or get_env_secret("SUPABASE_URL") or "").rstrip("/")
        self.publishable_key = publishable_key or get_env_secret("SUPABASE_PUBLISHABLE_KEY") or ""
        self.agent_email = agent_email or get_env_secret("SUPABASE_AGENT_EMAIL") or ""
        self.agent_password = agent_password or get_env_secret("SUPABASE_AGENT_PASSWORD") or ""
        self.device_id = device_id or get_or_create_device_id()
        self.display_name = display_name or get_env_secret("SUREBET_DEVICE_NAME") or socket.gethostname()
        self.remote_control_enabled = (
            remote_control_enabled
            if remote_control_enabled is not None
            else _parse_bool(get_env_secret("SUREBET_REMOTE_CONTROL"), True)
        )
        self.allow_continuous = (
            allow_continuous
            if allow_continuous is not None
            else _parse_bool(get_env_secret("SUREBET_ALLOW_CONTINUOUS"), False)
        )
        self.poll_interval = max(5.0, float(poll_interval_seconds))
        self.heartbeat_interval = max(5.0, float(heartbeat_interval_seconds))

        self._client = httpx.Client(timeout=12.0)
        self._jwt: Optional[str] = None
        self._jwt_exp: float = 0.0
        self._running = True
        self._child: Optional[subprocess.Popen] = None

    @property
    def is_configured(self) -> bool:
        return bool(self.url and self.publishable_key and self.agent_email and self.agent_password)

    def _auth(self) -> bool:
        if not self.is_configured:
            return False
        if self._jwt and time.monotonic() < (self._jwt_exp - 60.0):
            return True
        try:
            r = self._client.post(
                f"{self.url}/auth/v1/token?grant_type=password",
                headers={"apikey": self.publishable_key, "Content-Type": "application/json"},
                json={"email": self.agent_email, "password": self.agent_password},
            )
            if r.status_code != 200:
                logger.warning("Agent auth HTTP %s", r.status_code)
                self._jwt = None
                return False
            data = r.json()
            self._jwt = data.get("access_token")
            self._jwt_exp = time.monotonic() + float(data.get("expires_in") or 3600)
            return bool(self._jwt)
        except Exception as exc:
            logger.warning("Agent auth error de xarxa: %s", exc)
            self._jwt = None
            return False

    def _rpc(self, fn_name: str, payload: Optional[Dict[str, Any]] = None) -> Optional[Any]:
        if not self._auth():
            return None
        headers = {
            "apikey": self.publishable_key,
            "Authorization": f"Bearer {self._jwt}",
            "Content-Type": "application/json",
        }
        try:
            r = self._client.post(f"{self.url}/rest/v1/rpc/{fn_name}", headers=headers, json=payload or {})
            if r.status_code == 401:
                self._jwt = None
                if not self._auth():
                    return None
                headers["Authorization"] = f"Bearer {self._jwt}"
                r = self._client.post(f"{self.url}/rest/v1/rpc/{fn_name}", headers=headers, json=payload or {})
            if r.status_code not in (200, 204):
                logger.warning("RPC %s HTTP %s: %s", fn_name, r.status_code, r.text[:160])
                return None
            return r.json() if r.content else None
        except Exception as exc:
            logger.warning("RPC %s error: %s", fn_name, exc)
            return None

    def register_device(self) -> Optional[Dict[str, Any]]:
        res = self._rpc(
            "register_agent_device",
            {
                "p_device_id": self.device_id,
                "p_display_name": self.display_name,
                "p_monitor_version": _MONITOR_VERSION,
                "p_remote_control_enabled": self.remote_control_enabled,
                "p_allow_continuous": self.allow_continuous,
            },
        )
        return res if isinstance(res, dict) else None

    def _spawn_monitor(self) -> subprocess.Popen:
        if self._child is not None and self._child.poll() is None:
            return self._child
        cmd = [sys.executable, "-u", str(ROOT / "main.py"), "--save", "--arbs", "--supabase"]
        bookies = get_env_secret("SUREBET_BOOKMAKERS")
        if bookies:
            cmd.extend(["--bookmakers", bookies])
        logger.info("Iniciant SurebetMonitor (%s)", " ".join(cmd))
        self._child = subprocess.Popen(cmd, cwd=str(ROOT))
        return self._child

    def _stop_monitor(self) -> None:
        if self._child is None:
            return
        if self._child.poll() is None:
            logger.info("Aturant procés fill SurebetMonitor (PID=%s)...", self._child.pid)
            self._child.terminate()
            try:
                self._child.wait(timeout=8.0)
            except subprocess.TimeoutExpired:
                self._child.kill()
                self._child.wait(timeout=3.0)
        self._child = None

    def _check_local_stop(self) -> bool:
        if _STOP_SENTINEL.exists():
            logger.info("Detectat fitxer d'aturada local %s", _STOP_SENTINEL)
            self._running = False
            try:
                _STOP_SENTINEL.unlink()
            except OSError:
                pass
            return True
        return False

    def run_session(self, session_id: str, duration_sec: int, *, is_continuous: bool = False) -> str:
        """Executa SurebetMonitor durant `duration_sec` (o continu si `is_continuous` i consentit)."""
        continuous = bool(is_continuous or duration_sec == 0)
        if continuous and not self.allow_continuous:
            logger.warning("Sessió contínua rebutjada: SUREBET_ALLOW_CONTINUOUS=false en aquest dispositiu.")
            self._rpc("fail_session", {"p_session_id": session_id, "p_error_message": "Mode continu no autoritzat localment"})
            return "FAILED"

        dur = 0 if continuous else max(60, min(int(duration_sec), 86400))
        dur_label = "mode continu" if continuous else f"{dur}s"
        logger.info("▶ Sessió reclamada des de la web (id=%s, durada=%s). Engegant scrapers en viu...", session_id, dur_label)
        proc = self._spawn_monitor()
        t0 = time.monotonic()
        final_status = "COMPLETED"
        err_msg: Optional[str] = None

        try:
            while self._running and not self._check_local_stop():
                if proc.poll() is not None:
                    if proc.returncode != 0:
                        final_status = "FAILED"
                        err_msg = f"SurebetMonitor ha sortit amb codi {proc.returncode}"
                    break
                if not continuous and (time.monotonic() - t0) >= dur:
                    break
                hb = self._rpc("send_session_heartbeat", {"p_session_id": session_id})
                if isinstance(hb, dict) and hb.get("cancel_requested"):
                    final_status = "CANCELLED"
                    break
                if isinstance(hb, list) and hb and isinstance(hb[0], dict) and hb[0].get("cancel_requested"):
                    final_status = "CANCELLED"
                    break
                time.sleep(self.heartbeat_interval)
        finally:
            self._stop_monitor()

        if not self._running and final_status == "COMPLETED":
            final_status = "CANCELLED"

        if final_status == "COMPLETED":
            self._rpc("complete_session", {"p_session_id": session_id, "p_summary": {"duration_sec": dur, "continuous": continuous}})
        elif final_status == "CANCELLED":
            self._rpc("cancel_session", {"p_session_id": session_id})
        else:
            self._rpc("fail_session", {"p_session_id": session_id, "p_error_message": err_msg or "Error"})
        logger.info("■ Sessió %s finalitzada amb estat: %s", session_id, final_status)
        return final_status

    def poll_once(self) -> Optional[str]:
        """Registra el dispositiu i reclama atòmicament una sessió pendent si escau."""
        if self._check_local_stop():
            return None
        self.register_device()
        if not self.remote_control_enabled:
            return None
        claimed = self._rpc("claim_next_pending_session")
        if isinstance(claimed, list) and claimed:
            row = claimed[0]
            sid = str(row.get("session_id") or "")
            dur = int(row.get("duration_sec") or 0)
            cont = bool(row.get("is_continuous", False))
            if sid:
                return self.run_session(sid, dur, is_continuous=cont)
        return None

    def serve_forever(self) -> None:
        _claim_single_instance_pid()
        if _STOP_SENTINEL.exists():
            try:
                _STOP_SENTINEL.unlink()
            except OSError:
                pass
        logger.info(
            "Agent local '%s' (%s) actiu (remote=%s, continuous=%s, poll=%.0fs).",
            self.display_name,
            self.device_id,
            self.remote_control_enabled,
            self.allow_continuous,
            self.poll_interval,
        )
        idle_polls = 0
        while self._running and not self._check_local_stop():
            res = self.poll_once()
            if res is None:
                idle_polls += 1
                if idle_polls == 1 or idle_polls % 3 == 0:
                    logger.info(
                        "⏳ Agent connectat a Supabase (%s) · esperant sessió des de la web (Ctrl+C per aturar)...",
                        self.display_name,
                    )
            else:
                idle_polls = 0
            for _ in range(int(self.poll_interval)):
                if not self._running or self._check_local_stop():
                    break
                time.sleep(1.0)

    def shutdown(self) -> None:
        self._running = False
        self._stop_monitor()
        self._client.close()


def main(argv: list | None = None) -> int:
    parser = argparse.ArgumentParser(description="Agent local multidispositiu SurebetMonitor")
    parser.add_argument("--once", action="store_true", help="comprova una sola vegada i surt")
    parser.add_argument("--poll", type=float, default=20.0, help="segons entre comprovacions")
    args = parser.parse_args(argv)

    cfg = load_config()
    setup_logging(cfg.logging)
    agent = LocalMonitorAgent(poll_interval_seconds=args.poll)
    if not agent.is_configured:
        logger.error("Falten credencials SUPABASE_* a .env")
        return 1

    def _sig(signum, frame):
        agent.shutdown()

    signal.signal(signal.SIGINT, _sig)
    signal.signal(signal.SIGTERM, _sig)

    try:
        if args.once:
            agent.poll_once()
        else:
            agent.serve_forever()
    finally:
        agent.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
