"""Interfície comuna de tots els scrapers.

Contracte:
- Cada scraper hereta de BaseScraper i implementa `fetch()` retornant una
  llista d'OddsRecord amb el model de dades comú.
- `run_cycle()` envolta `fetch()` amb mètriques (latència, volum, CPU),
  circuit breaker i aïllament d'errors: una casa fallida no afecta les altres.
- Cada scraper s'ha de poder executar individualment (scripts/run_scraper.py).
"""
from __future__ import annotations

import logging
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from threading import Lock
from typing import Callable, Optional

from core.circuit_breaker import CircuitBreaker
from core.config import AppConfig, ScraperConfig
from core.errors import BlockedError, RateLimitedError, ScraperError
from core.schemas import OddsRecord, Phase, utcnow

logger = logging.getLogger(__name__)

try:  # mètriques de RAM opcionals; el core no exigeix psutil
    import psutil  # type: ignore
except ImportError:
    psutil = None


@dataclass
class ScraperRunResult:
    bookmaker: str
    started_at: datetime
    finished_at: Optional[datetime] = None
    status: str = "ok"                    # ok | partial | error | blocked | skipped
    records: int = 0
    events_seen: int = 0
    bytes_transferred: int = 0
    duration_ms: int = 0
    cpu_seconds: float = 0.0
    peak_rss_mb: Optional[float] = None
    error: Optional[str] = None
    retry_after_seconds: Optional[float] = None
    records_list: list = field(default_factory=list, repr=False)

    def summary(self) -> str:
        parts = [f"[{self.bookmaker}] {self.status}",
                 f"quotes={self.records}", f"events={self.events_seen}",
                 f"{self.bytes_transferred/1024:.0f} KB", f"{self.duration_ms} ms"]
        if self.peak_rss_mb is not None:
            parts.append(f"RAM={self.peak_rss_mb:.0f}MB")
        if self.error:
            parts.append(f"error={self.error}")
        return " | ".join(parts)


class EventOddsSnapshot(list[OddsRecord]):
    """Una resposta amb hora de captura, fins i tot quan el resultat és buit."""

    def __init__(self, records: list[OddsRecord], captured_at: datetime):
        super().__init__(records)
        self.captured_at = captured_at


class BaseScraper(ABC):
    """Classe base. Les subclasses defineixen key/name/version i fetch()."""

    key: str = "base"
    name: str = "Base"
    version: str = "0.0"
    allow_empty_cycle = False

    def __init__(self, app_config: AppConfig, scraper_config: ScraperConfig):
        self.config = app_config
        self.scraper_config = scraper_config
        self.breaker = CircuitBreaker(
            name=self.key,
            max_consecutive_failures=app_config.breaker.max_consecutive_failures,
            cooldown_seconds=app_config.breaker.cooldown_seconds,
        )
        self._verify_lock = Lock()
        self._verify_retry_until = 0.0

    # ------------------------------------------------------------------ API

    @abstractmethod
    def fetch(self) -> list[OddsRecord]:
        """Obté quotes reals de la casa i les retorna com a OddsRecord.
        Ha de llençar ScraperError (o subclasses) en cas de problemes."""

    def fetch_event(
        self,
        event_id: str,
        *,
        market_id: Optional[str] = None,
        sport: Optional[str] = None,
        phase: Phase = Phase.PREMATCH,
    ) -> Optional[list[OddsRecord]]:
        """None indica fallada o indisponibilitat, [] indica una absència validada."""
        return None

    def _run_event_check(self, check: Callable[[], list[OddsRecord]]) -> Optional[list[OddsRecord]]:
        with self._verify_lock:
            if not self.breaker.is_available() or time.monotonic() < self._verify_retry_until:
                return None
            try:
                return check()
            except BlockedError as exc:
                self.breaker.record_failure(str(exc), force_suspend=True)
            except RateLimitedError as exc:
                delay = getattr(exc, "retry_after", None)
                self._verify_retry_until = time.monotonic() + (
                    max(0.0, delay) if delay is not None else self.config.breaker.cooldown_seconds
                )
            except (ScraperError, OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
                logger.debug("%s: detall no verificable (%s)", self.key, exc)
        return None

    def run_cycle(self) -> ScraperRunResult:
        """Un cicle complet amb mètriques, breaker i aïllament d'errors."""
        result = ScraperRunResult(bookmaker=self.key, started_at=utcnow())
        cpu_before = time.process_time()
        if psutil is not None:
            proc = psutil.Process()
            rss_before = proc.memory_info().rss

        if not self.breaker.is_available() or time.monotonic() < self._verify_retry_until:
            result.status = "skipped"
            remaining = max(self.breaker.seconds_until_available(), self._verify_retry_until - time.monotonic())
            result.error = f"circuit breaker o Retry-After ({remaining:.0f}s restants)"
            result.finished_at = utcnow()
            result.duration_ms = int((result.finished_at - result.started_at).total_seconds() * 1000)
            return result

        try:
            records = self.fetch()
            result.records_list = records
            result.records = len(records)
            result.events_seen = len({(r.event_id, r.competition) for r in records})
            self.breaker.record_success()
            result.status = "ok" if records or self.allow_empty_cycle else "partial"
            if result.status == "partial":
                result.error = "cicle sense quotes: possible canvi de format o bloqueig silenciós"
        except BlockedError as exc:
            self.breaker.record_failure(f"blocked: {exc}", force_suspend=True)
            result.status = "blocked"
            result.error = str(exc)
        except ScraperError as exc:
            if isinstance(exc, RateLimitedError) and (delay := getattr(exc, "retry_after", None)) is not None:
                self._verify_retry_until = time.monotonic() + max(0.0, delay)
                result.retry_after_seconds = delay
            else:
                self.breaker.record_failure(str(exc))
            result.status = "error"
            result.error = str(exc)
        except Exception as exc:  # aïllament: mai propagar fora del scraper
            self.breaker.record_failure(f"inesperat: {exc!r}")
            result.status = "error"
            result.error = f"inesperat: {exc!r}"

        result.finished_at = utcnow()
        result.duration_ms = int((result.finished_at - result.started_at).total_seconds() * 1000)
        result.cpu_seconds = time.process_time() - cpu_before
        result.bytes_transferred = getattr(self, "_last_bytes_transferred", 0)
        if psutil is not None:
            try:
                result.peak_rss_mb = max(rss_before, proc.memory_info().rss) / (1024 * 1024)
            except Exception:
                pass
        logger.info(result.summary())
        return result
