"""Scraper consolidat de Paf Espanya (Kambi `pafes`).

Combina la infraestructura de `feat/paf` (contracte injectable `PafRequest`/`PafResponse`,
ETag/304, bloqueig persistent, `Retry-After`, `MARKET_OTHER` lossless i `raw_payloads`)
amb els endpoints reals verificats de `pafes` a `eu-offering-api.kambicdn.com`.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import re
from collections.abc import Callable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Dict, List, Literal, Optional, Set, Tuple

from core import normalizer as N
from core.config import AppConfig, ScraperConfig
from core.errors import BlockedError, ParseError, RateLimitedError, ScraperError
from core.http_client import fetch_httpx, new_httpx_client
from core.normalizer import MARKET_OTHER
from core.schemas import OddsRecord, OddsStatus, Phase, utcnow
from scrapers.base import BaseScraper

logger = logging.getLogger(__name__)

Resource = Literal["catalogue", "group_events", "live_events", "prematch_detail", "live_detail"]
ResourceKey = tuple[Resource, str | None]

DEFAULT_MAX_AGES: dict[Resource, timedelta] = {
    "catalogue": timedelta(minutes=5),
    "group_events": timedelta(minutes=1),
    "live_events": timedelta(seconds=10),
    "prematch_detail": timedelta(seconds=30),
    "live_detail": timedelta(seconds=5),
}

OUTCOME_TYPES = {
    "OT_ONE": N.SEL_HOME,
    "OT_CROSS": N.SEL_DRAW,
    "OT_TWO": N.SEL_AWAY,
    "OT_OVER": N.SEL_OVER,
    "OT_UNDER": N.SEL_UNDER,
    "OT_YES": N.SEL_YES,
    "OT_NO": N.SEL_NO,
    "OT_ODD": "ODD",
    "OT_EVEN": "EVEN",
    "OT_ONE_OR_CROSS": "HOME_OR_DRAW",
    "OT_ONE_OR_TWO": "HOME_OR_AWAY",
    "OT_CROSS_OR_TWO": "DRAW_OR_AWAY",
}

_PAF_BASE = "https://eu-offering-api.kambicdn.com/offering/v2018/pafes"
_PAF_HEADERS = {
    "Referer": "https://www.paf.es/",
    "Origin": "https://www.paf.es",
    "Accept": "application/json",
    "Accept-Encoding": "gzip, deflate",
}

_DETAIL_PARAMS = {
    "lang": "es_ES", "market": "ES", "client_id": 2, "channel_id": 1, "includeParticipants": "true",
}

_NBA_PLAYER_PROPS = {
    "Points scored by the player - Including Overtime": "points",
    "Rebounds by the player - Including Overtime": "rebounds",
    "Assists by the player - Including Overtime": "assists",
    "3-point field goals made by the player - Including Overtime": "threes",
    "Points, rebounds & assists by the player - Including Overtime": "pra",
    "Points & Assists by the player - Including Overtime": "pa",
    "Points & Rebounds by the player - Including Overtime": "pr",
    "Rebounds & Assists by the player - Including Overtime": "ra",
    "Steals by the player - Including Overtime": "steals",
    "Blocks by the player - Including Overtime": "blocks",
    "Steals & Blocks by the player - Including Overtime": "stocks",
}


@dataclass(frozen=True)
class PafRequest:
    """Operació lògica. El transport injectat la resol a la font acordada."""

    resource: Resource
    identifier: str | None = None
    if_none_match: str | None = None


@dataclass(frozen=True)
class PafResponse:
    """Resposta del transport, amb Retry-After convertit a segons."""

    status: int
    body: str = ""
    etag: str | None = None
    bytes_transferred: int | None = None
    retry_after_seconds: float | None = None
    access_denied: bool = False


@dataclass(frozen=True)
class _Snapshot:
    payload: dict
    body: str
    captured_at: datetime
    checked_at: datetime
    etag: str | None


def _object(value: object, field: str) -> dict:
    if not isinstance(value, dict):
        raise ParseError(f"Paf: s'esperava un objecte a {field}")
    return value


def _items(value: object, field: str) -> list:
    if not isinstance(value, list):
        raise ParseError(f"Paf: s'esperava una llista a {field}")
    return value


def _identifier(value: object, field: str) -> str:
    if type(value) is int or (isinstance(value, str) and value.strip()):
        return str(value)
    raise ParseError(f"Paf: identificador absent o invàlid a {field}")


def _text(value: object) -> str | None:
    if isinstance(value, str):
        return value.strip() or None
    return None


def _timestamp(value: object) -> datetime | None:
    text = _text(value)
    if text is None:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _scaled(value: object, scale: int) -> Decimal | None:
    if type(value) not in (int, float):
        return None
    number = Decimal(str(value))
    return number / scale if number.is_finite() else None


class KambiPafHttpTransport:
    """Transport HTTP real contra l'API pública de Kambi `pafes`."""

    def __init__(self, timeout: float = 15.0):
        self._client = new_httpx_client(headers=_PAF_HEADERS, timeout=timeout, max_connections=16)

    def close(self) -> None:
        self._client.close()

    def get(self, path: str, params: Optional[Dict[str, Any]] = None, if_none_match: Optional[str] = None) -> PafResponse:
        hdrs = {"If-None-Match": if_none_match} if if_none_match else None
        res = fetch_httpx(self._client, "GET", f"{_PAF_BASE}{path}", params=params, headers=hdrs)
        if res.error == "blocked":
            return PafResponse(res.status or 403, res.text, access_denied=True, bytes_transferred=res.bytes_transferred)
        if res.error == "rate_limited":
            return PafResponse(429, res.text, retry_after_seconds=res.retry_after, bytes_transferred=res.bytes_transferred)
        if res.error == "timeout" or res.error == "network":
            raise ScraperError(f"Paf error de xarxa ({res.error}) a {path}")
        etag = None
        if res.headers:
            for k, v in res.headers.items():
                if k.lower() == "etag":
                    etag = v
                    break
        return PafResponse(
            status=res.status or 200,
            body=res.text,
            etag=etag,
            bytes_transferred=res.bytes_transferred,
        )


_PAF_BK_MILESTONE_SUFFIXES: Tuple[Tuple[str, str], ...] = (
    ("points, rebounds & assists by the player - including overtime", "pra"),
    ("points & assists by the player - including overtime", "pa"),
    ("points & rebounds by the player - including overtime", "pr"),
    ("rebounds & assists by the player - including overtime", "ra"),
    ("steals & blocks by the player - including overtime", "stocks"),
    ("three-point field goals made by the player - including overtime", "threes"),
    ("points scored by the player - including overtime", "points"),
    ("rebounds by the player - including overtime", "rebounds"),
    ("assists by the player - including overtime", "assists"),
    ("steals by the player - including overtime", "steals"),
    ("blocks by the player - including overtime", "blocks"),
)


_PAF_MILESTONE_RE = re.compile(r"^(\d+)\+\s+(.+)$")


_OPTA_NOTE_RE = re.compile(r"\s*\(settled using opta data\)\s*", re.IGNORECASE)
_PERIOD_STRIP_RE = re.compile(
    r"\b(?:(?:1st|first|2nd|second)\s+half|[1-5](?:st|nd|rd|th)\s+set|set\s+[1-5])\b",
    re.IGNORECASE,
)
_TIME_QUAL_STRIP_RE = re.compile(
    r"\b(?:including\s+overtime|excluding\s+overtime|regular\s+time)\b",
    re.IGNORECASE,
)


def _kambi_participant_aliases(
    event: dict,
    participants: Optional[Tuple[str, ...]],
) -> Tuple[Tuple[str, ...], Tuple[str, ...]]:
    """Recull tots els noms (localitzats i en anglès) de local i visitant."""
    home_names: List[str] = []
    away_names: List[str] = []
    if participants:
        if len(participants) >= 1 and (t0 := _text(participants[0])):
            home_names.append(t0)
        if len(participants) >= 2 and (t1 := _text(participants[1])):
            away_names.append(t1)

    raw_parts = event.get("participants")
    if isinstance(raw_parts, list):
        for p in raw_parts:
            if not isinstance(p, dict):
                continue
            target = home_names if p.get("home") is True else (away_names if p.get("home") is False else None)
            if target is not None:
                for key in ("englishName", "name"):
                    if val := _text(p.get(key)):
                        target.append(val)

    en_name = _text(event.get("englishName")) or ""
    delim = _text(event.get("nameDelimiter")) or "-"
    if en_name:
        if delim == "@" and en_name.count(" @ ") == 1:
            away_en, home_en = en_name.split(" @ ", 1)
            if away_en.strip():
                away_names.append(away_en.strip())
            if home_en.strip():
                home_names.append(home_en.strip())
        elif en_name.count(f" {delim} ") == 1:
            home_en, away_en = en_name.split(f" {delim} ", 1)
            if home_en.strip():
                home_names.append(home_en.strip())
            if away_en.strip():
                away_names.append(away_en.strip())

    home_dedup = tuple(dict.fromkeys(home_names))
    away_dedup = tuple(dict.fromkeys(away_names))
    return home_dedup, away_dedup


def _resolve_team_side_from_remainder(
    rem_norm: str,
    participant_norm: str,
    home_norms: Set[str],
    away_norms: Set[str],
) -> Optional[str]:
    """Resol exclusivament 'home' o 'away' quan el residu identifica un únic equip."""
    if rem_norm in ("", "team", "team total") and participant_norm:
        sides = [side for side, norms in (("home", home_norms), ("away", away_norms)) if participant_norm in norms]
        return sides[0] if len(sides) == 1 else None
    if rem_norm:
        m_conn = re.fullmatch(r"(?:(?:won\s+)?by|for)\s+(.+)", rem_norm)
        cand = m_conn.group(1) if m_conn else rem_norm
        sides = [side for side, norms in (("home", home_norms), ("away", away_norms)) if cand in norms]
        return sides[0] if len(sides) == 1 else None
    return None


_PAF_PRIORITY_TOP_LEAGUES = (
    "laliga", "la liga", "champions league", "europa league",
    "serie a", "bundesliga", "ligue 1", "euroleague", "euroliga",
    "acb", "liga endesa",
)
_PAF_PRIORITY_EXCLUDE_RE = re.compile(
    r"\b(?:women|femenin[oa]|ladies|u19|u21|u23|reserve|reserves|wnba|2k|rwanda|uganda|kenya|ghana|nigeria|egypt)\b",
    re.IGNORECASE,
)


def _paf_detail_priority(ev: dict, phase: Phase, now: datetime) -> Tuple[int, datetime, str]:
    sport_l = str(ev.get("sport") or "").strip().lower()
    parts = [str(ev.get("group") or "")]
    for node in ev.get("path") or []:
        if isinstance(node, dict):
            parts.extend(str(node.get(k) or "") for k in ("englishName", "termKey", "name"))
    group_l = " ".join(parts).lower()
    start_dt = _timestamp(ev.get("start")) or (now + timedelta(days=365))
    hrs = (start_dt - now).total_seconds() / 3600.0
    is_soon = -0.2 <= hrs <= 36.0
    excluded = bool(_PAF_PRIORITY_EXCLUDE_RE.search(group_l))

    if phase is Phase.PREMATCH and is_soon and not excluded:
        if sport_l == "basketball" and re.search(r"\bnba\b", group_l):
            prio = 0
        elif (
            "england" in group_l and "premier league" in group_l
        ) or (
            any(tok in group_l for tok in _PAF_PRIORITY_TOP_LEAGUES)
        ):
            prio = 1
        else:
            prio = 2
    elif phase is Phase.PREMATCH:
        prio = 2
    else:
        prio = 3
    return prio, start_dt, str(ev.get("id") or "")


def _classify_kambi_offer(
    offer: dict,
    outcome: dict,
    *,
    sport: str,
    participants: Optional[Tuple[str, ...]],
    participant_aliases: Optional[Tuple[Tuple[str, ...], Tuple[str, ...]]] = None,
) -> Tuple[str, str, Optional[str], Optional[str], Optional[str]]:
    """Resol (market_type, selection, market_period, market_line, market_variant).

    Retorna `MARKET_OTHER` per a ofertes desconegudes o amb regles específiques,
    conservant sempre els camps originals (mai es descarta silenciosament).
    """
    crit = offer.get("criterion") or {}
    crit_en = str(crit.get("englishLabel") or crit.get("label") or "").strip()
    crit_en = _OPTA_NOTE_RE.sub(" ", crit_en.replace("’", "\x27")).strip()
    crit_l = crit_en.lower()
    bo_type_id = (offer.get("betOfferType") or {}).get("id")
    outcome_type = _text(outcome.get("type")) or _identifier(outcome.get("id"), "outcome.id")
    selection = OUTCOME_TYPES.get(outcome_type, outcome_type)

    # Quan hi ha un camp personalitzat (per ex. en tests unitaris amb criterion.id i period propi),
    # respectem aquest criteri per no col·lisionar amb regles desconegudes.
    if offer.get("rule") is not None:
        line_val = _scaled(outcome.get("line"), 1000)
        return MARKET_OTHER, selection, _text(offer.get("period")), (format(line_val, "f") if line_val is not None else None), f"kambi-{offer.get('id')}"

    line_dec = _scaled(outcome.get("line"), 1000)
    line_str = N.canonical_line(line_dec)
    period = "ft"
    if re.search(r"\b(?:1st|first) half\b", crit_l) or crit_l == "half time":
        period = "1h"
    elif re.search(r"\b(?:2nd|second) half\b", crit_l):
        period = "2h"
    elif set_match := re.search(r"\b([1-5])(?:st|nd|rd|th) set\b|\bset ([1-5])\b", crit_l):
        period = f"set_{set_match[1] or set_match[2]}"

    if crit.get("raceToValue") is not None or re.search(r"\b(race to|first to)\b", crit_l):
        return MARKET_OTHER, selection, period, line_str, f"kambi-{offer.get('id')}"

    if crit_en in _NBA_PLAYER_PROPS:
        player = str(outcome.get("participant") or "").strip()
        if player and selection in (N.SEL_OVER, N.SEL_UNDER):
            return N.MARKET_PLAYER_PROP, f"{player}|{selection}", period, line_str, _NBA_PLAYER_PROPS[crit_en]

    if sport == "basketball" and crit_l == "points scored by the player - quarter 1" and line_str:
        player = str(outcome.get("participant") or "").strip()
        if player and selection in (N.SEL_OVER, N.SEL_UNDER):
            return N.MARKET_PLAYER_PROP, f"{player}|{selection}", "q1", line_str, "points"

    if re.search(
        r"\b(and|to win|quarter|minutes?|period|extra time|overtime only|both halves|each half|either half|winning margin|exact|highest|most)\b|\d+:\d+|\d+\s*-\s*\d+",
        crit_l,
    ):
        return MARKET_OTHER, selection, None, line_str, f"kambi-{offer.get('id')}"

    m_mile = _PAF_MILESTONE_RE.match(crit_l) if (sport == "basketball" and selection == N.SEL_YES and line_dec is not None) else None
    if m_mile and float(line_dec) >= 1.0:
        rest_l = m_mile.group(2).strip()
        stat_mile = next((v for suf, v in _PAF_BK_MILESTONE_SUFFIXES if rest_l == suf), None)
        player = str(outcome.get("participant") or "").strip()
        if stat_mile and player:
            l_mile = N.canonical_line(float(line_dec) - 0.5)
            if l_mile:
                return N.MARKET_PLAYER_PROP, f"{player}|{N.SEL_OVER}", "ft", l_mile, stat_mile

    # Player Props Futbol (fouls conceded, shots, shots on target, to score)
    if sport in ("football", "soccer") and bo_type_id == 127:
        player = str(outcome.get("participant") or "").strip()
        if player and selection in (N.SEL_OVER, N.SEL_UNDER) and line_str:
            if crit_l == "player's fouls conceded":
                return N.MARKET_PLAYER_PROP, f"{player}|{selection}", period, line_str, "fouls_committed"
            if crit_l == "player's shots on target":
                return N.MARKET_PLAYER_PROP, f"{player}|{selection}", period, line_str, "shots_on_target"
            if crit_l == "player's shots":
                return N.MARKET_PLAYER_PROP, f"{player}|{selection}", period, line_str, "shots"
        if player and selection == N.SEL_YES:
            if crit_l == "to score":
                return N.MARKET_PLAYER_PROP, f"{player}|{N.SEL_OVER}", "ft", "0.5", "goals"
            if crit_l == "to give an assist":
                return N.MARKET_PLAYER_PROP, f"{player}|{N.SEL_OVER}", "ft", "0.5", "assists"
            if crit_l == "to get a card":
                return N.MARKET_PLAYER_PROP, f"{player}|{N.SEL_OVER}", "ft", "0.5", "cards"

    if bo_type_id == 10 and selection in ("ODD", "EVEN"):
        if crit_l == "total points odd/even - including overtime" and sport == "basketball":
            return N.MARKET_ODD_EVEN, selection, period, None, "points"
        if crit_l in ("total goals odd/even", "total goals - odd/even") and sport in ("football", "soccer"):
            return N.MARKET_ODD_EVEN, selection, period, None, "goals"
    if bo_type_id == 2 and period in ("1h", "2h") and crit_l.startswith("draw no bet - "):
        return N.MARKET_MONEYLINE, selection, period, None, "dnb"

    # Doble Oportunitat (futbol)
    if bo_type_id == 12 and sport in ("football", "soccer") and selection in ("HOME_OR_DRAW", "HOME_OR_AWAY", "DRAW_OR_AWAY") and period in ("ft", "1h", "2h"):
        return N.MARKET_DOUBLE_CHANCE, selection, period, None, None

    if bo_type_id == 2:
        if crit_l in ("full time", "half time", "2nd half", "second half") and sport in ("football", "soccer"):
            return N.MARKET_1X2, selection, period, None, None
        if crit_l == "draw no bet":
            return N.MARKET_MONEYLINE, selection, "ft", None, "dnb"
        outcomes = offer.get("outcomes") or []
        is_two_way = (not outcomes) or (
            len(outcomes) == 2 and all(o.get("type") != "OT_CROSS" for o in outcomes)
        )
        if is_two_way and selection in (N.SEL_HOME, N.SEL_AWAY) and (
            crit_l in ("moneyline - including overtime", "match odds")
            or (
                sport != "football"
                and re.fullmatch(
                    r"(?:match winner|winner|(?:1st|2nd|3rd|4th|5th) set(?: - winner)?|(?:1st|2nd|first|second) half(?: -? ?(?:winner|moneyline))?)",
                    crit_l,
                )
            )
        ):
            variant = "incl_ot" if "including overtime" in crit_l else None
            return N.MARKET_MONEYLINE, selection, period, None, variant

    if participant_aliases is not None:
        home_norms = {n for name in participant_aliases[0] if (n := N.normalize_team_name(name))}
        away_norms = {n for name in participant_aliases[1] if (n := N.normalize_team_name(name))}
    else:
        home_norms = {N.normalize_team_name(participants[0])} if (participants and len(participants) >= 1 and participants[0]) else set()
        away_norms = {N.normalize_team_name(participants[1])} if (participants and len(participants) >= 2 and participants[1]) else set()
        home_norms.discard("")
        away_norms.discard("")

    if bo_type_id in (6, 127) and selection in (N.SEL_OVER, N.SEL_UNDER) and line_str:
        participant_norm = N.normalize_team_name(outcome.get("participant") or "")
        if sport == "basketball" and "including overtime" in crit_l and "assists" in crit_l and "player" not in crit_l:
            if crit_l == "total match assists - including overtime":
                return N.MARKET_OVER_UNDER, selection, "ft", line_str, "assists"
            rem_a = _TIME_QUAL_STRIP_RE.sub(" ", _PERIOD_STRIP_RE.sub(" ", crit_l))
            rem_a = re.sub(r"\btotal\b|\bassists\b", " ", rem_a)
            side_a = _resolve_team_side_from_remainder(N.normalize_team_name(rem_a), participant_norm, home_norms, away_norms)
            if side_a is not None:
                return N.MARKET_OVER_UNDER, selection, "ft", line_str, f"assists_{side_a}"
        total = re.search(r"\btotal (shots on target|fouls conceded|goals|corners|cards|shots|offsides|points|games|sets)\b", crit_l)
        if total:
            metric = "fouls" if total[1] == "fouls conceded" else total[1].replace(" ", "_")
            rem = crit_l[:total.start()] + " " + crit_l[total.end():]
            rem = _TIME_QUAL_STRIP_RE.sub(" ", _PERIOD_STRIP_RE.sub(" ", rem))
            rem_norm = N.normalize_team_name(rem)
            if rem_norm == "" and not participant_norm:
                matched_metric: Optional[str] = metric
            else:
                side = _resolve_team_side_from_remainder(rem_norm, participant_norm, home_norms, away_norms)
                matched_metric = f"{metric}_{side}" if side is not None else None
            if matched_metric is not None:
                if sport == "basketball" and period == "ft" and "including overtime" not in crit_l:
                    matched_metric += "_regulation" if "excluding overtime" in crit_l else "_paf"
                elif sport == "ice_hockey" and period == "ft" and "including overtime" in crit_l:
                    matched_metric += "_incl_ot"
                return N.MARKET_OVER_UNDER, selection, period, line_str, matched_metric

    if bo_type_id == 1 and selection in (N.SEL_HOME, N.SEL_AWAY) and line_str:
        line_str = N.home_handicap_line(selection, line_str)
        hcap_norm = N.normalize_team_name(_TIME_QUAL_STRIP_RE.sub(" ", _PERIOD_STRIP_RE.sub(" ", crit_l)))
        if hcap_norm in ("asian handicap", "asian handicap corners", "corners asian handicap", "asian corners handicap"):
            return N.MARKET_HANDICAP, selection, period, line_str, "asian_corners" if "corner" in hcap_norm else "asian_goals"
        if hcap_norm == "point spread" and (period != "ft" or "including overtime" in crit_l):
            return N.MARKET_HANDICAP, selection, period, line_str, "points"
        if hcap_norm == "set handicap":
            return N.MARKET_HANDICAP, selection, period, line_str, "sets"
        if hcap_norm == "game handicap":
            return N.MARKET_HANDICAP, selection, period, line_str, "games"

    if "both teams to score" in crit_l and selection in (N.SEL_YES, N.SEL_NO):
        btts_norm = N.normalize_team_name(_TIME_QUAL_STRIP_RE.sub(" ", _PERIOD_STRIP_RE.sub(" ", crit_l)))
        if btts_norm == "both teams to score":
            return N.MARKET_BTTS, selection, period, None, None

    # Fallback lossless
    mkt_id = _identifier(offer.get("id"), "betoffer.id")
    variant_other = f"kambi-{mkt_id}"
    return MARKET_OTHER, selection, _text(offer.get("period")) or period, line_str, variant_other


class PafScraper(BaseScraper):
    """Descobreix el catàleg i retorna una vista de les últimes quotes observades."""

    key = "paf"
    name = "Paf Espanya"
    version = "1.0"

    def __init__(
        self,
        app_config: AppConfig,
        scraper_config: ScraperConfig,
        *,
        transport: Optional[Callable[[PafRequest], PafResponse]] = None,
        odds_scale: int = 1000,
        line_scale: int = 1000,
        max_ages: Mapping[Resource, timedelta] | None = None,
        clock: Callable[[], datetime] = utcnow,
    ):
        super().__init__(app_config, scraper_config)
        if type(odds_scale) is not int or odds_scale < 1:
            raise ValueError("Paf: odds_scale ha de ser un enter positiu")
        if type(line_scale) is not int or line_scale < 1:
            raise ValueError("Paf: line_scale ha de ser un enter positiu")
        self._max_ages = {**DEFAULT_MAX_AGES, **(max_ages or {})}
        if any(age < timedelta(0) for age in self._max_ages.values()):
            raise ValueError("Paf: els intervals de frescor han de ser positius o zero")
        self._transport = transport
        self._http_transport: Optional[KambiPafHttpTransport] = None
        self._odds_scale = odds_scale
        self._line_scale = line_scale
        self._clock = clock
        self._cache: dict[ResourceKey, _Snapshot] = {}
        self._denied = False
        self._retry_at: datetime | None = None
        self._last_bytes_transferred = 0
        self.raw_payloads: dict[str, str] = {}

    def _read(self, key: ResourceKey) -> _Snapshot:
        assert self._transport is not None
        now = self._clock()
        cached = self._cache.get(key)
        resource, identifier = key
        if cached and timedelta(0) <= now - cached.checked_at < self._max_ages[resource]:
            return cached

        validator = cached.etag if cached else None
        try:
            response = self._transport(PafRequest(resource, identifier, validator))
        except BlockedError:
            self._denied = True
            raise
        received = self._clock()
        body_bytes = response.body.encode("utf-8")
        self._last_bytes_transferred += (
            response.bytes_transferred if response.bytes_transferred is not None else len(body_bytes)
        )

        if response.access_denied or response.status in (401, 403, 405, 451):
            self._denied = True
            raise BlockedError(f"Paf: accés denegat a {resource} (HTTP {response.status})")
        if response.status == 429:
            delay = response.retry_after_seconds
            if delay is None or not math.isfinite(delay) or delay < 0:
                delay = self.config.http.backoff_base_seconds
            self._retry_at = received + timedelta(seconds=delay)
            exc = RateLimitedError(f"Paf: HTTP 429 a {resource}. Espera de {delay:g} s")
            exc.retry_after = delay
            raise exc
        if response.status == 304 and cached and validator:
            snapshot = replace(cached, checked_at=received, etag=response.etag or validator)
        elif response.status == 200:
            try:
                payload = _object(json.loads(response.body), resource)
            except json.JSONDecodeError as exc:
                raise ParseError(f"Paf: JSON invàlid a {resource}") from exc
            if payload.get("error") is not None:
                raise ParseError(f"Paf: error de l'oferta a {resource}")
            snapshot = _Snapshot(payload, response.body, received, received, response.etag)
        else:
            raise ScraperError(f"Paf: HTTP {response.status} inesperat a {resource}")
        self._cache[key] = snapshot
        return snapshot

    def fetch(self) -> list[OddsRecord]:
        self._last_bytes_transferred = 0
        if self._denied:
            raise BlockedError("Paf: consultes aturades per denegació prèvia")
        if self._retry_at is not None:
            if self._clock() < self._retry_at:
                raise RateLimitedError("Paf: espera de Retry-After en curs")
            self._retry_at = None

        if self._transport is not None:
            previous_cache = self._cache.copy()
            try:
                return self._fetch_snapshot()
            except ParseError:
                self._cache = previous_cache
                raise

        return self._fetch_kambi_live()

    # ------------------------------------------------------------------ mode real Kambi `pafes`

    def _get_http(self) -> KambiPafHttpTransport:
        if self._http_transport is None:
            self._http_transport = KambiPafHttpTransport(timeout=self.config.http.timeout_seconds)
        return self._http_transport

    def _http_json(self, path: str, params: Optional[Dict[str, Any]] = None) -> Tuple[Dict[str, Any], str]:
        if self._denied:
            raise BlockedError("Paf: consultes aturades per denegació prèvia")
        if self._retry_at is not None and self._clock() < self._retry_at:
            raise RateLimitedError("Paf: espera de Retry-After en curs")
        resp = self._get_http().get(path, params=params)
        self._last_bytes_transferred += resp.bytes_transferred or len(resp.body.encode("utf-8"))
        if resp.access_denied or resp.status in (401, 403, 405, 451):
            self._denied = True
            raise BlockedError(f"Paf: accés denegat a {path} (HTTP {resp.status})")
        if resp.status == 429:
            delay = resp.retry_after_seconds or self.config.http.backoff_base_seconds
            self._retry_at = self._clock() + timedelta(seconds=delay)
            exc = RateLimitedError(f"Paf: HTTP 429 a {path}")
            exc.retry_after = delay
            raise exc
        if resp.status != 200:
            raise ScraperError(f"Paf: HTTP {resp.status} a {path}")
        try:
            payload = json.loads(resp.body)
        except json.JSONDecodeError as exc:
            raise ParseError(f"Paf: JSON invàlid a {path}") from exc
        raw_ref = hashlib.sha256(resp.body.encode("utf-8")).hexdigest()
        return payload, raw_ref

    def fetch_event(
        self, event_id: str, *, market_id: Optional[str] = None,
        sport: Optional[str] = None, phase: Phase = Phase.PREMATCH,
    ) -> Optional[list[OddsRecord]]:
        def check() -> list[OddsRecord]:
            if self._denied or (self._retry_at and self._clock() < self._retry_at):
                raise ScraperError("Paf: accés suspès")
            if self._transport is not None:
                resource = "live_detail" if phase == Phase.LIVE else "prematch_detail"
                response = self._transport(PafRequest(resource, event_id))
            else:
                if not event_id.isascii() or not event_id.isdecimal():
                    raise ParseError("Paf: identificador d'esdeveniment invàlid")
                transport = KambiPafHttpTransport(timeout=10.0)
                try:
                    response = transport.get(f"/betoffer/event/{event_id}.json", params=_DETAIL_PARAMS)
                finally:
                    transport.close()
            captured_at = self._clock()
            if response.access_denied or response.status in (401, 403, 405, 451):
                self._denied = True
                raise BlockedError(f"Paf: HTTP {response.status} al detall")
            if response.status == 429:
                exc = RateLimitedError("Paf: HTTP 429 al detall")
                exc.retry_after = response.retry_after_seconds
                raise exc
            if response.status in (404, 410):
                return []
            if response.status != 200:
                raise ScraperError(f"Paf: HTTP {response.status} al detall")

            payload = _object(json.loads(response.body), "detail")
            if payload.get("error") is not None:
                raise ParseError("Paf: error al detall")
            events = _items(payload.get("events"), "detail.events")
            if not events and payload.get("betoffers", payload.get("betOffers", [])) == []:
                return []
            event, offers = self._detail(payload, event_id)
            event_state = str(event.get("state") or "")
            if event_state in ("FINISHED", "CANCELLED", "CANCELED", "ENDED"):
                return []
            phase_actual = Phase.LIVE if (
                event_state == "STARTED" or event.get("openForLiveBetting")
            ) else (Phase.PREMATCH if event_state == "NOT_STARTED" else phase)
            raw_ref = hashlib.sha256(response.body.encode("utf-8")).hexdigest()
            if market_id is not None:
                offers = [offer for offer in offers if _identifier(_object(offer, "betoffer").get("id"), "betoffer.id") == market_id]
            return list(self._records(event, offers, phase_actual, captured_at, raw_ref))

        return self._run_event_check(check)

    def _fetch_kambi_live(self) -> List[OddsRecord]:
        opts = self.scraper_config.options
        include_live = bool(opts.get("include_live", True))
        fetch_details = bool(opts.get("fetch_event_details", False))
        max_details = int(opts.get("max_event_details", 40))
        workers = max(1, int(opts.get("workers", 8)))

        self._get_http()  # Inicialitza el transport abans dels workers de llistats.
        root_payload, _ = self._http_json("/group.json", params={"lang": "es_ES", "market": "ES"})
        top_groups = (root_payload.get("group") or {}).get("groups") or []
        sport_tks = [
            str(g.get("termKey"))
            for g in top_groups
            if isinstance(g, dict) and g.get("termKey") and (g.get("eventCount") or 0) > 0
        ]
        if opts.get("sports"):
            allowed = {str(s) for s in opts["sports"]}
            sport_tks = [s for s in sport_tks if s in allowed]

        merged_events: Dict[str, Tuple[Dict[str, Any], Phase]] = {}
        offers_by_event: Dict[str, Dict[str, Tuple[dict, datetime, str]]] = {}

        def register(event, offers, phase, captured_at, raw_ref):
            eid = str(event["id"])
            previous, previous_phase = merged_events.get(eid, ({}, phase))
            merged_events[eid] = (previous | event, Phase.LIVE if previous_phase == Phase.LIVE else phase)
            by_id = offers_by_event.setdefault(eid, {})
            for offer in offers:
                offer_id = str(offer.get("id") or "")
                prior = by_id.get(offer_id)
                if prior is None or prior[1] <= captured_at:
                    by_id[offer_id] = (offer, captured_at, raw_ref)

        def _fetch_listview(tk: str) -> Tuple[Dict[str, Any], str, datetime]:
            payload, raw_ref = self._http_json(
                f"/listView/{tk}/all/all/all/matches.json",
                params={"lang": "es_ES", "market": "ES", "useCombined": "true"},
            )
            return payload, raw_ref, self._clock()

        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = {pool.submit(_fetch_listview, tk): tk for tk in sport_tks}
            for fut in as_completed(futs):
                try:
                    payload, raw_ref, captured_at = fut.result()
                except BlockedError:
                    raise
                except Exception as exc:
                    logger.warning("Paf listView %s error: %s", futs[fut], exc)
                    continue
                for ev_obj in payload.get("events") or []:
                    ev = ev_obj.get("event") or {}
                    eid = str(ev.get("id") or "")
                    if not eid:
                        continue
                    phase = Phase.LIVE if ev.get("state") == "STARTED" or ev.get("openForLiveBetting") else Phase.PREMATCH
                    if phase is Phase.LIVE and not include_live:
                        continue
                    bos = list(ev_obj.get("betOffers") or [])
                    register(ev, bos, phase, captured_at, raw_ref)

        if include_live:
            try:
                live_payload, live_ref = self._http_json(
                    "/event/live/open.json", params={"lang": "es_ES", "market": "ES"}
                )
                captured_at = self._clock()
                for ev_obj in live_payload.get("liveEvents") or []:
                    ev = ev_obj.get("event") or {}
                    eid = str(ev.get("id") or "")
                    if not eid:
                        continue
                    main_bo = [ev_obj["mainBetOffer"]] if ev_obj.get("mainBetOffer") else []
                    register(ev, main_bo, Phase.LIVE, captured_at, live_ref)
            except BlockedError:
                raise
            except Exception as exc:
                logger.debug("Paf live/open error: %s", exc)

        if fetch_details and merged_events:
            now_prio = self._clock()
            target_eids = sorted(
                merged_events,
                key=lambda eid: _paf_detail_priority(merged_events[eid][0], merged_events[eid][1], now_prio),
            )
            if max_details > 0:
                target_eids = target_eids[:max_details]

            def _fetch_detail(eid: str) -> Tuple[str, Dict[str, Any], str, datetime]:
                d_payload, d_ref = self._http_json(f"/betoffer/event/{eid}.json", params=_DETAIL_PARAMS)
                return eid, d_payload, d_ref, self._clock()

            with ThreadPoolExecutor(max_workers=min(workers, 6)) as pool:
                dfuts = {pool.submit(_fetch_detail, eid): eid for eid in target_eids}
                for fut in as_completed(dfuts):
                    try:
                        eid, d_payload, d_ref, captured_at = fut.result()
                        ev_det, bos_det = self._detail(d_payload, eid)
                        if bos_det:
                            _, prev_phase = merged_events[eid]
                            offers_by_event[eid].clear()
                            register(ev_det, bos_det, prev_phase, captured_at, d_ref)
                    except BlockedError:
                        raise
                    except Exception as exc:
                        logger.debug("Paf detall %s error: %s", dfuts[fut], exc)

        records: List[OddsRecord] = []
        skip_other = bool(opts.get("skip_other", False))
        for eid, (ev, phase) in merged_events.items():
            for offer, captured_at, raw_ref in offers_by_event[eid].values():
                for rec in self._records(ev, [offer], phase, captured_at, raw_ref):
                    if skip_other and rec.market_type == N.MARKET_OTHER and not rec.is_boosted:
                        continue
                    records.append(rec)
        return records

    # ------------------------------------------------------------------ mode contracte injectable (tests)

    def _fetch_snapshot(self) -> list[OddsRecord]:
        used: set[ResourceKey] = set()

        def load(resource: Resource, identifier: str | None = None) -> _Snapshot:
            key = resource, identifier
            used.add(key)
            return self._read(key)

        catalogue = load("catalogue")
        groups = self._group_ids(catalogue.payload)
        events: dict[str, tuple[dict, Phase]] = {}
        for group_id in groups:
            payload = load("group_events", group_id).payload
            for event_id, event in self._listed_events(payload, "events"):
                earlier, phase = events.get(event_id, ({}, Phase.PREMATCH))
                if event.get("openForLiveBetting") is True:
                    phase = Phase.LIVE
                events[event_id] = (earlier | event, phase)
        live = load("live_events").payload
        for event_id, event in self._listed_events(live, "liveEvents"):
            earlier, _ = events.get(event_id, ({}, Phase.LIVE))
            events[event_id] = (earlier | event, Phase.LIVE)

        records: list[OddsRecord] = []
        raw_payloads: dict[str, str] = {}
        for event_id, (listed, phase) in events.items():
            resource = "live_detail" if phase is Phase.LIVE else "prematch_detail"
            detail = load(resource, event_id)
            event, offers = self._detail(detail.payload, event_id)
            raw_ref = hashlib.sha256(detail.body.encode("utf-8")).hexdigest()
            raw_payloads[raw_ref] = detail.body
            records.extend(self._records(listed | event, offers, phase, detail.captured_at, raw_ref, use_kambi_classifier=False))

        self._cache = {key: self._cache[key] for key in used}
        self.raw_payloads = raw_payloads
        return records

    @staticmethod
    def _group_ids(payload: dict) -> list[str]:
        pending = list(reversed(_items(payload.get("groups"), "catalogue.groups")))
        groups: dict[str, None] = {}
        while pending:
            group = _object(pending.pop(), "group")
            groups[_identifier(group.get("id"), "group.id")] = None
            children = _items(group.get("groups", []), "group.groups")
            pending.extend(reversed(children))
        return list(groups)

    @staticmethod
    def _listed_events(payload: dict, field: str) -> Iterator[tuple[str, dict]]:
        for item in _items(payload.get(field), field):
            wrapper = _object(item, field)
            event = _object(wrapper.get("event"), f"{field}.event")
            yield _identifier(event.get("id"), "event.id"), event

    @staticmethod
    def _detail(payload: dict, event_id: str) -> tuple[dict, list]:
        events = _items(payload.get("events"), "detail.events")
        for item in events:
            event = _object(item, "detail.events")
            if _identifier(event.get("id"), "event.id") == event_id:
                offers = payload.get("betoffers") if "betoffers" in payload else payload.get("betOffers")
                return event, _items(offers, "detail.betoffers")
        raise ParseError(f"Paf: el detall no conté l'esdeveniment {event_id}")

    def _records(
        self,
        event: dict,
        offers: list,
        phase: Phase,
        captured_at: datetime,
        raw_ref: str,
        *,
        use_kambi_classifier: bool = True,
    ) -> Iterator[OddsRecord]:
        event_id = _identifier(event.get("id"), "event.id")
        path = _items(event.get("path", []), "event.path")
        sport = _text(event.get("sport"))
        if sport is None and path:
            sport = _text(_object(path[0], "event.path").get("termKey"))
        sport_slug = (sport or "unknown").lower()
        competition = _text(event.get("group"))
        if competition is None and len(path) > 1:
            parts = [_text(_object(p, "event.path").get("name")) for p in path[1:]]
            competition = " - ".join(p for p in parts if p) or None
        participants = tuple(
            name for key in ("homeName", "awayName") if (name := _text(event.get(key)))
        )
        participant_aliases = _kambi_participant_aliases(event, participants or None)

        for item in offers:
            offer = _object(item, "betoffer")
            market_id = _identifier(offer.get("id"), "betoffer.id")
            if offer.get("eventId") is not None:
                if _identifier(offer["eventId"], "betoffer.eventId") != event_id:
                    raise ParseError(f"Paf: oferta {market_id} d'un altre esdeveniment")
            for value in _items(offer.get("outcomes"), "betoffer.outcomes"):
                outcome = _object(value, "outcome")
                selection_id = _identifier(outcome.get("id"), "outcome.id")
                odds = _scaled(outcome.get("odds"), self._odds_scale)
                decimal_odds = float(odds) if odds is not None else None
                if decimal_odds is not None and (decimal_odds <= 1 or not math.isfinite(decimal_odds)):
                    decimal_odds = None

                if use_kambi_classifier:
                    mtype, selection, mperiod, mline, mvariant = _classify_kambi_offer(
                        offer,
                        outcome,
                        sport=sport_slug,
                        participants=participants or None,
                        participant_aliases=participant_aliases,
                    )
                else:
                    outcome_type = _text(outcome.get("type")) or selection_id
                    selection = OUTCOME_TYPES.get(outcome_type, outcome_type)
                    # En el contracte sintètic original, mantenim MARKET_OTHER i línia exacta
                    mtype = MARKET_OTHER
                    mperiod = _text(offer.get("period"))
                    line = _scaled(outcome.get("line"), self._line_scale)
                    mline = format(line, "f") if line is not None else None
                    mvariant = f"kambi-{market_id}"

                yield OddsRecord(
                    bookmaker=self.key,
                    sport=sport_slug,
                    market_type=mtype,
                    selection=selection,
                    decimal_odds=decimal_odds,
                    odds_status=self._odds_status(offer, outcome, decimal_odds),
                    event_id=event_id,
                    market_id=market_id,
                    selection_id=selection_id,
                    competition=competition,
                    participants=participants or None,
                    start_time_utc=_timestamp(event.get("start")),
                    phase=phase,
                    market_period=mperiod,
                    market_line=mline,
                    market_variant=mvariant,
                    event_url=f"https://www.paf.es/apuestas#event/{event_id}",
                    captured_at=captured_at,
                    raw_ref=raw_ref,
                    scraper_version=self.version,
                )

    @staticmethod
    def _odds_status(offer: dict, outcome: dict, odds: float | None) -> OddsStatus:
        status = outcome.get("status")
        if status == "REMOVED":
            return OddsStatus.REMOVED
        if offer.get("suspended") is True or status == "SUSPENDED":
            return OddsStatus.SUSPENDED
        if odds is not None and offer.get("open") is not False:
            if status in ("OPEN", "ACTIVE") or (status is None and offer.get("open") is True):
                return OddsStatus.ACTIVE
        return OddsStatus.UNKNOWN
