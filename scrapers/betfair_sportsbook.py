"""Scraper consolidat de Betfair Sportsbook Espanya (Fixed Odds, 0% comissió).

Endpoints públics només lectura:
- Facet discovery: `https://scan-inbf.betfair.es/www/sports/navigation/facet/v1/search`
- Market prices:   `https://smp.betfair.es/www/sports/fixedodds/readonly/v1/getMarketPrices`

Descobreix dinàmicament tots els esports actius (`EVENT_TYPE` facet), recupera tots
els mercats disponibles (sense filtre arbitrari de lligues ni llista tancada d'esports),
conserva mercats desconeguts com a `MARKET_OTHER` i distingeix prematch de directe.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import unicodedata
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

from core import normalizer as N
from core.backoff import run_with_retries
from core.config import AppConfig, ScraperConfig
from core.errors import BlockedError, NetworkError, ParseError, RateLimitedError
from core.http_client import fetch_httpx, new_httpx_client
from core.schemas import OddsRecord, OddsStatus, Phase, utcnow
from scrapers.base import BaseScraper

logger = logging.getLogger(__name__)

_APP_KEY = "K61C39rIC0WKzoQ7"
_FACET_URL = f"https://scan-inbf.betfair.es/www/sports/navigation/facet/v1/search?_ak={_APP_KEY}&alt=json"
_PRICES_URL = f"https://smp.betfair.es/www/sports/fixedodds/readonly/v1/getMarketPrices?_ak={_APP_KEY}&alt=json"

_HEADERS = {
    "Accept": "application/json",
    "Content-Type": "application/json",
    "Origin": "https://www.betfair.es",
    "Referer": "https://www.betfair.es/",
    "Accept-Encoding": "gzip, deflate",
}

_EVENT_TYPE_SLUGS: Dict[int, Tuple[str, str]] = {
    1: ("soccer", "futbol"),
    2: ("tennis", "tenis"),
    3: ("golf", "golf"),
    4: ("cricket", "criquet"),
    5: ("rugby_union", "rugby"),
    6: ("boxing", "boxeo"),
    8: ("motorsport", "motor"),
    10: ("specials", "especiales"),
    3503: ("darts", "dardos"),
    6422: ("snooker", "snooker"),
    6423: ("american_football", "futbol-americano"),
    7522: ("basketball", "baloncesto"),
    7524: ("ice_hockey", "hockey-hielo"),
    61420: ("australian_rules", "futbol-australiano"),
    2152880: ("gaelic_sports", "juegos-gaelicos"),
    26420387: ("mma", "mma"),
}

_DRAW_SELECTION_ID = 58805
_BTTS_YES_ID = 30246
_BTTS_NO_ID = 110503


def _parse_iso_utc(raw_date: Any) -> Optional[datetime]:
    if not raw_date:
        return None
    try:
        dt = datetime.fromisoformat(str(raw_date).strip().replace("Z", "+00:00"))
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    except Exception:
        return None


def _slugify(text: Optional[str], fallback: str = "x") -> str:
    if not text:
        return fallback
    norm = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    slug = re.sub(r"[^a-z0-9]+", "-", norm.lower()).strip("-")
    return slug or fallback


def _parse_event_teams(event_name: str) -> Optional[Tuple[str, str]]:
    if " @ " in event_name:
        a, h = event_name.split(" @ ", 1)
        return h.strip(), a.strip()
    if " - " in event_name:
        h, a = event_name.split(" - ", 1)
        return h.strip(), a.strip()
    if " v " in event_name:
        h, a = event_name.split(" v ", 1)
        return h.strip(), a.strip()
    return None


def _align_two_runners(
    runners: List[Dict[str, Any]], home_team: str, away_team: str
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    if len(runners) != 2:
        return None, None
    c_home = N.clean_team_name(home_team)
    c_away = N.clean_team_name(away_team)
    r0 = N.clean_team_name(runners[0]["runnerName"])
    r1 = N.clean_team_name(runners[1]["runnerName"])
    score_dir = N.token_sort_ratio(r0, c_home) + N.token_sort_ratio(r1, c_away)
    score_inv = N.token_sort_ratio(r0, c_away) + N.token_sort_ratio(r1, c_home)
    return (runners[0], runners[1]) if score_dir >= score_inv else (runners[1], runners[0])


class BetfairSportsbookScraper(BaseScraper):
    key = "betfair_sportsbook"
    name = "Betfair Sportsbook Espanya"
    version = "1.0"

    def __init__(self, app_config: AppConfig, scraper_config: ScraperConfig):
        super().__init__(app_config, scraper_config)
        self._last_bytes_transferred = 0
        self._meta_lock = threading.Lock()
        self._market_meta_cache: Dict[str, Tuple[Dict[str, Any], str, str, str, str, str, Optional[str], Optional[datetime]]] = {}

    def _post_json(self, client, url: str, body: Dict[str, Any]) -> Tuple[Any, str]:
        http_cfg = self.config.http

        def attempt() -> Tuple[Any, str]:
            res = fetch_httpx(client, "POST", url, json_body=body)
            self._last_bytes_transferred += res.bytes_transferred or 0
            if res.error == "blocked":
                raise BlockedError(f"Betfair Sportsbook ha denegat l'accés a {url}")
            if res.error == "rate_limited":
                exc = RateLimitedError(f"Betfair Sportsbook rate limit a {url}")
                exc.retry_after = res.retry_after
                raise exc
            if res.error is not None:
                raise NetworkError(f"Betfair error ({res.error}) a {url}")
            try:
                data = json.loads(res.text)
            except json.JSONDecodeError as exc:
                raise ParseError(f"Betfair JSON invàlid: {exc}") from exc
            raw_ref = hashlib.sha256(res.text.encode("utf-8")).hexdigest()
            return data, raw_ref

        return run_with_retries(
            attempt,
            max_attempts=http_cfg.max_attempts,
            base=http_cfg.backoff_base_seconds,
            max_backoff=http_cfg.backoff_max_seconds,
            on_retry=lambda n, msg, wait: logger.warning(
                "Betfair SB retry %d: %s (esperant %.1fs)", n, msg, wait
            ),
        )

    def _discover_event_types(self, client) -> List[int]:
        payload = {
            "filter": {"productTypes": ["SPORTSBOOK"]},
            "facets": [{"type": "EVENT_TYPE", "maxValues": 60}],
            "currencyCode": "EUR",
            "locale": "es",
        }
        data, _ = self._post_json(client, _FACET_URL, payload)
        ets = (data.get("attachments") or {}).get("eventTypes") or {}
        ids: List[int] = []
        for k in ets.keys():
            try:
                eid = int(k)
            except ValueError:
                continue
            # Excloem curses de cavalls/galgos per defecte si no tenen mercats tipus partit;
            # tots els esports d'esdeveniment hi entren.
            if eid in (7, 4339):
                continue
            ids.append(eid)
        return sorted(ids)

    @staticmethod
    def _classify_market(
        sport_slug: str,
        m_meta: Dict[str, Any],
        runners: List[Dict[str, Any]],
        home_team: str,
        away_team: str,
    ) -> List[Tuple[Dict[str, Any], str, str, Optional[str], Optional[str], Optional[str]]]:
        """Retorna [(runner, market_type, selection, period, line, variant)]."""
        m_type = str(m_meta.get("marketType") or "").upper()
        m_name = str(m_meta.get("marketName") or m_type)
        out: List[Tuple[Dict[str, Any], str, str, Optional[str], Optional[str], Optional[str]]] = []

        if m_type == "MATCH_ODDS" and len(runners) == 3 and sport_slug == "soccer":
            draw_r = next((r for r in runners if r["selectionId"] == _DRAW_SELECTION_ID), None)
            team_rs = [r for r in runners if r["selectionId"] != _DRAW_SELECTION_ID]
            if draw_r and len(team_rs) == 2:
                rh, ra = _align_two_runners(team_rs, home_team, away_team)
                if rh and ra:
                    return [
                        (rh, N.MARKET_1X2, N.SEL_HOME, "ft", None, None),
                        (draw_r, N.MARKET_1X2, N.SEL_DRAW, "ft", None, None),
                        (ra, N.MARKET_1X2, N.SEL_AWAY, "ft", None, None),
                    ]

        if m_type == "HALF_TIME" and len(runners) == 3 and sport_slug == "soccer":
            draw_r = next((r for r in runners if r["selectionId"] == _DRAW_SELECTION_ID or "empate" in r["runnerName"].lower() or "draw" in r["runnerName"].lower()), None)
            team_rs = [r for r in runners if r is not draw_r]
            if draw_r and len(team_rs) == 2:
                rh, ra = _align_two_runners(team_rs, home_team, away_team)
                if rh and ra:
                    return [
                        (rh, N.MARKET_1X2, N.SEL_HOME, "1h", None, None),
                        (draw_r, N.MARKET_1X2, N.SEL_DRAW, "1h", None, None),
                        (ra, N.MARKET_1X2, N.SEL_AWAY, "1h", None, None),
                    ]

        if m_type == "DRAW_NO_BET" and len(runners) == 2 and sport_slug == "soccer":
            rh, ra = _align_two_runners(runners, home_team, away_team)
            if rh and ra:
                return [
                    (rh, N.MARKET_MONEYLINE, N.SEL_HOME, "ft", None, "dnb"),
                    (ra, N.MARKET_MONEYLINE, N.SEL_AWAY, "ft", None, "dnb"),
                ]

        if m_type in ("SET_01_WINNER", "SET_1_WINNER", "SET_02_WINNER", "SET_2_WINNER") and len(runners) == 2 and sport_slug == "tennis":
            rh, ra = _align_two_runners(runners, home_team, away_team)
            if rh and ra:
                per = "set_2" if "2" in m_type else "set_1"
                return [
                    (rh, N.MARKET_MONEYLINE, N.SEL_HOME, per, None, None),
                    (ra, N.MARKET_MONEYLINE, N.SEL_AWAY, per, None, None),
                ]

        if m_type in ("MONEY_LINE", "MATCH_ODDS") and len(runners) == 2:
            rh, ra = _align_two_runners(runners, home_team, away_team)
            if rh and ra:
                variant = "incl_ot" if sport_slug == "basketball" and m_type == "MONEY_LINE" else None
                return [
                    (rh, N.MARKET_MONEYLINE, N.SEL_HOME, "ft", None, variant),
                    (ra, N.MARKET_MONEYLINE, N.SEL_AWAY, "ft", None, variant),
                ]

        if m_type == "DOUBLE_CHANCE" and len(runners) == 3 and sport_slug == "soccer":
            c_h = N.clean_team_name(home_team)
            c_a = N.clean_team_name(away_team)
            dc_map: List[Tuple[Dict[str, Any], str, str, Optional[str], Optional[str], Optional[str]]] = []
            seen_dc: Set[str] = set()
            for r in runners:
                r_raw = str(r.get("runnerName") or "")
                r_low = N._clean_label(r_raw)
                r_cl = N.clean_team_name(r_raw)
                has_draw = "empate" in r_low or "draw" in r_low
                has_h = bool(c_h) and c_h in r_cl
                has_a = bool(c_a) and c_a in r_cl
                sel_dc: Optional[str] = None
                if has_h and has_draw and not has_a:
                    sel_dc = "HOME_OR_DRAW"
                elif has_a and has_draw and not has_h:
                    sel_dc = "DRAW_OR_AWAY"
                elif has_h and has_a:
                    sel_dc = "HOME_OR_AWAY"
                elif r_low.replace(" ", "") in ("1x", "localoempate"):
                    sel_dc = "HOME_OR_DRAW"
                elif r_low.replace(" ", "") in ("x2", "empateovisitante"):
                    sel_dc = "DRAW_OR_AWAY"
                elif r_low.replace(" ", "") in ("12", "localovisitante"):
                    sel_dc = "HOME_OR_AWAY"
                if sel_dc and sel_dc not in seen_dc:
                    seen_dc.add(sel_dc)
                    dc_map.append((r, N.MARKET_DOUBLE_CHANCE, sel_dc, "ft", None, None))
            if len(dc_map) == 3:
                return dc_map

        if m_type == "BOTH_TEAMS_TO_SCORE" and len(runners) == 2:
            ry = next((r for r in runners if r["selectionId"] == _BTTS_YES_ID or r["runnerName"].lower() in ("sí", "si", "yes")), None)
            rn = next((r for r in runners if r["selectionId"] == _BTTS_NO_ID or r["runnerName"].lower() == "no"), None)
            if ry and rn:
                return [
                    (ry, N.MARKET_BTTS, N.SEL_YES, "ft", None, None),
                    (rn, N.MARKET_BTTS, N.SEL_NO, "ft", None, None),
                ]

        if m_type.startswith("OVER/UNDER_") and m_type.endswith("_CARDS") and len(runners) == 2:
            mid_tok = m_type[len("OVER/UNDER_") : -len("_CARDS")]
            line_str = N.canonical_line(mid_tok)
            ro = next((r for r in runners if "más" in r["runnerName"].lower() or "mas" in r["runnerName"].lower() or "over" in r["runnerName"].lower()), None)
            ru = next((r for r in runners if "menos" in r["runnerName"].lower() or "under" in r["runnerName"].lower()), None)
            if ro and ru and line_str:
                return [
                    (ro, N.MARKET_OVER_UNDER, N.SEL_OVER, "ft", line_str, "cards"),
                    (ru, N.MARKET_OVER_UNDER, N.SEL_UNDER, "ft", line_str, "cards"),
                ]

        if m_type.startswith("OVER_UNDER_HALF_TIME_") and len(runners) == 2:
            suffix = m_type.replace("OVER_UNDER_HALF_TIME_", "")
            if suffix.isdigit() and len(suffix) >= 2:
                line_str = N.canonical_line(f"{int(suffix[:-1])}.{suffix[-1]}")
                ro = next((r for r in runners if "más" in r["runnerName"].lower() or "mas" in r["runnerName"].lower() or "over" in r["runnerName"].lower()), None)
                ru = next((r for r in runners if "menos" in r["runnerName"].lower() or "under" in r["runnerName"].lower()), None)
                if ro and ru and line_str:
                    return [
                        (ro, N.MARKET_OVER_UNDER, N.SEL_OVER, "1h", line_str, "goals"),
                        (ru, N.MARKET_OVER_UNDER, N.SEL_UNDER, "1h", line_str, "goals"),
                    ]

        if m_type.startswith("OVER_UNDER_") and len(runners) == 2:
            suffix = m_type.replace("OVER_UNDER_", "")
            if suffix.isdigit() and len(suffix) >= 2:
                line_str = N.canonical_line(f"{int(suffix[:-1])}.{suffix[-1]}")
                ro = next((r for r in runners if "más" in r["runnerName"].lower() or "mas" in r["runnerName"].lower() or "over" in r["runnerName"].lower()), None)
                ru = next((r for r in runners if "menos" in r["runnerName"].lower() or "under" in r["runnerName"].lower()), None)
                if ro and ru and line_str:
                    return [
                        (ro, N.MARKET_OVER_UNDER, N.SEL_OVER, "ft", line_str, "goals"),
                        (ru, N.MARKET_OVER_UNDER, N.SEL_UNDER, "ft", line_str, "goals"),
                    ]

        if m_type.startswith("TOTAL_CORNERS_") and len(runners) == 2:
            suffix = m_type.replace("TOTAL_CORNERS_", "")
            line_str = N.canonical_line(f"{int(suffix[:-1])}.{suffix[-1]}" if (suffix.isdigit() and len(suffix) >= 2) else suffix)
            ro = next((r for r in runners if "más" in r["runnerName"].lower() or "mas" in r["runnerName"].lower() or "over" in r["runnerName"].lower()), None)
            ru = next((r for r in runners if "menos" in r["runnerName"].lower() or "under" in r["runnerName"].lower()), None)
            if ro and ru and line_str:
                return [
                    (ro, N.MARKET_OVER_UNDER, N.SEL_OVER, "ft", line_str, "corners"),
                    (ru, N.MARKET_OVER_UNDER, N.SEL_UNDER, "ft", line_str, "corners"),
                ]

        if m_type in ("OVER/UNDER_POINTS", "TOTAL_GAMES", "OVER_UNDER_GAMES") and len(runners) == 2:
            ro = next((r for r in runners if "más" in r["runnerName"].lower() or "mas" in r["runnerName"].lower() or "over" in r["runnerName"].lower()), None)
            ru = next((r for r in runners if "menos" in r["runnerName"].lower() or "under" in r["runnerName"].lower()), None)
            raw_l = ro.get("handicap") if ro else None
            if raw_l is None and ro:
                raw_l = N.extract_line(ro.get("runnerName"))
            line_str = N.canonical_line(raw_l)
            if ro and ru and line_str:
                var = "games" if ("GAMES" in m_type or sport_slug == "tennis") else "points"
                return [
                    (ro, N.MARKET_OVER_UNDER, N.SEL_OVER, "ft", line_str, var),
                    (ru, N.MARKET_OVER_UNDER, N.SEL_UNDER, "ft", line_str, var),
                ]

        if m_type in ("MATCH_ODDS_HANDICAP", "GAME_HANDICAP", "SET_HANDICAP") and len(runners) == 2:
            rh, ra = _align_two_runners(runners, home_team, away_team)
            if rh and ra and rh.get("handicap") is not None:
                h_line = N.canonical_line(rh["handicap"])
                if h_line:
                    var = "points" if sport_slug == "basketball" else ("sets" if "SET" in m_type else ("games" if ("GAME" in m_type or sport_slug == "tennis") else None))
                    return [
                        (rh, N.MARKET_HANDICAP, N.SEL_HOME, "ft", h_line, var),
                        (ra, N.MARKET_HANDICAP, N.SEL_AWAY, "ft", h_line, var),
                    ]

        # Fallback lossless -> MARKET_OTHER
        for r in runners:
            sel_other = r["runnerName"] or str(r["selectionId"])
            hcap_s = str(r["handicap"]) if r.get("handicap") not in (None, 0, 0.0, "") else None
            out.append((r, N.MARKET_OTHER, sel_other, None, hcap_s, f"bf_{m_type.lower() or _slugify(m_name)}"))
        return out

    def fetch(self) -> List[OddsRecord]:
        self._last_bytes_transferred = 0
        opts = self.scraper_config.options
        include_live = bool(opts.get("include_live", True))
        skip_other = bool(opts.get("skip_other", False))
        max_events = int(opts.get("max_events_per_sport", 250))
        max_mkts = int(opts.get("max_markets_per_event", 20))
        explicit_ets = opts.get("event_type_ids")

        records: List[OddsRecord] = []
        with new_httpx_client(headers=_HEADERS, timeout=self.config.http.timeout_seconds) as client:
            event_type_ids = [int(x) for x in explicit_ets] if explicit_ets else self._discover_event_types(client)
            for et_id in event_type_ids:
                sport_slug, sport_url_slug = _EVENT_TYPE_SLUGS.get(et_id, (f"betfair_sport_{et_id}", "deportes"))
                facet_payload = {
                    "filter": {
                        "productTypes": ["SPORTSBOOK"],
                        "eventTypeIds": [et_id],
                        "selectBy": "RANK",
                        "contentGroup": {"language": "es", "regionCode": "UK"},
                    },
                    "facets": [
                        {
                            "type": "COMPETITION",
                            "maxValues": 200,
                            "next": {
                                "type": "EVENT",
                                "maxValues": max_events,
                                "next": {"type": "MARKET", "maxValues": max_mkts},
                            },
                        }
                    ],
                    "currencyCode": "EUR",
                    "locale": "es",
                }
                if opts.get("market_types"):
                    facet_payload["filter"]["marketTypes"] = list(opts["market_types"])

                data, _ = self._post_json(client, _FACET_URL, facet_payload)
                att = data.get("attachments") or {}
                markets_meta: Dict[str, Dict[str, Any]] = att.get("sportsBookMarkets") or {}
                events_meta: Dict[str, Dict[str, Any]] = att.get("events") or {}
                comps_meta: Dict[str, Dict[str, Any]] = att.get("competitions") or {}
                if not markets_meta:
                    continue

                candidate_markets: Dict[str, Tuple[Dict[str, Any], str, str, str, Optional[str], Optional[datetime]]] = {}
                for mid, m in markets_meta.items():
                    ev_id = str(m.get("eventId") or "")
                    ev = events_meta.get(ev_id, {})
                    teams = _parse_event_teams(str(ev.get("name") or ""))
                    if not teams:
                        continue
                    comp_id = str(ev.get("competitionId") or m.get("competitionId") or "")
                    comp = str((comps_meta.get(comp_id) or {}).get("name") or "").strip() or None
                    start_dt = _parse_iso_utc(ev.get("openDate") or m.get("marketTime"))
                    candidate_markets[mid] = (m, ev_id, teams[0], teams[1], comp, start_dt)
                    with self._meta_lock:
                        self._market_meta_cache[mid] = (m, sport_slug, sport_url_slug, ev_id, teams[0], teams[1], comp, start_dt)

                market_ids = list(candidate_markets.keys())
                for i in range(0, len(market_ids), 75):
                    batch = market_ids[i : i + 75]
                    price_docs, raw_ref = self._post_json(client, _PRICES_URL, {"marketIds": batch, "priceHistory": 0})
                    if not isinstance(price_docs, list):
                        continue
                    captured_at = utcnow()
                    records.extend(
                        self._parse_price_docs(
                            price_docs,
                            candidate_markets=candidate_markets,
                            sport_slug=sport_slug,
                            sport_url_slug=sport_url_slug,
                            raw_ref=raw_ref,
                            captured_at=captured_at,
                            include_live=include_live,
                            skip_other=skip_other,
                        )
                    )
        return records

    def _parse_price_docs(
        self,
        price_docs: List[Dict[str, Any]],
        *,
        candidate_markets: Dict[str, Tuple[Dict[str, Any], str, str, str, Optional[str], Optional[datetime]]],
        sport_slug: str,
        sport_url_slug: str,
        raw_ref: str,
        captured_at: datetime,
        include_live: bool,
        skip_other: bool,
    ) -> List[OddsRecord]:
        out: List[OddsRecord] = []
        for pdoc in price_docs:
            mid = str(pdoc.get("marketId") or "")
            meta = candidate_markets.get(mid)
            if not meta:
                continue
            is_live = bool(pdoc.get("inplay"))
            if is_live and not include_live:
                continue
            phase = Phase.LIVE if is_live else Phase.PREMATCH
            m_meta, ev_id, home_team, away_team, comp, start_dt = meta
            runner_meta = {
                r["selectionId"]: r for r in (m_meta.get("runners") or []) if "selectionId" in r
            }
            runners: List[Dict[str, Any]] = []
            for rd in pdoc.get("runnerDetails") or []:
                sel_id = rd.get("selectionId")
                rm = runner_meta.get(sel_id, {})
                r_status = rd.get("runnerStatus")
                try:
                    dec = float(
                        (rd.get("winRunnerOdds") or {})
                        .get("decimalDisplayOdds", {})
                        .get("decimalOdds", 0)
                    )
                except (TypeError, ValueError):
                    dec = 0.0
                runners.append(
                    {
                        "selectionId": sel_id,
                        "runnerName": str(rm.get("runnerName") or ""),
                        "handicap": rm.get("handicap", rd.get("handicap")),
                        "odd": dec if dec > 1.0 else None,
                        "status": OddsStatus.ACTIVE if (r_status == "ACTIVE" and dec > 1.0) else (
                            OddsStatus.SUSPENDED if r_status == "SUSPENDED" else OddsStatus.REMOVED
                        ),
                    }
                )
            if not runners:
                continue
            ev_url = f"https://www.betfair.es/apuestas/{sport_url_slug}/{_slugify(comp)}/{_slugify(home_team + ' ' + away_team)}/e-{ev_id}"
            classified = self._classify_market(sport_slug, m_meta, runners, home_team, away_team)
            for r_info, mtype, sel, mperiod, mline, mvariant in classified:
                if skip_other and mtype == N.MARKET_OTHER:
                    continue
                rec = OddsRecord(
                    bookmaker=self.key,
                    sport=sport_slug,
                    market_type=mtype,
                    selection=sel,
                    decimal_odds=r_info["odd"],
                    odds_status=r_info["status"],
                    event_id=ev_id,
                    market_id=mid,
                    selection_id=str(r_info["selectionId"]),
                    competition=comp,
                    participants=(home_team, away_team),
                    start_time_utc=start_dt,
                    phase=phase,
                    market_period=mperiod,
                    market_line=mline,
                    market_variant=mvariant,
                    captured_at=captured_at,
                    event_url=ev_url,
                    raw_ref=raw_ref,
                    scraper_version=self.version,
                )
                if not rec.validation_problems():
                    out.append(rec)
        return out

    def fetch_event(
        self,
        event_id: str,
        *,
        market_id: Optional[str] = None,
        sport: Optional[str] = None,
        phase: Phase = Phase.PREMATCH,
    ) -> Optional[List[OddsRecord]]:
        """Re-consulta ràpida d'un mercat/esdeveniment via `getMarketPrices` usant metadades en cau."""
        if not event_id:
            return None
        with self._meta_lock:
            if market_id and market_id in self._market_meta_cache and self._market_meta_cache[market_id][3] == str(event_id):
                matched = [(market_id, self._market_meta_cache[market_id])]
            else:
                matched = [
                    (mid, meta)
                    for mid, meta in self._market_meta_cache.items()
                    if meta[3] == str(event_id)
                ][:20]
        if not matched:
            return None

        cand_by_sport: Dict[Tuple[str, str], Dict[str, Tuple[Dict[str, Any], str, str, str, Optional[str], Optional[datetime]]]] = {}
        target_mids: List[str] = []
        for mid, (m_meta, sp_slug, sp_url_slug, ev_id, h, a, comp, st_dt) in matched:
            target_mids.append(mid)
            cand_by_sport.setdefault((sp_slug, sp_url_slug), {})[mid] = (m_meta, ev_id, h, a, comp, st_dt)

        try:
            with new_httpx_client(headers=_HEADERS, timeout=10.0) as client:
                res = fetch_httpx(client, "POST", _PRICES_URL, json_body={"marketIds": target_mids, "priceHistory": 0})
        except Exception as exc:
            logger.debug("Betfair fetch_event %s error: %s", event_id, exc)
            return None
        if res.error is not None or not res.text:
            return None
        try:
            price_docs = json.loads(res.text)
        except json.JSONDecodeError:
            return None
        if not isinstance(price_docs, list):
            return None

        raw_ref = hashlib.sha256(res.text.encode("utf-8")).hexdigest()
        captured_at = utcnow()
        include_live = bool(self.scraper_config.options.get("include_live", True))
        skip_other = bool(self.scraper_config.options.get("skip_other", False))
        records: List[OddsRecord] = []
        for (sp_slug, sp_url_slug), c_map in cand_by_sport.items():
            records.extend(
                self._parse_price_docs(
                    price_docs,
                    candidate_markets=c_map,
                    sport_slug=sp_slug,
                    sport_url_slug=sp_url_slug,
                    raw_ref=raw_ref,
                    captured_at=captured_at,
                    include_live=include_live,
                    skip_other=skip_other,
                )
            )
        return records
