"""Scraper consolidat de William Hill Espanya (API NGS).

Millores respecte de l'extern:
- Reducció dràstica de peticions: agrupa múltiples `competitions` en lots separats
  per coma i evita multiplicadors innecessaris, respectant pauses configurables.
- Circuit Breaker persistent (`PersistentCooldownStore`): davant qualsevol HTTP 403/405
  (WAF/CloudFront), atura immediatament tots els esports i persisteix el cooldown
  a disc perquè un reinici no repeteixi ràfegues contra un bloqueig actiu.
- Cobertura multiesportiva + prematch + directe + conservació de `MARKET_OTHER`.
"""
from __future__ import annotations

import hashlib
import json
import logging
import random
import re
import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

from core import normalizer as N
from core.circuit_breaker import PersistentCooldownStore
from core.config import AppConfig, ScraperConfig, worktree_path
from core.errors import BlockedError, NetworkError, ParseError, RateLimitedError
from core.http_client import _retry_after
from core.schemas import OddsRecord, OddsStatus, Phase, utcnow
from scrapers.base import BaseScraper, EventOddsSnapshot

try:
    from curl_cffi import requests as creq  # type: ignore
except ImportError:  # pragma: no cover
    creq = None

logger = logging.getLogger(__name__)

_BASE = "https://sports.williamhill.es/data/ngs/matches-competitions/matches/es-es"
_SOURCE = "ngs@3.15.0"

_HEADERS = {
    "Accept": "application/json",
    "Origin": "https://sports.williamhill.es",
    "Referer": "https://sports.williamhill.es/betting/es-es/f%C3%BAtbol",
}

_SPORTS: Dict[str, Tuple[str, str, List[Tuple[str, int]]]] = {
    "soccer": (
        "OB_SP9",
        "f%C3%BAtbol",
        [
            ("Ganador del Partido - Cuotas mejoradas", 15),
            ("Total de goles Más/Menos 2.5 goles", 8),
            ("Ambos equipos marcarán", 8),
            ("Doble oportunidad", 8),
            ("Total de goles Más/Menos 1.5 goles", 5),
            ("Total de goles Más/Menos 3.5 goles", 5),
            ("Total de goles Más/Menos 0.5 goles", 3),
        ],
    ),
    "basketball": (
        "OB_SP27",
        "baloncesto",
        [
            ("Ganador del partido", 12),
            ("Hándicap", 4),
            ("Total de puntos", 4),
        ],
    ),
    "tennis": (
        "OB_SP24",
        "tenis",
        [
            ("Ganador del partido", 6),
            ("Total de juegos del partido", 4),
            ("Hándicap por juegos", 4),
        ],
    ),
    "ice_hockey": (
        "OB_SP26",
        "hockey-hielo",
        [
            ("Ganador del partido", 4),
            ("Apuestas a los 60 minutos", 4),
        ],
    ),
    "handball": ("OB_SP12", "balonmano", [("Ganador del partido", 4)]),
    "volleyball": ("OB_SP30", "voleibol", [("Ganador del partido", 4)]),
    "mma": ("OB_SP25", "ufc-artes-marciales-mixtas", [("Ganador del partido", 4)]),
}

_CLASSIFIED_SPORTS = frozenset({"soccer", "basketball", "tennis", "handball", "mma", "ice_hockey", "volleyball"})

_WH_ESPORTS_TAG_RE = re.compile(
    r"\((?!(?i:women|fem\.?|femenin[oa]|ladies|reserves?|reservas?|res\.?|u\d+|chile|peru|ecuador|colombia|bolivia|paraguay|uruguay|brasil|brazil|mexico|cuba)\b)[A-Z][a-z0-9_]{3,}\)",
)

_TEAM_SEPARATORS = (" \u208b ", "\u208b", " - ", " – ", " — ", " vs ", " v ")
_FRAC_OVERRIDES: Dict[Tuple[int, int], float] = {(8, 13): 1.61, (11, 8): 2.37, (13, 8): 2.62}
_TOTAL_LINE_RE = re.compile(r"(\d+(?:\.\d+)?)")


def _parse_iso_utc(raw_date: Any) -> Optional[datetime]:
    if not raw_date:
        return None
    try:
        s = str(raw_date).strip().replace("Z", "+00:00")
        s = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", s)
        dt = datetime.fromisoformat(s)
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    except Exception:
        return None


def _parse_teams(event_name: str) -> Optional[Tuple[str, str]]:
    if not event_name:
        return None
    if " @ " in event_name:
        away, home = event_name.split(" @ ", 1)
        return home.strip(), away.strip()
    for sep in _TEAM_SEPARATORS:
        if sep in event_name:
            home, away = event_name.split(sep, 1)
            return home.strip(), away.strip()
    return None


def _frac_to_decimal(num: Any, den: Any) -> Optional[float]:
    try:
        n_int, d_int = int(num), int(den)
    except (TypeError, ValueError):
        return None
    if n_int < 0 or d_int <= 0:
        return None
    dec = _FRAC_OVERRIDES.get((n_int, d_int))
    if dec is None:
        dec = round(1.0 + (float(n_int) / float(d_int)), 2)
    return dec if dec > 1.0 else None


def _match_participant_side(sel_name: str, participants: Optional[Tuple[str, ...]]) -> Optional[str]:
    if N._clean_label(sel_name) in ("empate", "empat", "draw", "x"):
        return N.SEL_DRAW
    if not participants or len(participants) < 2:
        return None
    c_sel = N.clean_team_name(sel_name)
    c_home = N.clean_team_name(participants[0])
    c_away = N.clean_team_name(participants[1])
    if not c_sel:
        return None
    if c_sel == c_home and c_sel != c_away:
        return N.SEL_HOME
    if c_sel == c_away and c_sel != c_home:
        return N.SEL_AWAY
    s_h = N.token_sort_ratio(c_sel, c_home) if c_home else 0.0
    s_a = N.token_sort_ratio(c_sel, c_away) if c_away else 0.0
    if s_h >= 85.0 and s_h > s_a + 10.0:
        return N.SEL_HOME
    if s_a >= 85.0 and s_a > s_h + 10.0:
        return N.SEL_AWAY
    return None


class WilliamHillScraper(BaseScraper):
    key = "williamhill"
    name = "William Hill Espanya"
    version = "1.0"

    def __init__(self, app_config: AppConfig, scraper_config: ScraperConfig):
        super().__init__(app_config, scraper_config)
        self._last_bytes_transferred = 0
        self._cooldown_store = PersistentCooldownStore(worktree_path("data/breaker_state.json"))
        self._locator_lock = threading.Lock()
        self._market_locator: Dict[Tuple[str, str], Tuple[str, str, str, str, Optional[str], int, Optional[str]]] = {}
        self._event_locators: Dict[str, List[Tuple[str, str, str, str, Optional[str], int, Optional[str]]]] = {}
        self._verify_cache: Dict[Tuple[str, str, Optional[str], Optional[str], int], Tuple[float, Set[str], bool, EventOddsSnapshot]] = {}
        self._comp_names_cache: Dict[str, Tuple[float, Dict[str, str]]] = {}
        self._rate_lock = threading.Lock()
        self._last_request_mono: Optional[float] = None
        self._verify_req_times: List[float] = []
        self._block_strikes: int = 0
        self._persisted_cd_active: Optional[bool] = None

    def _pace_request(self, delay: float, *, jitter: float = 0.0) -> None:
        if delay <= 0.0:
            return
        target_gap = delay + (random.uniform(0.0, jitter) if jitter > 0.0 else 0.0)
        with self._rate_lock:
            if self._last_request_mono is not None:
                wait = target_gap - (time.monotonic() - self._last_request_mono)
                if wait > 0.0:
                    time.sleep(wait)
            self._last_request_mono = time.monotonic()

    def _get_json(
        self,
        sess,
        url: str,
        params: Dict[str, Any],
        *,
        timeout: Optional[float] = None,
        allow_not_found: bool = False,
    ) -> Tuple[Optional[Dict[str, Any]], str]:
        r = sess.get(url, params=params, timeout=timeout or self.config.http.timeout_seconds)
        content = r.content or b""
        self._last_bytes_transferred += len(content)
        if r.status_code in (401, 403, 405, 451):
            base_cd = float(self.scraper_config.options.get("block_cooldown_seconds", self.config.breaker.cooldown_seconds))
            max_cd = float(self.scraper_config.options.get("block_cooldown_max_seconds", max(base_cd, 14400.0)))
            prev = self._cooldown_store._load_all().get(self.key)
            recent_prev = (
                isinstance(prev, dict)
                and isinstance(prev.get("updated_at_epoch"), (int, float))
                and (time.time() - float(prev["updated_at_epoch"])) <= max_cd * 2
            )
            if self._block_strikes > 0 or recent_prev:
                self._block_strikes = max(self._block_strikes + 1, 2 if recent_prev else 1)
            else:
                self._block_strikes = 1
            cooldown = min(max_cd, base_cd * (2 ** min(self._block_strikes - 1, 3)))
            self._cooldown_store.set_cooldown(
                self.key, cooldown, f"HTTP {r.status_code} WAF/CloudFront"
            )
            self._persisted_cd_active = True
            raise BlockedError(f"William Hill HTTP {r.status_code} (bloqueig CloudFront/WAF)")
        if r.status_code == 429:
            ra = _retry_after(r.headers)
            self._cooldown_store.set_cooldown(
                self.key, ra if ra is not None else self.config.breaker.cooldown_seconds, "HTTP 429"
            )
            self._persisted_cd_active = True
            exc = RateLimitedError("William Hill HTTP 429")
            exc.retry_after = ra
            raise exc
        if allow_not_found and r.status_code in (404, 410):
            return None, ""
        if r.status_code != 200:
            raise NetworkError(f"William Hill HTTP {r.status_code} a {url}")
        try:
            data = r.json()
        except Exception as exc:
            raise ParseError(f"William Hill JSON invàlid: {exc}") from exc
        if self._persisted_cd_active is None:
            self._persisted_cd_active = bool(self._cooldown_store._load_all().get(self.key))
        if self._block_strikes > 0 or self._persisted_cd_active:
            self._block_strikes = 0
            self._persisted_cd_active = False
            self._cooldown_store.clear(self.key)
        raw_ref = hashlib.sha256(content).hexdigest()
        return data, raw_ref

    @staticmethod
    def _classify_market(sport: str, m: Dict[str, Any], s: Dict[str, Any], participants=None) -> Tuple[str, str, Optional[str], Optional[str], Optional[str]]:
        token = str(m.get("marketGroupNameToken") or "").strip()
        label = N._clean_label(token.strip("|") or str(m.get("name") or ""))
        sel_name = str(s.get("name") or "").strip()
        fb = str(s.get("fbResult") or "").upper()
        stype = str(s.get("selectionType") or "").lower()

        if sport == "soccer":
            if token in ("|Ganador del partido|", "|Full Time Result|", "|Match Result|"):
                sel = N.SEL_HOME if fb == "H" else (N.SEL_DRAW if fb == "D" else (N.SEL_AWAY if fb == "A" else N.canonical_selection(sel_name, N.MARKET_1X2)))
                return N.MARKET_1X2, sel, "ft", None, None
            if token == "|Double Chance|":
                if fb == "1":
                    return N.MARKET_DOUBLE_CHANCE, "HOME_OR_DRAW", "ft", None, None
                if fb == "2":
                    return N.MARKET_DOUBLE_CHANCE, "DRAW_OR_AWAY", "ft", None, None
                if fb == "3":
                    return N.MARKET_DOUBLE_CHANCE, "HOME_OR_AWAY", "ft", None, None
                low_s = N._clean_label(sel_name)
                if participants and len(participants) >= 2:
                    c_h = N.clean_team_name(participants[0])
                    c_a = N.clean_team_name(participants[1])
                    has_draw = "empate" in low_s or "draw" in low_s
                    has_h = bool(c_h) and c_h in N.clean_team_name(sel_name)
                    has_a = bool(c_a) and c_a in N.clean_team_name(sel_name)
                    if has_h and has_draw and not has_a:
                        return N.MARKET_DOUBLE_CHANCE, "HOME_OR_DRAW", "ft", None, None
                    if has_a and has_draw and not has_h:
                        return N.MARKET_DOUBLE_CHANCE, "DRAW_OR_AWAY", "ft", None, None
                    if has_h and has_a:
                        return N.MARKET_DOUBLE_CHANCE, "HOME_OR_AWAY", "ft", None, None
            if token.startswith("|Total Match Goals Over/Under "):
                lm = _TOTAL_LINE_RE.search(token)
                line_s = N.canonical_line(lm.group(1)) if lm else None
                sel = N.SEL_OVER if (stype == "over" or "más" in sel_name.lower() or "over" in sel_name.lower()) else (
                    N.SEL_UNDER if (stype == "under" or "menos" in sel_name.lower() or "under" in sel_name.lower()) else sel_name
                )
                return N.MARKET_OVER_UNDER, sel, "ft", line_s, "goals"
            if token == "|Both Teams To Score?|":
                sel = N.SEL_YES if sel_name.lower() in ("sí", "si", "yes") else (N.SEL_NO if sel_name.lower() == "no" else sel_name)
                return N.MARKET_BTTS, sel, "ft", None, None

        if sport == "basketball":
            if token in ("|Money Line|", "|Ganador del partido|"):
                sel = N.SEL_HOME if (fb == "H" or stype == "home") else (N.SEL_AWAY if (fb == "A" or stype == "away") else sel_name)
                return N.MARKET_MONEYLINE, sel, "ft", None, "incl_ot"
            if token in ("|Spread|", "|Spread Static|", "|Spread Static Lines|") or label == "handicap":
                sel = N.SEL_HOME if stype == "home" else (N.SEL_AWAY if stype == "away" else sel_name)
                return N.MARKET_HANDICAP, sel, "ft", N.home_handicap_line(sel, s.get("name"), label=True), "points"
            if token in ("|Total Points|", "|Total Points Static|", "|Total Points Static Lines|") or label == "total de puntos":
                sel = N.SEL_OVER if stype == "over" else (N.SEL_UNDER if stype == "under" else sel_name)
                return N.MARKET_OVER_UNDER, sel, "ft", N.canonical_line(m.get("line")) or N.canonical_line(N.extract_line(sel_name)), "points"

        if sport == "tennis":
            if token in ("|Match Betting|", "|Match Betting Live|", "|Ganador del partido|"):
                sel = N.SEL_HOME if (fb == "H" or stype == "home") else (N.SEL_AWAY if (fb == "A" or stype == "away") else sel_name)
                return N.MARKET_MONEYLINE, sel, "ft", None, None
            if token == "|Static Total Match Games|":
                sel = N.SEL_OVER if stype == "over" else (N.SEL_UNDER if stype == "under" else sel_name)
                return N.MARKET_OVER_UNDER, sel, "ft", N.canonical_line(m.get("line")), "games"
            if token == "|Static Game Handicap Betting|":
                sel = N.SEL_HOME if stype == "home" else (N.SEL_AWAY if stype == "away" else sel_name)
                return N.MARKET_HANDICAP, sel, "ft", N.home_handicap_line(sel, s.get("name"), label=True), "games"

        n_sels = len(m.get("selections") or [])
        if sport in ("handball", "ice_hockey"):
            if token in ("|60 Minutes Betting|", "|Match Betting|", "|Full Time Result|", "|Ganador del partido|", "|Match Result|"):
                if n_sels == 3 or (n_sels == 0 and fb in ("H", "D", "A")):
                    sel = (
                        N.SEL_HOME if fb == "H"
                        else (N.SEL_DRAW if fb == "D"
                        else (N.SEL_AWAY if fb == "A" else N.canonical_selection(sel_name, N.MARKET_1X2)))
                    )
                    if sel not in (N.SEL_HOME, N.SEL_DRAW, N.SEL_AWAY):
                        sel = _match_participant_side(sel_name, participants) or sel_name
                    if sel in (N.SEL_HOME, N.SEL_DRAW, N.SEL_AWAY):
                        return N.MARKET_1X2, sel, "ft", None, None
                elif n_sels == 2:
                    sel = (
                        N.SEL_HOME if (fb == "H" or stype == "home")
                        else (N.SEL_AWAY if (fb == "A" or stype == "away") else (_match_participant_side(sel_name, participants) or sel_name))
                    )
                    if sel in (N.SEL_HOME, N.SEL_AWAY):
                        return N.MARKET_MONEYLINE, sel, "ft", None, None
            if sport == "ice_hockey" and token in ("|Money Line|", "|Money Line Live|") and n_sels in (0, 2):
                sel = (
                    N.SEL_HOME if (fb == "H" or stype == "home")
                    else (N.SEL_AWAY if (fb == "A" or stype == "away") else (_match_participant_side(sel_name, participants) or sel_name))
                )
                if sel in (N.SEL_HOME, N.SEL_AWAY):
                    return N.MARKET_MONEYLINE, sel, "ft", None, None

        if sport in ("mma", "volleyball"):
            if token in ("|Bout Betting|", "|Fight Betting|", "|Match Betting|", "|Ganador del partido|") and n_sels in (0, 2):
                sel = (
                    N.SEL_HOME if (fb == "H" or stype == "home")
                    else (N.SEL_AWAY if (fb == "A" or stype == "away") else (_match_participant_side(sel_name, participants) or sel_name))
                )
                if sel in (N.SEL_HOME, N.SEL_AWAY):
                    return N.MARKET_MONEYLINE, sel, "ft", None, None

        return N.MARKET_OTHER, sel_name or str(s.get("id") or "unknown"), None, (
            str(m.get("line")) if m.get("line") is not None else None
        ), f"wh_{token.strip('|').lower().replace(' ', '_')[:36]}"

    def parse_events(
        self,
        payload: Dict[str, Any],
        *,
        sport: str,
        sport_slug: str,
        comp_names: Dict[str, str],
        raw_ref: Optional[str] = None,
        captured_at: Optional[datetime] = None,
        sport_id: Optional[str] = None,
        market_type_label: Optional[str] = None,
        page: int = 0,
    ) -> List[OddsRecord]:
        obs_time = captured_at or utcnow()
        records: List[OddsRecord] = []
        loc_updates_mkt: List[Tuple[Tuple[str, str], Tuple[str, str, str, str, Optional[str], int, Optional[str]]]] = []
        loc_updates_ev: List[Tuple[str, Tuple[str, str, str, str, Optional[str], int, Optional[str]]]] = []
        for ev in payload.get("events") or []:
            if not isinstance(ev, dict):
                continue
            ev_id = str(ev.get("id") or "")
            teams = _parse_teams(str(ev.get("name") or ""))
            if not ev_id or not teams:
                continue
            is_live = bool(ev.get("isInPlay")) or ev.get("state") == "IP"
            phase = Phase.LIVE if is_live else Phase.PREMATCH
            start_dt = _parse_iso_utc(ev.get("startDateTime"))
            comp_id = str(ev.get("competitionId") or "")
            comp = comp_names.get(comp_id) or ev.get("competitionName")
            if not comp and any(_WH_ESPORTS_TAG_RE.search(t) for t in teams):
                comp = "Esports Virtual"
            loc = (
                (sport, sport_id, sport_slug, market_type_label, comp_id or None, int(page), str(comp) if comp else None)
                if (sport_id and market_type_label)
                else None
            )
            pathname = str(ev.get("pathname") or "").strip("/")
            url = (
                f"https://sports.williamhill.es/betting/es-es/{sport_slug}/{ev_id}/{pathname}"
                if pathname
                else f"https://sports.williamhill.es/betting/es-es/{sport_slug}/{ev_id}"
            )

            for m in ev.get("markets") or []:
                mkt_id = str(m.get("id") or "")
                if loc is not None and mkt_id:
                    loc_updates_mkt.append(((ev_id, mkt_id), loc))
                    loc_updates_ev.append((ev_id, loc))
                m_active = m.get("active") is True and m.get("displayed", True) and not m.get("settled") and m.get("status") == "A"
                for s in m.get("selections") or []:
                    s_active = s.get("active") is True and s.get("displayed", True) and not s.get("settled") and s.get("status") == "A"
                    dec = _frac_to_decimal(s.get("currentPriceNum"), s.get("currentPriceDen"))
                    if m_active and s_active and dec is not None:
                        ostatus = OddsStatus.ACTIVE
                    elif s.get("displayed") is False:
                        ostatus = OddsStatus.REMOVED
                    else:
                        ostatus = OddsStatus.SUSPENDED
                    mtype, sel, mperiod, mline, mvariant = self._classify_market(sport, m, s, teams)
                    rec = OddsRecord(
                        bookmaker=self.key,
                        sport=sport,
                        market_type=mtype,
                        selection=sel,
                        decimal_odds=dec,
                        odds_status=ostatus,
                        event_id=ev_id,
                        market_id=mkt_id,
                        selection_id=str(s.get("id") or ""),
                        competition=str(comp) if comp else None,
                        participants=teams,
                        start_time_utc=start_dt,
                        phase=phase,
                        market_period=mperiod,
                        market_line=mline,
                        market_variant=mvariant,
                        captured_at=obs_time,
                        event_url=url,
                        raw_ref=raw_ref,
                        scraper_version=self.version,
                    )
                    if not rec.validation_problems():
                        records.append(rec)
        if loc_updates_mkt:
            with self._locator_lock:
                for k, loc_val in loc_updates_mkt:
                    self._market_locator[k] = loc_val
                for ev_k, loc_val in loc_updates_ev:
                    locs = self._event_locators.setdefault(ev_k, [])
                    if loc_val not in locs:
                        locs.append(loc_val)
        return records

    def fetch_event(
        self,
        event_id: str,
        *,
        market_id: Optional[str] = None,
        sport: Optional[str] = None,
        phase: Phase = Phase.PREMATCH,
    ) -> Optional[List[OddsRecord]]:
        """Reverifica en directe un esdeveniment/mercat usant el localitzador cacheadat."""
        if self._cooldown_store.get_remaining(self.key) > 0 or creq is None:
            return None

        ev_key = str(event_id)
        with self._locator_lock:
            loc = self._market_locator.get((ev_key, str(market_id))) if market_id is not None else None
            locators = [loc] if loc is not None else list(self._event_locators.get(ev_key) or [])
        if sport:
            locators = [entry for entry in locators if entry[0] == sport]
        if not locators:
            return None

        opts = self.scraper_config.options
        skip_other = bool(opts.get("skip_other", False))
        verify_ttl = max(5.0, float(opts.get("verify_cache_ttl_seconds", 30.0)))
        verify_delay = float(opts.get("verify_delay_seconds", opts.get("request_delay_seconds", 0.35)))
        verify_jitter = max(0.0, float(opts.get("request_jitter_seconds", 0.0)))
        max_verify_5m = max(0, int(opts.get("max_verify_requests_per_5min", 0)))

        def _query_slice(
            sess,
            loc_sport: str,
            sp_id: str,
            sp_slug: str,
            mt_label: str,
            comp_filter: Optional[str],
            page_idx: int,
            comp_map: Dict[str, str],
        ) -> Optional[Tuple[Set[str], bool, EventOddsSnapshot]]:
            state_val = "PM" if phase == Phase.PREMATCH else None
            cache_key = (sp_id, mt_label, comp_filter, state_val, page_idx)
            now_mono = time.monotonic()
            cached = self._verify_cache.get(cache_key)
            if cached is not None and (now_mono - cached[0]) <= verify_ttl:
                return cached[1], cached[2], cached[3]
            with self._rate_lock:
                cutoff = now_mono - 300.0
                self._verify_req_times = [t for t in self._verify_req_times if t >= cutoff]
                if max_verify_5m > 0 and len(self._verify_req_times) >= max_verify_5m:
                    return None
                self._verify_req_times.append(now_mono)
            self._pace_request(verify_delay, jitter=verify_jitter)
            params: Dict[str, Any] = {
                "outright": "false",
                "marketType": mt_label,
                "source": _SOURCE,
                "page": page_idx,
            }
            if comp_filter:
                params["competitions"] = comp_filter
            if state_val:
                params["state"] = state_val
            data, _ = self._get_json(sess, f"{_BASE}/{sp_id}", params, timeout=10.0, allow_not_found=True)
            obs_time = utcnow()
            if data is None:
                snap = EventOddsSnapshot([], obs_time)
                self._verify_cache[cache_key] = (now_mono, set(), False, snap)
                return set(), False, snap
            raw_evs = data.get("events") or []
            raw_ids = {str(e.get("id") or "") for e in raw_evs if isinstance(e, dict)}
            parsed = self.parse_events(
                data,
                sport=loc_sport,
                sport_slug=sp_slug,
                comp_names=comp_map,
                raw_ref=None,
                captured_at=obs_time,
            )
            snap = EventOddsSnapshot(parsed, obs_time)
            has_more = bool(data.get("hasMore"))
            self._verify_cache[cache_key] = (now_mono, raw_ids, has_more, snap)
            return raw_ids, has_more, snap

        def _check() -> Optional[List[OddsRecord]]:
            sess = creq.Session(impersonate="chrome124")
            sess.headers.update(_HEADERS)
            matched: List[OddsRecord] = []
            seen_keys: Set[Tuple[str, str, str]] = set()
            snap_times: List[datetime] = []
            seen_queries: Set[Tuple[str, str, Optional[str], int]] = set()
            budget_hit = False

            try:
                for loc_sport, sp_id, sp_slug, mt_label, comp_id, page_idx, comp_name in locators:
                    comp_map = {comp_id: comp_name} if (comp_id and comp_name) else {}
                    snaps: List[EventOddsSnapshot] = []
                    if comp_id:
                        q_key = (sp_id, mt_label, comp_id, 0)
                        if q_key not in seen_queries:
                            seen_queries.add(q_key)
                            q_res = _query_slice(sess, loc_sport, sp_id, sp_slug, mt_label, comp_id, 0, comp_map)
                            if q_res is None:
                                budget_hit = True
                            else:
                                raw_ids, has_more, snap = q_res
                                snaps.append(snap)
                                if ev_key not in raw_ids and (not raw_ids or has_more):
                                    fb_key = (sp_id, mt_label, None, page_idx)
                                    if fb_key not in seen_queries:
                                        seen_queries.add(fb_key)
                                        fb_res = _query_slice(sess, loc_sport, sp_id, sp_slug, mt_label, None, page_idx, comp_map)
                                        if fb_res is None:
                                            budget_hit = True
                                        else:
                                            snaps.append(fb_res[2])
                    else:
                        fb_key = (sp_id, mt_label, None, page_idx)
                        if fb_key not in seen_queries:
                            seen_queries.add(fb_key)
                            fb_res = _query_slice(sess, loc_sport, sp_id, sp_slug, mt_label, None, page_idx, comp_map)
                            if fb_res is None:
                                budget_hit = True
                            else:
                                snaps.append(fb_res[2])

                    for snap in snaps:
                        snap_times.append(snap.captured_at)
                        for rec in snap:
                            if rec.event_id != ev_key:
                                continue
                            if market_id is not None and rec.market_id != str(market_id):
                                continue
                            if rec.phase != phase:
                                continue
                            if skip_other and rec.market_type == N.MARKET_OTHER and not rec.is_boosted:
                                continue
                            dk = (rec.event_id, rec.market_id, rec.selection_id)
                            if dk not in seen_keys:
                                seen_keys.add(dk)
                                matched.append(rec)

                if not snap_times and budget_hit:
                    return None
                snapshot_dt = min(snap_times) if snap_times else utcnow()
                return EventOddsSnapshot(matched, snapshot_dt)
            finally:
                if callable(getattr(sess, "close", None)):
                    sess.close()

        return self._run_event_check(_check)

    def fetch(self) -> List[OddsRecord]:
        self._last_bytes_transferred = 0
        rem = self._cooldown_store.get_remaining(self.key)
        if rem > 0:
            raise BlockedError(f"William Hill en refredament persistent per 403 previ ({rem:.0f}s restants)")
        if creq is None:
            raise NetworkError("curl_cffi no instal·lat per William Hill")

        opts = self.scraper_config.options
        delay = float(opts.get("request_delay_seconds", 0.35))
        jitter = max(0.0, float(opts.get("request_jitter_seconds", 0.0)))
        cfg_ttl = max(0.0, float(opts.get("config_cache_ttl_seconds", 21600.0)))
        market_pages_cfg = opts.get("market_pages") or {}
        include_live = bool(opts.get("include_live", True))
        skip_other = bool(opts.get("skip_other", False))
        max_pages = max(1, int(opts.get("max_pages", 15)))
        selected_sports = opts.get("sports") or (
            [s for s in _SPORTS if s in _CLASSIFIED_SPORTS] if skip_other else list(_SPORTS.keys())
        )

        sess = creq.Session(impersonate="chrome124")
        sess.headers.update(_HEADERS)

        records: List[OddsRecord] = []
        seen_keys: Set[Tuple[str, str, str]] = set()
        try:
            for sport in selected_sports:
                if sport not in _SPORTS:
                    continue
                sport_id, sport_slug, market_entries = _SPORTS[sport]
                now_cfg = time.monotonic()
                cached_cfg = self._comp_names_cache.get(sport_id)
                if cached_cfg is not None and cfg_ttl > 0.0 and (now_cfg - cached_cfg[0]) <= cfg_ttl:
                    comp_names = dict(cached_cfg[1])
                else:
                    self._pace_request(delay, jitter=jitter)
                    cfg_data, _ = self._get_json(sess, f"{_BASE}/{sport_id}/configuration", {"source": _SOURCE})
                    comp_names = {}
                    for grp in (cfg_data or {}).get("competitionFilters") or []:
                        for c in grp.get("competitions") or []:
                            cid = str(c.get("competition_id") or "")
                            if cid and c.get("hasMatches"):
                                comp_names[cid] = str(c.get("name") or "").strip()
                    if cfg_ttl > 0.0:
                        self._comp_names_cache[sport_id] = (time.monotonic(), dict(comp_names))

                # Consulta paginada global per esport (evita ?competitions=id1,id2 que sovint torna buit o dispara 403 WAF)
                for mt_label, default_pages in market_entries:
                    mt_cap = max(1, min(max_pages, int(market_pages_cfg.get(mt_label, default_pages))))
                    page = 0
                    while page < mt_cap:
                        self._pace_request(delay, jitter=jitter)
                        params: Dict[str, Any] = {
                            "outright": "false",
                            "marketType": mt_label,
                            "source": _SOURCE,
                            "page": page,
                        }
                        if not include_live:
                            params["state"] = "PM"
                        data, raw_ref = self._get_json(sess, f"{_BASE}/{sport_id}", params)
                        events = (data or {}).get("events") or []
                        if not events:
                            break
                        for rec in self.parse_events(
                            data or {},
                            sport=sport,
                            sport_slug=sport_slug,
                            comp_names=comp_names,
                            raw_ref=raw_ref,
                            sport_id=sport_id,
                            market_type_label=mt_label,
                            page=page,
                        ):
                            if skip_other and rec.market_type == N.MARKET_OTHER and not rec.is_boosted:
                                continue
                            dk = (str(rec.event_id), str(rec.market_id), str(rec.selection_id))
                            if dk not in seen_keys and (include_live or rec.phase != Phase.LIVE):
                                seen_keys.add(dk)
                                records.append(rec)
                        if not (data or {}).get("hasMore"):
                            break
                        page += 1
        finally:
            if callable(getattr(sess, "close", None)):
                sess.close()
        return records
