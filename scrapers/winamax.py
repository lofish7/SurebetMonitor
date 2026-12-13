"""Scraper consolidat de Winamax Espanya (winamax.es).

Implementació híbrida:
- Transport: binari `curl` del sistema via `core.http_client.fetch_text_curl`
  amb lectura real de codis HTTP 403/429 i `Retry-After`.
- Cobertura: descoberta dinàmica de tots els esports actius a `PRELOADED_STATE`,
  prematch + directe (`Phase.LIVE`), mercats del llistat + detall de partit
  (`fetch_event_details`), incloent Player Props NBA i Supercuotas (`/sports/100000`)
  etiquetades amb `is_boosted=True` i `settlement_rule="winamax_supercuota"`.
- Conserva tots els mercats no classificats com a `MARKET_OTHER` sense descartar-ne cap.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import tempfile
import time
from collections import Counter, defaultdict, deque
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from typing import Any, Dict, Iterator, List, Optional, Set, Tuple

from core import normalizer as N
from core.backoff import run_with_retries
from core.config import AppConfig, ScraperConfig, worktree_path
from core.errors import BlockedError, NetworkError, ParseError, RateLimitedError
from core.http_client import fetch_text_curl
from core.supercuota_parser import parse_supercuota_event_and_sport, parse_supercuota_market
from core.schemas import OddsRecord, OddsStatus, Phase, utcnow
from scrapers.base import BaseScraper

logger = logging.getLogger(__name__)

SPORT_ID_MAP: Dict[int, str] = {
    1: "soccer",
    2: "basketball",
    3: "baseball",
    4: "ice_hockey",
    5: "tennis",
    6: "handball",
    12: "rugby",
    16: "american_football",
    20: "table_tennis",
    21: "cricket",
    22: "darts",
    23: "volleyball",
    26: "waterpolo",
    29: "futsal",
    31: "badminton",
    32: "snooker",
    34: "mma",
    35: "boxing",
    109: "esports",
    110: "esports",
    100000: "supercuotas",
}

EVENT_URL_TEMPLATE = "https://www.winamax.es/apuestas-deportivas/match/{match_id}"
SPORT_URL_TEMPLATE = "https://www.winamax.es/apuestas-deportivas/sports/{sport_id}"
HOME_SPORTS_URL = "https://www.winamax.es/apuestas-deportivas"
SUPERCUOTAS_URL = "https://www.winamax.es/apuestas-deportivas/sports/100000"

_PREFIX = "var PRELOADED_STATE = "
_MAX_STAKE_RE = re.compile(r"apuesta\s+m[aá]xima\s+(\d+(?:[.,]\d+)?)\s*€", re.IGNORECASE)

_NBA_PLAYER_PROP_BETS: Dict[int, str] = {
    921: "points",
    922: "assists",
    923: "rebounds",
    924: "threes",
    9053: "pra",
    9054: "pa",
    9055: "ra",
    9056: "pr",
    9174: "steals",
    9175: "blocks",
    9176: "turnovers",
    9177: "stocks",
}

_NBA_PLAYER_PROP_MILESTONE_BETS: Dict[int, str] = {
    9060: "points",
    9067: "assists",
    9068: "rebounds",
    9070: "threes",
    9178: "pra",
    9179: "pa",
    9180: "ra",
    9181: "pr",
    9182: "steals",
    9183: "blocks",
    9184: "turnovers",
    9185: "stocks",
}

_SOCCER_PLAYER_PROP_MILESTONE_BETS: Dict[int, Tuple[str, Optional[str]]] = {
    1677: ("shots", "count"),
    1678: ("shots_on_target", "count"),
    1577: ("fouls_committed", "count"),
    1578: ("fouls_won", "count"),
    1415: ("assists", "count"),
    40: ("goals", None),
    9001: ("goals", "goals"),
    1680: ("cards", None),
}

_NON_PLAYER_LABELS = frozenset({"", "ninguno", "ningun", "nadie", "empate", "otros", "otro", "no", "unknown"})
_PRIORITY_EXCLUDE_RE = re.compile(r"\b(?:women|femenin[oa]|f\.|ladies|u19|u21|u23|sub[-\s]?19|sub[-\s]?21|wnba|2k|g[-\s]?league)\b", re.IGNORECASE)


# Resultat, període, variant. Els IDs sense captura es contrasten amb l'etiqueta.
_WINAMAX_MARKETS = {
    1: (N.MARKET_1X2, "ft", None), 60: (N.MARKET_1X2, "1h", None),
    10: (N.MARKET_DOUBLE_CHANCE, "ft", None), 63: (N.MARKET_DOUBLE_CHANCE, "1h", None),
    11: (N.MARKET_MONEYLINE, "ft", "dnb"),
    64: (N.MARKET_MONEYLINE, "1h", "dnb"),
    219: (N.MARKET_MONEYLINE, "ft", None), 186: (N.MARKET_MONEYLINE, "ft", None),
    202: (N.MARKET_MONEYLINE, "set_1", None), 203: (N.MARKET_MONEYLINE, "set_2", None),
    204: (N.MARKET_MONEYLINE, "set_3", None),
    18: (N.MARKET_OVER_UNDER, "ft", "goals"), 19: (N.MARKET_OVER_UNDER, "ft", "goals_home"),
    20: (N.MARKET_OVER_UNDER, "ft", "goals_away"), 68: (N.MARKET_OVER_UNDER, "1h", "goals"),
    69: (N.MARKET_OVER_UNDER, "1h", "goals_home"), 70: (N.MARKET_OVER_UNDER, "1h", "goals_away"),
    90: (N.MARKET_OVER_UNDER, "2h", "goals"), 91: (N.MARKET_OVER_UNDER, "2h", "goals_home"),
    92: (N.MARKET_OVER_UNDER, "2h", "goals_away"),
    29: (N.MARKET_BTTS, "ft", None), 75: (N.MARKET_BTTS, "1h", None),
    95: (N.MARKET_BTTS, "2h", None),
    165: (N.MARKET_HANDICAP, "ft", "corners"),
    166: (N.MARKET_OVER_UNDER, "ft", "corners"),
    167: (N.MARKET_OVER_UNDER, "ft", "corners_home"),
    168: (N.MARKET_OVER_UNDER, "ft", "corners_away"),
    172: (N.MARKET_ODD_EVEN, "ft", "corners"),
    177: (N.MARKET_OVER_UNDER, "1h", "corners"),
    183: (N.MARKET_ODD_EVEN, "1h", "corners"),
    139: (N.MARKET_OVER_UNDER, "ft", "cards"), 152: (N.MARKET_OVER_UNDER, "1h", "cards"),
    26: (N.MARKET_ODD_EVEN, "ft", "goals"),
    27: (N.MARKET_ODD_EVEN, "ft", "goals_home"),
    28: (N.MARKET_ODD_EVEN, "ft", "goals_away"),
    74: (N.MARKET_ODD_EVEN, "1h", "goals"),
    9223: (N.MARKET_OVER_UNDER, "ft", "shots"),
    9224: (N.MARKET_OVER_UNDER, "ft", "shots_home"),
    9225: (N.MARKET_OVER_UNDER, "ft", "shots_away"),
    9226: (N.MARKET_OVER_UNDER, "ft", "shots_on_target"),
    9227: (N.MARKET_OVER_UNDER, "ft", "shots_on_target_home"),
    9228: (N.MARKET_OVER_UNDER, "ft", "shots_on_target_away"),
    9428: (N.MARKET_OVER_UNDER, "ft", "offsides"),
    9429: (N.MARKET_OVER_UNDER, "ft", "offsides_home"),
    9430: (N.MARKET_OVER_UNDER, "ft", "offsides_away"),
    9432: (N.MARKET_OVER_UNDER, "ft", "fouls"),
    9433: (N.MARKET_OVER_UNDER, "ft", "fouls_home"),
    9434: (N.MARKET_OVER_UNDER, "ft", "fouls_away"),
    225: (N.MARKET_OVER_UNDER, "ft", "points"), 227: (N.MARKET_OVER_UNDER, "ft", "points_home"),
    228: (N.MARKET_OVER_UNDER, "ft", "points_away"),
    229: (N.MARKET_ODD_EVEN, "ft", "points"),
    9127: (N.MARKET_OVER_UNDER, "ft", "threes"),
    9128: (N.MARKET_OVER_UNDER, "ft", "threes_home"),
    9129: (N.MARKET_OVER_UNDER, "ft", "threes_away"),
    236: (N.MARKET_OVER_UNDER, "q1", "points"),
    756: (N.MARKET_OVER_UNDER, "q1", "points_home"),
    757: (N.MARKET_OVER_UNDER, "q1", "points_away"),
    302: (N.MARKET_MONEYLINE, "q1", "dnb"),
    303: (N.MARKET_HANDICAP, "q1", "points"),
    304: (N.MARKET_ODD_EVEN, "q1", "points"),
    189: (N.MARKET_OVER_UNDER, "ft", "games"), 314: (N.MARKET_OVER_UNDER, "ft", "sets"),
    16: (N.MARKET_HANDICAP, "ft", "asian_goals"), 7016: (N.MARKET_HANDICAP, "ft", "asian_goals"),
    223: (N.MARKET_HANDICAP, "ft", "points"), 66: (N.MARKET_HANDICAP, "1h", "asian_goals"),
    187: (N.MARKET_HANDICAP, "ft", "games"), 188: (N.MARKET_HANDICAP, "ft", "sets"),
}
_CAPTURED_MARKET_IDS = {
    1, 10, 60, 63, 11, 64, 18, 19, 20, 26, 27, 28, 68, 69, 70, 74, 29, 75,
    165, 166, 167, 168, 172, 177, 183, 139, 152, 7016, 66,
    9223, 9224, 9225, 9226, 9227, 9228,
    9428, 9429, 9430, 9432, 9433, 9434,
    229, 9127, 9128, 9129, 236, 756, 757, 302, 303, 304,
}
_ACTIVE_AVAILABILITY = {"active", "open", "available", "opened", "disponible", "activa", "activo"}
_SUSPENDED_AVAILABILITY = {"suspended", "suspendida", "suspendido", "closed", "inactive", "unavailable", "bloqueado", "bloqueada"}
_REMOVED_AVAILABILITY = {"removed", "withdrawn", "withdrawal", "retired", "retiree", "deleted", "retirada", "retirado", "eliminada", "eliminado"}

_RAW_MATCH_FIELDS = (
    "matchId", "sportId", "status", "period", "live", "reallyLive", "matchStart",
    "categoryId", "tournamentId", "competitor1Name", "competitor2Name", "mainBetId",
    "bets", "title",
)
_RAW_BET_FIELDS = (
    "betId", "marketId", "betTypeName", "betTitle", "betName", "specialBetValue",
    "outcomes", "available", "status",
)
_RAW_OUTCOME_FIELDS = ("id", "label", "code", "available", "status")
_SENSITIVE_RAW_TEXT = re.compile(
    r"(?i)\b(?:bearer\s+[A-Za-z0-9._~+/-]+=*|(?:api[_-]?key|access[_-]?token|refresh[_-]?token|"
    r"auth(?:orization)?|session(?:[_-]?id)?|cookie|password|credential)\s*[:=])|"
    r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}"
)


def _raw_market_projection(state: Dict[str, Any]) -> Dict[str, Any]:
    """Reté només camps públics necessaris per reproduir la normalització.

    La projecció evita persistir blocs opacs de sessió, capçaleres, dades de
    compte o camps aliens als mercats que puguin aparèixer a PRELOADED_STATE.
    """
    def pick_map(source: Any, fields: Tuple[str, ...]) -> Dict[str, Dict[str, Any]]:
        if not isinstance(source, dict):
            return {}
        result: Dict[str, Dict[str, Any]] = {}
        for key, value in source.items():
            key_text = str(key)
            if not key_text.isascii() or not key_text.isdecimal() or len(key_text) > 24:
                continue
            if not isinstance(value, dict):
                continue
            picked: Dict[str, Any] = {}
            for field in fields:
                item = value.get(field)
                if isinstance(item, list):
                    if field in ("bets", "outcomes"):
                        picked[field] = [
                            entry for entry in item
                            if (
                                (isinstance(entry, int) and not isinstance(entry, bool)
                                 and len(str(entry)) <= 24)
                                or (isinstance(entry, str) and entry.isascii()
                                    and entry.isdecimal() and len(entry) <= 24)
                            )
                        ]
                    continue
                if item is None or isinstance(item, (bool, int, float)):
                    if field in value and isinstance(item, (bool, int, float)):
                        picked[field] = item
                    continue
                if isinstance(item, str) and len(item) <= 256 and not _SENSITIVE_RAW_TEXT.search(item):
                    picked[field] = item
            result[key_text] = picked
        return result

    odds = state.get("odds")
    safe_odds: Dict[str, Any] = {}
    if isinstance(odds, dict):
        for key, value in odds.items():
            key_text = str(key)
            if not key_text.isascii() or not key_text.isdecimal() or len(key_text) > 24:
                continue
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                safe_odds[key_text] = value
            elif isinstance(value, str) and len(value) <= 32:
                try:
                    float(value)
                except ValueError:
                    continue
                safe_odds[key_text] = value

    return {
        "matches": pick_map(state.get("matches"), _RAW_MATCH_FIELDS),
        "bets": pick_map(state.get("bets"), _RAW_BET_FIELDS),
        "outcomes": pick_map(state.get("outcomes"), _RAW_OUTCOME_FIELDS),
        "odds": safe_odds,
        "sports": pick_map(state.get("sports"), ("sportName", "name")),
        "categories": pick_map(state.get("categories"), ("categoryName", "name")),
        "tournaments": pick_map(state.get("tournaments"), ("tournamentName", "name")),
    }


def extract_preloaded_state(html: str) -> Dict[str, Any]:
    """Extreu i descodifica el JSON de `var PRELOADED_STATE`."""
    idx = html.find(_PREFIX)
    if idx == -1:
        alt = "PRELOADED_STATE = "
        idx = html.find(alt)
        if idx == -1:
            raise ParseError("PRELOADED_STATE absent: resposta de bloqueig o format nou")
        start = idx + len(alt)
    else:
        start = idx + len(_PREFIX)
    decoder = json.JSONDecoder()
    try:
        state, _ = decoder.raw_decode(html[start:])
    except json.JSONDecodeError as exc:
        raise ParseError(f"PRELOADED_STATE no és JSON vàlid: {exc}") from exc
    if not isinstance(state, dict):
        raise ParseError("PRELOADED_STATE no és un objecte JSON")
    return state


def _epoch_to_utc(epoch: Any) -> Optional[datetime]:
    try:
        val = float(epoch)
    except (TypeError, ValueError):
        return None
    if val <= 0:
        return None
    if val > 1e11:
        val /= 1000.0
    try:
        return datetime.fromtimestamp(val, tz=timezone.utc)
    except (OSError, OverflowError, ValueError):
        return None


def _market_variant(label: str) -> Optional[str]:
    low = N._clean_label(label)
    if "corner" in low or "córner" in low:
        return "corners"
    if "tarjeta" in low:
        return "cards"
    if "tiros a puerta" in low or "a puerta" in low:
        return "shots_on_target"
    if "tiros" in low or "remates" in low:
        return "shots"
    if "fuera de juego" in low or "fueras de juego" in low:
        return "offsides"
    if "falta" in low:
        return "fouls"
    if "triple" in low:
        return "threes"
    if "juego" in low:
        return "games"
    if "punto" in low:
        return "points"
    if "set" in low:
        return "sets"
    if "gol" in low:
        return "goals"
    return None


def _period_from_label(label: str) -> Optional[str]:
    low = N._clean_label(label)
    if low.startswith(("1a mitad", "1a part", "primer tiempo", "1er tiempo", "1st half")):
        return "1h"
    if low.startswith(("2a mitad", "2a part", "segundo tiempo", "2nd half")):
        return "2h"
    if low.startswith(("1er cuarto", "1o cuarto", "1º cuarto", "primer cuarto", "1st quarter")):
        return "q1"
    sets = {
        "1": r"1(?:a|o|er|st)?|primer(?:o)?",
        "2": r"2(?:a|o|do|nd)?|segundo",
        "3": r"3(?:a|o|er|rd)?|tercer(?:o)?",
        "4": r"4(?:a|o|th)?|cuarto",
        "5": r"5(?:a|o|th)?|quinto",
    }
    for number, ordinal in sets.items():
        if re.search(rf"\b(?:(?:{ordinal}) set|set {number})\b", low):
            return f"set_{number}"
    return None


def _team_total_scope(label: str, match: Dict[str, Any]) -> Optional[str]:
    """Separa totals d'equip dels totals de partit quan l'etiqueta ho permet."""
    low = N._clean_label(label)
    found = []
    for side, field in (("home", "competitor1Name"), ("away", "competitor2Name")):
        name = N._clean_label(str(match.get(field) or ""))
        if name and re.search(rf"(?<!\w){re.escape(name)}(?!\w)", low):
            found.append(side)
    return found[0] if len(found) == 1 else None


def _availability_status(*objects: Dict[str, Any]) -> OddsStatus:
    """Mapeja estats explícits sense tractar com a activa una selecció retirada."""
    unavailable = False
    uncertain = False
    for obj in objects:
        if not isinstance(obj, dict):
            continue
        available = obj.get("available")
        if available is False or available == 0 or (
            isinstance(available, str) and available.strip().lower() in {"false", "0", "no"}
        ):
            unavailable = True
        status = obj.get("status")
        if not isinstance(status, str) or not status.strip():
            continue
        clean = N._clean_label(status).replace("_", " ").replace("-", " ")
        if clean in _REMOVED_AVAILABILITY:
            return OddsStatus.REMOVED
        if clean in _SUSPENDED_AVAILABILITY:
            unavailable = True
        elif clean not in _ACTIVE_AVAILABILITY:
            uncertain = True
    if unavailable:
        return OddsStatus.SUSPENDED
    if uncertain:
        return OddsStatus.UNKNOWN
    return OddsStatus.ACTIVE


def _merge_latest_records(
    records: List[OddsRecord],
    indexes: Dict[
        Tuple[str, str, str, str, Optional[str], Optional[str], Optional[str], bool, Optional[str]],
        int,
    ],
    new_records: List[OddsRecord],
) -> None:
    """Deduplica quotes natives equivalents i conserva la captura més recent.

    Els identificadors natius poden coincidir mentre canvien el període, la
    línia o la variant. Aquestes dimensions i la regla de liquidació formen
    part de la identitat normalitzada perquè cap merge amagui mercats diferents.
    """
    for record in new_records:
        key = (
            str(record.event_id), str(record.market_id), str(record.selection_id),
            record.market_type, record.market_period, record.market_line,
            record.market_variant, record.is_boosted, record.settlement_rule,
        )
        index = indexes.get(key)
        if index is None:
            indexes[key] = len(records)
            records.append(record)
        elif record.captured_at > records[index].captured_at:
            records[index] = record


def _line_from_special(special: Any) -> Optional[str]:
    """specialBetValue pot portar 'total=2.5' o 'handicap=-1.5' (o separats per '|')."""
    for part in str(special or "").split("|"):
        key, _, value = part.partition("=")
        if key.strip().lower() in ("total", "handicap", "hcp", "line"):
            return N.canonical_line(value)
    return None


def _milestone_line_from_special(special: Any, sbv_key: Optional[str]) -> Optional[str]:
    if sbv_key is None:
        return "0.5"
    target = sbv_key.lower()
    for part in str(special or "").split("|"):
        key, _, value = part.partition("=")
        if key.strip().lower() == target:
            try:
                val = float(value.strip().replace(",", "."))
            except ValueError:
                return None
            if val >= 1.0:
                return N.canonical_line(val - 0.5)
            return None
    return None


def _matches_priority_competition(comp_low: str, priority_comps: List[str]) -> bool:
    if not comp_low or not priority_comps or _PRIORITY_EXCLUDE_RE.search(comp_low):
        return False
    for token in priority_comps:
        if token == "nba":
            if re.search(r"\bnba\b", comp_low):
                return True
        elif token == "premier league":
            if "premier league" in comp_low and not any(
                bad in comp_low for bad in ("rwanda", "uganda", "kenya", "ghana", "egypt", "nigeria", "india")
            ):
                return True
        elif token in comp_low:
            return True
    return False


def _market_spec(market_id, sport, label, outcome_count):
    spec = _WINAMAX_MARKETS.get(market_id)
    if not spec:
        return None
    market_type, period, variant = spec
    low = N._clean_label(label)
    if market_id in (16, 7016, 66, 223, 187, 188, 165, 303) and outcome_count != 2:
        return (N.MARKET_OTHER, period, None)
    if market_id == 1 and sport != "soccer" and outcome_count == 2:
        if sport == "basketball":
            if "prorroga incluida" in low or "incluyendo prorroga" in low:
                variant = "incl_ot"
            elif "sin prorroga" in low or "tiempo reglamentario" in low:
                variant = "regulation"
            else:
                variant = "winamax_overtime_unspecified"
        else:
            variant = None
        return (N.MARKET_MONEYLINE, period, variant)
    if sport == "basketball" and market_id in (66, 68, 69, 70, 90, 91, 92, 74):
        variant = {
            "asian_goals": "points",
            "goals": "points",
            "goals_home": "points_home",
            "goals_away": "points_away",
        }.get(variant, variant)
    if market_id not in _CAPTURED_MARKET_IDS:
        metric = (variant or "").split("_")[0]
        if market_type == N.MARKET_HANDICAP and (
            "handicap" not in low or (metric == "asian" and "asiatico" not in low)
        ):
            return (N.MARKET_OTHER, period, None)
        if market_type == N.MARKET_OVER_UNDER and ("total" not in low or _market_variant(label) != metric):
            return (N.MARKET_OTHER, period, None)
        if market_type == N.MARKET_BTTS and "ambos equipos" not in low:
            return (N.MARKET_OTHER, period, None)
        if market_type == N.MARKET_MONEYLINE and (outcome_count != 2 or not re.search(r"ganador|resultado|victoria", low)):
            return (N.MARKET_OTHER, period, None)
        if period != "ft" and _period_from_label(label) != period:
            return (N.MARKET_OTHER, period, None)
    if sport == "basketball" and period == "ft":
        if market_type == N.MARKET_MONEYLINE and variant != "dnb":
            variant = "incl_ot" if "prorroga incluida" in low or "incluyendo prorroga" in low else None
        elif variant and variant.startswith("points"):
            if "sin prorroga" in low or "tiempo reglamentario" in low:
                variant += "_regulation"
            elif "prorroga incluida" not in low and "incluyendo prorroga" not in low:
                variant += "_winamax"
    return market_type, period, variant


class WinamaxScraper(BaseScraper):
    key = "winamax"
    name = "Winamax Espanya"
    version = "2.1"

    def __init__(self, app_config: AppConfig, scraper_config: ScraperConfig):
        super().__init__(app_config, scraper_config)
        self._last_bytes_transferred = 0
        self._metrics_lock = Lock()
        self.last_coverage_metrics: Dict[str, Any] = {}
        self.raw_payloads: Dict[str, Tuple[str, datetime]] = {}
        self._raw_payload_bytes = 0
        self._raw_payload_lock = Lock()
        self._max_raw_cycle_bytes = max(0, int(scraper_config.options.get("max_raw_cycle_bytes", 8 * 1024 * 1024)))
        self._detail_queue_path = worktree_path(
            scraper_config.options.get("detail_queue_path", "data/tmp/winamax_detail_queue.json")
        )

    # ---------------------------------------------------------------- transport

    def _fetch_html(self, url: str, *, retry_rate_limited: bool = True) -> str:
        http_cfg = self.config.http

        def attempt() -> str:
            result = fetch_text_curl(
                url,
                timeout=http_cfg.curl_timeout_seconds,
                extra_headers={"Accept-Language": "es-ES,es;q=0.9"},
            )
            with self._metrics_lock:
                self._last_bytes_transferred += result.bytes_transferred or 0
            if result.error == "blocked":
                raise BlockedError(f"Winamax ha denegat l'accés (bloqueig explícit) a {url}")
            if result.error == "rate_limited":
                exc = RateLimitedError(f"rate limit a {url}")
                exc.retry_after = result.retry_after
                raise exc
            if result.error == "timeout":
                raise NetworkError(f"timeout a {url}")
            if result.error is not None:
                raise NetworkError(f"error de xarxa a {url}: {result.error}")
            return result.text

        return run_with_retries(
            attempt,
            max_attempts=http_cfg.max_attempts,
            base=http_cfg.backoff_base_seconds,
            max_backoff=http_cfg.backoff_max_seconds,
            retry_rate_limited=retry_rate_limited,
            on_retry=lambda attempt, msg, wait: logger.warning(
                "Winamax retry %d: %s (esperant %.1fs)", attempt, msg, wait
            ),
        )

    def _capture_raw_state(
        self, state: Dict[str, Any], fetched_at: Optional[datetime] = None
    ) -> Optional[str]:
        if not self.config.storage.keep_raw_payloads or self._max_raw_cycle_bytes <= 0:
            return None
        safe = json.dumps(
            _raw_market_projection(state), ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
        encoded_size = len(safe.encode("utf-8"))
        if encoded_size > self.config.storage.max_raw_payload_bytes:
            return None
        digest = hashlib.sha256(safe.encode("utf-8")).hexdigest()
        with self._raw_payload_lock:
            if digest not in self.raw_payloads:
                if self._raw_payload_bytes + encoded_size > self._max_raw_cycle_bytes:
                    return None
                self.raw_payloads[digest] = (safe, fetched_at or utcnow())
                self._raw_payload_bytes += encoded_size
        return digest

    def take_raw_payloads(self) -> Dict[str, Tuple[str, datetime]]:
        """Retira els payloads temporals perquè el pipeline els persisteixi."""
        with self._raw_payload_lock:
            payloads = self.raw_payloads
            self.raw_payloads = {}
            self._raw_payload_bytes = 0
            return payloads

    def _load_detail_cursors(self) -> Dict[str, str]:
        try:
            state = json.loads(self._detail_queue_path.read_text(encoding="utf-8"))
            cursors = state.get("next_event_by_sport", {}) if isinstance(state, dict) else {}
            if isinstance(cursors, dict):
                return {str(k): str(v) for k, v in cursors.items()}
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError) as exc:
            logger.warning("Winamax: no s'ha pogut llegir el cursor incremental (%s)", type(exc).__name__)
        return {}

    def _save_detail_cursors(self, cursors: Dict[str, str]) -> None:
        temp_path: Optional[Path] = None
        try:
            self._detail_queue_path.parent.mkdir(parents=True, exist_ok=True)
            temp_dir = worktree_path("data/tmp")
            temp_dir.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=temp_dir, prefix="winamax-detail-", suffix=".tmp", delete=False
            ) as handle:
                temp_path = Path(handle.name)
                json.dump({"version": 1, "next_event_by_sport": cursors}, handle, sort_keys=True)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_path, self._detail_queue_path)
        except OSError as exc:
            logger.warning("Winamax: no s'ha pogut persistir el cursor incremental (%s)", type(exc).__name__)
            if temp_path is not None:
                try:
                    temp_path.unlink(missing_ok=True)
                except OSError:
                    pass

    @contextmanager
    def _detail_queue_lock(self) -> Iterator[None]:
        """Serialitza selecció, consultes i checkpoints entre processos."""
        lock_path = self._detail_queue_path.with_name(self._detail_queue_path.name + ".lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with lock_path.open("a+b") as handle:
            if os.name == "nt":
                import msvcrt

                handle.seek(0, os.SEEK_END)
                if handle.tell() == 0:
                    handle.write(b"\0")
                    handle.flush()
                handle.seek(0)
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                except OSError as exc:
                    raise TimeoutError("la cua de detall ja està bloquejada") from exc
                try:
                    yield
                finally:
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as exc:
                    raise TimeoutError("la cua de detall ja està bloquejada") from exc
                try:
                    yield
                finally:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def _select_detail_events(
        self, records: List[OddsRecord], max_details: int
    ) -> Tuple[List[str], List[Dict[str, str]]]:
        priority_comps = [
            str(c).strip().lower()
            for c in (self.scraper_config.options.get("priority_competitions") or [])
            if str(c).strip()
        ]
        cursors = self._load_detail_cursors()
        selected: List[str] = []
        checkpoints: List[Dict[str, str]] = []

        if priority_comps and max_details > 0:
            priority_slots = max(0, min(max_details, int(self.scraper_config.options.get("priority_slots", 16))))
            priority_max_hours = float(self.scraper_config.options.get("priority_max_hours", 30.0))
            event_info: Dict[str, Tuple[str, str, Optional[datetime]]] = {}
            for record in records:
                if not record.event_id or record.is_boosted:
                    continue
                eid = str(record.event_id)
                comp_low = str(record.competition or "").strip().lower()
                prev = event_info.get(eid)
                if prev is None or (not prev[1] and comp_low) or (prev[2] is None and record.start_time_utc is not None):
                    event_info[eid] = (record.sport, comp_low or (prev[1] if prev else ""), record.start_time_utc or (prev[2] if prev else None))

            now = utcnow()
            prio_candidates: List[Tuple[int, float, int, int | str, str]] = []
            for eid, (sport, comp_low, start_dt) in event_info.items():
                if not _matches_priority_competition(comp_low, priority_comps):
                    continue
                if start_dt is not None:
                    delta_s = (start_dt - now).total_seconds()
                    if delta_s < -600.0 or delta_s > priority_max_hours * 3600.0:
                        continue
                nba_rank = 0 if (sport == "basketball" and re.search(r"\bnba\b", comp_low)) else 1
                start_ts = start_dt.timestamp() if start_dt is not None else float("inf")
                prio_candidates.append((nba_rank, start_ts, not eid.isdigit(), int(eid) if eid.isdigit() else eid, eid))

            prio_candidates.sort(key=lambda item: (item[0], item[1], item[2], item[3]))
            for item in prio_candidates[:priority_slots]:
                selected.append(item[4])
                checkpoints.append(dict(cursors))

        selected_set = set(selected)
        by_sport: Dict[str, List[str]] = defaultdict(list)
        for record in records:
            if record.event_id and not record.is_boosted:
                eid = str(record.event_id)
                if eid not in selected_set:
                    by_sport[record.sport].append(eid)
        by_sport = {sport: sorted(set(ids), key=lambda value: (not value.isdigit(), int(value) if value.isdigit() else value))
                    for sport, ids in by_sport.items()}

        queues: Dict[str, deque[str]] = {}
        start_indexes: Dict[str, int] = {}
        for sport, ids in by_sport.items():
            start = ids.index(cursors[sport]) if cursors.get(sport) in ids else 0
            start_indexes[sport] = start
            queues[sport] = deque(ids[start:] + ids[:start])

        sport_order = sorted(queues)
        next_sport = cursors.get("__next_sport__")
        if next_sport in sport_order:
            start_sport = sport_order.index(next_sport)
            sport_order = sport_order[start_sport:] + sport_order[:start_sport]

        progress = dict(cursors)
        while queues and max_details > 0 and len(selected) < max_details:
            for sport in sport_order:
                if sport not in queues:
                    continue
                event_id = queues[sport].popleft()
                selected.append(event_id)
                ids = by_sport[sport]
                progress[sport] = ids[(ids.index(event_id) + 1) % len(ids)]
                progress["__next_sport__"] = sport_order[(sport_order.index(sport) + 1) % len(sport_order)]
                checkpoints.append(dict(progress))
                if not queues[sport]:
                    del queues[sport]
                if len(selected) >= max_details:
                    break
        for sport, ids in by_sport.items():
            if sport not in progress or progress[sport] not in ids:
                progress[sport] = ids[0]
        if checkpoints:
            checkpoints[-1] = progress
        return selected, checkpoints

    # ------------------------------------------------------------------ parsing

    def _resolve_sport_slug(self, sport_id: Any, state: Dict[str, Any]) -> str:
        try:
            sid = int(sport_id)
        except (TypeError, ValueError):
            return "unknown"
        if sid in SPORT_ID_MAP:
            return SPORT_ID_MAP[sid]
        sports_dict = state.get("sports") or {}
        sp_info = sports_dict.get(str(sid))
        if isinstance(sp_info, dict):
            name = sp_info.get("sportName") or sp_info.get("name")
            if name:
                return N.normalize_team_name(str(name)).replace(" ", "_")
        return f"winamax_sport_{sid}"

    @staticmethod
    def _resolve_competition_name(match: Dict[str, Any], state: Dict[str, Any], fallback: Optional[str]) -> Optional[str]:
        cats = state.get("categories") or {}
        tourns = state.get("tournaments") or {}
        cat_name = str((cats.get(str(match.get("categoryId"))) or {}).get("categoryName") or "").strip()
        tourn_name = str((tourns.get(str(match.get("tournamentId"))) or {}).get("tournamentName") or "").strip()
        composed = f"{cat_name} - {tourn_name}".strip(" -")
        return composed or fallback

    def _build_record(
        self,
        match: Dict[str, Any],
        bet: Dict[str, Any],
        outcome: Dict[str, Any],
        odd: Any,
        outcome_id: Any,
        *,
        competition: Optional[str],
        state: Dict[str, Any],
        raw_ref: Optional[str] = None,
        captured_at: Optional[datetime] = None,
        is_boosted: bool = False,
        max_stake: Optional[float] = None,
        boost_label: Optional[str] = None,
        settlement_rule: Optional[str] = None,
    ) -> Optional[OddsRecord]:
        """Converteix una tripleta (match, bet, outcome) a OddsRecord."""
        label = str(bet.get("betTypeName") or bet.get("betTitle") or "").strip()
        raw_market_id = str(bet.get("marketId") or "")
        mkt_id_num = int(raw_market_id) if raw_market_id.isdigit() else None
        sport = self._resolve_sport_slug(match.get("sportId"), state)

        spec = _market_spec(mkt_id_num, sport, label, len(bet.get("outcomes") or []))
        market_period = _period_from_label(label)
        if mkt_id_num in (534, 8016):
            spec = (N.MARKET_OTHER, None, f"winamax_{mkt_id_num}")
        handled_prop = False
        if mkt_id_num in _NBA_PLAYER_PROP_BETS and " - " in label:
            market_type = N.MARKET_PLAYER_PROP
            variant = _NBA_PLAYER_PROP_BETS[int(mkt_id_num)]
            player_name = label.rsplit(" - ", 1)[-1].strip()
            line = _line_from_special(bet.get("specialBetValue"))
            sel_base = N.canonical_selection(str(outcome.get("label") or ""), N.MARKET_OVER_UNDER)
            selection = f"{player_name}|{sel_base}" if player_name else sel_base
            handled_prop = True
        elif mkt_id_num in _NBA_PLAYER_PROP_MILESTONE_BETS and " - " in label:
            player_name = label.rsplit(" - ", 1)[-1].strip()
            m_line = _line_from_special(bet.get("specialBetValue"))
            sel_base = N.canonical_selection(str(outcome.get("label") or ""), N.MARKET_OVER_UNDER)
            if player_name and m_line and sel_base == N.SEL_OVER:
                market_type = N.MARKET_PLAYER_PROP
                variant = _NBA_PLAYER_PROP_MILESTONE_BETS[int(mkt_id_num)]
                line = m_line
                market_period = "ft"
                selection = f"{player_name}|{N.SEL_OVER}"
                handled_prop = True
        elif sport == "soccer" and mkt_id_num in _SOCCER_PLAYER_PROP_MILESTONE_BETS:
            prop_variant, sbv_key = _SOCCER_PLAYER_PROP_MILESTONE_BETS[int(mkt_id_num)]
            player_name = str(outcome.get("label") or "").strip()
            m_line = _milestone_line_from_special(bet.get("specialBetValue"), sbv_key)
            if player_name and N._clean_label(player_name) not in _NON_PLAYER_LABELS and m_line:
                market_type = N.MARKET_PLAYER_PROP
                variant = prop_variant
                line = m_line
                market_period = "ft"
                selection = f"{player_name}|{N.SEL_OVER}"
                handled_prop = True

        if not handled_prop:
            market_type = N.canonical_market_type(label)
            if market_type == N.MARKET_1X2 and sport in ("basketball", "tennis", "volleyball", "table_tennis", "badminton", "snooker", "darts", "mma", "boxing") and len(bet.get("outcomes") or []) == 2:
                market_type = N.MARKET_MONEYLINE
            variant = _market_variant(label)
            if spec is not None:
                market_type, market_period, variant = spec
            if market_type == N.MARKET_DOUBLE_CHANCE and sport != "soccer":
                market_type = N.MARKET_OTHER
            code = outcome.get("code")
            olabel = str(outcome.get("label") or "").strip()

            line = _line_from_special(bet.get("specialBetValue"))
            if market_type == N.MARKET_HANDICAP:
                signed = re.search(r"\s+\(?([+−-]?\d+(?:[.,]\d+)?)\)?$", olabel)
                name = N.normalize_team_name(olabel[:signed.start()] if signed else olabel)
                named_sides = {
                    N.normalize_team_name(match.get("competitor1Name")): N.SEL_HOME,
                    N.normalize_team_name(match.get("competitor2Name")): N.SEL_AWAY,
                }
                selection = named_sides.get(name) if name else None
                normalized = N.home_handicap_line(selection, signed[1]) if signed else line
                if selection is None or normalized is None or (line is not None and line != normalized):
                    market_type, selection = N.MARKET_OTHER, olabel
                else:
                    line = normalized
            elif market_type == N.MARKET_1X2:
                selection = N.canonical_selection(str(code), market_type)
                if selection not in (N.SEL_HOME, N.SEL_DRAW, N.SEL_AWAY):
                    selection = N.canonical_selection(olabel, market_type)
            elif market_type == N.MARKET_DOUBLE_CHANCE:
                selection = self._resolve_double_chance(olabel, match) or N.canonical_selection(olabel, market_type)
                if len(bet.get("outcomes") or []) != 3 or selection not in ("HOME_OR_DRAW", "HOME_OR_AWAY", "DRAW_OR_AWAY"):
                    market_type = N.MARKET_OTHER
            elif market_type == N.MARKET_MONEYLINE:
                c1 = str(match.get("competitor1Name") or "")
                c2 = str(match.get("competitor2Name") or "")
                if str(code) == "1" or (c1 and N.normalize_team_name(olabel) == N.normalize_team_name(c1)):
                    selection = N.SEL_HOME
                elif str(code) == "2" or (c2 and N.normalize_team_name(olabel) == N.normalize_team_name(c2)):
                    selection = N.SEL_AWAY
                else:
                    selection = N.canonical_selection(olabel or str(code), market_type)
            else:
                selection = N.canonical_selection(olabel, market_type)
                if selection == N._clean_label(olabel):
                    selection = N.canonical_selection(str(code), market_type)

            if market_type == N.MARKET_OTHER and olabel:
                selection = olabel

            if selection in ("unknown", ""):
                selection = N._clean_label(olabel or str(code)) or f"outcome_{outcome_id}"

            if market_type == N.MARKET_OVER_UNDER and selection not in (N.SEL_OVER, N.SEL_UNDER):
                market_type = N.MARKET_OTHER

            if line is None and market_type == N.MARKET_OVER_UNDER:
                line = N.canonical_line(N.extract_line(olabel))
            if market_type == N.MARKET_OTHER:
                source_label = N._clean_label(label)[:80]
                variant = f"winamax_{raw_market_id or 'unknown'}:{source_label}" if source_label else (
                    variant or f"winamax_{raw_market_id or 'unknown'}"
                )

            if sport == "basketball" and market_type == N.MARKET_MONEYLINE and variant != "dnb" and (market_period or "ft") == "ft":
                low_label = N._clean_label(label)
                if "prorroga incluida" in low_label or "incluyendo prorroga" in low_label:
                    variant = "incl_ot"
                elif "sin prorroga" in low_label or "tiempo reglamentario" in low_label:
                    variant = "regulation"
                else:
                    variant = variant or "winamax_overtime_unspecified"

            if market_type == N.MARKET_OVER_UNDER and variant in (
                "goals", "corners", "cards", "points", "shots", "shots_on_target", "offsides", "fouls", "threes"
            ):
                scope = _team_total_scope(label, match)
                if scope:
                    variant = f"{variant}_{scope}"
            elif market_type == N.MARKET_ODD_EVEN and spec is None:
                scope = _team_total_scope(label, match)
                if scope and variant in ("goals", "corners", "cards", "points"):
                    variant = f"{variant}_{scope}"
                elif any(tok in N._clean_label(label) for tok in (" por ", "marcado", "equipo")):
                    market_type = N.MARKET_OTHER
                    if olabel:
                        selection = olabel
                    source_label = N._clean_label(label)[:80]
                    variant = f"winamax_{raw_market_id or 'unknown'}:{source_label}" if source_label else f"winamax_{raw_market_id or 'unknown'}"

        status = _availability_status(bet, outcome)
        decimal_odds: Optional[float] = None
        try:
            value = float(odd)
            if value > 1.0:
                decimal_odds = value
            elif status == OddsStatus.ACTIVE:
                status = OddsStatus.UNKNOWN
        except (TypeError, ValueError):
            if status == OddsStatus.ACTIVE:
                status = OddsStatus.UNKNOWN
        match_status = str(match.get("status") or "").upper()
        period_name = str(match.get("period") or "")
        if match_status == "LIVE" or bool(match.get("live") or match.get("reallyLive")) or (
            period_name not in ("not_started", "")
        ):
            phase = Phase.LIVE
        elif match_status == "PREMATCH":
            phase = Phase.PREMATCH
        else:
            phase = Phase.UNKNOWN

        market_period = market_period or ("ft" if market_type != N.MARKET_OTHER else None)
        comp_resolved = self._resolve_competition_name(match, state, competition)
        mid_str = str(match.get("matchId") or match.get("id") or "")

        return OddsRecord(
            bookmaker=self.key,
            sport=sport,
            market_type=market_type,
            selection=selection,
            decimal_odds=decimal_odds,
            odds_status=status,
            event_id=mid_str,
            market_id=str(bet.get("betId") or ""),
            selection_id=str(outcome_id),
            competition=comp_resolved,
            participants=(
                str(match.get("competitor1Name") or ""),
                str(match.get("competitor2Name") or ""),
            ),
            start_time_utc=_epoch_to_utc(match.get("matchStart")),
            phase=phase,
            market_period=market_period,
            market_line=line,
            market_variant=variant,
            captured_at=captured_at or utcnow(),
            event_url=EVENT_URL_TEMPLATE.format(match_id=mid_str),
            raw_ref=raw_ref,
            scraper_version=self.version,
            is_boosted=is_boosted,
            max_stake=max_stake,
            boost_label=boost_label,
            settlement_rule=settlement_rule,
        )

    @staticmethod
    def _resolve_double_chance(label: str, match: Dict[str, Any]) -> Optional[str]:
        low = N._clean_label(label)
        c1 = N.normalize_team_name(match.get("competitor1Name") or "")
        c2 = N.normalize_team_name(match.get("competitor2Name") or "")
        has_draw = "empate" in low or "empat" in low
        in1 = bool(c1) and c1 in low
        in2 = bool(c2) and c2 in low
        if in1 and has_draw:
            return "HOME_OR_DRAW"
        if in2 and has_draw:
            return "DRAW_OR_AWAY"
        if in1 and in2:
            return "HOME_OR_AWAY"
        return None

    def parse_tournament(
        self,
        state: Dict[str, Any],
        *,
        competition: Optional[str] = None,
        raw_ref: Optional[str] = None,
        captured_at: Optional[datetime] = None,
        include_all_loaded_bets: bool = False,
    ) -> List[OddsRecord]:
        """Parseja els esdeveniments prematch/live del PRELOADED_STATE."""
        captured_at = captured_at or utcnow()
        matches = state.get("matches")
        if not isinstance(matches, dict):
            raise ParseError("payload sense 'matches': format de torneig canviat")
        bets = state.get("bets", {})
        odds = state.get("odds", {})
        outcomes = state.get("outcomes", {})
        records: List[OddsRecord] = []
        seen_keys: Set[Tuple[str, str, str]] = set()

        for match_key, match in matches.items():
            if not isinstance(match, dict):
                continue
            status = str(match.get("status") or "").upper()
            if status not in ("PREMATCH", "LIVE"):
                continue

            if include_all_loaded_bets and isinstance(match.get("bets"), list) and match["bets"]:
                bet_ids = match["bets"]
            else:
                main_bet_id = match.get("mainBetId")
                bet_ids = [main_bet_id] if main_bet_id is not None else []

            for bid in bet_ids:
                bet = bets.get(str(bid))
                if not isinstance(bet, dict):
                    continue
                for outcome_id in bet.get("outcomes") or []:
                    outcome = outcomes.get(str(outcome_id))
                    odd = odds.get(str(outcome_id))
                    if not isinstance(outcome, dict):
                        continue
                    record = self._build_record(
                        match, bet, outcome, odd, outcome_id,
                        competition=competition, state=state, raw_ref=raw_ref,
                        captured_at=captured_at,
                    )
                    if record is not None:
                        dk = (str(record.event_id), str(record.market_id), str(record.selection_id))
                        if dk not in seen_keys:
                            seen_keys.add(dk)
                            records.append(record)
        return records

    def parse_match_markets(
        self,
        state: Dict[str, Any],
        *,
        competition: Optional[str] = None,
        match_id: str,
        raw_ref: Optional[str] = None,
        captured_at: Optional[datetime] = None,
        market_id: Optional[str] = None,
        strict: bool = False,
    ) -> List[OddsRecord]:
        """Parseja TOTS els mercats d'una pàgina de partit (payload complet)."""
        captured_at = captured_at or utcnow()
        matches = state.get("matches", {})
        match = matches.get(str(match_id))
        if not isinstance(match, dict):
            raise ParseError(f"el payload de partit no conté el match {match_id}")
        bets = state.get("bets", {})
        odds = state.get("odds", {})
        outcomes = state.get("outcomes", {})
        records: List[OddsRecord] = []
        bet_ids = match.get("bets")
        if strict and not isinstance(bet_ids, list):
            raise ParseError("Winamax: llista de mercats absent")
        bet_ids = bet_ids or []
        if strict:
            status = str(match.get("status") or "").upper()
            if status in ("FINISHED", "CANCELLED", "CANCELED", "CLOSED", "ENDED"):
                return []
            if status not in ("PREMATCH", "LIVE"):
                raise ParseError("Winamax: estat d'esdeveniment desconegut")
        for bet_id in bet_ids:
            bet = bets.get(str(bet_id))
            if market_id is not None and str(bet_id) != market_id:
                continue
            if not isinstance(bet, dict) or not isinstance(bet.get("outcomes"), list):
                if strict:
                    raise ParseError("Winamax: mercat incomplet al detall")
                continue
            for outcome_id in bet["outcomes"]:
                outcome = outcomes.get(str(outcome_id))
                odd = odds.get(str(outcome_id))
                if not isinstance(outcome, dict):
                    if strict:
                        raise ParseError("Winamax: selecció absent al detall")
                    continue
                record = self._build_record(
                    match, bet, outcome, odd, outcome_id,
                    competition=competition, state=state, raw_ref=raw_ref,
                    captured_at=captured_at,
                )
                if record is not None:
                    records.append(replace(record, captured_at=captured_at))
        return records

    def parse_supercuotas(
        self, state: Dict[str, Any], *, raw_ref: Optional[str] = None,
        captured_at: Optional[datetime] = None,
    ) -> List[OddsRecord]:
        """Extreu les Supercuotas (/sports/100000) amb tope màxim en EUR i regla separada."""
        captured_at = captured_at or utcnow()
        matches = state.get("matches") or {}
        bets = state.get("bets") or {}
        outcomes = state.get("outcomes") or {}
        odds = state.get("odds") or {}
        records: List[OddsRecord] = []
        for mid, match in matches.items():
            if not isinstance(match, dict):
                continue
            main_bet = bets.get(str(match.get("mainBetId")))
            if not isinstance(main_bet, dict):
                continue
            bet_title = str(main_bet.get("betTitle") or main_bet.get("betName") or "").strip()
            match_title = str(match.get("title") or "").replace("\xa0", " ").strip()
            m_cap = _MAX_STAKE_RE.search(bet_title) or _MAX_STAKE_RE.search(match_title)
            if m_cap:
                max_stake = float(m_cap.group(1).replace(",", "."))
            else:
                max_stake = None
            boost_label = bet_title or "Winamax Supercuota"
            for oid in main_bet.get("outcomes") or []:
                outcome = outcomes.get(str(oid))
                odd = odds.get(str(oid))
                if not isinstance(outcome, dict):
                    continue
                rec = self._build_record(
                    match, main_bet, outcome, odd, oid,
                    competition=match_title or "Supercuotas",
                    state=state,
                    raw_ref=raw_ref,
                    is_boosted=True,
                    max_stake=max_stake,
                    boost_label=boost_label,
                    settlement_rule="winamax_supercuota",
                    captured_at=captured_at,
                )
                if rec is not None:
                    category = (state.get("categories") or {}).get(str(match.get("categoryId"))) or {}
                    event = parse_supercuota_event_and_sport(match_title, category.get("name"), str(outcome.get("label") or ""))
                    market = parse_supercuota_market(event[2], event[0], *event[1]) if event else None
                    if market:
                        kind, selection, period, line, variant = market
                        rec = replace(rec, sport=event[0], participants=event[1], market_type=kind,
                                      selection=selection, market_period=period, market_line=line, market_variant=variant)
                    else:
                        rec = replace(rec, market_type=N.MARKET_OTHER)
                    records.append(rec)
        return records

    def fetch_event(
        self, event_id: str, *, market_id: Optional[str] = None,
        sport: Optional[str] = None, phase: Phase = Phase.PREMATCH,
    ) -> Optional[list[OddsRecord]]:
        def check() -> list[OddsRecord]:
            if not event_id.isascii() or not event_id.isdecimal():
                raise ParseError("Winamax: identificador d'esdeveniment invàlid")
            response = fetch_text_curl(
                EVENT_URL_TEMPLATE.format(match_id=event_id),
                timeout=10.0, extra_headers={"Accept-Language": "es-ES,es;q=0.9"},
            )
            captured_at = utcnow()
            if response.error == "blocked":
                raise BlockedError("Winamax: accés denegat al detall")
            if response.error == "rate_limited":
                exc = RateLimitedError("Winamax: límit de peticions al detall")
                exc.retry_after = response.retry_after
                raise exc
            if response.status in (404, 410):
                return []
            if not response.ok:
                raise NetworkError("Winamax: detall no disponible")
            state = extract_preloaded_state(response.text)
            if not all(isinstance(state.get(field), dict) for field in ("matches", "bets", "outcomes", "odds")):
                raise ParseError("Winamax: detall incomplet")
            if event_id not in state["matches"]:
                return []
            with self._metrics_lock:
                self._last_bytes_transferred += response.bytes_transferred or 0
            return self.parse_match_markets(
                state, match_id=event_id, raw_ref=None, captured_at=captured_at,
                market_id=market_id, strict=True,
            )

        return self._run_event_check(check)

    # ---------------------------------------------------------------- discovery

    def _discover_sport_ids(self) -> List[int]:
        html = self._fetch_html(HOME_SPORTS_URL)
        state = extract_preloaded_state(html)
        sports = state.get("sports") or {}
        ids: List[int] = []
        for sid_str, info in sports.items():
            if not isinstance(info, dict):
                continue
            try:
                sid = int(sid_str)
            except ValueError:
                continue
            if sid == 100000:
                continue
            match_count = info.get("matchCount")
            if match_count is not None and int(match_count) <= 0:
                continue
            ids.append(sid)
        return sorted(ids)

    def _fetch_event_details(
        self, records: List[OddsRecord], max_details: int, workers: int
    ) -> Tuple[List[OddsRecord], int, int, int]:
        """Recupera un lot acotat i actualitza la cua sota bloqueig exclusiu."""
        max_details = min(40, max(0, int(max_details)))
        workers = min(4, max(1, int(workers)))
        started = time.monotonic()
        detail_records: List[OddsRecord] = []
        requests = 0
        pages_ok = 0
        try:
            with self._detail_queue_lock():
                event_ids, checkpoints = self._select_detail_events(records, max_details)
                last_checkpoint = self._load_detail_cursors()

                def _fetch_ev(mid: str) -> List[OddsRecord]:
                    ev_html = self._fetch_html(
                        EVENT_URL_TEMPLATE.format(match_id=mid), retry_rate_limited=False
                    )
                    fetched_at = utcnow()
                    ev_state = extract_preloaded_state(ev_html)
                    ev_ref = self._capture_raw_state(ev_state, fetched_at=fetched_at)
                    return self.parse_match_markets(
                        ev_state, match_id=mid, raw_ref=ev_ref, captured_at=fetched_at
                    )

                for batch_start in range(0, len(event_ids), workers):
                    batch = event_ids[batch_start:batch_start + workers]
                    requests += len(batch)
                    blocked_error: Optional[BlockedError] = None
                    rate_limited: Optional[RateLimitedError] = None
                    with ThreadPoolExecutor(max_workers=len(batch)) as pool:
                        futures = {pool.submit(_fetch_ev, mid): mid for mid in batch}
                        for future in as_completed(futures):
                            try:
                                detail_records.extend(future.result())
                                pages_ok += 1
                            except BlockedError as exc:
                                blocked_error = exc
                            except RateLimitedError as exc:
                                rate_limited = exc
                                logger.warning(
                                    "Winamax: pausa de detalls per HTTP 429 (%s)", exc.retry_after
                                )
                            except Exception as exc:
                                logger.warning(
                                    "Winamax detall match %s: %s", futures[future], exc
                                )

                    checkpoint_index = min(batch_start + len(batch), len(checkpoints)) - 1
                    if checkpoint_index >= 0:
                        checkpoint = checkpoints[checkpoint_index]
                    else:
                        checkpoint = last_checkpoint
                    if blocked_error is not None:
                        self._save_detail_cursors(last_checkpoint)
                        raise blocked_error
                    if rate_limited is not None:
                        # Reprendre le lot que va limitar Winamax un cop hagi passat
                        # Retry-After; no avancem el cursor sobre aquests esdeveniments.
                        self._save_detail_cursors(last_checkpoint)
                        delay = rate_limited.retry_after
                        if delay is None or delay <= 0:
                            delay = self.config.breaker.cooldown_seconds
                        self._verify_retry_until = max(
                            self._verify_retry_until, time.monotonic() + delay
                        )
                        break
                    self._save_detail_cursors(checkpoint)
                    last_checkpoint = checkpoint
        except TimeoutError:
            logger.info("Winamax: detall omès perquè la cua ja està en ús per un altre procés")
            requests = 0
            pages_ok = 0
            detail_records = []
        elapsed_ms = int((time.monotonic() - started) * 1000)
        return detail_records, requests, pages_ok, elapsed_ms

    # ------------------------------------------------------------------- cicle

    def fetch(self) -> List[OddsRecord]:
        self._last_bytes_transferred = 0
        with self._raw_payload_lock:
            self.raw_payloads = {}
            self._raw_payload_bytes = 0
        opts = self.scraper_config.options
        records: List[OddsRecord] = []
        record_indexes: Dict[
            Tuple[str, str, str, str, Optional[str], Optional[str], Optional[str], bool, Optional[str]],
            int,
        ] = {}
        detail_requests = 0
        detail_pages_ok = 0
        detail_elapsed_ms = 0

        def _append_unique(new_recs: List[OddsRecord]) -> None:
            _merge_latest_records(records, record_indexes, new_recs)

        # Si hi ha URLs explícites configurades (p. ex. tests o perfil acotat), les consultem directament.
        if self.scraper_config.competitions:
            for comp_key, comp_cfg in self.scraper_config.competitions.items():
                url = comp_cfg.get("url")
                if not url:
                    logger.warning("Winamax: competició %s sense URL; ignorada", comp_key)
                    continue
                html = self._fetch_html(url)
                captured_at = utcnow()
                state = extract_preloaded_state(html)
                raw_ref = self._capture_raw_state(state, fetched_at=captured_at)
                _append_unique(self.parse_tournament(
                    state, competition=comp_key, raw_ref=raw_ref, captured_at=captured_at
                ))
        else:
            # Descoberta dinàmica de tots els esports disponibles
            sport_ids = opts.get("sport_ids")
            if not sport_ids:
                sport_ids = self._discover_sport_ids()
            for sid in sport_ids:
                url = SPORT_URL_TEMPLATE.format(sport_id=int(sid))
                html = self._fetch_html(url)
                captured_at = utcnow()
                state = extract_preloaded_state(html)
                raw_ref = self._capture_raw_state(state, fetched_at=captured_at)
                _append_unique(
                    self.parse_tournament(
                        state, competition=None, raw_ref=raw_ref, captured_at=captured_at,
                        include_all_loaded_bets=True,
                    )
                )

            if opts.get("include_supercuotas", True):
                try:
                    sc_html = self._fetch_html(SUPERCUOTAS_URL)
                    sc_captured_at = utcnow()
                    sc_state = extract_preloaded_state(sc_html)
                    sc_ref = self._capture_raw_state(sc_state, fetched_at=sc_captured_at)
                    _append_unique(self.parse_supercuotas(
                        sc_state, raw_ref=sc_ref, captured_at=sc_captured_at
                    ))
                except BlockedError:
                    raise
                except Exception as exc:
                    logger.warning("Winamax Supercuotas error: %s", exc)

        listing_bytes = self._last_bytes_transferred
        # Extracció opcional de mercats complets per partit
        if opts.get("fetch_event_details", False):
            # El màxim és un pressupost per cicle; la cua persistent rota els
            # esdeveniments perquè els primers del llistat no monopolitzin el límit.
            max_details = min(40, max(0, int(opts.get("max_event_details", 40))))
            workers = min(4, max(1, int(opts.get("detail_workers", 4))))
            detail_records, detail_requests, detail_pages_ok, detail_elapsed_ms = (
                self._fetch_event_details(records, max_details, workers)
            )
            _append_unique(detail_records)

        if opts.get("skip_other", False):
            records = [r for r in records if r.market_type != N.MARKET_OTHER or r.is_boosted]

        market_type_counts = Counter(record.market_type for record in records)
        total_bytes = self._last_bytes_transferred
        self.last_coverage_metrics = {
            "events": len({record.event_id for record in records if record.event_id}),
            "markets": len({(record.event_id, record.market_id) for record in records}),
            "market_shapes": len({
                (record.event_id, record.market_type, record.market_period,
                 record.market_line, record.market_variant)
                for record in records
            }),
            "variants": len({
                (record.market_type, record.market_period, record.market_variant)
                for record in records
            }),
            "selections": len({(record.event_id, record.market_id, record.selection_id) for record in records}),
            "market_type_counts": dict(sorted(market_type_counts.items())),
            "detail_requests": detail_requests,
            "detail_pages_ok": detail_pages_ok,
            "detail_elapsed_ms": detail_elapsed_ms,
            "listing_bytes_transferred": listing_bytes,
            "detail_bytes_transferred": max(0, total_bytes - listing_bytes),
            "bytes_transferred": total_bytes,
            "raw_payloads_staged": len(self.raw_payloads),
            "raw_payload_bytes_staged": self._raw_payload_bytes,
        }
        logger.info(
            "Winamax coverage events=%d markets=%d shapes=%d variants=%d selections=%d "
            "details=%d/%d detail_ms=%d bytes_listing=%d bytes_details=%d "
            "raw_payloads=%d raw_bytes=%d market_types=%s",
            self.last_coverage_metrics["events"], self.last_coverage_metrics["markets"],
            self.last_coverage_metrics["market_shapes"], self.last_coverage_metrics["variants"],
            self.last_coverage_metrics["selections"], detail_pages_ok, detail_requests,
            detail_elapsed_ms, listing_bytes, self.last_coverage_metrics["detail_bytes_transferred"],
            self.last_coverage_metrics["raw_payloads_staged"],
            self.last_coverage_metrics["raw_payload_bytes_staged"],
            json.dumps(self.last_coverage_metrics["market_type_counts"], sort_keys=True),
        )

        return records
