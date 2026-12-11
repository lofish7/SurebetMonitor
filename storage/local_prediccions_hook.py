"""Hook local, oportunista i aïllat per propagar quotes Winamax fresques a PreddicionsLliga.

Disseny:
- Només actua en execucions locals quan Winamax acaba un cicle `ok` i persisteix a SQLite.
- Manté `SurebetMonitor` i `PreddicionsLliga` totalment desacoplats (sense imports creuats
  ni enviament de quotes brutes a Supabase): invoca el punt d'entrada local
  `scripts/refresh_winamax_quotes.py --persist-local`, el qual actualitza quotes i
  combinades pendents a `data/laliga.db` i `web/data/data.json` sense sobreescriure mai
  combinades ja congelades.
- Aïllament total de fallades: mai bloqueja ni fa caure SurebetMonitor.
"""
from __future__ import annotations

import logging
import os
import subprocess
import sys
from pathlib import Path
from threading import Lock
from typing import Optional

logger = logging.getLogger(__name__)

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_LOCK = Lock()
_ACTIVE_PROC: Optional[subprocess.Popen] = None


def _resolve_prediccions_dir() -> Optional[Path]:
    configured = os.environ.get("PREDICCIONS_LLIGA_DIR", "").strip()
    candidates = [Path(configured)] if configured else [_PROJECT_ROOT.parent / "PreddicionsLliga"]
    for candidate in candidates:
        script = candidate / "scripts" / "refresh_winamax_quotes.py"
        target_data = candidate / "web" / "data" / "data.json"
        if script.is_file() and target_data.is_file():
            return candidate
    return None


def trigger_local_prediccions_winamax_refresh(
    db_path: str | Path,
    *,
    bookmaker: str,
    status: str,
    wait_seconds: Optional[float] = None,
    allow_in_tests: bool = False,
) -> bool:
    """Llança de manera oportunista i no bloquejant el refresc local de quotes a PreddicionsLliga."""
    global _ACTIVE_PROC

    if str(bookmaker or "").strip().lower() != "winamax":
        return False
    if str(status or "").strip().lower() != "ok":
        return False
    if not allow_in_tests and os.environ.get("PYTEST_CURRENT_TEST"):
        return False
    if os.environ.get("SUREBET_DISABLE_PREDICCIONS_SYNC", "").strip().lower() in {"1", "true", "yes", "on"}:
        return False

    pred_dir = _resolve_prediccions_dir()
    if pred_dir is None:
        return False

    resolved_db = Path(db_path).expanduser().resolve()
    if not resolved_db.is_file():
        return False

    refresh_script = pred_dir / "scripts" / "refresh_winamax_quotes.py"
    cmd = [
        sys.executable,
        str(refresh_script),
        "--persist-local",
        "--enrich-combo-markets",
        "--surebet-db",
        str(resolved_db),
    ]

    with _LOCK:
        if _ACTIVE_PROC is not None and _ACTIVE_PROC.poll() is None:
            logger.debug("PreddicionsLliga sync ja en curs (PID=%s); s'omet encavalcament.", _ACTIVE_PROC.pid)
            return False
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=str(pred_dir),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            _ACTIVE_PROC = proc
        except Exception as exc:
            logger.warning("No s'ha pogut llançar el refresc oportunista de PreddicionsLliga (%s)", type(exc).__name__)
            return False

    if wait_seconds is not None and wait_seconds > 0:
        try:
            proc.wait(timeout=wait_seconds)
        except subprocess.TimeoutExpired:
            logger.warning("Refresc oportunista de PreddicionsLliga encara en curs (>%.1fs).", wait_seconds)
    logger.info("Refresc oportunista Winamax enviat a PreddicionsLliga (%s).", pred_dir)
    return True
