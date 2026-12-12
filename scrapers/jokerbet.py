"""Scraper consolidat de Jokerbet Espanya (jokerbet.es / Altenar).

Prioritza la implementació multiesportiva de `feat/jokerbet` (descoberta dinàmica
de tots els esports actius via `GetSportMenu`, `GetEvents`, `GetLivenow`,
`GetEventDetails` i conservació lossless de `MARKET_OTHER`), incorporant la
detecció de Quotes Millorades (`0% margen` / `is_boosted=True`) i control de
codi HTTP / `Retry-After` via `fetch_text_curl`.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple
from urllib.parse import urlencode

from core import normalizer as N
from core.backoff import run_with_retries
from core.config import AppConfig, ScraperConfig
from core.errors import BlockedError, NetworkError, ParseError, RateLimitedError
from core.http_client import fetch_text_curl
from core.schemas import OddsRecord, OddsStatus, Phase, utcnow
from scrapers.base import BaseScraper

logger = logging.getLogger(__name__)

ALTENAR_BASE_URL = "https://sb2frontend-altenar2.biahosted.com/api/widget"
SPORT_MENU_URL = f"{ALTENAR_BASE_URL}/GetSportMenu"
EVENTS_URL = f"{ALTENAR_BASE_URL}/GetEvents"
UPCOMING_BASE_URL = f"{ALTENAR_BASE_URL}/GetUpcoming"
LIVENOW_URL = f"{ALTENAR_BASE_URL}/GetLivenow"
EVENT_DETAILS_URL = f"{ALTENAR_BASE_URL}/GetEventDetails"
EVENT_URL_TEMPLATE = "https://www.jokerbet.es/apuestas-deportivas.html#/event/{event_id}"

COMMON_PARAMS: Dict[str, Any] = {
    "culture": "es-ES",
    "timezoneOffset": -60,
    "integration": "jokerbet",
    "deviceType": 1,
    "numFormat": "en-GB",
    "countryCode": "ES",
}

SPORT_ID_MAP: Dict[int, str] = {
    66: "soccer",
    67: "basketball",
    68: "tennis",
    69: "volleyball",
    70: "hockey",
    71: "boxing",
    72: "badminton",
    73: "handball",
    74: "cricket",
    75: "american_football",
    76: "baseball",
    77: "table_tennis",
    78: "darts",
    80: "floorball",
    81: "snooker",
    83: "waterpolo",
    84: "mma",
    85: "golf",
    88: "futsal",
    89: "cycling",
    90: "specials",
    92: "alpine_skiing",
    93: "biathlon",
    101: "rugby_league",
    102: "rugby",
    103: "motorsport",
    106: "australian_football",
    118: "cross_country_skiing",
    145: "esports",
    146: "efootball",
    147: "ebasket",
    148: "ehockey",
    164: "padel",
    179: "speed_soccer",
}

TOTAL_VARIANT_BY_SPORT: Dict[str, Optional[str]] = {
    "soccer": "goals",
    "futsal": "goals",
    "speed_soccer": "goals",
    "hockey": "goals",
    "ehockey": "goals",
    "handball": "goals",
    "waterpolo": "goals",
    "floorball": "goals",
    "basketball": "points",
    "ebasket": "points",
    "american_football": "points",
    "rugby": "points",
    "rugby_league": "points",
    "volleyball": "points",
    "table_tennis": "points",
    "badminton": "points",
    "tennis": "games",
    "padel": "games",
    "baseball": "runs",
    "cricket": "runs",
}

_1X2_ODD_TYPE_MAP: Dict[int, str] = {1: N.SEL_HOME, 2: N.SEL_DRAW, 3: N.SEL_AWAY}
_DC_ODD_TYPE_MAP: Dict[int, str] = {9: "HOME_OR_DRAW", 10: "HOME_OR_AWAY", 11: "DRAW_OR_AWAY"}
_HANDICAP_ODD_TYPE_MAP: Dict[int, str] = {1714: N.SEL_HOME, 1715: N.SEL_AWAY}
_TOTAL_ODD_TYPE_MAP: Dict[int, str] = {12: N.SEL_OVER, 13: N.SEL_UNDER}
_BTTS_ODD_TYPE_MAP: Dict[int, str] = {74: N.SEL_YES, 76: N.SEL_NO}
_ODD_EVEN_TYPE_MAP: Dict[int, str] = {70: "ODD", 72: "EVEN"}

_MARKET_TYPE_SPEC: Dict[int, Tuple[str, str, Optional[str]]] = {
    1: (N.MARKET_1X2, "ft", None),
    20135: (N.MARKET_1X2, "ft", None),
    60: (N.MARKET_1X2, "1h", None),
    443: (N.MARKET_1X2, "p1", None),
    10: (N.MARKET_DOUBLE_CHANCE, "ft", None),
    63: (N.MARKET_DOUBLE_CHANCE, "1h", None),
    85: (N.MARKET_DOUBLE_CHANCE, "2h", None),
    529: (N.MARKET_DOUBLE_CHANCE, "p1", None),
    186: (N.MARKET_MONEYLINE, "ft", None),
    219: (N.MARKET_MONEYLINE, "ft", None),
    406: (N.MARKET_MONEYLINE, "ft", None),
    202: (N.MARKET_MONEYLINE, "set_1", None),
    203: (N.MARKET_MONEYLINE, "set_2", None),
    204: (N.MARKET_MONEYLINE, "set_3", None),
    11: (N.MARKET_MONEYLINE, "ft", "dnb"),
    86: (N.MARKET_MONEYLINE, "2h", "dnb"),
    459: (N.MARKET_MONEYLINE, "p1", "dnb"),
    16: (N.MARKET_HANDICAP, "ft", "__sport__"),
    187: (N.MARKET_HANDICAP, "ft", "games"),
    188: (N.MARKET_HANDICAP, "ft", "sets"),
    223: (N.MARKET_HANDICAP, "ft", "points"),
    410: (N.MARKET_HANDICAP, "ft", "goals"),
    66: (N.MARKET_HANDICAP, "1h", "__sport__"),
    460: (N.MARKET_HANDICAP, "p1", "goals"),
    176: (N.MARKET_HANDICAP, "1h", "corners"),
    18: (N.MARKET_OVER_UNDER, "ft", "__sport__"),
    189: (N.MARKET_OVER_UNDER, "ft", "games"),
    225: (N.MARKET_OVER_UNDER, "ft", "points"),
    314: (N.MARKET_OVER_UNDER, "ft", "sets"),
    68: (N.MARKET_OVER_UNDER, "1h", "__sport__"),
    90: (N.MARKET_OVER_UNDER, "2h", "__sport__"),
    446: (N.MARKET_OVER_UNDER, "p1", "goals"),
    166: (N.MARKET_OVER_UNDER, "ft", "corners"),
    167: (N.MARKET_OVER_UNDER, "ft", "corners_home"),
    168: (N.MARKET_OVER_UNDER, "ft", "corners_away"),
    177: (N.MARKET_OVER_UNDER, "1h", "corners"),
    139: (N.MARKET_OVER_UNDER, "ft", "cards"),
    140: (N.MARKET_OVER_UNDER, "ft", "cards_home"),
    141: (N.MARKET_OVER_UNDER, "ft", "cards_away"),
    152: (N.MARKET_OVER_UNDER, "1h", "cards"),
    19: (N.MARKET_OVER_UNDER, "ft", "goals_home"),
    20: (N.MARKET_OVER_UNDER, "ft", "goals_away"),
    227: (N.MARKET_OVER_UNDER, "ft", "points_home"),
    228: (N.MARKET_OVER_UNDER, "ft", "points_away"),
    15739: (N.MARKET_OVER_UNDER, "ft", "offsides"),
    15730: (N.MARKET_OVER_UNDER, "ft", "offsides_home"),
    15731: (N.MARKET_OVER_UNDER, "ft", "offsides_away"),
    29: (N.MARKET_BTTS, "ft", None),
    75: (N.MARKET_BTTS, "1h", None),
    95: (N.MARKET_BTTS, "2h", None),
    229: (N.MARKET_ODD_EVEN, "ft", "__sport__"),
    94: (N.MARKET_ODD_EVEN, "2h", "__sport__"),
    172: (N.MARKET_ODD_EVEN, "ft", "corners"),
    183: (N.MARKET_ODD_EVEN, "1h", "corners"),
    64: (N.MARKET_MONEYLINE, "1h", "dnb"),
    88: (N.MARKET_HANDICAP, "2h", "__sport__"),
    190: (N.MARKET_OVER_UNDER, "ft", "games_home"),
    191: (N.MARKET_OVER_UNDER, "ft", "games_away"),
    69: (N.MARKET_OVER_UNDER, "1h", "__sport___home"),
    70: (N.MARKET_OVER_UNDER, "1h", "__sport___away"),
    91: (N.MARKET_OVER_UNDER, "2h", "__sport___home"),
    92: (N.MARKET_OVER_UNDER, "2h", "__sport___away"),
    178: (N.MARKET_OVER_UNDER, "1h", "corners_home"),
    179: (N.MARKET_OVER_UNDER, "1h", "corners_away"),
    153: (N.MARKET_OVER_UNDER, "1h", "cards_home"),
    154: (N.MARKET_OVER_UNDER, "1h", "cards_away"),
    2256: (N.MARKET_OVER_UNDER, "ft", "threes"),
    2257: (N.MARKET_OVER_UNDER, "ft", "threes_home"),
    2258: (N.MARKET_OVER_UNDER, "ft", "threes_away"),
    2264: (N.MARKET_OVER_UNDER, "ft", "assists"),
    2265: (N.MARKET_OVER_UNDER, "ft", "assists_home"),
    2266: (N.MARKET_OVER_UNDER, "ft", "assists_away"),
    2268: (N.MARKET_OVER_UNDER, "ft", "steals"),
    2269: (N.MARKET_OVER_UNDER, "ft", "steals_home"),
    2270: (N.MARKET_OVER_UNDER, "ft", "steals_away"),
    2272: (N.MARKET_OVER_UNDER, "ft", "blocks"),
    2273: (N.MARKET_OVER_UNDER, "ft", "blocks_home"),
    2274: (N.MARKET_OVER_UNDER, "ft", "blocks_away"),
    236: (N.MARKET_OVER_UNDER, "q1", "points"),
    756: (N.MARKET_OVER_UNDER, "q1", "points_home"),
    757: (N.MARKET_OVER_UNDER, "q1", "points_away"),
    302: (N.MARKET_MONEYLINE, "q1", "dnb"),
    303: (N.MARKET_HANDICAP, "q1", "points"),
    304: (N.MARKET_ODD_EVEN, "q1", "points"),
    26: (N.MARKET_ODD_EVEN, "ft", "goals"),
    74: (N.MARKET_ODD_EVEN, "1h", "__sport__"),
    198: (N.MARKET_ODD_EVEN, "ft", "games"),
}


def _slugify(text: str, *, max_len: int = 48) -> str:
    norm = unicodedata.normalize("NFKD", str(text or "").strip().lower())
    ascii_only = "".join(c for c in norm if not unicodedata.combining(c))
    slug = re.sub(r"[^a-z0-9]+", "_", ascii_only).strip("_")
    return slug[:max_len] or "unknown"


def _sport_slug(sport_id: Any, sport_name: Optional[str] = None) -> str:
    if sport_id is not None:
        try:
            sid = int(sport_id)
            if sid in SPORT_ID_MAP:
                return SPORT_ID_MAP[sid]
        except (TypeError, ValueError):
            pass
    if sport_name:
        return _slugify(sport_name, max_len=32)
    return f"altenar_sport_{sport_id}"


def _parse_iso_utc(raw: Any) -> Optional[datetime]:
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _index_by_id(items: Any) -> Dict[int, Dict[str, Any]]:
    if not isinstance(items, list):
        return {}
    out: Dict[int, Dict[str, Any]] = {}
    for item in items:
        if isinstance(item, dict) and item.get("id") is not None:
            out[int(item["id"])] = item
    return out


def _flatten_odd_ids(market: Dict[str, Any]) -> List[int]:
    raw_ids: List[int] = []
    seen: Set[int] = set()

    def add_id(val: Any) -> None:
        if val is None:
            return
        try:
            oid = int(val)
        except (TypeError, ValueError):
            return
        if oid not in seen:
            seen.add(oid)
            raw_ids.append(oid)

    for key in ("oddIds", "desktopOddIds", "mobileOddIds"):
        seq = market.get(key)
        if not isinstance(seq, list):
            continue
        for item in seq:
            if isinstance(item, list):
                for sub in item:
                    add_id(sub)
            else:
                add_id(item)
    return raw_ids


def _infer_other_period(market_name: str) -> Optional[str]:
    clean = N._clean_label(market_name)
    if clean.startswith(("1a mitad", "1a part", "1o mitad", "1º mitad", "primer tiempo", "1st half")):
        return "1h"
    if clean.startswith(("2a mitad", "2a part", "2o mitad", "2º mitad", "segundo tiempo", "2nd half")):
        return "2h"
    if clean.startswith(("primer periodo", "primero periodo", "1st period")):
        return "p1"
    if clean.startswith(("primer set", "1st set")):
        return "set_1"
    return None


_JB_PRIORITY_TOP_LEAGUES = (
    "spain - laliga", "laliga", "la liga", "england - premier league",
    "italy - serie a", "germany - bundesliga", "france - ligue 1",
    "champions league", "europa league", "euroleague", "euroliga",
    "acb", "liga endesa",
)
_JB_PRIORITY_EXCLUDE_RE = re.compile(
    r"\b(?:women|femenin[oa]|ladies|u19|u21|u23|reserve|reserves|wnba|2k|rwanda|uganda|kenya|ghana|nigeria|egypt)\b",
    re.IGNORECASE,
)


def _jokerbet_detail_priority(
    eid: int,
    phase: Phase,
    meta: Optional[Tuple[str, str, Optional[datetime]]],
    now: datetime,
) -> Tuple[int, float, int]:
    sport_slug, comp_low, start_dt = meta or ("", "", None)
    start_ts = start_dt.timestamp() if start_dt is not None else float("inf")
    hrs = ((start_dt - now).total_seconds() / 3600.0) if start_dt is not None else 0.0
    is_soon = (start_dt is None) or (-0.2 <= hrs <= 36.0)
    excluded = bool(_JB_PRIORITY_EXCLUDE_RE.search(comp_low))

    if phase is Phase.PREMATCH and is_soon and not excluded:
        if sport_slug == "basketball" and re.search(r"\bnba\b", comp_low):
            prio = 0
        elif ("premier league" in comp_low and "england" in comp_low) or any(
            tok in comp_low for tok in _JB_PRIORITY_TOP_LEAGUES if "premier league" not in tok
        ):
            prio = 1
        else:
            prio = 2
    elif phase is Phase.PREMATCH:
        prio = 2
    else:
        prio = 3
    return prio, start_ts, int(eid)


class JokerbetScraper(BaseScraper):
    key = "jokerbet"
    name = "Jokerbet Espanya"
    version = "0.3"

    def __init__(self, app_config: AppConfig, scraper_config: ScraperConfig):
        super().__init__(app_config, scraper_config)
        self._last_bytes_transferred = 0
        self._bytes_lock = threading.Lock()
        self._options = self._load_options()
        self._event_meta: Dict[int, Tuple[str, str, Optional[datetime]]] = {}

    def _load_options(self) -> Dict[str, Any]:
        opts: Dict[str, Any] = {
            "fetch_event_details": True,
            "detail_workers": 4,
            "max_event_details": 0,   # 0 = sense límit artificial
            "champ_batch_size": 25,
            "include_live": True,
            "sport_ids": None,
        }
        opts.update(self.scraper_config.options)
        comp_opts = (self.scraper_config.competitions or {}).get("_options")
        if isinstance(comp_opts, dict):
            opts.update(comp_opts)
        return opts

    # ---------------------------------------------------------------- URLs

    @staticmethod
    def _build_url(base_url: str, **extra: Any) -> str:
        params = dict(COMMON_PARAMS)
        params.update({k: v for k, v in extra.items() if v is not None})
        return f"{base_url}?{urlencode(params)}"

    @classmethod
    def build_sport_menu_url(cls, *, period: int = 0) -> str:
        return cls._build_url(SPORT_MENU_URL, period=int(period))

    @classmethod
    def build_events_url(cls, champ_ids: Iterable[int], *, page: int = 1) -> str:
        ids_csv = ",".join(str(int(c)) for c in champ_ids)
        extra: Dict[str, Any] = {"champIds": ids_csv}
        if page > 1:
            extra["page"] = int(page)
        return cls._build_url(EVENTS_URL, **extra)

    @classmethod
    def build_upcoming_url(cls, sport_id: int, *, event_count: int = 50, page: int = 1) -> str:
        extra: Dict[str, Any] = {"sportId": int(sport_id), "eventCount": int(event_count)}
        if page > 1:
            extra["page"] = int(page)
        return cls._build_url(UPCOMING_BASE_URL, **extra)

    @classmethod
    def build_livenow_url(cls, *, sport_id: int = 0, event_count: int = 100, page: int = 1) -> str:
        extra: Dict[str, Any] = {"sportId": int(sport_id), "eventCount": int(event_count)}
        if page > 1:
            extra["page"] = int(page)
        return cls._build_url(LIVENOW_URL, **extra)

    @classmethod
    def build_event_details_url(cls, event_id: int | str) -> str:
        return cls._build_url(EVENT_DETAILS_URL, eventId=int(event_id), showNonBoosts="false")

    # ---------------------------------------------------------------- transport

    def _fetch_json(self, url: str, *, verification: bool = False) -> Tuple[Optional[Dict[str, Any]], str]:
        http_cfg = self.config.http

        def attempt() -> Optional[str]:
            result = fetch_text_curl(url, timeout=10.0 if verification else http_cfg.curl_timeout_seconds)
            if verification and result.status in (404, 410) and result.error != "blocked":
                return None
            with self._bytes_lock:
                self._last_bytes_transferred += result.bytes_transferred or 0
            if result.error == "blocked":
                raise BlockedError(f"Jokerbet ha denegat l'accés a {url}")
            if result.error == "rate_limited":
                exc = RateLimitedError(f"Jokerbet rate limit a {url}")
                exc.retry_after = result.retry_after
                raise exc
            if result.error is not None:
                raise NetworkError(f"error de xarxa ({result.error}) a {url}")
            return result.text

        raw_text = run_with_retries(
            attempt,
            max_attempts=1 if verification else http_cfg.max_attempts,
            base=http_cfg.backoff_base_seconds,
            max_backoff=http_cfg.backoff_max_seconds,
            on_retry=lambda n, msg, wait: logger.warning(
                "Jokerbet retry %d: %s (esperant %.1fs)", n, msg, wait
            ),
        )
        if raw_text is None:
            return None, "not_found"
        try:
            payload = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            raise ParseError(f"Jokerbet resposta no és JSON vàlid: {exc}") from exc
        if payload is None:
            return None, ""
        if not isinstance(payload, dict):
            raise ParseError("Jokerbet payload no és un objecte JSON")
        raw_ref = hashlib.sha256(raw_text.encode("utf-8")).hexdigest()
        return payload, raw_ref

    # ------------------------------------------------------------------ mapping

    @staticmethod
    def _sport_variant(sport_slug: str) -> Optional[str]:
        return TOTAL_VARIANT_BY_SPORT.get(sport_slug)

    def _resolve_market(
        self,
        market: Dict[str, Any],
        odd: Dict[str, Any],
        *,
        sport_slug: str,
        participants: Optional[Tuple[str, ...]],
        raw_sha256: Optional[str],
    ) -> Tuple[str, str, Optional[str], Optional[str], Optional[str], Optional[str], bool]:
        m_type_id = market.get("typeId")
        m_name = str(market.get("name") or "")
        m_name_low = m_name.lower()
        is_boosted = (
            "mejorada" in m_name_low
            or "boost" in m_name_low
            or "0%" in m_name_low
            or "supercuota" in m_name_low
            or "super cuota" in m_name_low
        )
        o_name = str(odd.get("name") or "").strip()
        o_type_id = odd.get("typeId")

        line_raw = odd.get("sv") if odd.get("sv") is not None else market.get("sv")
        line = str(line_raw).strip().split("|", 1)[0] if line_raw is not None else None

        type_id = int(m_type_id) if str(m_type_id).isdigit() else None
        spec = _MARKET_TYPE_SPEC.get(type_id)
        if spec is not None:
            mtype, period, variant_override = spec
            variant = self._sport_variant(sport_slug) if variant_override == "__sport__" else variant_override
            if variant_override and variant_override.startswith("__sport___"):
                metric = self._sport_variant(sport_slug)
                variant = metric + variant_override[len("__sport__"):] if metric else None
                if not metric:
                    mtype = N.MARKET_OTHER
            if type_id == 219 and sport_slug == "basketball":
                variant = "incl_ot"
            if type_id in (203, 204):
                label = N._clean_label(m_name)
                ordinal = "2|segundo" if type_id == 203 else "3|tercer"
                number = "2" if type_id == 203 else "3"
                if sport_slug != "tennis" or not re.search(rf"\b(?:set {number}|(?:{ordinal})\w* set)\b", label):
                    mtype = N.MARKET_OTHER

            sel: Optional[str] = None
            if mtype == N.MARKET_1X2:
                sel = _1X2_ODD_TYPE_MAP.get(o_type_id) or N.canonical_selection(o_name, N.MARKET_1X2)
                if sel not in (N.SEL_HOME, N.SEL_DRAW, N.SEL_AWAY):
                    sel = None
                    norm_o = N.normalize_team_name(o_name)
                    if norm_o in ("empate", "empat", "draw", "x"):
                        sel = N.SEL_DRAW
                    elif participants and len(participants) >= 2:
                        if norm_o == N.normalize_team_name(participants[0]):
                            sel = N.SEL_HOME
                        elif norm_o == N.normalize_team_name(participants[1]):
                            sel = N.SEL_AWAY
            elif mtype == N.MARKET_DOUBLE_CHANCE:
                sel = _DC_ODD_TYPE_MAP.get(o_type_id)
                if sel is None and participants and len(participants) >= 2:
                    sel = self._resolve_dc_from_names(o_name, participants[0], participants[1])
            elif mtype == N.MARKET_MONEYLINE:
                if o_type_id == 1:
                    sel = N.SEL_HOME
                elif o_type_id in (2, 3):
                    sel = N.SEL_AWAY
                elif participants and len(participants) >= 2:
                    norm_o = N.normalize_team_name(o_name)
                    if norm_o == N.normalize_team_name(participants[0]):
                        sel = N.SEL_HOME
                    elif norm_o == N.normalize_team_name(participants[1]):
                        sel = N.SEL_AWAY
            elif mtype == N.MARKET_HANDICAP:
                sel = _HANDICAP_ODD_TYPE_MAP.get(o_type_id)
                if sel is None and participants and len(participants) >= 2:
                    norm_o = N.normalize_team_name(o_name)
                    if N.normalize_team_name(participants[0]) in norm_o:
                        sel = N.SEL_HOME
                    elif N.normalize_team_name(participants[1]) in norm_o:
                        sel = N.SEL_AWAY
                line = N.home_handicap_line(sel, o_name, label=True)
            elif mtype == N.MARKET_OVER_UNDER:
                sel = _TOTAL_ODD_TYPE_MAP.get(o_type_id) or N.canonical_selection(o_name, N.MARKET_OVER_UNDER)
                if sel not in (N.SEL_OVER, N.SEL_UNDER):
                    sel = None
                if line is None:
                    line = N.extract_line(o_name)
            elif mtype == N.MARKET_BTTS:
                sel = _BTTS_ODD_TYPE_MAP.get(o_type_id) or N.canonical_selection(o_name, N.MARKET_BTTS)
                if sel not in (N.SEL_YES, N.SEL_NO):
                    sel = None
            elif mtype == N.MARKET_ODD_EVEN:
                sel = _ODD_EVEN_TYPE_MAP.get(o_type_id) or N.canonical_selection(o_name, N.MARKET_ODD_EVEN)
                if sel not in ("ODD", "EVEN"):
                    sel = None

            if sel is not None:
                clean_line = N.canonical_line(line) if mtype in (N.MARKET_OVER_UNDER, N.MARKET_HANDICAP) else None
                return mtype, sel, period, clean_line, variant, raw_sha256, is_boosted

        type_tag = str(m_type_id) if m_type_id is not None else "none"
        market_slug = _slugify(m_name)
        variant_other = f"altenar_{type_tag}:{market_slug}"
        sel_other = o_name or (f"type_{o_type_id}" if o_type_id is not None else f"odd_{odd.get('id')}")
        period_other = _infer_other_period(m_name)
        meta_parts = [raw_sha256] if raw_sha256 else []
        meta_parts.append(f"typeId={type_tag}")
        meta_parts.append(f"market={m_name}")
        return N.MARKET_OTHER, sel_other, period_other, line, variant_other, "|".join(meta_parts), is_boosted

    @staticmethod
    def _resolve_dc_from_names(label: str, home: str, away: str) -> Optional[str]:
        low = N._clean_label(label)
        c1 = N.normalize_team_name(home)
        c2 = N.normalize_team_name(away)
        has_draw = "empate" in low or "empat" in low or "draw" in low
        in1 = bool(c1) and c1 in low
        in2 = bool(c2) and c2 in low
        if in1 and has_draw and not in2:
            return "HOME_OR_DRAW"
        if in2 and has_draw and not in1:
            return "DRAW_OR_AWAY"
        if in1 and in2:
            return "HOME_OR_AWAY"
        return None

    def _build_record(
        self,
        *,
        event_id: str,
        sport_slug: str,
        competition: Optional[str],
        participants: Optional[Tuple[str, ...]],
        start_time_utc: Optional[datetime],
        phase: Phase,
        market: Dict[str, Any],
        odd: Dict[str, Any],
        raw_sha256: Optional[str],
        seen_keys: Set[Tuple[str, str, str]],
    ) -> Optional[OddsRecord]:
        m_type, sel, m_period, m_line, m_variant, raw_ref, is_boosted = self._resolve_market(
            market,
            odd,
            sport_slug=sport_slug,
            participants=participants,
            raw_sha256=raw_sha256,
        )
        if self._options.get("skip_other", False) and m_type == N.MARKET_OTHER and not is_boosted:
            return None

        raw_price = odd.get("price")
        decimal_odds: Optional[float] = None
        try:
            val = float(raw_price)
            if val > 1.0:
                decimal_odds = val
        except (TypeError, ValueError):
            decimal_odds = None

        if odd.get("oddStatus") == 0 and decimal_odds is not None:
            odds_status = OddsStatus.ACTIVE
        else:
            odds_status = OddsStatus.SUSPENDED

        market_id = str(market.get("id") or "")
        boost_label = "Jokerbet Cuota Mejorada (0% margen)" if is_boosted else None
        settlement_rule = "jokerbet_boost" if is_boosted else None
        probe = OddsRecord(
            bookmaker=self.key,
            sport=sport_slug,
            market_type=m_type,
            selection=sel,
            decimal_odds=decimal_odds,
            odds_status=odds_status,
            event_id=event_id,
            market_id=market_id,
            selection_id=str(odd.get("id") or ""),
            competition=competition,
            participants=participants,
            start_time_utc=start_time_utc,
            phase=phase,
            market_period=m_period,
            market_line=m_line,
            market_variant=m_variant,
            event_url=EVENT_URL_TEMPLATE.format(event_id=event_id),
            raw_ref=raw_ref,
            scraper_version=self.version,
            is_boosted=is_boosted,
            boost_label=boost_label,
            settlement_rule=settlement_rule,
        )

        dedup_key = (event_id, probe.compatibility_key, probe.selection)
        if dedup_key in seen_keys:
            if m_type == N.MARKET_OTHER:
                alt_variant = f"{m_variant}_{market_id}" if m_variant else market_id
                probe = OddsRecord(
                    bookmaker=probe.bookmaker,
                    sport=probe.sport,
                    market_type=probe.market_type,
                    selection=probe.selection,
                    decimal_odds=probe.decimal_odds,
                    odds_status=probe.odds_status,
                    event_id=probe.event_id,
                    market_id=probe.market_id,
                    selection_id=probe.selection_id,
                    competition=probe.competition,
                    participants=probe.participants,
                    start_time_utc=probe.start_time_utc,
                    phase=probe.phase,
                    market_period=probe.market_period,
                    market_line=probe.market_line,
                    market_variant=alt_variant,
                    event_url=probe.event_url,
                    raw_ref=probe.raw_ref,
                    scraper_version=probe.scraper_version,
                    is_boosted=probe.is_boosted,
                    boost_label=probe.boost_label,
                    settlement_rule=probe.settlement_rule,
                )
                dedup_key = (event_id, probe.compatibility_key, probe.selection)
                if dedup_key in seen_keys:
                    probe = OddsRecord(
                        bookmaker=probe.bookmaker,
                        sport=probe.sport,
                        market_type=probe.market_type,
                        selection=f"{probe.selection}#{probe.selection_id}",
                        decimal_odds=probe.decimal_odds,
                        odds_status=probe.odds_status,
                        event_id=probe.event_id,
                        market_id=probe.market_id,
                        selection_id=probe.selection_id,
                        competition=probe.competition,
                        participants=probe.participants,
                        start_time_utc=probe.start_time_utc,
                        phase=probe.phase,
                        market_period=probe.market_period,
                        market_line=probe.market_line,
                        market_variant=probe.market_variant,
                        event_url=probe.event_url,
                        raw_ref=probe.raw_ref,
                        scraper_version=probe.scraper_version,
                        is_boosted=probe.is_boosted,
                        boost_label=probe.boost_label,
                        settlement_rule=probe.settlement_rule,
                    )
                    dedup_key = (event_id, probe.compatibility_key, probe.selection)
            else:
                return None

        if probe.validation_problems():
            return None
        seen_keys.add(dedup_key)
        return probe

    # ------------------------------------------------------------------ parsers

    def parse_upcoming(
        self,
        payload: Dict[str, Any],
        *,
        raw_ref: Optional[str] = None,
        phase_override: Optional[Phase] = None,
    ) -> List[OddsRecord]:
        for required_key in ("events", "markets", "odds"):
            if not isinstance(payload.get(required_key), list):
                raise ParseError(f"Jokerbet payload sense llista '{required_key}'")

        sports_by_id = _index_by_id(payload.get("sports"))
        cats_by_id = _index_by_id(payload.get("categories"))
        champs_by_id = _index_by_id(payload.get("champs"))
        comps_by_id = _index_by_id(payload.get("competitors"))
        markets_by_id = _index_by_id(payload.get("markets"))
        odds_by_id = _index_by_id(payload.get("odds"))

        records: List[OddsRecord] = []
        for ev in payload["events"]:
            if not isinstance(ev, dict):
                continue
            event_id = str(ev.get("id") or "")
            if not event_id:
                continue

            comp_ids = ev.get("competitorIds") or []
            resolved_names = [
                str(comps_by_id[int(cid)]["name"]).strip()
                for cid in comp_ids
                if cid is not None and int(cid) in comps_by_id and comps_by_id[int(cid)].get("name")
            ]
            if not resolved_names:
                continue
            participants = tuple(resolved_names)

            sport_id = ev.get("sportId")
            sport_name = (sports_by_id.get(int(sport_id)) or {}).get("name") if sport_id is not None else None
            sport_slug = _sport_slug(sport_id, sport_name)

            cat_name = (cats_by_id.get(int(ev["catId"])) or {}).get("name") if ev.get("catId") is not None else None
            champ_name = (champs_by_id.get(int(ev["champId"])) or {}).get("name") if ev.get("champId") is not None else None
            competition = f"{cat_name} - {champ_name}" if (cat_name and champ_name) else (champ_name or cat_name or None)

            start_time_utc = _parse_iso_utc(ev.get("startDate"))
            phase = phase_override or (Phase.LIVE if ev.get("isLive") else Phase.PREMATCH)

            seen_odd_ids: Set[int] = set()
            seen_keys: Set[Tuple[str, str, str]] = set()
            for mid in ev.get("marketIds") or []:
                market = markets_by_id.get(int(mid))
                if not market:
                    continue
                for oid in _flatten_odd_ids(market):
                    if oid in seen_odd_ids:
                        continue
                    odd = odds_by_id.get(oid)
                    if not odd:
                        continue
                    seen_odd_ids.add(oid)
                    rec = self._build_record(
                        event_id=event_id,
                        sport_slug=sport_slug,
                        competition=competition,
                        participants=participants,
                        start_time_utc=start_time_utc,
                        phase=phase,
                        market=market,
                        odd=odd,
                        raw_sha256=raw_ref,
                        seen_keys=seen_keys,
                    )
                    if rec is not None:
                        records.append(rec)
        return records

    def parse_event_details(
        self,
        payload: Dict[str, Any],
        *,
        phase: Phase = Phase.PREMATCH,
        raw_ref: Optional[str] = None,
        strict: bool = False,
    ) -> List[OddsRecord]:
        captured_at = utcnow()
        if not isinstance(payload, dict) or payload.get("id") is None:
            raise ParseError("Jokerbet GetEventDetails sense 'id' d'esdeveniment")
        if not isinstance(payload.get("markets"), list) or not isinstance(payload.get("odds"), list):
            raise ParseError("Jokerbet GetEventDetails sense 'markets' o 'odds'")

        event_id = str(payload["id"])
        sport_obj = payload.get("sport") if isinstance(payload.get("sport"), dict) else {}
        sport_slug = _sport_slug(sport_obj.get("id"), sport_obj.get("name"))

        cat_obj = payload.get("category") if isinstance(payload.get("category"), dict) else {}
        champ_obj = payload.get("champ") if isinstance(payload.get("champ"), dict) else {}
        cat_name = cat_obj.get("name")
        champ_name = champ_obj.get("name")
        competition = f"{cat_name} - {champ_name}" if (cat_name and champ_name) else (champ_name or cat_name or None)

        comps_raw = payload.get("competitors") or []
        resolved_names = [
            str(c["name"]).strip()
            for c in comps_raw
            if isinstance(c, dict) and c.get("name")
        ]
        participants = tuple(resolved_names) if resolved_names else None
        start_time_utc = _parse_iso_utc(payload.get("startDate"))

        odds_by_id = _index_by_id(payload.get("odds"))
        all_markets: List[Dict[str, Any]] = []
        all_markets.extend(m for m in payload.get("markets") or [] if isinstance(m, dict))
        all_markets.extend(m for m in payload.get("childMarkets") or [] if isinstance(m, dict))

        if strict and (
            any(not isinstance(item, dict) or item.get("id") is None for item in payload["odds"])
            or any(not isinstance(item, dict) or item.get("id") is None for item in payload["markets"])
        ):
            raise ParseError("Jokerbet: mercats o seleccions invàlids al detall")

        seen_odd_ids: Set[int] = set()
        seen_keys: Set[Tuple[str, str, str]] = set()
        records: List[OddsRecord] = []

        for market in all_markets:
            for oid in _flatten_odd_ids(market):
                if oid in seen_odd_ids:
                    continue
                odd = odds_by_id.get(oid)
                if not odd:
                    if strict:
                        raise ParseError("Jokerbet: falta una selecció del detall")
                    continue
                seen_odd_ids.add(oid)
                rec = self._build_record(
                    event_id=event_id,
                    sport_slug=sport_slug,
                    competition=competition,
                    participants=participants,
                    start_time_utc=start_time_utc,
                    phase=phase,
                    market=market,
                    odd=odd,
                    raw_sha256=raw_ref,
                    seen_keys=seen_keys,
                )
                if rec is not None:
                    records.append(replace(rec, captured_at=captured_at))

        return records

    def fetch_event(
        self, event_id: str, *, market_id: Optional[str] = None,
        sport: Optional[str] = None, phase: Phase = Phase.PREMATCH,
    ) -> Optional[list[OddsRecord]]:
        def check() -> list[OddsRecord]:
            payload, raw_ref = self._fetch_json(self.build_event_details_url(int(event_id)), verification=True)
            if payload is None and raw_ref == "not_found":
                return []
            if payload is None or str(payload.get("id")) != event_id:
                raise ParseError("Jokerbet: el detall no identifica l'esdeveniment")
            actual_phase = (
                Phase.LIVE if payload.get("isLive") is True
                else Phase.PREMATCH if payload.get("isLive") is False else phase
            )
            records = self.parse_event_details(payload, phase=actual_phase, raw_ref=raw_ref, strict=True)
            return [
                r for r in records
                if (market_id is None or r.market_id == market_id)
                and (not self._options.get("skip_other", False) or r.market_type != N.MARKET_OTHER or r.is_boosted)
            ]

        return self._run_event_check(check)

    # ---------------------------------------------------------------- discovery

    def _selected_sport_ids(self) -> Optional[Set[int]]:
        explicit = self._options.get("sport_ids")
        if isinstance(explicit, list) and explicit:
            return {int(x) for x in explicit}

        comps = self.scraper_config.competitions or {}
        from_comps: Set[int] = set()
        for key, comp_cfg in comps.items():
            if key == "_options" or not isinstance(comp_cfg, dict):
                continue
            sid = comp_cfg.get("sport_id")
            if sid is not None:
                from_comps.add(int(sid))
        return from_comps or None

    def discover_champ_ids(self) -> List[int]:
        menu, _ = self._fetch_json(self.build_sport_menu_url(period=0))
        if not menu:
            raise ParseError("GetSportMenu ha retornat buit")

        selected = self._selected_sport_ids()
        sports = menu.get("sports") or []
        cats_by_id = _index_by_id(menu.get("categories"))

        champ_ids: List[int] = []
        seen_champs: Set[int] = set()
        for sp in sports:
            if not isinstance(sp, dict):
                continue
            sid = sp.get("id")
            if sid is None or (sp.get("count") or 0) <= 0:
                continue
            if selected is not None and int(sid) not in selected:
                continue
            for cat_id in sp.get("catIds") or []:
                cat = cats_by_id.get(int(cat_id))
                if not cat:
                    continue
                for cid in cat.get("champIds") or []:
                    cid_int = int(cid)
                    if cid_int not in seen_champs:
                        seen_champs.add(cid_int)
                        champ_ids.append(cid_int)
        return champ_ids

    def discover_events(self) -> Tuple[Dict[int, Phase], List[OddsRecord]]:
        champ_ids = self.discover_champ_ids()
        batch_size = max(1, int(self._options.get("champ_batch_size", 25)))
        include_live = bool(self._options.get("include_live", True))
        selected = self._selected_sport_ids()
        need_summary = (not self._options.get("fetch_event_details", True)) or (
            int(self._options.get("max_event_details", 0)) > 0
        )

        event_phases: Dict[int, Phase] = {}
        fallback_by_event: Dict[int, List[OddsRecord]] = {}
        self._event_meta = {}

        def _record_event_meta(ev_obj: Dict[str, Any], cats_by_id: Dict[int, Dict[str, Any]], champs_by_id: Dict[int, Dict[str, Any]]) -> None:
            eid = int(ev_obj["id"])
            sp_slug = _sport_slug(ev_obj.get("sportId"))
            cat_name = None
            champ_name = None
            try:
                if ev_obj.get("catId") is not None:
                    cat_name = (cats_by_id.get(int(ev_obj["catId"])) or {}).get("name")
            except (TypeError, ValueError):
                pass
            try:
                if ev_obj.get("champId") is not None:
                    champ_name = (champs_by_id.get(int(ev_obj["champId"])) or {}).get("name")
            except (TypeError, ValueError):
                pass
            comp_low = (f"{cat_name} - {champ_name}" if (cat_name and champ_name) else (champ_name or cat_name or "")).lower()
            self._event_meta[eid] = (sp_slug, comp_low, _parse_iso_utc(ev_obj.get("startDate")))

        for i in range(0, len(champ_ids), batch_size):
            batch = champ_ids[i : i + batch_size]
            page = 1
            while True:
                payload, raw_ref = self._fetch_json(self.build_events_url(batch, page=page))
                if not payload:
                    break
                cats_by_id = _index_by_id(payload.get("categories"))
                champs_by_id = _index_by_id(payload.get("champs"))
                for ev in payload.get("events") or []:
                    if isinstance(ev, dict) and ev.get("id") is not None:
                        eid = int(ev["id"])
                        event_phases.setdefault(eid, Phase.LIVE if ev.get("isLive") else Phase.PREMATCH)
                        _record_event_meta(ev, cats_by_id, champs_by_id)
                if need_summary:
                    for rec in self.parse_upcoming(payload, raw_ref=raw_ref):
                        if rec.event_id:
                            fallback_by_event.setdefault(int(rec.event_id), []).append(rec)
                page_count = int(payload.get("pageCount") or 1)
                if page >= page_count:
                    break
                page += 1

        if include_live:
            page = 1
            while True:
                payload, raw_ref = self._fetch_json(self.build_livenow_url(sport_id=0, event_count=100, page=page))
                if not payload:
                    break
                cats_by_id = _index_by_id(payload.get("categories"))
                champs_by_id = _index_by_id(payload.get("champs"))
                live_evs = payload.get("events") or []
                for ev in live_evs:
                    if not isinstance(ev, dict) or ev.get("id") is None:
                        continue
                    if selected is not None and ev.get("sportId") is not None and int(ev["sportId"]) not in selected:
                        continue
                    eid = int(ev["id"])
                    event_phases[eid] = Phase.LIVE
                    _record_event_meta(ev, cats_by_id, champs_by_id)
                if need_summary:
                    for rec in self.parse_upcoming(payload, raw_ref=raw_ref, phase_override=Phase.LIVE):
                        if rec.event_id and int(rec.event_id) in event_phases:
                            fallback_by_event.setdefault(int(rec.event_id), []).append(rec)
                page_count = int(payload.get("pageCount") or 1)
                if page >= page_count or not live_evs:
                    break
                page += 1

        fallback_records: List[OddsRecord] = []
        for eid, recs in fallback_by_event.items():
            target_phase = event_phases.get(eid, Phase.PREMATCH)
            for rec in recs:
                if rec.phase != target_phase:
                    rec = replace(rec, phase=target_phase)
                fallback_records.append(rec)
        return event_phases, fallback_records

    def _fetch_one_event_details(self, event_id: int, phase: Phase) -> List[OddsRecord]:
        url = self.build_event_details_url(event_id)
        payload, raw_ref = self._fetch_json(url)
        if not payload:
            return []
        return self.parse_event_details(payload, phase=phase, raw_ref=raw_ref)

    def fetch(self) -> List[OddsRecord]:
        with self._bytes_lock:
            self._last_bytes_transferred = 0

        event_phases, summary_records = self.discover_events()
        if not event_phases:
            return summary_records

        if not self._options.get("fetch_event_details", True):
            return summary_records

        max_details = int(self._options.get("max_event_details", 0))
        now_prio = utcnow()
        items = sorted(
            event_phases.items(),
            key=lambda kv: _jokerbet_detail_priority(kv[0], kv[1], self._event_meta.get(kv[0]), now_prio),
        )
        if max_details > 0:
            items = items[:max_details]

        workers = max(1, int(self._options.get("detail_workers", 4)))
        records: List[OddsRecord] = []
        failures = 0

        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {
                pool.submit(self._fetch_one_event_details, eid, phase): eid
                for eid, phase in items
            }
            for fut in as_completed(futures):
                eid = futures[fut]
                try:
                    records.extend(fut.result())
                except BlockedError:
                    for pending in futures:
                        pending.cancel()
                    raise
                except (NetworkError, ParseError) as exc:
                    failures += 1
                    logger.warning("Jokerbet error detall event %s: %s", eid, exc)

        if not summary_records and not records and failures == len(items):
            raise NetworkError(f"Jokerbet tots els {failures} detalls d'esdeveniments han fallat")

        # El detall preval quan retorna la mateixa selecció, i conserva la resta del llistat.
        by_selection = {
            (r.event_id, r.market_id, r.selection_id): r for r in (*summary_records, *records)
        }
        return list(by_selection.values())
