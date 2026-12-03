"""Model de dades comú: OddsRecord i enums associats.

Regles fonamentals (decisions de projecte aprovades):
- Mai s'inventa informació absent: els camps desconeguts són None i l'estat
  s'indica explícitament (odds_status, phase).
- `captured_at` és el timestamp de la NOSTRA consulta; `source_updated_at`
  només s'omple si el proveïdor indica la seva pròpia hora d'actualització.
  Una quota acabada de descarregar NO és automàticament una quota actual.
- Cada quota pertany a una clau de mercat composta (tipus + període + línia)
  per distingir mercats aparentment equivalents (ex: Over/Under 1a part vs
  partit complet, o normes de liquidació diferents).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Optional, Tuple


class Phase(str, Enum):
    PREMATCH = "prematch"
    LIVE = "live"
    UNKNOWN = "unknown"


class OddsStatus(str, Enum):
    """Disponibilitat de l'aposta tal com la reporta la casa."""

    ACTIVE = "active"
    SUSPENDED = "suspended"
    REMOVED = "removed"
    UNKNOWN = "unknown"


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _coerce_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        raise ValueError("els datetimes han de portar zona horària (UTC)")
    return dt.astimezone(timezone.utc)


@dataclass(frozen=True)
class OddsRecord:
    """Una quota decimal observada en un moment concret."""

    bookmaker: str
    sport: str
    market_type: str                    # clau canònica, ex: "1X2", "OVER_UNDER"
    selection: str                      # clau canònica, ex: "HOME", "OVER"
    decimal_odds: Optional[float] = None
    odds_status: OddsStatus = OddsStatus.UNKNOWN
    event_id: Optional[str] = None      # identificador original de la casa
    market_id: Optional[str] = None
    selection_id: Optional[str] = None
    competition: Optional[str] = None
    participants: Optional[Tuple[str, ...]] = None  # participants en ordre oficial
    start_time_utc: Optional[datetime] = None
    phase: Phase = Phase.UNKNOWN
    market_period: Optional[str] = None  # "ft", "1h", "set_2", "full_time"...
    market_line: Optional[str] = None    # "2.5", "-1.5"...
    market_variant: Optional[str] = None # "goals"|"corners"|"cards"...: distingeix
                                         # totals amb normes de liquidació diferents
    captured_at: datetime = field(default_factory=utcnow)
    source_updated_at: Optional[datetime] = None
    event_url: Optional[str] = None
    liquidity: Optional[float] = None    # aplicable a exchanges (Betfair)
    commission_rate: Optional[float] = None
    raw_ref: Optional[str] = None        # sha256 del payload original, per depuració
    scraper_version: str = "unknown"
    is_boosted: bool = False
    max_stake: Optional[float] = None
    boost_label: Optional[str] = None
    settlement_rule: Optional[str] = None  # distingeix regles incompatibles (ex: 1up/2up, no_2up)

    def __post_init__(self) -> None:
        for name in ("start_time_utc", "captured_at", "source_updated_at"):
            value = getattr(self, name)
            if value is not None:
                object.__setattr__(self, name, _coerce_utc(value))

    @property
    def market_key(self) -> str:
        """Clau composta del mercat: tipus[:variant]:període[:línia]."""
        period = self.market_period or "unknown"
        variant = f":{self.market_variant}" if self.market_variant else ""
        line = f":{self.market_line}" if self.market_line else ""
        return f"{self.market_type}{variant}:{period}{line}"

    @property
    def compatibility_key(self) -> str:
        """Clau estesa incloent norma de liquidació explícita per evitar falses surebets."""
        rule = f":{self.settlement_rule}" if self.settlement_rule else ""
        return f"{self.market_key}{rule}"

    @property
    def event_key(self) -> str:
        """Clau d'esdeveniment dins d'una casa: esport+competició+event_id."""
        return f"{self.bookmaker}:{self.sport}:{self.event_id or 'unknown'}"

    def validation_problems(self) -> list:
        problems = []
        if not self.bookmaker:
            problems.append("bookmaker buit")
        if not self.sport:
            problems.append("sport buit")
        if not self.market_type:
            problems.append("market_type buit")
        if not self.selection:
            problems.append("selection buit")
        if self.decimal_odds is not None and self.decimal_odds <= 1.0:
            problems.append(f"quota invàlida per una casa: {self.decimal_odds}")
        if self.odds_status == OddsStatus.ACTIVE and self.decimal_odds is None:
            problems.append("status active sense quota")
        if self.max_stake is not None and self.max_stake < 0:
            problems.append(f"max_stake negatiu: {self.max_stake}")
        return problems
