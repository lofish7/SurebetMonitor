"""Harness de tests offline: cap test pot accedir a la xarxa ni executar curl real.

Regles d'aïllament:
- socket.socket.connect: prohibit fora de 127.0.0.1/localhost.
- urllib.request.urlopen: prohibit.
- requests (Session.send/get/request): prohibit a nivell de classe; els tests
  que volen simular respostes fan monkeypatch explícit a nivell de test.
- subprocess amb curl: interceptat; els tests de Winamax serveixen fixtures
  via el fixture de conftest (vegeu fake_curl).
"""
from __future__ import annotations

import socket
import subprocess
import urllib.request

import pytest

_OFFLINE_ENV = "SUREBETMONITOR_TEST_OFFLINE"


@pytest.fixture(autouse=True)
def enforce_offline(monkeypatch):
    """Bloqueja qualsevol accés real a xarxa durant els tests."""
    real_connect = socket.socket.connect

    def guarded_connect(self, address):
        host = address[0] if isinstance(address, tuple) else str(address)
        if host not in ("127.0.0.1", "localhost", "::1"):
            raise RuntimeError("XARXA PROHIBIDA ALS TESTS (intent de connectar a "
                               f"{host}). Fes servir fixtures.")
        return real_connect(self, address)

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)

    def blocked_urlopen(*args, **kwargs):
        raise RuntimeError("urllib.urlopen PROHIBIT ALS TESTS")

    monkeypatch.setattr(urllib.request, "urlopen", blocked_urlopen)

    import requests

    def blocked_session_send(self, *args, **kwargs):
        raise RuntimeError("requests HTTP PROHIBIT ALS TESTS (sense mock)")

    monkeypatch.setattr(requests.Session, "send", blocked_session_send)


@pytest.fixture
def fake_curl(monkeypatch):
    """Substitueix el binari curl per una funció controlada pel test.

    Retorna un recorder perquè el test pugui programar respostes:
        responses.append({"stdout": "...", "returncode": 0})
    """
    calls: list[dict] = []
    responses: list[dict] = []

    def fake_run(cmd, **kwargs):
        url = cmd[-1] if cmd else ""
        calls.append({"cmd": cmd, "url": url})
        if not responses:
            return subprocess.CompletedProcess(cmd, 1, "", "no response programmed")
        spec = responses.pop(0)
        return subprocess.CompletedProcess(cmd, spec.get("returncode", 0),
                                           spec.get("stdout", ""), spec.get("stderr", ""))

    monkeypatch.setattr(subprocess, "run", fake_run)
    fake_curl.calls = calls          # type: ignore[attr-defined]
    fake_curl.responses = responses  # type: ignore[attr-defined]
    return fake_curl
