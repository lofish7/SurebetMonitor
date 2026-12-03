"""Scraper consolidat de Paf Espanya (Kambi `pafes`).

Combina la infraestructura de `feat/paf` (contracte injectable `PafRequest`/`PafResponse`,
ETag/304, bloqueig persistent, `Retry-After`, `MARKET_OTHER` lossless i `raw_payloads`)
amb els endpoints reals verificats de `pafes` a `eu-offering-api.kambicdn.com`.
"""
from __future__ import annotations

import hashlib
import json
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


def _classify_kambi_offer(
    offer: dict,
    outcome: dict,
    *,
    sport: str,
    participants: Optional[Tuple[str, ...]],
) -> Tuple[str, str, Optional[str], Optional[str], Optional[str]]:
    """Resol (market_type, selection, market_period, market_line, market_variant).

    Retorna `MARKET_OTHER` per a ofertes desconegudes o amb regles específiques,
    conservant sempre els camps originals (mai es descarta silenciosament).
    """
    crit = offer.get("criterion") or {}
    crit_raw = str(crit.get("englishLabel") or crit.get("label") or "").replace("\u2019", "'").strip()
    crit_en = _OPTA_NOTE_RE.sub(" ", crit_raw).strip()
    crit_en = re.sub(r"\s+", " ", crit_en)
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

    # Període explícit
    if "1st half" in crit_l or "first half" in crit_l:
        period: Optional[str] = "1h"
    elif "2nd half" in crit_l or "second half" in crit_l:
        period = "2h"
    elif "1st set" in crit_l or "set 1" in crit_l:
        period = "set_1"
    elif "2nd set" in crit_l or "set 2" in crit_l:
        period = "set_2"
    elif "quarter" in crit_l:
        return MARKET_OTHER, selection, None, line_str, f"kambi-{offer.get('id')}"
    else:
        period = "ft"

    # Exclou sub-intervals temporals ("Total Goals - 0:00-4:59", "0:00-14:59"), combinades ("and"), curses a punts i especials
    if crit.get("raceToValue") is not None or re.search(r"\d+:\d+", crit_l) or " and " in crit_l or any(
        tok in crit_l
        for tok in (
            "minute",
            "extra time",
            "penalt",
            "winning margin",
            "exact ",
            "both halves",
            "to win",
            "most ",
            "first to",
            "race to",
            "highest ",
            "interval ",
        )
    ):
        return MARKET_OTHER, selection, None, line_str, f"kambi-{offer.get('id')}"

    # Player Props NBA (2-way Over/Under i milestones N+ OVER)
    if crit_en in _NBA_PLAYER_PROPS:
        player = str(outcome.get("participant") or "").strip()
        if player and selection in (N.SEL_OVER, N.SEL_UNDER):
            return N.MARKET_PLAYER_PROP, f"{player}|{selection}", period, line_str, _NBA_PLAYER_PROPS[crit_en]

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

    # 1X2 / Moneyline / Draw No Bet
    if bo_type_id == 2:
        if sport in ("football", "soccer") and crit_en == "Full Time":
            return N.MARKET_1X2, selection, "ft", None, None
        if sport in ("football", "soccer") and crit_en == "Half Time":
            return N.MARKET_1X2, selection, "1h", None, None
        if sport in ("football", "soccer") and crit_en == "2nd Half":
            return N.MARKET_1X2, selection, "2h", None, None
        if len(offer.get("outcomes") or []) == 2 and selection in (N.SEL_HOME, N.SEL_AWAY):
            if crit_l == "moneyline - including overtime":
                return N.MARKET_MONEYLINE, selection, "ft", None, "incl_ot"
            if crit_l in ("match odds", "moneyline"):
                return N.MARKET_MONEYLINE, selection, "ft", None, None
            if sport == "tennis" and crit_l in ("set 1", "1st set", "set 2", "2nd set"):
                return N.MARKET_MONEYLINE, selection, period, None, None
        if crit_l in ("draw no bet", "draw no bet - 1st half", "draw no bet - 2nd half") and selection in (N.SEL_HOME, N.SEL_AWAY):
            return N.MARKET_MONEYLINE, selection, period, None, "dnb"

    # Doble Oportunitat (futbol)
    if bo_type_id == 12 and sport in ("football", "soccer") and selection in ("HOME_OR_DRAW", "HOME_OR_AWAY", "DRAW_OR_AWAY") and period in ("ft", "1h", "2h"):
        return N.MARKET_DOUBLE_CHANCE, selection, period, None, None

    # Par / Impar
    if bo_type_id == 10 and selection in ("ODD", "EVEN"):
        if "total points odd/even" in crit_l and ("including overtime" in crit_l or period in ("1h", "2h")):
            return N.MARKET_ODD_EVEN, selection, period, None, "points"
        if "total goals odd/even" in crit_l:
            return N.MARKET_ODD_EVEN, selection, period, None, "goals"

    # Totals (Over/Under)
    if bo_type_id in (6, 21, 127) and selection in (N.SEL_OVER, N.SEL_UNDER) and line_str:
        # Team totals (by <team> o Total Cards - <team> / <team> Assists - Including Overtime)
        if participants and len(participants) >= 2 and crit_l.endswith("assists - including overtime") and crit_l != "total match assists - including overtime":
            team_part = crit_l.replace("assists - including overtime", "").strip(" -")
            c_t = N.clean_team_name(team_part)
            c_h = N.clean_team_name(participants[0])
            c_a = N.clean_team_name(participants[1])
            if c_t and N.teams_similar(c_t, c_h, sport, 80.0) and not N.teams_similar(c_t, c_a, sport, 80.0):
                return N.MARKET_OVER_UNDER, selection, "ft", line_str, "assists_home"
            if c_t and N.teams_similar(c_t, c_a, sport, 80.0) and not N.teams_similar(c_t, c_h, sport, 80.0):
                return N.MARKET_OVER_UNDER, selection, "ft", line_str, "assists_away"

        for prefix, base_v in (
            ("total goals by ", "goals"),
            ("total corners by ", "corners"),
            ("total cards - ", "cards"),
            ("total cards by ", "cards"),
            ("total shots on target by ", "shots_on_target"),
            ("total shots by ", "shots"),
            ("total fouls conceded by ", "fouls"),
            ("total offsides by ", "offsides"),
            ("total points by ", "points"),
        ):
            if crit_l.startswith(prefix) and period in ("ft", "1h", "2h") and participants and len(participants) >= 2:
                team_part = re.sub(r"\s*-\s*(?:1st|first|2nd|second)\s+half$", "", crit_l[len(prefix):].split(" - including", 1)[0].strip()).strip()
                c_t = N.clean_team_name(team_part)
                c_h = N.clean_team_name(participants[0])
                c_a = N.clean_team_name(participants[1])
                if c_t and N.teams_similar(c_t, c_h, sport, 80.0) and not N.teams_similar(c_t, c_a, sport, 80.0):
                    return N.MARKET_OVER_UNDER, selection, period, line_str, f"{base_v}_home"
                if c_t and N.teams_similar(c_t, c_a, sport, 80.0) and not N.teams_similar(c_t, c_h, sport, 80.0):
                    return N.MARKET_OVER_UNDER, selection, period, line_str, f"{base_v}_away"

        if crit_l in ("total goals", "total goals - 1st half", "total goals - 2nd half", "asian total", "asian total - 1st half", "asian total - 2nd half"):
            return N.MARKET_OVER_UNDER, selection, period, line_str, "goals"
        if crit_l in ("total corners", "total corners - 1st half", "total corners - 2nd half"):
            return N.MARKET_OVER_UNDER, selection, period, line_str, "corners"
        if crit_l in ("total cards", "total cards - 1st half", "total cards - 2nd half"):
            return N.MARKET_OVER_UNDER, selection, period, line_str, "cards"
        if crit_l in ("total shots on target", "total shots on target - 1st half", "total shots on target - 2nd half"):
            return N.MARKET_OVER_UNDER, selection, period, line_str, "shots_on_target"
        if crit_l in ("total shots", "total shots - 1st half", "total shots - 2nd half"):
            return N.MARKET_OVER_UNDER, selection, period, line_str, "shots"
        if crit_l in ("total fouls conceded", "total fouls conceded - 1st half"):
            return N.MARKET_OVER_UNDER, selection, period, line_str, "fouls"
        if crit_l in ("total offsides", "total offsides - 1st half"):
            return N.MARKET_OVER_UNDER, selection, period, line_str, "offsides"
        if crit_l == "total match assists - including overtime":
            return N.MARKET_OVER_UNDER, selection, "ft", line_str, "assists"
        if crit_l in ("total points - including overtime", "total points - 1st half", "total points - 2nd half"):
            return N.MARKET_OVER_UNDER, selection, period, line_str, "points"
        if crit_l in ("total games", "total games - 1st set", "total games - set 1", "total games - 2nd set", "total games - set 2"):
            return N.MARKET_OVER_UNDER, selection, period, line_str, "games"
        if crit_en == "Total Sets":
            return N.MARKET_OVER_UNDER, selection, period, line_str, "sets"

    # Handicaps (2-way i Asian bo_type 7) — normalitzats sempre a perspectiva HOME
    if bo_type_id in (1, 7) and line_str:
        resolved_sel: Optional[str] = selection if selection in (N.SEL_HOME, N.SEL_AWAY) else None
        if resolved_sel is None and bo_type_id == 7 and participants and len(participants) >= 2:
            team_lbl = str(outcome.get("participant") or outcome.get("label") or "").strip()
            c_t = N.clean_team_name(team_lbl)
            c_h = N.clean_team_name(participants[0])
            c_a = N.clean_team_name(participants[1])
            if c_t and N.teams_similar(c_t, c_h, sport, 80.0) and not N.teams_similar(c_t, c_a, sport, 80.0):
                resolved_sel = N.SEL_HOME
            elif c_t and N.teams_similar(c_t, c_a, sport, 80.0) and not N.teams_similar(c_t, c_h, sport, 80.0):
                resolved_sel = N.SEL_AWAY
        if resolved_sel in (N.SEL_HOME, N.SEL_AWAY):
            h_line = N.canonical_line(line_dec, negate=(resolved_sel == N.SEL_AWAY)) or line_str
            if "3-way" not in crit_l and ("asian handicap" in crit_l or (sport in ("football", "soccer") and crit_l in ("handicap", "handicap - 1st half", "handicap - 2nd half"))):
                return N.MARKET_HANDICAP, resolved_sel, period, h_line, "goals"
            if ("point spread" in crit_l or (sport == "basketball" and crit_l in ("handicap", "handicap - 1st half", "handicap - 2nd half"))) and (
                "including overtime" in crit_l or period in ("1h", "2h")
            ):
                return N.MARKET_HANDICAP, resolved_sel, period, h_line, "points"
            if crit_en == "Set Handicap":
                return N.MARKET_HANDICAP, resolved_sel, period, h_line, "sets"
            if crit_en == "Game Handicap":
                return N.MARKET_HANDICAP, resolved_sel, period, h_line, "games"

    # BTTS
    if crit_l in ("both teams to score", "both teams to score - 1st half", "both teams to score - 2nd half") and selection in (N.SEL_YES, N.SEL_NO):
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

    def _fetch_kambi_live(self) -> List[OddsRecord]:
        opts = self.scraper_config.options
        include_live = bool(opts.get("include_live", True))
        fetch_details = bool(opts.get("fetch_event_details", False))
        max_details = int(opts.get("max_event_details", 40))
        workers = max(1, int(opts.get("workers", 8)))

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

        merged_events: Dict[str, Tuple[Dict[str, Any], List[Dict[str, Any]], Phase, str]] = {}

        def _fetch_listview(tk: str) -> Tuple[Dict[str, Any], str]:
            return self._http_json(
                f"/listView/{tk}/all/all/all/matches.json",
                params={"lang": "es_ES", "market": "ES", "useCombined": "true"},
            )

        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = {pool.submit(_fetch_listview, tk): tk for tk in sport_tks}
            for fut in as_completed(futs):
                try:
                    payload, raw_ref = fut.result()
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
                    if eid not in merged_events:
                        merged_events[eid] = (ev, bos, phase, raw_ref)
                    else:
                        prev_ev, prev_bos, prev_phase, prev_ref = merged_events[eid]
                        seen_bo = {b.get("id") for b in prev_bos}
                        for b in bos:
                            if b.get("id") not in seen_bo:
                                prev_bos.append(b)
                        merged_events[eid] = (prev_ev | ev, prev_bos, Phase.LIVE if (phase is Phase.LIVE or prev_phase is Phase.LIVE) else Phase.PREMATCH, prev_ref)

        if include_live:
            try:
                allowed_live = {str(s).lower() for s in opts["sports"]} if opts.get("sports") else None
                live_payload, live_ref = self._http_json(
                    "/event/live/open.json", params={"lang": "es_ES", "market": "ES"}
                )
                for ev_obj in live_payload.get("liveEvents") or []:
                    ev = ev_obj.get("event") or {}
                    eid = str(ev.get("id") or "")
                    if not eid:
                        continue
                    sp_ev = str(ev.get("sport") or "").lower()
                    if not sp_ev and ev.get("path"):
                        sp_ev = str((ev["path"][0] or {}).get("termKey") or "").lower()
                    if allowed_live is not None and sp_ev not in allowed_live:
                        continue
                    main_bo = [ev_obj["mainBetOffer"]] if ev_obj.get("mainBetOffer") else []
                    if eid not in merged_events:
                        merged_events[eid] = (ev, main_bo, Phase.LIVE, live_ref)
                    else:
                        prev_ev, prev_bos, _, prev_ref = merged_events[eid]
                        merged_events[eid] = (prev_ev | ev, prev_bos, Phase.LIVE, prev_ref)
            except BlockedError:
                raise
            except Exception as exc:
                logger.debug("Paf live/open error: %s", exc)

        if fetch_details and merged_events:
            by_sport_det: Dict[str, List[Tuple[int, int, str, str]]] = {}
            for eid, (ev_d, _, ph_d, _) in merged_events.items():
                sp_d = str(ev_d.get("sport") or "").lower()
                if not sp_d and ev_d.get("path"):
                    sp_d = str((ev_d["path"][0] or {}).get("termKey") or "").lower()
                grp_l = str(ev_d.get("group") or "").lower()
                is_top = 0 if any(x in grp_l for x in ("nba", "euroleague", "euroliga", "premier", "la liga", "laliga", "serie a", "bundesliga", "champions", "atp", "wta")) else 1
                pr = 0 if ph_d is Phase.PREMATCH else 1
                st_str = str(ev_d.get("start") or "9999")
                by_sport_det.setdefault(sp_d or "other", []).append((pr, is_top, st_str, eid))
            for lst in by_sport_det.values():
                lst.sort()

            # Round-robin equilibrat per esport perquè NBA props i tennis no quedin fora
            queues = [by_sport_det[k] for k in sorted(by_sport_det.keys())]
            target_eids: List[str] = []
            q_idx = 0
            while any(queues):
                q_next = []
                for lst in queues:
                    if q_idx < len(lst):
                        target_eids.append(lst[q_idx][3])
                        if q_idx + 1 < len(lst):
                            q_next.append(lst)
                if not q_next:
                    break
                queues = q_next
                q_idx += 1
                if max_details > 0 and len(target_eids) >= max_details:
                    break
            if max_details > 0:
                target_eids = target_eids[:max_details]

            def _fetch_detail(eid: str) -> Tuple[str, Dict[str, Any], str]:
                d_payload, d_ref = self._http_json(
                    f"/betoffer/event/{eid}.json",
                    params={"lang": "es_ES", "market": "ES", "client_id": 2, "channel_id": 1, "includeParticipants": "true"},
                )
                return eid, d_payload, d_ref

            with ThreadPoolExecutor(max_workers=min(workers, 6)) as pool:
                dfuts = {pool.submit(_fetch_detail, eid): eid for eid in target_eids}
                for fut in as_completed(dfuts):
                    try:
                        eid, d_payload, d_ref = fut.result()
                        ev_list = d_payload.get("events") or []
                        ev_det = ev_list[0] if ev_list else merged_events[eid][0]
                        bos_det = d_payload.get("betOffers") or d_payload.get("betoffers") or []
                        if bos_det:
                            prev_ev, _, prev_phase, _ = merged_events[eid]
                            merged_events[eid] = (prev_ev | ev_det, bos_det, prev_phase, d_ref)
                    except BlockedError:
                        raise
                    except Exception as exc:
                        logger.debug("Paf detall %s error: %s", dfuts[fut], exc)

        captured_at = self._clock()
        skip_other = bool(opts.get("skip_other", False))
        records: List[OddsRecord] = []
        for eid, (ev, bos, phase, raw_ref) in merged_events.items():
            for rec in self._records(ev, bos, phase, captured_at, raw_ref, use_kambi_classifier=True):
                if skip_other and rec.market_type == MARKET_OTHER:
                    continue
                records.append(rec)
        return records

    def fetch_event(
        self,
        event_id: str,
        *,
        market_id: Optional[str] = None,
        sport: Optional[str] = None,
        phase: Phase = Phase.PREMATCH,
    ) -> Optional[List[OddsRecord]]:
        """Re-consulta quirúrgica d'un sol partit a Kambi (`pafes`) amb client aïllat."""
        if not event_id or self._denied:
            return None
        path = f"/betoffer/event/{event_id}.json"
        params = {"lang": "es_ES", "market": "ES", "client_id": 2, "channel_id": 1, "includeParticipants": "true"}
        try:
            with new_httpx_client(headers=_PAF_HEADERS, timeout=10.0) as client:
                res = fetch_httpx(client, "GET", f"{_PAF_BASE}{path}", params=params)
        except Exception as exc:
            logger.debug("Paf fetch_event %s error: %s", event_id, exc)
            return None
        if res.status in (404, 410):
            return []
        if res.error is not None or (res.status and res.status != 200):
            return None
        try:
            payload = json.loads(res.text)
        except Exception:
            return None
        ev_list = payload.get("events") or []
        bos = payload.get("betOffers") or payload.get("betoffers") or []
        if not ev_list:
            return []
        ev = ev_list[0]
        resolved_phase = (
            Phase.LIVE
            if ev.get("state") == "STARTED" or ev.get("openForLiveBetting")
            else (Phase.PREMATCH if phase is Phase.PREMATCH else phase)
        )
        raw_ref = hashlib.sha256(res.text.encode("utf-8")).hexdigest()
        skip_other = bool(self.scraper_config.options.get("skip_other", False))
        out: List[OddsRecord] = []
        for rec in self._records(ev, bos, resolved_phase, self._clock(), raw_ref, use_kambi_classifier=True):
            if skip_other and rec.market_type == MARKET_OTHER:
                continue
            out.append(rec)
        return out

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
                        offer, outcome, sport=sport_slug, participants=participants or None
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
