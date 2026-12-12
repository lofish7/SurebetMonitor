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
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from threading import Lock
from typing import Any, Dict, List, Optional, Set, Tuple

try:
    from curl_cffi import requests as creq  # type: ignore
except ImportError:  # pragma: no cover
    creq = None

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
_BOOST_MARKET_RE = re.compile(
    r"\b(?:boost|enhanced|price_boost|odds_boost|supercuota|super\s+cuota|cuota\s+mejorada|mejorada)\b",
    re.IGNORECASE,
)
_MAIN_MARKET_TYPES = frozenset({
    "MATCH_ODDS", "MONEY_LINE", "DRAW_NO_BET", "BOTH_TEAMS_TO_SCORE",
    "OVER_UNDER_25", "OVER/UNDER_POINTS", "MATCH_ODDS_HANDICAP",
    "TOTAL_GAMES", "GAME_HANDICAP", "SET_HANDICAP",
    "SET_01_WINNER", "SET_1_WINNER", "SET_02_WINNER", "SET_2_WINNER",
})
_CORE_SECONDARY_TYPES = frozenset({"HALF_TIME", "OVER_UNDER_15", "OVER_UNDER_35"})
_MarketMeta = Tuple[Dict[str, Any], str, str, str, Optional[str], Optional[datetime], str, str]

_BF_NBA_PLAYER_PROP_SUFFIXES: Dict[str, str] = {
    "puntos": "points",
    "rebotes": "rebounds",
    "asistencias": "assists",
    "triples anotados": "threes",
    "puntos + rebotes + asistencias": "pra",
    "puntos + rebotes": "pr",
    "puntos + asistencias": "pa",
    "rebotes + asistencias": "ra",
    "robos": "steals",
    "tapones": "blocks",
}
_BF_MARKET_CARD_RE = re.compile(
    r'"urn"\s*:\s*"ppb:tbd:card:(?:expandableMarket|market):(924\.\d+)\|[^"]*"\s*,\s*"title"\s*:\s*"((?:\\.|[^"\\])+)"'
)
_BF_NBA_PLAYER_MARKETS_RE = re.compile(r'"SportsbookMarket"\s*:\s*\[')
_BF_NBA_TAB_URL = "https://www.betfair.es/apuestas/baloncesto/nba/match/e-{event_id}?tab={tab}"


def _parse_betfair_player_tab_selection_map(html: str) -> Dict[str, Dict[int, str]]:
    """Extreu el mapa verificat jugador -> {selectionId: OVER|UNDER} de ?tab=jugador."""
    match = _BF_NBA_PLAYER_MARKETS_RE.search(html)
    if match is None:
        return {}
    arr_start = match.end() - 1
    try:
        markets, _ = json.JSONDecoder().raw_decode(html, arr_start)
    except json.JSONDecodeError:
        return {}
    if not isinstance(markets, list):
        return {}

    raw_map: Dict[str, Dict[int, str]] = {}
    for m in markets:
        if not isinstance(m, dict):
            continue
        name = re.sub(r"\s+", " ", str(m.get("name") or "").replace("\xa0", " ")).strip()
        if " - " not in name:
            continue
        player_low = name.rsplit(" - ", 1)[0].strip().lower()
        if not player_low:
            continue
        pair: Dict[int, str] = {}
        for rn in m.get("runners") or []:
            if not isinstance(rn, dict):
                continue
            rt = str(rn.get("resultType") or "").upper()
            sid = rn.get("selectionId")
            if rt in ("OVER", "UNDER") and sid is not None and not isinstance(sid, bool):
                try:
                    pair[int(sid)] = rt
                except (TypeError, ValueError):
                    continue
        if set(pair.values()) == {"OVER", "UNDER"} and len(pair) == 2:
            raw_map[player_low] = pair
    return raw_map


def _parse_betfair_nba_prop_cards(
    html: str, sel_map: Dict[str, Dict[int, str]], event_id: str
) -> Dict[str, Dict[str, Any]]:
    """Construeix metadades de mercats 2-vies NBA a partir de ?tab=todos-los-mercados."""
    if not sel_map:
        return {}
    discovered: Dict[str, Dict[str, Any]] = {}
    for match in _BF_MARKET_CARD_RE.finditer(html):
        mid, raw_title = match.group(1), match.group(2)
        try:
            title = json.loads(f'"{raw_title}"')
        except Exception:
            title = raw_title
        title = re.sub(r"\s+", " ", str(title).replace("\xa0", " ")).strip()
        if " - " not in title:
            continue
        player, suffix = title.rsplit(" - ", 1)
        player = player.strip()
        variant = _BF_NBA_PLAYER_PROP_SUFFIXES.get(suffix.strip().lower())
        if not player or not variant:
            continue
        pair = sel_map.get(player.lower())
        if not pair:
            continue
        over_sid = next((sid for sid, rt in pair.items() if rt == "OVER"), None)
        under_sid = next((sid for sid, rt in pair.items() if rt == "UNDER"), None)
        if over_sid is None or under_sid is None:
            continue
        discovered[mid] = {
            "marketId": mid,
            "eventId": str(event_id),
            "marketType": "PLAYER_PROP_2WAY",
            "marketName": title,
            "_player": player,
            "_prop_variant": variant,
            "runners": [
                {"selectionId": over_sid, "runnerName": f"{player} Más", "resultType": "OVER", "handicap": None},
                {"selectionId": under_sid, "runnerName": f"{player} Menos", "resultType": "UNDER", "handicap": None},
            ],
        }
    return discovered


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
        self._market_meta_lock = Lock()
        self._market_meta_cache: Dict[str, _MarketMeta] = {}
        self._secondary_cursor = 0
        self._nba_prop_meta_cache: Dict[str, Tuple[float, Dict[str, _MarketMeta]]] = {}
        self._web_html_cooldown_until: float = 0.0

    def _post_json(self, client, url: str, body: Dict[str, Any], *, verification: bool = False) -> Tuple[Any, str]:
        http_cfg = self.config.http

        def attempt() -> Tuple[Any, str]:
            res = fetch_httpx(client, "POST", url, json_body=body)
            if not verification:
                self._last_bytes_transferred += res.bytes_transferred or 0
            if res.error == "blocked":
                raise BlockedError(f"Betfair Sportsbook ha denegat l'accés a {url}")
            if res.error == "rate_limited":
                fallback_cd = float(self.scraper_config.options.get("rate_limit_cooldown_seconds", 600.0))
                exc = RateLimitedError(f"Betfair Sportsbook rate limit a {url}")
                exc.retry_after = res.retry_after if res.retry_after is not None else fallback_cd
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
            max_attempts=1 if verification else http_cfg.max_attempts,
            base=http_cfg.backoff_base_seconds,
            max_backoff=http_cfg.backoff_max_seconds,
            on_retry=lambda n, msg, wait: logger.warning(
                "Betfair SB retry %d: %s (esperant %.1fs)", n, msg, wait
            ),
            retry_rate_limited=False,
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

        if m_type == "PLAYER_PROP_2WAY" and len(runners) == 2:
            player = str(m_meta.get("_player") or "").strip()
            variant = str(m_meta.get("_prop_variant") or "").strip()
            ro = next((r for r in runners if r.get("resultType") == "OVER"), None)
            ru = next((r for r in runners if r.get("resultType") == "UNDER"), None)
            lo = N.canonical_line(ro.get("handicap")) if ro else None
            lu = N.canonical_line(ru.get("handicap")) if ru else None
            if player and variant and ro and ru and lo is not None and lo == lu:
                try:
                    if float(lo) > 0.0:
                        return [
                            (ro, N.MARKET_PLAYER_PROP, f"{player}|{N.SEL_OVER}", "ft", lo, variant),
                            (ru, N.MARKET_PLAYER_PROP, f"{player}|{N.SEL_UNDER}", "ft", lu, variant),
                        ]
                except ValueError:
                    pass

        if m_type in ("MATCH_ODDS", "HALF_TIME") and len(runners) == 3 and sport_slug == "soccer":
            period = "1h" if m_type == "HALF_TIME" else "ft"
            draw_r = next((r for r in runners if r["selectionId"] == _DRAW_SELECTION_ID), None)
            team_rs = [r for r in runners if r["selectionId"] != _DRAW_SELECTION_ID]
            if draw_r and len(team_rs) == 2:
                rh, ra = _align_two_runners(team_rs, home_team, away_team)
                if rh and ra:
                    return [
                        (rh, N.MARKET_1X2, N.SEL_HOME, period, None, None),
                        (draw_r, N.MARKET_1X2, N.SEL_DRAW, period, None, None),
                        (ra, N.MARKET_1X2, N.SEL_AWAY, period, None, None),
                    ]

        if m_type in ("MONEY_LINE", "MATCH_ODDS", "DRAW_NO_BET", "SET_01_WINNER", "SET_1_WINNER", "SET_02_WINNER", "SET_2_WINNER") and len(runners) == 2:
            rh, ra = _align_two_runners(runners, home_team, away_team)
            if rh and ra:
                period = {"SET_01_WINNER": "set_1", "SET_1_WINNER": "set_1", "SET_02_WINNER": "set_2", "SET_2_WINNER": "set_2"}.get(m_type, "ft")
                variant = "dnb" if m_type == "DRAW_NO_BET" else (
                    "incl_ot" if sport_slug == "basketball" and m_type == "MONEY_LINE" else None
                )
                return [
                    (rh, N.MARKET_MONEYLINE, N.SEL_HOME, period, None, variant),
                    (ra, N.MARKET_MONEYLINE, N.SEL_AWAY, period, None, variant),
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

        if (
            m_type.endswith("_CARDS")
            and (m_type.startswith("OVER/UNDER_") or m_type.startswith("OVER_UNDER_"))
            and len(runners) == 2
        ):
            prefix = "OVER/UNDER_" if m_type.startswith("OVER/UNDER_") else "OVER_UNDER_"
            mid_tok = m_type[len(prefix) : -len("_CARDS")]
            line_str = N.canonical_line(mid_tok)
            ro = next((r for r in runners if "más" in r["runnerName"].lower() or "mas" in r["runnerName"].lower() or "over" in r["runnerName"].lower()), None)
            ru = next((r for r in runners if "menos" in r["runnerName"].lower() or "under" in r["runnerName"].lower()), None)
            if ro and ru and line_str:
                return [
                    (ro, N.MARKET_OVER_UNDER, N.SEL_OVER, "ft", line_str, "cards"),
                    (ru, N.MARKET_OVER_UNDER, N.SEL_UNDER, "ft", line_str, "cards"),
                ]

        if m_type.startswith("OVER_UNDER_") and len(runners) == 2:
            suffix = m_type.removeprefix("OVER_UNDER_")
            period = "1h" if suffix.startswith("HALF_TIME_") else "ft"
            suffix = suffix.removeprefix("HALF_TIME_")
            if suffix.isdigit() and len(suffix) >= 2:
                line_str = f"{int(suffix[:-1])}.{suffix[-1]}"
                ro = next((r for r in runners if "más" in r["runnerName"].lower() or "over" in r["runnerName"].lower()), None)
                ru = next((r for r in runners if "menos" in r["runnerName"].lower() or "under" in r["runnerName"].lower()), None)
                if ro and ru:
                    return [
                        (ro, N.MARKET_OVER_UNDER, N.SEL_OVER, period, line_str, "goals"),
                        (ru, N.MARKET_OVER_UNDER, N.SEL_UNDER, period, line_str, "goals"),
                    ]

        if m_type.startswith("TOTAL_CORNERS_") and len(runners) == 2:
            line_str = m_type.replace("TOTAL_CORNERS_", "")
            ro = next((r for r in runners if "más" in r["runnerName"].lower() or "over" in r["runnerName"].lower()), None)
            ru = next((r for r in runners if "menos" in r["runnerName"].lower() or "under" in r["runnerName"].lower()), None)
            if ro and ru:
                return [
                    (ro, N.MARKET_OVER_UNDER, N.SEL_OVER, "ft", line_str, "corners"),
                    (ru, N.MARKET_OVER_UNDER, N.SEL_UNDER, "ft", line_str, "corners"),
                ]

        if m_type in ("OVER/UNDER_POINTS", "TOTAL_GAMES") and len(runners) == 2:
            variant = "games" if m_type == "TOTAL_GAMES" else "points"
            ro = next((r for r in runners if "más" in r["runnerName"].lower() or "over" in r["runnerName"].lower()), None)
            ru = next((r for r in runners if "menos" in r["runnerName"].lower() or "under" in r["runnerName"].lower()), None)
            if ro and ru:
                line = N.canonical_line(ro.get("handicap"))
                if line in (None, "0.0"):
                    line = N.canonical_line(N.extract_line(ro["runnerName"]))
                if line is not None:
                    return [
                        (ro, N.MARKET_OVER_UNDER, N.SEL_OVER, "ft", line, variant),
                        (ru, N.MARKET_OVER_UNDER, N.SEL_UNDER, "ft", line, variant),
                    ]

        if m_type in ("MATCH_ODDS_HANDICAP", "GAME_HANDICAP", "SET_HANDICAP") and len(runners) == 2:
            variant = {"GAME_HANDICAP": "games", "SET_HANDICAP": "sets"}.get(m_type)
            if m_type == "MATCH_ODDS_HANDICAP" and sport_slug == "basketball":
                variant = "points"
            rh, ra = _align_two_runners(runners, home_team, away_team)
            if rh and ra:
                home_line = N.home_handicap_line(N.SEL_HOME, rh["runnerName"], label=True) or N.home_handicap_line(N.SEL_HOME, rh.get("handicap"))
                away_line = N.home_handicap_line(N.SEL_AWAY, ra["runnerName"], label=True) or N.home_handicap_line(N.SEL_AWAY, ra.get("handicap"))
                if home_line is not None and home_line == away_line:
                    return [
                        (rh, N.MARKET_HANDICAP, N.SEL_HOME, "ft", home_line, variant),
                        (ra, N.MARKET_HANDICAP, N.SEL_AWAY, "ft", away_line, variant),
                    ]

        # Fallback lossless -> MARKET_OTHER
        for r in runners:
            sel_other = r["runnerName"] or str(r["selectionId"])
            hcap_s = str(r["handicap"]) if r.get("handicap") not in (None, 0, 0.0, "") else None
            out.append((r, N.MARKET_OTHER, sel_other, None, hcap_s, f"bf_{m_type.lower() or _slugify(m_name)}"))
        return out

    @classmethod
    def _is_useful_market(
        cls,
        sport_slug: str,
        m_meta: Dict[str, Any],
        home_team: str,
        away_team: str,
    ) -> bool:
        """Retorna True si el mercat té tipus útil per a arbitratge o sembla promocional."""
        m_type = str(m_meta.get("marketType") or "")
        m_name = str(m_meta.get("marketName") or "")
        if m_type.upper() == "PLAYER_PROP_2WAY":
            return True
        if _BOOST_MARKET_RE.search(m_type) or _BOOST_MARKET_RE.search(m_name):
            return True
        meta_runners = [
            {
                "selectionId": r.get("selectionId"),
                "runnerName": str(r.get("runnerName") or ""),
                "handicap": r.get("handicap"),
            }
            for r in (m_meta.get("runners") or [])
            if isinstance(r, dict)
        ]
        if not meta_runners:
            return False
        classified = cls._classify_market(sport_slug, m_meta, meta_runners, home_team, away_team)
        return any(item[1] != N.MARKET_OTHER for item in classified)

    def _parse_prices(
        self, price_docs: Any, markets: Dict[str, _MarketMeta], *,
        raw_ref: str, strict: bool = False,
    ) -> List[OddsRecord]:
        captured_at = utcnow()
        opts = self.scraper_config.options
        if not isinstance(price_docs, list):
            if strict:
                raise ParseError("Betfair: resposta de preus sense llista")
            return []
        records: List[OddsRecord] = []
        for price in price_docs:
            mid = str(price.get("marketId") or "")
            if mid not in markets:
                if strict:
                    raise ParseError("Betfair: el preu pertany a un mercat diferent")
                continue
            metadata, event_id, home, away, competition, start, sport, url_sport = markets[mid]
            phase = Phase.LIVE if price.get("inplay") else Phase.PREMATCH
            if phase == Phase.LIVE and not opts.get("include_live", True):
                continue
            runners_by_id = {
                str(r["selectionId"]): r for r in metadata.get("runners", []) if "selectionId" in r
            }
            details = price.get("runnerDetails")
            market_status = str(price.get("marketStatus") or "").upper()
            if strict and not isinstance(details, list) and market_status not in ("CLOSED", "INACTIVE", "SUSPENDED"):
                raise ParseError("Betfair: mercat sense identificació de les seleccions")
            m_type_upper = str(metadata.get("marketType") or "").upper()
            runners: List[Dict[str, Any]] = []
            for detail in details or []:
                sid = str(detail.get("selectionId") or "")
                runner = runners_by_id.get(sid)
                if strict and runner is None:
                    raise ParseError("Betfair: selecció absent de les metadades del mercat")
                runner = runner or {}
                decimal = (detail.get("winRunnerOdds") or {}).get("decimalDisplayOdds") or {}
                try:
                    odd = float(decimal.get("decimalOdds", 0))
                except (TypeError, ValueError):
                    odd = 0.0
                status = detail.get("runnerStatus")
                if market_status == "SUSPENDED" or status == "SUSPENDED":
                    odds_status = OddsStatus.SUSPENDED
                elif market_status not in ("CLOSED", "INACTIVE") and status == "ACTIVE" and odd > 1.0:
                    odds_status = OddsStatus.ACTIVE
                else:
                    odds_status = OddsStatus.REMOVED
                raw_handicap = (
                    detail.get("handicap")
                    if m_type_upper == "PLAYER_PROP_2WAY" or runner.get("handicap") is None
                    else runner.get("handicap", detail.get("handicap"))
                )
                runners.append({
                    "selectionId": runner.get("selectionId", detail.get("selectionId")),
                    "runnerName": str(runner.get("runnerName") or ""),
                    "resultType": runner.get("resultType"),
                    "handicap": raw_handicap,
                    "odd": odd if odd > 1.0 else None,
                    "status": odds_status,
                })
            url = f"https://www.betfair.es/apuestas/{url_sport}/{_slugify(competition)}/{_slugify(home + ' ' + away)}/e-{event_id}"
            is_boost_mkt = bool(
                _BOOST_MARKET_RE.search(str(metadata.get("marketType") or ""))
                or _BOOST_MARKET_RE.search(str(metadata.get("marketName") or ""))
            )
            for runner, market_type, selection, period, line, variant in self._classify_market(
                sport, metadata, runners, home, away
            ):
                if opts.get("skip_other", False) and market_type == N.MARKET_OTHER and not is_boost_mkt:
                    continue
                record = OddsRecord(
                    bookmaker=self.key, sport=sport, market_type=market_type, selection=selection,
                    decimal_odds=runner["odd"], odds_status=runner["status"], event_id=event_id,
                    market_id=mid, selection_id=str(runner["selectionId"]), competition=competition,
                    participants=(home, away), start_time_utc=start, phase=phase, market_period=period,
                    market_line=N.canonical_line(line) if market_type != N.MARKET_OTHER else line,
                    market_variant=variant, captured_at=captured_at, event_url=url, raw_ref=raw_ref,
                    scraper_version=self.version,
                )
                if not record.validation_problems():
                    records.append(record)
                elif strict:
                    raise ParseError("Betfair: quota invàlida al detall")
        return records

    def fetch_event(
        self, event_id: str, *, market_id: Optional[str] = None,
        sport: Optional[str] = None, phase: Phase = Phase.PREMATCH,
    ) -> Optional[list[OddsRecord]]:
        def check() -> list[OddsRecord]:
            with self._market_meta_lock:
                if market_id is not None:
                    meta = self._market_meta_cache.get(market_id)
                    markets = {market_id: meta} if meta is not None and meta[1] == event_id else {}
                else:
                    markets = {}
                    for mid, meta in self._market_meta_cache.items():
                        if meta[1] == event_id:
                            markets[mid] = meta
                            if len(markets) == 20:
                                break
            if not markets:
                raise ParseError("Betfair: detall sense metadades anteriors")
            with new_httpx_client(headers=_HEADERS, timeout=10.0) as client:
                prices, raw_ref = self._post_json(
                    client, _PRICES_URL, {"marketIds": list(markets), "priceHistory": 0}, verification=True,
                )
            return self._parse_prices(prices, markets, raw_ref=raw_ref, strict=True)

        return self._run_event_check(check)

    def _select_price_market_ids(
        self,
        all_market_meta: Dict[str, _MarketMeta],
        *,
        max_markets: int,
        reorder_live_last: bool,
    ) -> List[str]:
        """Prioritza boosts/mercats principals i rota els secundaris dins el límit de lots."""
        now = utcnow()
        now_ts = now.timestamp()
        if max_markets <= 0 or len(all_market_meta) <= max_markets:
            selected = list(all_market_meta.keys())
        else:
            core: List[Tuple[int, float, str]] = []
            secondary: List[Tuple[int, float, str]] = []
            for mid, meta in all_market_meta.items():
                m_meta = meta[0]
                start_dt = meta[5]
                m_type = str(m_meta.get("marketType") or "").upper()
                m_name = str(m_meta.get("marketName") or "")
                hrs = (start_dt - now).total_seconds() / 3600.0 if start_dt is not None else 0.0
                start_ts_or_0 = start_dt.timestamp() if start_dt is not None else 0.0
                start_ts_or_far = start_dt.timestamp() if start_dt is not None else float("inf")

                if _BOOST_MARKET_RE.search(m_type) or _BOOST_MARKET_RE.search(m_name):
                    core.append((0, start_ts_or_0, mid))
                elif m_type in _MAIN_MARKET_TYPES and (start_dt is None or hrs <= 24.0):
                    core.append((1, start_ts_or_0, mid))
                elif m_type == "PLAYER_PROP_2WAY" and (start_dt is None or hrs <= 36.0):
                    core.append((2, start_ts_or_0, mid))
                elif m_type in _MAIN_MARKET_TYPES and (start_dt is None or hrs <= 48.0):
                    core.append((3, start_ts_or_0, mid))
                elif (
                    m_type in _CORE_SECONDARY_TYPES
                    or m_type.startswith("TOTAL_CORNERS_")
                    or m_type.endswith("_CARDS")
                ) and (start_dt is None or hrs <= 24.0):
                    core.append((4, start_ts_or_0, mid))
                else:
                    sec_prio = 0 if hrs <= 24.0 else (1 if m_type in _MAIN_MARKET_TYPES else 2)
                    secondary.append((sec_prio, start_ts_or_far, mid))

            core.sort(key=lambda item: (item[0], item[1], item[2]))
            secondary.sort(key=lambda item: (item[0], item[1], item[2]))

            selected = [mid for _, _, mid in core[:max_markets]]
            slots = max_markets - len(selected)
            if slots > 0 and secondary:
                n_sec = len(secondary)
                start = self._secondary_cursor % n_sec
                take = min(slots, n_sec)
                if start + take <= n_sec:
                    picked_items = secondary[start : start + take]
                else:
                    first_part = secondary[start:]
                    picked_items = first_part + secondary[: take - len(first_part)]
                self._secondary_cursor = (start + len(picked_items)) % n_sec
                selected.extend(mid for _, _, mid in picked_items)

        if reorder_live_last:
            selected.sort(
                key=lambda mid: (
                    1 if (all_market_meta[mid][5] is None or all_market_meta[mid][5].timestamp() <= now_ts) else 0,
                    -(all_market_meta[mid][5].timestamp() if all_market_meta[mid][5] is not None else 0.0),
                    mid,
                )
            )
        return selected

    def _fetch_nba_prop_html(self, sess: Any, url: str) -> Optional[str]:
        timeout = float(self.config.http.curl_timeout_seconds or self.config.http.timeout_seconds)
        resp = sess.get(url, timeout=timeout)
        content = getattr(resp, "content", None)
        if content is not None:
            self._last_bytes_transferred += len(content)
        else:
            self._last_bytes_transferred += len((resp.text or "").encode("utf-8", errors="ignore"))
        status = int(resp.status_code)
        if status in (403, 405, 429):
            self._web_html_cooldown_until = time.monotonic() + 1800.0
            logger.warning("Betfair web props HTTP %d a %s (pausa suau 30 min)", status, url)
            return None
        if status != 200:
            logger.debug("Betfair web props HTTP %d a %s", status, url)
            return None
        return resp.text

    def _discover_nba_player_props(
        self,
        nba_events: List[Tuple[str, str, str, Optional[str], Optional[datetime], str, str]],
    ) -> Dict[str, _MarketMeta]:
        """Descobreix player props NBA 2-vies amb memòria cau de 30 minuts i pausa suau."""
        opts = self.scraper_config.options
        if not opts.get("include_nba_player_props", False) or not nba_events:
            return {}

        now = utcnow()
        max_hours = float(opts.get("player_props_max_hours", 36.0))
        max_ev = max(0, int(opts.get("max_player_prop_events", 8)))
        ttl_s = max(60.0, float(opts.get("player_props_cache_ttl_seconds", 1800.0)))
        delay = max(0.0, float(opts.get("request_delay_seconds", 1.0)))

        candidates: List[Tuple[str, str, str, Optional[str], datetime, str, str]] = []
        for ev_id, home, away, comp, start_dt, sp_slug, url_slug in nba_events:
            if start_dt is None:
                continue
            delta_s = (start_dt - now).total_seconds()
            if -600.0 <= delta_s <= max_hours * 3600.0:
                candidates.append((ev_id, home, away, comp, start_dt, sp_slug, url_slug))
        candidates.sort(key=lambda item: (item[4], item[0]))
        if max_ev > 0:
            candidates = candidates[:max_ev]
        if not candidates:
            return {}

        now_mono = time.monotonic()
        combined: Dict[str, _MarketMeta] = {}
        to_fetch: List[Tuple[str, str, str, Optional[str], datetime, str, str]] = []
        for item in candidates:
            ev_id = item[0]
            cached = self._nba_prop_meta_cache.get(ev_id)
            if cached is not None and now_mono < cached[0]:
                combined.update(cached[1])
            else:
                to_fetch.append(item)

        if not to_fetch or now_mono < self._web_html_cooldown_until or creq is None:
            return combined

        try:
            sess = creq.Session(impersonate="chrome124")
        except Exception as exc:
            logger.debug("Betfair creq.Session error: %s", exc)
            return combined

        req_sent = 0
        try:
            for ev_id, home, away, comp, start_dt, sp_slug, url_slug in to_fetch:
                if time.monotonic() < self._web_html_cooldown_until:
                    break
                if req_sent > 0 and delay > 0.0:
                    time.sleep(delay)
                try:
                    html_jug = self._fetch_nba_prop_html(
                        sess, _BF_NBA_TAB_URL.format(event_id=ev_id, tab="jugador")
                    )
                    req_sent += 1
                    if html_jug is None:
                        continue
                    sel_map = _parse_betfair_player_tab_selection_map(html_jug)
                    if not sel_map:
                        self._nba_prop_meta_cache[ev_id] = (time.monotonic() + min(ttl_s, 600.0), {})
                        continue
                    if delay > 0.0:
                        time.sleep(delay)
                    html_all = self._fetch_nba_prop_html(
                        sess, _BF_NBA_TAB_URL.format(event_id=ev_id, tab="todos-los-mercados")
                    )
                    req_sent += 1
                    if html_all is None:
                        continue
                    prop_markets = _parse_betfair_nba_prop_cards(html_all, sel_map, ev_id)
                except Exception as exc:
                    logger.debug("Betfair NBA props event %s error: %s", ev_id, exc)
                    continue

                ev_meta_map: Dict[str, _MarketMeta] = {
                    str(mid): (m_meta, ev_id, home, away, comp, start_dt, sp_slug, url_slug)
                    for mid, m_meta in prop_markets.items()
                }
                cache_ttl = ttl_s if ev_meta_map else min(ttl_s, 600.0)
                self._nba_prop_meta_cache[ev_id] = (time.monotonic() + cache_ttl, ev_meta_map)
                combined.update(ev_meta_map)
        finally:
            try:
                sess.close()
            except Exception:
                pass
        return combined

    def fetch(self) -> List[OddsRecord]:
        self._last_bytes_transferred = 0
        opts = self.scraper_config.options
        max_events = int(opts.get("max_events_per_sport", 250))
        max_mkts = int(opts.get("max_markets_per_event", 20))
        explicit_ets = opts.get("event_type_ids")
        skip_other = bool(opts.get("skip_other", False))
        batch_size = max(1, int(opts.get("price_batch_size", 75)))
        max_batches = max(0, int(opts.get("max_price_batches", 0)))
        request_delay = max(0.0, float(opts.get("request_delay_seconds", 0.0)))

        records: List[OddsRecord] = []
        all_market_meta: Dict[str, _MarketMeta] = {}
        nba_events_by_id: Dict[str, Tuple[str, str, str, Optional[str], Optional[datetime], str, str]] = {}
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

                for mid, m in markets_meta.items():
                    ev_id = str(m.get("eventId") or "")
                    ev = events_meta.get(ev_id, {})
                    teams = _parse_event_teams(str(ev.get("name") or ""))
                    if not teams:
                        continue
                    comp_id = str(ev.get("competitionId") or m.get("competitionId") or "")
                    comp = str((comps_meta.get(comp_id) or {}).get("name") or "").strip() or None
                    start_dt = _parse_iso_utc(ev.get("openDate") or m.get("marketTime"))
                    if (
                        sport_slug == "basketball"
                        and comp
                        and re.search(r"\bnba\b", comp, re.IGNORECASE)
                        and not re.search(r"\b(?:g\s*league|2k)\b", comp, re.IGNORECASE)
                        and ev_id not in nba_events_by_id
                    ):
                        nba_events_by_id[ev_id] = (ev_id, *teams, comp, start_dt, sport_slug, sport_url_slug)
                    if skip_other and not self._is_useful_market(sport_slug, m, teams[0], teams[1]):
                        continue
                    all_market_meta[str(mid)] = (m, ev_id, *teams, comp, start_dt, sport_slug, sport_url_slug)

            if nba_events_by_id:
                nba_prop_meta = self._discover_nba_player_props(list(nba_events_by_id.values()))
                for mid, meta in nba_prop_meta.items():
                    all_market_meta.setdefault(mid, meta)

            market_ids = self._select_price_market_ids(
                all_market_meta,
                max_markets=max_batches * batch_size,
                reorder_live_last=bool(max_batches > 0 or request_delay > 0.0),
            )
            for prices_batches_sent, i in enumerate(range(0, len(market_ids), batch_size)):
                if request_delay > 0.0 and prices_batches_sent > 0:
                    time.sleep(request_delay)
                batch = market_ids[i : i + batch_size]
                price_docs, raw_ref = self._post_json(client, _PRICES_URL, {"marketIds": batch, "priceHistory": 0})
                records.extend(self._parse_prices(price_docs, all_market_meta, raw_ref=raw_ref))
        with self._market_meta_lock:
            self._market_meta_cache = all_market_meta
        return records
