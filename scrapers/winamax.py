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
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

from core import normalizer as N
from core.backoff import run_with_retries
from core.config import AppConfig, ScraperConfig
from core.errors import BlockedError, NetworkError, ParseError, RateLimitedError
from core.http_client import fetch_text_curl
from core.schemas import OddsRecord, OddsStatus, Phase
from core.supercuota_parser import parse_supercuota_event_and_sport, parse_supercuota_market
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

_SOCCER_COUNT_PLAYER_PROPS: Dict[int, str] = {
    1577: "fouls_committed",
    1578: "fouls_won",
    1677: "shots",
    1678: "shots_on_target",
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
    if low.startswith(("1er set", "primer set", "1st set")):
        return "set_1"
    return None


def _line_from_special(special: Any) -> Optional[str]:
    """specialBetValue pot portar 'total=2.5' o 'handicap=-1.5' (o separats per '|')."""
    if not special:
        return None
    for part in str(special).split("|"):
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        if k.strip().lower() in ("total", "handicap", "hcp", "line", "count", "goals"):
            val = v.strip()
            if re.fullmatch(r"-?\d+(?:\.\d+)?", val):
                return val
    if "=" in str(special):
        value = str(special).split("=", 1)[1].strip()
        return value if re.fullmatch(r"-?\d+(?:\.\d+)?", value) else None
    return None


class WinamaxScraper(BaseScraper):
    key = "winamax"
    name = "Winamax Espanya"
    version = "2.0"

    def __init__(self, app_config: AppConfig, scraper_config: ScraperConfig):
        super().__init__(app_config, scraper_config)
        self._last_bytes_transferred = 0

    # ---------------------------------------------------------------- transport

    def _fetch_html(self, url: str) -> str:
        http_cfg = self.config.http

        def attempt() -> str:
            result = fetch_text_curl(
                url,
                timeout=http_cfg.curl_timeout_seconds,
                extra_headers={"Accept-Language": "es-ES,es;q=0.9"},
            )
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
            on_retry=lambda attempt, msg, wait: logger.warning(
                "Winamax retry %d: %s (esperant %.1fs)", attempt, msg, wait
            ),
        )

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

    @staticmethod
    def _resolve_status_and_phase(
        match: Dict[str, Any],
        bet: Dict[str, Any],
        outcome: Dict[str, Any],
        odd: Any,
    ) -> Tuple[Optional[float], OddsStatus, Phase, str]:
        status = OddsStatus.ACTIVE
        decimal_odds: Optional[float] = None
        try:
            value = float(odd)
            if value > 1.0:
                decimal_odds = value
            else:
                status = OddsStatus.UNKNOWN
        except (TypeError, ValueError):
            status = OddsStatus.UNKNOWN
        if outcome.get("available") is False or bet.get("available") is False:
            status = OddsStatus.SUSPENDED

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

        mid_str = str(match.get("matchId") or match.get("id") or "")
        return decimal_odds, status, phase, mid_str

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
        is_boosted: bool = False,
        max_stake: Optional[float] = None,
        boost_label: Optional[str] = None,
        settlement_rule: Optional[str] = None,
    ) -> Optional[OddsRecord]:
        """Converteix una tripleta (match, bet, outcome) a OddsRecord."""
        label = str(bet.get("betTypeName") or bet.get("betTitle") or "").strip()
        mkt_id_num = bet.get("marketId")
        try:
            mkt_id_int = int(mkt_id_num) if mkt_id_num is not None else -1
        except (TypeError, ValueError):
            mkt_id_int = -1
        sport = self._resolve_sport_slug(match.get("sportId"), state)
        sv_raw = str(bet.get("specialBetValue") or "")
        sv_low = sv_raw.lower()
        code = outcome.get("code")
        code_low = str(code or "").strip().lower()
        olabel = str(outcome.get("label") or "").strip()

        _WINAMAX_MKT_SPEC: Dict[int, Tuple[str, str, Optional[str]]] = {
            1: (N.MARKET_1X2, "ft", None),
            60: (N.MARKET_1X2, "1h", None),
            10: (N.MARKET_DOUBLE_CHANCE, "ft", None),
            63: (N.MARKET_DOUBLE_CHANCE, "1h", None),
            11: (N.MARKET_MONEYLINE, "ft", "dnb"),
            64: (N.MARKET_MONEYLINE, "1h", "dnb"),
            219: (N.MARKET_MONEYLINE, "ft", "incl_ot" if sport == "basketball" else None),
            186: (N.MARKET_MONEYLINE, "ft", None),
            202: (N.MARKET_MONEYLINE, "set_2" if ("setnr=2" in sv_low or "2º set" in label.lower()) else "set_1", None),
            18: (N.MARKET_OVER_UNDER, "ft", "goals"),
            19: (N.MARKET_OVER_UNDER, "ft", "goals_home"),
            20: (N.MARKET_OVER_UNDER, "ft", "goals_away"),
            68: (N.MARKET_OVER_UNDER, "1h", "points" if sport == "basketball" else "goals"),
            69: (N.MARKET_OVER_UNDER, "1h", "points_home" if sport == "basketball" else "goals_home"),
            70: (N.MARKET_OVER_UNDER, "1h", "points_away" if sport == "basketball" else "goals_away"),
            90: (N.MARKET_OVER_UNDER, "2h", "points" if sport == "basketball" else "goals"),
            91: (N.MARKET_OVER_UNDER, "2h", "points_home" if sport == "basketball" else "goals_home"),
            92: (N.MARKET_OVER_UNDER, "2h", "points_away" if sport == "basketball" else "goals_away"),
            29: (N.MARKET_BTTS, "ft", None),
            75: (N.MARKET_BTTS, "1h", None),
            95: (N.MARKET_BTTS, "2h", None),
            26: (N.MARKET_ODD_EVEN, "ft", "goals"),
            74: (N.MARKET_ODD_EVEN, "1h", "points" if sport == "basketball" else "goals"),
            165: (N.MARKET_HANDICAP, "ft", "corners"),
            166: (N.MARKET_OVER_UNDER, "ft", "corners"),
            167: (N.MARKET_OVER_UNDER, "ft", "corners_home"),
            168: (N.MARKET_OVER_UNDER, "ft", "corners_away"),
            172: (N.MARKET_ODD_EVEN, "ft", "corners"),
            177: (N.MARKET_OVER_UNDER, "1h", "corners"),
            183: (N.MARKET_ODD_EVEN, "1h", "corners"),
            139: (N.MARKET_OVER_UNDER, "ft", "cards"),
            152: (N.MARKET_OVER_UNDER, "1h", "cards"),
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
            225: (N.MARKET_OVER_UNDER, "ft", "points"),
            227: (N.MARKET_OVER_UNDER, "ft", "points_home"),
            228: (N.MARKET_OVER_UNDER, "ft", "points_away"),
            229: (N.MARKET_ODD_EVEN, "ft", "points"),
            9127: (N.MARKET_OVER_UNDER, "ft", "threes"),
            9128: (N.MARKET_OVER_UNDER, "ft", "threes_home"),
            9129: (N.MARKET_OVER_UNDER, "ft", "threes_away"),
            189: (N.MARKET_OVER_UNDER, "ft", "games"),
            190: (N.MARKET_OVER_UNDER, "ft", "games_home"),
            191: (N.MARKET_OVER_UNDER, "ft", "games_away"),
            198: (N.MARKET_ODD_EVEN, "ft", "games"),
            204: (N.MARKET_OVER_UNDER, "set_2" if "setnr=2" in sv_low else "set_1", "games"),
            314: (N.MARKET_OVER_UNDER, "ft", "sets"),
            16: (N.MARKET_HANDICAP, "ft", "goals"),
            7016: (N.MARKET_HANDICAP, "ft", "goals"),
            223: (N.MARKET_HANDICAP, "ft", "points"),
            66: (N.MARKET_HANDICAP, "1h", "points" if sport == "basketball" else "goals"),
            187: (N.MARKET_HANDICAP, "ft", "games"),
            188: (N.MARKET_HANDICAP, "ft", "sets"),
            203: (N.MARKET_HANDICAP, "set_1", "games"),
        }

        if mkt_id_int in _NBA_PLAYER_PROP_BETS and " - " in label:
            market_type = N.MARKET_PLAYER_PROP
            variant = _NBA_PLAYER_PROP_BETS[mkt_id_int]
            player_name = label.rsplit(" - ", 1)[-1].strip()
            line = N.canonical_line(_line_from_special(bet.get("specialBetValue")))
            sel_base = N.canonical_selection(olabel, N.MARKET_OVER_UNDER)
            selection = f"{player_name}|{sel_base}" if player_name else sel_base
            spec_period: Optional[str] = "ft"
        elif sport == "soccer" and mkt_id_int in _SOCCER_COUNT_PLAYER_PROPS and olabel:
            count_raw = _line_from_special(bet.get("specialBetValue"))
            try:
                cnt_val = float(count_raw) if count_raw is not None else 1.0
            except ValueError:
                cnt_val = 0.0
            if cnt_val >= 1.0:
                market_type = N.MARKET_PLAYER_PROP
                variant = _SOCCER_COUNT_PLAYER_PROPS[mkt_id_int]
                line = N.canonical_line(cnt_val - 0.5)
                selection = f"{olabel}|{N.SEL_OVER}"
                spec_period = "ft"
            else:
                market_type = N.MARKET_OTHER
                variant = f"winamax_{mkt_id_int}"
                selection = N._clean_label(olabel or str(code)) or f"outcome_{outcome_id}"
                line = None
                spec_period = None
        elif mkt_id_int == 534 or mkt_id_int == 8016:
            # 534 = Outrights (guanyador de torneig/lliga); 8016 = guanya per X o més gols (Sí/No)
            market_type = N.MARKET_OTHER
            variant = f"winamax_{mkt_id_int}"
            selection = N._clean_label(olabel or str(code)) or f"outcome_{outcome_id}"
            line = N.canonical_line(_line_from_special(bet.get("specialBetValue")))
            spec_period = None
        elif mkt_id_int in _WINAMAX_MKT_SPEC and not (mkt_id_int in (1, 60) and sport != "soccer"):
            market_type, spec_period, variant = _WINAMAX_MKT_SPEC[mkt_id_int]
            line = N.canonical_line(_line_from_special(bet.get("specialBetValue")))
            c1 = str(match.get("competitor1Name") or "")
            c2 = str(match.get("competitor2Name") or "")
            if market_type == N.MARKET_1X2:
                selection = N.canonical_selection(str(code), market_type)
                if selection not in (N.SEL_HOME, N.SEL_DRAW, N.SEL_AWAY):
                    selection = N.canonical_selection(olabel, market_type)
            elif market_type == N.MARKET_MONEYLINE:
                if code_low == "1" or (c1 and N.normalize_team_name(olabel) == N.normalize_team_name(c1)):
                    selection = N.SEL_HOME
                elif code_low == "2" or (c2 and N.normalize_team_name(olabel) == N.normalize_team_name(c2)):
                    selection = N.SEL_AWAY
                else:
                    selection = N.canonical_selection(olabel or str(code), market_type)
            elif market_type == N.MARKET_HANDICAP:
                selection = ""
                # Prioritat 1: nom real de l'equip/jugador dins olabel ("Fiorentina -2.5" / "Udinese +2.5")
                lbl_team = re.sub(r"\s*[+-]?\d+(?:[.,]\d+)?\s*$", "", olabel).strip()
                if lbl_team and c1 and c2:
                    cl = N.clean_team_name(lbl_team)
                    c1n = N.clean_team_name(c1)
                    c2n = N.clean_team_name(c2)
                    sim1 = N.token_sort_ratio(cl, c1n)
                    sim2 = N.token_sort_ratio(cl, c2n)
                    t1_ok = N.teams_similar(cl, c1n, sport, 68.0)
                    t2_ok = N.teams_similar(cl, c2n, sport, 68.0)
                    if t1_ok and not t2_ok:
                        selection = N.SEL_HOME
                    elif t2_ok and not t1_ok:
                        selection = N.SEL_AWAY
                    elif (t1_ok or t2_ok) and abs(sim1 - sim2) >= 12.0:
                        selection = N.SEL_HOME if sim1 > sim2 else N.SEL_AWAY
                # Prioritat 2: codi Winamax ('1'/'1714' = HOME, '2'/'1715' = AWAY, 'yes'/'no' depèn del signe hcp)
                if not selection:
                    if code_low in ("1", "1714"):
                        selection = N.SEL_HOME
                    elif code_low in ("2", "1715"):
                        selection = N.SEL_AWAY
                    elif code_low in ("yes", "no") and line is not None:
                        hcp_val = float(line)
                        if hcp_val <= 0:
                            selection = N.SEL_HOME if code_low == "yes" else N.SEL_AWAY
                        else:
                            selection = N.SEL_HOME if code_low == "no" else N.SEL_AWAY
                    else:
                        selection = N.canonical_selection(olabel or str(code), market_type)
                if selection not in (N.SEL_HOME, N.SEL_AWAY):
                    market_type = N.MARKET_OTHER
            elif market_type == N.MARKET_OVER_UNDER:
                selection = N.canonical_selection(olabel or str(code), N.MARKET_OVER_UNDER)
                if selection not in (N.SEL_OVER, N.SEL_UNDER):
                    market_type = N.MARKET_OTHER
                if line is None:
                    line = N.extract_line(olabel)
            elif market_type == N.MARKET_BTTS:
                selection = N.canonical_selection(olabel or str(code), N.MARKET_BTTS)
            elif market_type == N.MARKET_DOUBLE_CHANCE:
                selection = N.canonical_selection(str(code), N.MARKET_DOUBLE_CHANCE)
                if selection not in ("HOME_OR_DRAW", "HOME_OR_AWAY", "DRAW_OR_AWAY"):
                    selection = self._resolve_double_chance(olabel, match) or ""
                if selection not in ("HOME_OR_DRAW", "HOME_OR_AWAY", "DRAW_OR_AWAY"):
                    market_type = N.MARKET_OTHER
                    selection = N._clean_label(olabel or str(code)) or f"outcome_{outcome_id}"
            elif market_type == N.MARKET_ODD_EVEN:
                selection = N.canonical_selection(olabel, N.MARKET_ODD_EVEN)
                if selection not in ("ODD", "EVEN"):
                    selection = N.canonical_selection(str(code), N.MARKET_ODD_EVEN)
                if selection not in ("ODD", "EVEN"):
                    market_type = N.MARKET_OTHER
            else:
                selection = N.canonical_selection(olabel or str(code), market_type)
        else:
            spec_period = None
            c1 = str(match.get("competitor1Name") or "")
            c2 = str(match.get("competitor2Name") or "")
            lbl_clean = N._clean_label(label)
            # Evita classificar sub-mercats d'equip/quart/minut/combinades com a totals o BTTS del partit
            has_team_in_lbl = bool(
                (c1 and N.clean_team_name(c1) and N.clean_team_name(c1) in N.clean_team_name(label))
                or (c2 and N.clean_team_name(c2) and N.clean_team_name(c2) in N.clean_team_name(label))
                or " por " in f" {lbl_clean} "
                or " cada " in f" {lbl_clean} "
                or " cuarto" in lbl_clean
                or " minut" in lbl_clean
                or re.search(r"\d+:\d+", lbl_clean)
            )
            market_type = N.MARKET_OTHER if has_team_in_lbl else N.canonical_market_type(label)
            if market_type == N.MARKET_1X2 and sport in ("basketball", "tennis", "volleyball", "table_tennis", "badminton", "snooker", "darts", "mma", "boxing") and len(bet.get("outcomes") or []) == 2:
                market_type = N.MARKET_MONEYLINE
            variant = _market_variant(label)

            if market_type == N.MARKET_1X2:
                selection = N.canonical_selection(str(code), market_type)
                if selection not in (N.SEL_HOME, N.SEL_DRAW, N.SEL_AWAY):
                    selection = N.canonical_selection(olabel, market_type)
            elif market_type == N.MARKET_DOUBLE_CHANCE:
                selection = self._resolve_double_chance(olabel, match) or N.canonical_selection(olabel, market_type)
            elif market_type == N.MARKET_MONEYLINE:
                c1 = str(match.get("competitor1Name") or "")
                c2 = str(match.get("competitor2Name") or "")
                if str(code) == "1" or (c1 and N.normalize_team_name(olabel) == N.normalize_team_name(c1)):
                    selection = N.SEL_HOME
                elif str(code) == "2" or (c2 and N.normalize_team_name(olabel) == N.normalize_team_name(c2)):
                    selection = N.SEL_AWAY
                else:
                    selection = N.canonical_selection(olabel or str(code), market_type)
                if sport == "basketball" and len(bet.get("outcomes") or []) == 2 and variant is None:
                    variant = "incl_ot"
            else:
                selection = N.canonical_selection(olabel, market_type)
                if selection == N._clean_label(olabel):
                    selection = N.canonical_selection(str(code), market_type)

            if selection in ("unknown", ""):
                selection = N._clean_label(olabel or str(code)) or f"outcome_{outcome_id}"

            if market_type == N.MARKET_OVER_UNDER and selection not in (N.SEL_OVER, N.SEL_UNDER):
                market_type = N.MARKET_OTHER

            line = N.canonical_line(_line_from_special(bet.get("specialBetValue")))
            if line is None and market_type == N.MARKET_OVER_UNDER:
                line = N.extract_line(olabel)

        decimal_odds, status, phase, mid_str = self._resolve_status_and_phase(match, bet, outcome, odd)

        market_period = spec_period or _period_from_label(label) or ("ft" if market_type != N.MARKET_OTHER else None)
        comp_resolved = self._resolve_competition_name(match, state, competition)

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
        include_all_loaded_bets: bool = False,
    ) -> List[OddsRecord]:
        """Parseja els esdeveniments prematch/live del PRELOADED_STATE."""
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
    ) -> List[OddsRecord]:
        """Parseja TOTS els mercats d'una pàgina de partit (payload complet)."""
        matches = state.get("matches", {})
        match = matches.get(str(match_id))
        if not isinstance(match, dict):
            raise ParseError(f"el payload de partit no conté el match {match_id}")
        bets = state.get("bets", {})
        odds = state.get("odds", {})
        outcomes = state.get("outcomes", {})
        records: List[OddsRecord] = []
        bet_ids = match.get("bets") or []
        for bet_id in bet_ids:
            bet = bets.get(str(bet_id))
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
                )
                if record is not None:
                    records.append(record)
        return records

    def parse_supercuotas(self, state: Dict[str, Any], *, raw_ref: Optional[str] = None) -> List[OddsRecord]:
        """Extreu les Supercuotas (/sports/100000) amb tope màxim en EUR i mapeig canònic."""
        matches = state.get("matches") or {}
        bets = state.get("bets") or {}
        outcomes = state.get("outcomes") or {}
        odds = state.get("odds") or {}
        cats = state.get("categories") or {}
        records: List[OddsRecord] = []
        for mid, match in matches.items():
            if not isinstance(match, dict):
                continue
            main_bet = bets.get(str(match.get("mainBetId")))
            if not isinstance(main_bet, dict):
                continue
            bet_title = str(main_bet.get("betTitle") or main_bet.get("betName") or "").strip()
            match_title = str(match.get("title") or "").replace("\xa0", " ").strip()
            cat_name = str((cats.get(str(match.get("categoryId"))) or {}).get("categoryName") or "").strip()
            m_cap = _MAX_STAKE_RE.search(bet_title) or _MAX_STAKE_RE.search(match_title)
            if m_cap:
                max_stake = float(m_cap.group(1).replace(",", "."))
            elif "gran supercuota" in (bet_title + " " + match_title).lower():
                max_stake = 10.0
            else:
                max_stake = 20.0
            for oid in main_bet.get("outcomes") or []:
                outcome = outcomes.get(str(oid))
                odd = odds.get(str(oid))
                if not isinstance(outcome, dict):
                    continue
                olabel = str(outcome.get("label") or "").replace("\xa0", " ").strip()
                parsed_ev = parse_supercuota_event_and_sport(match_title, cat_name, olabel, is_betway=False)
                if parsed_ev is None:
                    continue
                real_sport, participants, prop_text = parsed_ev
                parsed_mkt = parse_supercuota_market(prop_text, real_sport, participants[0], participants[1])
                if parsed_mkt is not None:
                    mtype, sel, mperiod, mline, mvariant = parsed_mkt
                else:
                    mtype = N.MARKET_OTHER
                    sel = N._clean_label(olabel) or f"outcome_{oid}"
                    mperiod, mline, mvariant = None, None, "winamax_supercuota_combo"

                decimal_odds, status, phase, mid_str = self._resolve_status_and_phase(match, main_bet, outcome, odd)
                boost_label = f"{bet_title}: {prop_text}" if bet_title else prop_text
                rec = OddsRecord(
                    bookmaker=self.key,
                    sport=real_sport,
                    market_type=mtype,
                    selection=sel,
                    decimal_odds=decimal_odds,
                    odds_status=status,
                    event_id=mid_str or str(mid),
                    market_id=str(main_bet.get("betId") or ""),
                    selection_id=str(oid),
                    competition=self._resolve_competition_name(match, state, match_title or "Supercuotas"),
                    participants=participants,
                    start_time_utc=_epoch_to_utc(match.get("matchStart")),
                    phase=phase,
                    market_period=mperiod,
                    market_line=mline,
                    market_variant=mvariant,
                    event_url=EVENT_URL_TEMPLATE.format(match_id=mid_str or str(mid)),
                    raw_ref=raw_ref,
                    scraper_version=self.version,
                    is_boosted=True,
                    max_stake=max_stake,
                    boost_label=boost_label,
                    settlement_rule="winamax_supercuota",
                )
                if not rec.validation_problems():
                    records.append(rec)
        return records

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

    # ------------------------------------------------------------------- cicle

    def fetch(self) -> List[OddsRecord]:
        self._last_bytes_transferred = 0
        opts = self.scraper_config.options
        records: List[OddsRecord] = []
        seen_keys: Set[Tuple[str, str, str]] = set()

        skip_other = bool(opts.get("skip_other", False))

        def _append_unique(new_recs: List[OddsRecord]) -> None:
            for r in new_recs:
                if skip_other and r.market_type == N.MARKET_OTHER and not r.is_boosted:
                    continue
                k = (str(r.event_id), str(r.market_id), str(r.selection_id))
                if k not in seen_keys:
                    seen_keys.add(k)
                    records.append(r)

        # Si hi ha URLs explícites configurades (p. ex. tests o perfil acotat), les consultem directament.
        if self.scraper_config.competitions:
            for comp_key, comp_cfg in self.scraper_config.competitions.items():
                url = comp_cfg.get("url")
                if not url:
                    logger.warning("Winamax: competició %s sense URL; ignorada", comp_key)
                    continue
                html = self._fetch_html(url)
                raw_ref = hashlib.sha256(html.encode("utf-8", errors="replace")).hexdigest()
                state = extract_preloaded_state(html)
                _append_unique(self.parse_tournament(state, competition=comp_key, raw_ref=raw_ref))
        else:
            # Descoberta dinàmica de tots els esports disponibles
            sport_ids = opts.get("sport_ids")
            if not sport_ids:
                sport_ids = self._discover_sport_ids()
            for sid in sport_ids:
                url = SPORT_URL_TEMPLATE.format(sport_id=int(sid))
                html = self._fetch_html(url)
                raw_ref = hashlib.sha256(html.encode("utf-8", errors="replace")).hexdigest()
                state = extract_preloaded_state(html)
                _append_unique(
                    self.parse_tournament(state, competition=None, raw_ref=raw_ref, include_all_loaded_bets=True)
                )

            if opts.get("include_supercuotas", True):
                try:
                    sc_html = self._fetch_html(SUPERCUOTAS_URL)
                    sc_ref = hashlib.sha256(sc_html.encode("utf-8", errors="replace")).hexdigest()
                    sc_state = extract_preloaded_state(sc_html)
                    _append_unique(self.parse_supercuotas(sc_state, raw_ref=sc_ref))
                except BlockedError:
                    raise
                except Exception as exc:
                    logger.warning("Winamax Supercuotas error: %s", exc)

        # Extracció opcional de mercats complets per partit (prioritzant prematch propers equilibrats per esport)
        if opts.get("fetch_event_details", False):
            max_details = int(opts.get("max_event_details", 40))
            workers = max(1, int(opts.get("detail_workers", 4)))
            by_ev: Dict[str, Tuple[int, float, str]] = {}
            for r in records:
                if not r.event_id or r.is_boosted or r.event_id in by_ev:
                    continue
                ph_rank = 0 if r.phase is Phase.PREMATCH else 1
                ts_rank = r.start_time_utc.timestamp() if r.start_time_utc else 9e12
                by_ev[str(r.event_id)] = (ph_rank, ts_rank, r.sport)
            by_sport: Dict[str, List[Tuple[int, float, str]]] = {}
            for mid, (ph_r, ts_r, sp_r) in by_ev.items():
                by_sport.setdefault(sp_r, []).append((ph_r, ts_r, mid))
            for lst in by_sport.values():
                lst.sort()
            event_ids: List[str] = []
            # Round-robin per esport perquè futbol no tapi bàsquet ni tennis
            queues = [by_sport[k] for k in sorted(by_sport.keys())]
            idx = 0
            while any(queues):
                q_next = []
                for lst in queues:
                    if idx < len(lst):
                        event_ids.append(lst[idx][2])
                        if idx + 1 < len(lst):
                            q_next.append(lst)
                if not q_next:
                    break
                queues = q_next
                idx += 1
                if max_details > 0 and len(event_ids) >= max_details:
                    break
            if max_details > 0:
                event_ids = event_ids[:max_details]

            def _fetch_ev(mid: str) -> List[OddsRecord]:
                ev_html = self._fetch_html(EVENT_URL_TEMPLATE.format(match_id=mid))
                ev_ref = hashlib.sha256(ev_html.encode("utf-8", errors="replace")).hexdigest()
                ev_state = extract_preloaded_state(ev_html)
                return self.parse_match_markets(ev_state, match_id=mid, raw_ref=ev_ref)

            with ThreadPoolExecutor(max_workers=workers) as pool:
                futs = {pool.submit(_fetch_ev, mid): mid for mid in event_ids}
                for fut in as_completed(futs):
                    try:
                        _append_unique(fut.result())
                    except BlockedError:
                        raise
                    except Exception as exc:
                        logger.warning("Winamax detall match %s: %s", futs[fut], exc)

        return records

    def fetch_event(
        self,
        event_id: str,
        *,
        market_id: Optional[str] = None,
        sport: Optional[str] = None,
        phase: Phase = Phase.PREMATCH,
    ) -> Optional[List[OddsRecord]]:
        """Re-consulta quirúrgica d'un partit a Winamax via pàgina de detall (`fetch_text_curl`)."""
        if not event_id:
            return None
        url = EVENT_URL_TEMPLATE.format(match_id=event_id)
        result = fetch_text_curl(url, timeout=min(12.0, float(self.config.http.curl_timeout_seconds)))
        if result.error == "http_error" and getattr(result, "status", None) in (404, 410):
            return []
        if result.error is not None or not result.text:
            return None
        try:
            state = extract_preloaded_state(result.text)
        except ParseError:
            return None
        match_obj = (state.get("matches") or {}).get(str(event_id))
        if not match_obj:
            return []
        raw_ref = hashlib.sha256(result.text.encode("utf-8", errors="replace")).hexdigest()
        try:
            if str(match_obj.get("sportId") or "") == "100000":
                recs = [
                    r for r in self.parse_supercuotas(state, raw_ref=raw_ref)
                    if str(r.event_id) == str(event_id)
                ]
            else:
                recs = self.parse_match_markets(state, match_id=str(event_id), raw_ref=raw_ref)
        except ParseError:
            return []
        skip_other = bool(self.scraper_config.options.get("skip_other", False))
        return [r for r in recs if not (skip_other and r.market_type == N.MARKET_OTHER and not r.is_boosted)]
