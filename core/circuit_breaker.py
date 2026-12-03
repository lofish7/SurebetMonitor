"""Circuit breaker per scraper: aïllament de fallades i persistència opcional.

Si un scraper acumula N fallades consecutives (o rep un bloqueig explícit 403/WAF),
se suspèn durant un període de refredament en comptes de martellejar el servidor.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional


@dataclass
class CircuitBreaker:
    name: str
    max_consecutive_failures: int = 3
    cooldown_seconds: float = 600.0
    consecutive_failures: int = 0
    status: str = "active"                    # active | error | suspended
    suspended_until: Optional[float] = None   # monotonic o epoch si persistent
    last_error: Optional[str] = None
    last_success_at: Optional[float] = None

    def record_success(self) -> None:
        self.consecutive_failures = 0
        self.status = "active"
        self.suspended_until = None
        self.last_error = None
        self.last_success_at = time.monotonic()

    def record_failure(self, message: str, *, now: Optional[float] = None, force_suspend: bool = False) -> None:
        now = now if now is not None else time.monotonic()
        self.consecutive_failures += 1
        self.last_error = message
        if force_suspend or self.consecutive_failures >= self.max_consecutive_failures:
            self.status = "suspended"
            self.suspended_until = now + self.cooldown_seconds
        else:
            self.status = "error"

    def is_available(self, *, now: Optional[float] = None) -> bool:
        now = now if now is not None else time.monotonic()
        if self.status == "suspended":
            if self.suspended_until is not None and now >= self.suspended_until:
                self.status = "active"
                self.suspended_until = None
                self.consecutive_failures = 0
                return True
            return False
        return True

    def seconds_until_available(self, *, now: Optional[float] = None) -> float:
        now = now if now is not None else time.monotonic()
        if self.status == "suspended" and self.suspended_until is not None:
            return max(0.0, self.suspended_until - now)
        return 0.0


class PersistentCooldownStore:
    """Persistència en disc de refredaments (epoch UTC) per sobreviure reinicis."""

    def __init__(self, path: Path):
        self.path = path

    def _load_all(self) -> Dict[str, Any]:
        if not self.path.exists():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save_all(self, data: Dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        tmp.replace(self.path)

    def get_remaining(self, key: str, *, now_epoch: Optional[float] = None) -> float:
        now_epoch = now_epoch if now_epoch is not None else time.time()
        entry = self._load_all().get(key)
        if not isinstance(entry, dict):
            return 0.0
        until = entry.get("suspended_until_epoch")
        if not isinstance(until, (int, float)):
            return 0.0
        return max(0.0, float(until) - now_epoch)

    def set_cooldown(self, key: str, cooldown_seconds: float, reason: str, *, now_epoch: Optional[float] = None) -> None:
        now_epoch = now_epoch if now_epoch is not None else time.time()
        data = self._load_all()
        data[key] = {
            "suspended_until_epoch": now_epoch + max(0.0, cooldown_seconds),
            "reason": reason,
            "updated_at_epoch": now_epoch,
        }
        self._save_all(data)

    def clear(self, key: str) -> None:
        data = self._load_all()
        if key in data:
            del data[key]
            self._save_all(data)
