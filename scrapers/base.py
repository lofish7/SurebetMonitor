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
from datetime import datetime, timezone
from typing import Optional

from core.circuit_breaker import CircuitBreaker
from core.config import AppConfig, ScraperConfig
from core.errors import BlockedError, ScraperError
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


class BaseScraper(ABC):
    """Classe base. Les subclasses defineixen key/name/version i fetch()."""

    key: str = "base"
    name: str = "Base"
    version: str = "0.0"

    def __init__(self, app_config: AppConfig, scraper_config: ScraperConfig):
        self.config = app_config
        self.scraper_config = scraper_config
        self.breaker = CircuitBreaker(
            name=self.key,
            max_consecutive_failures=app_config.breaker.max_consecutive_failures,
            cooldown_seconds=app_config.breaker.cooldown_seconds,
        )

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
        """Re-consulta ràpida d'un únic esdeveniment/mercat per verificar una surebet candidata.

        Retorna None si el scraper no suporta consulta quirúrgica o en cas d'error temporal.
        """
        return None

    def run_cycle(self) -> ScraperRunResult:
        """Un cicle complet amb mètriques, breaker i aïllament d'errors."""
        result = ScraperRunResult(bookmaker=self.key, started_at=utcnow())
        cpu_before = time.process_time()
        if psutil is not None:
            proc = psutil.Process()
            rss_before = proc.memory_info().rss

        if not self.breaker.is_available():
            result.status = "skipped"
            result.error = (f"circuit breaker suspès "
                            f"({self.breaker.seconds_until_available():.0f}s restants)")
            result.finished_at = utcnow()
            result.duration_ms = int((result.finished_at - result.started_at).total_seconds() * 1000)
            return result

        try:
            records = self.fetch()
            result.records_list = records
            result.records = len(records)
            result.events_seen = len({(r.event_id, r.competition) for r in records})
            self.breaker.record_success()
            result.status = "ok" if records else "partial"
            if not records:
                result.error = "cicle sense quotes: possible canvi de format o bloqueig silenciós"
        except BlockedError as exc:
            self.breaker.record_failure(f"blocked: {exc}")
            result.status = "blocked"
            result.error = str(exc)
        except ScraperError as exc:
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
