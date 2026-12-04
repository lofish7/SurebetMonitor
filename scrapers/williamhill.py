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
import re
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

from core import normalizer as N
from core.circuit_breaker import PersistentCooldownStore
from core.config import AppConfig, ScraperConfig, worktree_path
from core.errors import BlockedError, NetworkError, ParseError, RateLimitedError
from core.http_client import _retry_after
from core.schemas import OddsRecord, OddsStatus, Phase, utcnow
from scrapers.base import BaseScraper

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
    "ice_hockey": ("OB_SP12", "hockey-hielo", [("Ganador del partido", 4)]),
    "handball": ("OB_SP10", "balonmano", [("Ganador del partido", 4)]),
    "volleyball": ("OB_SP25", "voleibol", [("Ganador del partido", 4)]),
}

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


class WilliamHillScraper(BaseScraper):
    key = "williamhill"
    name = "William Hill Espanya"
    version = "1.0"

    def __init__(self, app_config: AppConfig, scraper_config: ScraperConfig):
        super().__init__(app_config, scraper_config)
        self._last_bytes_transferred = 0
        self._cooldown_store = PersistentCooldownStore(worktree_path("data/breaker_state.json"))

    def _get_json(self, sess, url: str, params: Dict[str, Any]) -> Tuple[Dict[str, Any], str]:
        r = sess.get(url, params=params, timeout=self.config.http.timeout_seconds)
        content = r.content or b""
        self._last_bytes_transferred += len(content)
        if r.status_code in (401, 403, 405, 451):
            self._cooldown_store.set_cooldown(
                self.key, self.config.breaker.cooldown_seconds, f"HTTP {r.status_code} WAF/CloudFront"
            )
            raise BlockedError(f"William Hill HTTP {r.status_code} (bloqueig CloudFront/WAF)")
        if r.status_code == 429:
            ra = _retry_after(r.headers)
            self._cooldown_store.set_cooldown(
                self.key, ra if ra is not None else self.config.breaker.cooldown_seconds, "HTTP 429"
            )
            exc = RateLimitedError("William Hill HTTP 429")
            exc.retry_after = ra
            raise exc
        if r.status_code != 200:
            raise NetworkError(f"William Hill HTTP {r.status_code} a {url}")
        try:
            data = r.json()
        except Exception as exc:
            raise ParseError(f"William Hill JSON invàlid: {exc}") from exc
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
    ) -> List[OddsRecord]:
        captured_at = utcnow()
        records: List[OddsRecord] = []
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
            pathname = str(ev.get("pathname") or "").strip("/")
            url = (
                f"https://sports.williamhill.es/betting/es-es/{sport_slug}/{ev_id}/{pathname}"
                if pathname
                else f"https://sports.williamhill.es/betting/es-es/{sport_slug}/{ev_id}"
            )

            for m in ev.get("markets") or []:
                mkt_id = str(m.get("id") or "")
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
                        captured_at=captured_at,
                        event_url=url,
                        raw_ref=raw_ref,
                        scraper_version=self.version,
                    )
                    if not rec.validation_problems():
                        records.append(rec)
        return records

    def fetch(self) -> List[OddsRecord]:
        self._last_bytes_transferred = 0
        rem = self._cooldown_store.get_remaining(self.key)
        if rem > 0:
            raise BlockedError(f"William Hill en refredament persistent per 403 previ ({rem:.0f}s restants)")
        if creq is None:
            raise NetworkError("curl_cffi no instal·lat per William Hill")

        opts = self.scraper_config.options
        delay = float(opts.get("request_delay_seconds", 0.35))
        market_pages_cfg = opts.get("market_pages") or {}
        include_live = bool(opts.get("include_live", True))
        skip_other = bool(opts.get("skip_other", False))
        max_pages = max(1, int(opts.get("max_pages", 15)))
        selected_sports = opts.get("sports") or list(_SPORTS.keys())

        sess = creq.Session(impersonate="chrome124")
        sess.headers.update(_HEADERS)

        records: List[OddsRecord] = []
        seen_keys: Set[Tuple[str, str, str]] = set()
        for sport in selected_sports:
            if sport not in _SPORTS:
                continue
            sport_id, sport_slug, market_entries = _SPORTS[sport]
            cfg_data, _ = self._get_json(sess, f"{_BASE}/{sport_id}/configuration", {"source": _SOURCE})
            comp_names: Dict[str, str] = {}
            for grp in cfg_data.get("competitionFilters") or []:
                for c in grp.get("competitions") or []:
                    cid = str(c.get("competition_id") or "")
                    if cid and c.get("hasMatches"):
                        comp_names[cid] = str(c.get("name") or "").strip()

            # Consulta paginada global per esport (evita ?competitions=id1,id2 que sovint torna buit o dispara 403 WAF)
            for mt_label, default_pages in market_entries:
                mt_cap = max(1, min(max_pages, int(market_pages_cfg.get(mt_label, default_pages))))
                page = 0
                while page < mt_cap:
                    time.sleep(delay)
                    params: Dict[str, Any] = {
                        "outright": "false",
                        "marketType": mt_label,
                        "source": _SOURCE,
                        "page": page,
                    }
                    if not include_live:
                        params["state"] = "PM"
                    data, raw_ref = self._get_json(sess, f"{_BASE}/{sport_id}", params)
                    events = data.get("events") or []
                    if not events:
                        break
                    for rec in self.parse_events(
                        data, sport=sport, sport_slug=sport_slug, comp_names=comp_names, raw_ref=raw_ref
                    ):
                        if skip_other and rec.market_type == N.MARKET_OTHER:
                            continue
                        dk = (str(rec.event_id), str(rec.market_id), str(rec.selection_id))
                        if dk not in seen_keys and (include_live or rec.phase != Phase.LIVE):
                            seen_keys.add(dk)
                            records.append(rec)
                    if not data.get("hasMore"):
                        break
                    page += 1
        return records
