"""Scraper consolidat de Bet365 Espanya mitjançant l'API MoviOdds.

Excepció autoritzada exclusivament per a Bet365 (mai per substituir les altres sis cases):
- Límit absolut mensual: 500 crèdits gratuïts compartits.
- Aturada preventiva global: 480 crèdits consumits (`hard_limit=500`, `preventive_stop=480`).
- Comptador persistent a disc (`data/moviodds_quota.json`) amb escriptura atòmica,
  control del cost real en crèdits per petició i suport per `MOVIODDS_SHARED_CREDITS_USED`
  i `local_monthly_cap` de 500 crèdits quan l'API no exposa quota compartida restant.
- Validació estricta de frescor (heretada de `PreddiccionsLliga`): comprova
  `generated_at`, `polled_at`, `group_status[gid].stale`, `group_status[gid].polled_at`,
  `ts` de modificació en origen i desajust de rellotge (`future_clock_skew`).
- **Mai** utilitza quotes antigues de memòria cau com a oportunitats actuals.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from core import normalizer as N
from core.config import AppConfig, ScraperConfig, get_env_secret, worktree_path
from core.errors import BlockedError, ConfigError, NetworkError, ParseError, RateLimitedError
from core.http_client import fetch_httpx, new_httpx_client
from core.schemas import OddsRecord, OddsStatus, Phase, utcnow
from scrapers.base import BaseScraper

logger = logging.getLogger(__name__)

_MOVIODDS_URL = "https://moviodds.com/odds"
_MOVIODDS_USAGE_URL = "https://moviodds.com/usage"

_HARD_MONTHLY_LIMIT = 500
_PREVENTIVE_GLOBAL_STOP = 480
_DEFAULT_UNKNOWN_SHARED_LOCAL_CAP = 500   # Conservador si no es pot verificar el consum compartit

_QUOTA_LOCK = threading.Lock()


def _parse_iso_utc(raw: Any) -> Optional[datetime]:
    if not raw or not isinstance(raw, str):
        return None
    s = re_sub_ns(raw.strip())
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    except ValueError:
        return None


def re_sub_ns(s: str) -> str:
    """Trunca nanosegons (>6 dígits decimals) per compatibilitat Python <= 3.10/3.14."""
    dot = s.find(".")
    if dot == -1:
        return s
    end = dot + 1
    while end < len(s) and s[end].isdigit():
        end += 1
    frac = s[dot + 1 : end]
    if len(frac) > 6:
        return s[: dot + 1] + frac[:6] + s[end:]
    return s


class MoviOddsQuotaGuard:
    """Controlador persistent i conservador de la quota gratuïta mensual de MoviOdds."""

    def __init__(
        self,
        quota_path: Path,
        *,
        hard_limit: int = _HARD_MONTHLY_LIMIT,
        preventive_global_stop: int = _PREVENTIVE_GLOBAL_STOP,
        shared_used_offset: int = 0,
        local_monthly_cap: Optional[int] = None,
    ):
        self.quota_path = quota_path
        self.hard_limit = max(1, int(hard_limit))
        self.preventive_global_stop = min(max(1, int(preventive_global_stop)), self.hard_limit)
        self.shared_used_offset = max(0, int(shared_used_offset))
        self.local_monthly_cap = local_monthly_cap

    def _load_unlocked(self, now_utc: datetime) -> Dict[str, Any]:
        month = now_utc.strftime("%Y-%m")
        day = now_utc.strftime("%Y-%m-%d")
        raw: Dict[str, Any] = {}
        if self.quota_path.exists():
            try:
                raw = json.loads(self.quota_path.read_text(encoding="utf-8"))
            except Exception:
                raw = {}
        same_month = raw.get("month") == month
        local_used = int(raw.get("local_monthly_used", 0)) if same_month else 0
        daily_used = int(raw.get("local_daily_used", 0)) if (same_month and raw.get("day") == day) else 0
        api_reported_used = raw.get("api_reported_monthly_used") if same_month else None
        shared_offset = max(self.shared_used_offset, int(raw.get("shared_used_offset", 0)) if same_month else 0)
        return {
            "month": month,
            "day": day,
            "local_monthly_used": local_used,
            "local_daily_used": daily_used,
            "shared_used_offset": shared_offset,
            "api_reported_monthly_used": api_reported_used,
            "hard_monthly_limit": self.hard_limit,
            "preventive_global_stop": self.preventive_global_stop,
            "local_monthly_cap": self.local_monthly_cap,
            "exhausted_by_server": bool(raw.get("exhausted_by_server", False)) if same_month else False,
            "last_request_cost": raw.get("last_request_cost"),
            "updated_at": now_utc.isoformat(),
        }

    def _save_unlocked(self, data: Dict[str, Any]) -> None:
        self.quota_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.quota_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        tmp.replace(self.quota_path)

    def status(self, now_utc: Optional[datetime] = None) -> Dict[str, Any]:
        now = now_utc or utcnow()
        with _QUOTA_LOCK:
            q = self._load_unlocked(now)
            global_est = q["local_monthly_used"] + q["shared_used_offset"]
            if q["api_reported_monthly_used"] is not None:
                global_est = max(global_est, int(q["api_reported_monthly_used"]))
            q["estimated_global_used"] = global_est
            q["global_remaining_to_preventive_stop"] = max(0, self.preventive_global_stop - global_est)
            return q

    def can_spend(self, estimated_cost: int = 1, now_utc: Optional[datetime] = None) -> Tuple[bool, str]:
        now = now_utc or utcnow()
        with _QUOTA_LOCK:
            q = self._load_unlocked(now)
            if q["exhausted_by_server"]:
                return False, "quota marcada com esgotada pel servidor"
            global_est = q["local_monthly_used"] + q["shared_used_offset"]
            if q["api_reported_monthly_used"] is not None:
                global_est = max(global_est, int(q["api_reported_monthly_used"]))
            if global_est + estimated_cost > self.preventive_global_stop:
                return False, f"aturada preventiva assolida ({global_est}/{self.preventive_global_stop} global, límit {self.hard_limit})"
            # Si no podem verificar quota compartida amb l'API, apliquem el topall local conservador
            if q["api_reported_monthly_used"] is None:
                eff_local_cap = self.local_monthly_cap if self.local_monthly_cap is not None else _DEFAULT_UNKNOWN_SHARED_LOCAL_CAP
                if q["local_monthly_used"] + estimated_cost > eff_local_cap:
                    return False, (
                        f"límit local conservador assolit ({q['local_monthly_used']}/{eff_local_cap}) "
                        "sense visibilitat de la quota compartida de l'API"
                    )
            return True, "ok"

    def record_usage(
        self,
        *,
        cost: int = 1,
        api_reported_used: Optional[int] = None,
        exhausted_by_server: bool = False,
        now_utc: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        now = now_utc or utcnow()
        with _QUOTA_LOCK:
            q = self._load_unlocked(now)
            q["local_monthly_used"] += max(0, int(cost))
            q["local_daily_used"] += max(0, int(cost))
            q["last_request_cost"] = int(cost)
            if api_reported_used is not None:
                q["api_reported_monthly_used"] = int(api_reported_used)
            if exhausted_by_server:
                q["exhausted_by_server"] = True
            self._save_unlocked(q)
            return q


def _extract_credit_cost_and_usage(headers: Optional[Dict[str, str]], payload: Any) -> Tuple[int, Optional[int]]:
    """Intenta llegir cost real en crèdits i ús mensual des de capçaleres o JSON."""
    cost = 1
    used: Optional[int] = None
    if headers:
        lower = {k.lower(): v for k, v in headers.items()}
        for hk in ("x-credits-cost", "x-request-cost", "x-credit-cost"):
            if hk in lower and str(lower[hk]).isdigit():
                cost = max(1, int(lower[hk]))
                break
        for hk in ("x-credits-used", "x-quota-used", "x-monthly-used"):
            if hk in lower and str(lower[hk]).isdigit():
                used = int(lower[hk])
                break
    if isinstance(payload, dict):
        for pk in ("credits_cost", "request_cost", "cost"):
            if isinstance(payload.get(pk), int) and payload[pk] > 0:
                cost = int(payload[pk])
                break
        for pk in ("credits_used", "monthly_used", "quota_used"):
            if isinstance(payload.get(pk), int):
                used = int(payload[pk])
                break
    return cost, used


def _max_origin_age_seconds(kickoff_dt: Optional[datetime], now_utc: datetime) -> float:
    if kickoff_dt is None:
        return 72.0 * 3600.0
    h_to_ko = (kickoff_dt - now_utc).total_seconds() / 3600.0
    if h_to_ko > 24.0:
        return 72.0 * 3600.0
    if h_to_ko > 2.0:
        return 24.0 * 3600.0
    if h_to_ko >= 0.0:
        return 4.0 * 3600.0
    return 3600.0


def _match_team_side(label: str, home: str, away: str) -> Optional[str]:
    lbl = str(label or "").strip()
    if not lbl:
        return None
    ll, hl, al = lbl.lower(), home.strip().lower(), away.strip().lower()
    if ll == hl or ll in ("home", "1", "local"):
        return N.SEL_HOME
    if ll == al or ll in ("away", "2", "visitante"):
        return N.SEL_AWAY
    cl, ch, ca = N.clean_team_name(lbl), N.clean_team_name(home), N.clean_team_name(away)
    if cl and ch and cl == ch and ch != ca:
        return N.SEL_HOME
    if cl and ca and cl == ca and ch != ca:
        return N.SEL_AWAY
    sh = N.token_sort_ratio(cl or ll, ch or hl)
    sa = N.token_sort_ratio(cl or ll, ca or al)
    best = max(sh, sa)
    diff = abs(sh - sa)
    if best < 65 or (best < 85 and diff < 10) or diff == 0:
        return None
    return N.SEL_HOME if sh > sa else N.SEL_AWAY


# Perfil de grups de Lofish. groups="all" recupera el feed complet.
_LOFISH_GROUPS = (
    "40,4001,1579,10208,10114,10257,10111,10206,50433,981,10202,10143,50139,10150,"
    "10127,10164,10235,10236,10233,10165,10166,10542,10242,938,50138,178002,50137,50265,"
    "178004,10538,50136,50266,10209,10544,50424,50432,50528,50532,50527,50530,1453,928,"
    "180968,180979,181285,181286,181335,181137,181148,181159,180013,181204,181446,181447,181448,181449,"
    "182003,182004,182005,182006,182007,182008,182009,83,130104,130107,130066,130108,130364"
)


_BK_PLAYER_PROP_GROUPS: Dict[str, str] = {
    "181446": "points",
    "181447": "assists",
    "181448": "rebounds",
    "181449": "threes",
    "182003": "pra",
    "182004": "pr",
    "182005": "pa",
    "182006": "ra",
    "182007": "stocks",
    "182008": "blocks",
    "182009": "steals",
}


class Bet365Scraper(BaseScraper):
    key = "bet365"
    name = "Bet365 Espanya (via MoviOdds)"
    version = "1.0"
    allow_empty_cycle = True

    def __init__(self, app_config: AppConfig, scraper_config: ScraperConfig):
        super().__init__(app_config, scraper_config)
        self._last_bytes_transferred = 0
        self.last_reservation_mono: Optional[float] = None
        opts = scraper_config.options
        shared_env = get_env_secret("MOVIODDS_SHARED_CREDITS_USED")
        shared_offset = int(shared_env) if (shared_env and shared_env.isdigit()) else int(opts.get("shared_credits_used", 0))
        hard_env = get_env_secret("MOVIODDS_HARD_MONTHLY_LIMIT")
        hard_limit = (
            int(hard_env)
            if (hard_env and str(hard_env).isdigit())
            else int(opts.get("hard_monthly_limit", _HARD_MONTHLY_LIMIT))
        )
        stop_env = get_env_secret("MOVIODDS_PREVENTIVE_STOP")
        default_stop = _PREVENTIVE_GLOBAL_STOP if hard_limit == _HARD_MONTHLY_LIMIT else max(1, int(hard_limit * 0.96))
        preventive_stop = (
            int(stop_env)
            if (stop_env and str(stop_env).isdigit())
            else int(opts.get("preventive_global_stop", default_stop))
        )
        local_cap_env = get_env_secret("MOVIODDS_LOCAL_MONTHLY_CAP")
        local_cap_raw = opts.get("local_monthly_cap")
        if local_cap_env and str(local_cap_env).isdigit():
            local_cap = int(local_cap_env)
        else:
            local_cap = int(local_cap_raw) if local_cap_raw is not None else _DEFAULT_UNKNOWN_SHARED_LOCAL_CAP
        quota_file = worktree_path(str(opts.get("quota_path", "data/moviodds_quota.json")))
        self.quota = MoviOddsQuotaGuard(
            quota_file,
            hard_limit=hard_limit,
            preventive_global_stop=preventive_stop,
            shared_used_offset=shared_offset,
            local_monthly_cap=local_cap,
        )

    def _resolve_freshness(
        self,
        q: Dict[str, Any],
        match: Dict[str, Any],
        *,
        now_utc: datetime,
        max_poll_age_s: float,
        max_origin_age_s: float,
        max_future_skew_s: float = 300.0,
    ) -> Tuple[bool, Optional[datetime], Optional[datetime]]:
        """Avalua frescor real sense usar dades caducades ni futures incoherents.

        Retorna (is_fresh, captured_at_dt, source_updated_at_dt).
        """
        if q.get("suspended") is True:
            return False, None, None

        group_status = match.get("group_status") or {}
        gid = str(q.get("group_id") or "")
        mid = str(q.get("market_id") or "")
        gst = group_status.get(gid) or group_status.get(mid) or {}
        if isinstance(gst, dict) and gst.get("stale") is True:
            return False, None, None
        if isinstance(gst, dict) and gst.get("suspended") is True:
            return False, None, None

        polled_str = (gst.get("polled_at") if isinstance(gst, dict) else None) or match.get("polled_at")
        polled_dt = _parse_iso_utc(polled_str)
        if polled_dt is not None:
            poll_age = (now_utc - polled_dt).total_seconds()
            if poll_age < -max_future_skew_s or poll_age > max_poll_age_s:
                return False, polled_dt, None

        ts_dt = _parse_iso_utc(q.get("ts"))
        if ts_dt is not None:
            orig_age = (now_utc - ts_dt).total_seconds()
            if orig_age < -max_future_skew_s or orig_age > max_origin_age_s:
                return False, polled_dt or now_utc, ts_dt

        return (polled_dt is not None or ts_dt is not None), (polled_dt or ts_dt), ts_dt

    @staticmethod
    def _classify_team_ou(
        q: Dict[str, Any],
        home: str,
        away: str,
        base_variant: str,
        line_clean: Optional[str],
        *,
        period: str = "ft",
    ) -> Optional[Tuple[str, str, Optional[str], Optional[str], Optional[str], bool, Optional[str]]]:
        lbl = str(q.get("label") or "").strip()
        side_raw = str(q.get("side") or "").strip()
        n2_raw = str(q.get("n2") or "").strip()
        side_low = side_raw.lower()

        if n2_raw and side_low in ("over", "o", "más", "mas", "under", "u", "menos"):
            sel_ou = N.SEL_OVER if side_low in ("over", "o", "más", "mas") else N.SEL_UNDER
            eff_line = line_clean or N.extract_line(lbl)
            side_team = _match_team_side(n2_raw, home, away)
            if eff_line and side_team in (N.SEL_HOME, N.SEL_AWAY):
                sfx = "home" if side_team == N.SEL_HOME else "away"
                return N.MARKET_OVER_UNDER, sel_ou, period, eff_line, f"{base_variant}_{sfx}", False, None
            return None

        combined = f"{side_raw} {lbl}".strip()
        low = combined.lower()
        if "over" in low or "más" in low or "mas " in low:
            sel_ou = N.SEL_OVER
        elif "under" in low or "menos" in low:
            sel_ou = N.SEL_UNDER
        else:
            return None
        eff_line = line_clean or N.extract_line(combined)
        if not eff_line:
            return None
        team_part = re.sub(r"\b(?:over|under|o|u|más|mas|menos)\b", " ", combined, flags=re.IGNORECASE)
        team_part = re.sub(r"[+-]?\d+(?:\.\d+)?", " ", team_part).strip()
        side_team = _match_team_side(team_part, home, away)
        if side_team == N.SEL_HOME:
            return N.MARKET_OVER_UNDER, sel_ou, period, eff_line, f"{base_variant}_home", False, None
        if side_team == N.SEL_AWAY:
            return N.MARKET_OVER_UNDER, sel_ou, period, eff_line, f"{base_variant}_away", False, None
        return None

    @staticmethod
    def _classify_quote(
        q: Dict[str, Any],
        sport: str,
        home: str,
        away: str,
        *,
        bo3_total_sets: bool = False,
    ) -> Tuple[str, str, Optional[str], Optional[str], Optional[str], bool, Optional[str]]:
        """Retorna (market_type, selection, period, line, variant, is_boosted, settlement_rule)."""
        gid = str(q.get("group_id") or "").strip()
        mid = str(q.get("market_id") or "").strip()
        gname = str(q.get("group_name") or "").strip()
        lbl = str(q.get("label") or "").strip()
        side_raw = str(q.get("side") or "").strip()
        line_raw = q.get("handicap") if q.get("handicap") is not None else q.get("line")
        line_clean = N.canonical_line(line_raw)
        if line_clean is None and lbl:
            m_lbl = re.search(r"([+-]\d+(?:\.\d+)?)$", lbl)
            if m_lbl:
                line_clean = N.canonical_line(m_lbl.group(1))

        if sport == "soccer":
            if gid in ("40", "4001", "1579", "10208") or mid in ("40", "4001", "1579", "10208"):
                is_boost = gid == "4001" or mid == "4001"
                period = "1h" if (gid == "1579" or mid == "1579") else ("2h" if (gid == "10208" or mid == "10208") else "ft")
                rule = ("bet365_no_2up" if is_boost else "bet365_2up") if period == "ft" else None
                n2_s = str(q.get("n2") or "").strip().upper()
                if lbl.lower() in ("draw", "x", "empate") or n2_s == "X":
                    sel = N.SEL_DRAW
                elif n2_s == "1":
                    sel = N.SEL_HOME
                elif n2_s == "2":
                    sel = N.SEL_AWAY
                else:
                    sel = _match_team_side(lbl, home, away) or lbl
                return N.MARKET_1X2, sel, period, None, None, is_boost, rule

            if gid in ("10114", "10257") or mid in ("10114", "10257"):
                period = "1h" if (gid == "10257" or mid == "10257") else "ft"
                dc_sel = N.canonical_selection(str(q.get("n2") or ""), N.MARKET_DOUBLE_CHANCE)
                if dc_sel in ("HOME_OR_DRAW", "HOME_OR_AWAY", "DRAW_OR_AWAY"):
                    return N.MARKET_DOUBLE_CHANCE, dc_sel, period, None, None, False, None

            if gid in ("10111", "10206", "50433"):
                sel_oe = N.canonical_selection(lbl or side_raw, N.MARKET_ODD_EVEN)
                if sel_oe in ("ODD", "EVEN"):
                    per_oe = "1h" if gid == "10206" else ("2h" if gid == "50433" else "ft")
                    return N.MARKET_ODD_EVEN, sel_oe, per_oe, None, "goals", False, None

            if gid in ("981", "10202", "10143", "50139", "10538", "50136", "50266", "10209", "10164", "10235", "10233", "10166", "10542", "50528", "50527"):
                sel = N.canonical_selection(side_raw or lbl, N.MARKET_OVER_UNDER)
                if sel in (N.SEL_OVER, N.SEL_UNDER) and line_clean:
                    period = "1h" if gid in ("10538", "50136", "50266", "10233") else ("2h" if gid == "10209" else "ft")
                    variant = (
                        "corners" if gid in ("10164", "10235", "10233")
                        else ("cards" if gid in ("10166", "10542")
                              else ("shots" if gid == "50528" else ("shots_on_target" if gid == "50527" else "goals")))
                    )
                    return N.MARKET_OVER_UNDER, sel, period, line_clean, variant, False, None

            if gid in ("10127", "10236", "10242", "50532", "50530"):
                base_v = {
                    "10127": "goals",
                    "10236": "corners",
                    "10242": "cards",
                    "50532": "shots",
                    "50530": "shots_on_target",
                }[gid]
                team_ou = Bet365Scraper._classify_team_ou(q, home, away, base_v, line_clean)
                if team_ou is not None:
                    return team_ou

            if gid in ("10150", "50424", "50432"):
                sel = N.canonical_selection(lbl or side_raw, N.MARKET_BTTS)
                if sel in (N.SEL_YES, N.SEL_NO):
                    period = "1h" if gid == "50424" else ("2h" if gid == "50432" else "ft")
                    return N.MARKET_BTTS, sel, period, None, None, False, None

            if gid in ("938", "50138", "178002", "50137", "50265", "178004", "10165") and line_clean:
                sel = _match_team_side(side_raw or lbl, home, away)
                if sel in (N.SEL_HOME, N.SEL_AWAY):
                    variant = "corners" if gid == "10165" else "goals"
                    period = "1h" if gid in ("50137", "50265", "178004") else "ft"
                    h_line = N.canonical_line(line_clean, negate=(sel == N.SEL_AWAY)) or line_clean
                    return N.MARKET_HANDICAP, sel, period, h_line, variant, False, None

            if gid == "10544":
                sel = _match_team_side(lbl or side_raw, home, away)
                if sel in (N.SEL_HOME, N.SEL_AWAY):
                    return N.MARKET_MONEYLINE, sel, "ft", None, "dnb", False, None

        if sport == "basketball":
            l_tag = str(q.get("line") or "").strip().lower()
            if gid == "960" or (gid in ("1453", "1454") and l_tag == "to win"):
                sel = _match_team_side(side_raw or lbl, home, away)
                if sel in (N.SEL_HOME, N.SEL_AWAY):
                    return N.MARKET_MONEYLINE, sel, "ft", None, "incl_ot", False, None
            if gid in ("180979", "180988", "181286", "181148") or (gid in ("1453", "1454") and l_tag == "total"):
                sel = N.canonical_selection(side_raw or lbl, N.MARKET_OVER_UNDER)
                if sel in (N.SEL_OVER, N.SEL_UNDER) and line_clean:
                    per_bk = "1h" if gid == "181148" else "ft"
                    return N.MARKET_OVER_UNDER, sel, per_bk, line_clean, "points", False, None
            if gid in ("180968", "180972", "181285", "181137") or (gid in ("1453", "1454") and l_tag == "line"):
                sel = _match_team_side(side_raw or lbl, home, away)
                if sel in (N.SEL_HOME, N.SEL_AWAY) and line_clean:
                    per_bk = "1h" if gid == "181137" else "ft"
                    h_line = N.canonical_line(line_clean, negate=(sel == N.SEL_AWAY)) or line_clean
                    return N.MARKET_HANDICAP, sel, per_bk, h_line, "points", False, None
            if gid in ("181335", "181005", "181159", "181160"):
                per_t = "1h" if gid in ("181159", "181160") else "ft"
                team_ou = Bet365Scraper._classify_team_ou(q, home, away, "points", line_clean, period=per_t)
                if team_ou is not None:
                    return team_ou
            if gid in ("180013", "181204"):
                sel_oe = N.canonical_selection(lbl or side_raw, N.MARKET_ODD_EVEN)
                if sel_oe in ("ODD", "EVEN"):
                    return N.MARKET_ODD_EVEN, sel_oe, ("1h" if gid == "181204" else "ft"), None, "points", False, None
            if gid == "928":
                if l_tag == "to win" or mid == "180019":
                    sel_w = _match_team_side(side_raw or lbl, home, away)
                    if sel_w in (N.SEL_HOME, N.SEL_AWAY):
                        return N.MARKET_MONEYLINE, sel_w, "1h", None, "dnb", False, None
                sel_ou = N.canonical_selection(side_raw or lbl, N.MARKET_OVER_UNDER)
                if sel_ou in (N.SEL_OVER, N.SEL_UNDER) and line_clean:
                    return N.MARKET_OVER_UNDER, sel_ou, "1h", line_clean, "points", False, None
                sel_t = _match_team_side(side_raw or lbl, home, away)
                if sel_t in (N.SEL_HOME, N.SEL_AWAY) and line_clean:
                    h_line = N.canonical_line(line_clean, negate=(sel_t == N.SEL_AWAY)) or line_clean
                    return N.MARKET_HANDICAP, sel_t, "1h", h_line, "points", False, None
            if gid in _BK_PLAYER_PROP_GROUPS:
                player = str(q.get("line") or "").strip()
                try:
                    t_val = float(side_raw)
                except ValueError:
                    t_val = -1.0
                if player and t_val >= 1.0:
                    p_line = N.canonical_line(t_val - 0.5)
                    if p_line:
                        return N.MARKET_PLAYER_PROP, f"{player}|{N.SEL_OVER}", "ft", p_line, _BK_PLAYER_PROP_GROUPS[gid], False, None

        if sport == "tennis":
            if gid in ("83", "130066"):
                sel = _match_team_side(lbl or side_raw, home, away)
                if sel in (N.SEL_HOME, N.SEL_AWAY):
                    period = "set_1" if gid == "130066" else "ft"
                    return N.MARKET_MONEYLINE, sel, period, None, None, False, None
            if gid in ("130107", "130108"):
                sel = N.canonical_selection(side_raw or lbl, N.MARKET_OVER_UNDER)
                if sel in (N.SEL_OVER, N.SEL_UNDER) and line_clean:
                    period = "set_1" if gid == "130108" else "ft"
                    return N.MARKET_OVER_UNDER, sel, period, line_clean, "games", False, None
            if gid == "130364" and bo3_total_sets:
                ll = lbl.lower()
                if ll == "2 sets":
                    return N.MARKET_OVER_UNDER, N.SEL_UNDER, "ft", "2.5", "sets", False, None
                if ll == "3 sets":
                    return N.MARKET_OVER_UNDER, N.SEL_OVER, "ft", "2.5", "sets", False, None
            if gid == "130104" and line_clean:
                sel = _match_team_side(side_raw or lbl, home, away)
                if sel in (N.SEL_HOME, N.SEL_AWAY):
                    h_line = N.canonical_line(line_clean, negate=(sel == N.SEL_AWAY)) or line_clean
                    return N.MARKET_HANDICAP, sel, "ft", h_line, "games", False, None

        # Fallback lossless -> MARKET_OTHER
        sel_other = f"{side_raw} {lbl}".strip() or str(q.get("sel_id") or "unknown")
        gslug = re.sub(r"[^a-z0-9]+", "_", gname.lower()).strip("_")[:28] or gid or mid
        return N.MARKET_OTHER, sel_other, None, line_clean, f"b365_{gid or mid}:{gslug}", False, None

    def parse_feed(
        self,
        payload: Dict[str, Any],
        *,
        now_utc: Optional[datetime] = None,
        raw_ref: Optional[str] = None,
        strict_freshness: bool = False,
    ) -> List[OddsRecord]:
        """Parseja una resposta completa de MoviOdds validant frescor real de cada quota."""
        if not isinstance(payload, dict) or not isinstance(payload.get("matches"), list):
            raise ParseError("Bet365/MoviOdds payload sense llista 'matches'")

        now = now_utc or utcnow()
        opts = self.scraper_config.options
        max_poll_age_s = float(opts.get("max_poll_age_seconds", 480.0))
        max_feed_age_s = float(opts.get("max_feed_age_seconds", 300.0))
        include_live = bool(opts.get("include_live", False))
        allowed_sports = set(opts["sports"]) if opts.get("sports") else None

        gen_dt = _parse_iso_utc(payload.get("generated_at") or payload.get("server_time"))
        if gen_dt is not None:
            feed_age = (now - gen_dt).total_seconds()
            if feed_age > max_feed_age_s or feed_age < -300.0:
                if strict_freshness:
                    raise ParseError(f"MoviOdds: feed fora de la finestra de frescor ({feed_age:.1f}s)")
                logger.warning("Bet365/MoviOdds feed descartat per frescor (age=%.1fs)", feed_age)
                return []

        records: List[OddsRecord] = []
        for m in payload["matches"]:
            if not isinstance(m, dict) or (strict_freshness and not isinstance(m.get("quotes"), list)):
                if strict_freshness:
                    raise ParseError("MoviOdds: esdeveniment amb estructura de quotes invàlida")
                continue
            sport = str(m.get("sport") or "unknown").lower()
            if allowed_sports is not None and sport not in allowed_sports:
                continue
            is_live = bool(m.get("in_play"))
            if is_live and not include_live:
                continue
            phase = Phase.LIVE if is_live else Phase.PREMATCH
            ev_id = str(m.get("id") or "")
            home = str(m.get("home") or "").strip()
            away = str(m.get("away") or "").strip()
            if not ev_id or not home or not away:
                continue

            kickoff_dt = _parse_iso_utc(m.get("kickoff_utc"))
            max_orig_age_s = _max_origin_age_seconds(kickoff_dt, now)
            league = str(m.get("league") or "").strip() or None
            ev_url = f"https://www.bet365.es/#/AS/B1/" if sport == "soccer" else "https://www.bet365.es/"

            seen_sel: Set[Tuple[str, str, str]] = set()
            quotes_raw = m.get("quotes") or []
            set_130364 = {
                str(q.get("label") or "").strip().lower()
                for q in quotes_raw
                if isinstance(q, dict) and str(q.get("group_id") or "") == "130364"
            } if sport == "tennis" else set()
            bo3_total_sets = set_130364 == {"2 sets", "3 sets"}

            for q in quotes_raw:
                if not isinstance(q, dict):
                    continue
                is_fresh, cap_dt, src_dt = self._resolve_freshness(
                    q, m, now_utc=now, max_poll_age_s=max_poll_age_s, max_origin_age_s=max_orig_age_s
                )
                if not is_fresh:
                    continue
                try:
                    dec = float(q.get("odds_dec"))
                except (TypeError, ValueError):
                    continue
                if not math.isfinite(dec) or dec <= 1.01:
                    continue
                if not math.isfinite(dec * 100):
                    continue
                dec = math.floor(dec * 100 + 1e-9) / 100
                if dec <= 1.01:
                    continue

                mtype, sel, mperiod, mline, mvariant, is_boost, rule = self._classify_quote(q, sport, home, away, bo3_total_sets=bo3_total_sets)
                if opts.get("skip_other", False) and mtype == N.MARKET_OTHER:
                    continue
                rec = OddsRecord(
                    bookmaker=self.key,
                    sport=sport,
                    market_type=mtype,
                    selection=sel,
                    decimal_odds=dec,
                    odds_status=OddsStatus.ACTIVE,
                    event_id=ev_id,
                    market_id=str(q.get("market_id") or q.get("group_id") or ""),
                    selection_id=str(q.get("sel_id") or ""),
                    competition=league,
                    participants=(home, away),
                    start_time_utc=kickoff_dt,
                    phase=phase,
                    market_period=mperiod,
                    market_line=mline,
                    market_variant=mvariant,
                    captured_at=cap_dt,
                    source_updated_at=src_dt,
                    event_url=ev_url,
                    raw_ref=raw_ref,
                    scraper_version=self.version,
                    is_boosted=is_boost,
                    boost_label="Bet365 Cuota Mejorada 1X2 (sin 2 goles de ventaja)" if is_boost else None,
                    settlement_rule=rule,
                )
                dk = (ev_id, rec.compatibility_key, rec.selection)
                if dk in seen_sel:
                    if mtype == N.MARKET_OTHER:
                        rec = OddsRecord(
                            bookmaker=rec.bookmaker,
                            sport=rec.sport,
                            market_type=rec.market_type,
                            selection=f"{rec.selection}#{rec.selection_id}",
                            decimal_odds=rec.decimal_odds,
                            odds_status=rec.odds_status,
                            event_id=rec.event_id,
                            market_id=rec.market_id,
                            selection_id=rec.selection_id,
                            competition=rec.competition,
                            participants=rec.participants,
                            start_time_utc=rec.start_time_utc,
                            phase=rec.phase,
                            market_period=rec.market_period,
                            market_line=rec.market_line,
                            market_variant=rec.market_variant,
                            captured_at=rec.captured_at,
                            source_updated_at=rec.source_updated_at,
                            event_url=rec.event_url,
                            raw_ref=rec.raw_ref,
                            scraper_version=rec.scraper_version,
                            is_boosted=rec.is_boosted,
                            boost_label=rec.boost_label,
                            settlement_rule=rec.settlement_rule,
                        )
                    else:
                        continue
                if not rec.validation_problems():
                    seen_sel.add((ev_id, rec.compatibility_key, rec.selection))
                    records.append(rec)
        return records

    def _supabase_quota_rpc(self, fn_name: str, payload: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
        """Crida opcional als RPCs centralitzats de quota a Supabase (sense bloquejar si no configurat)."""
        sb_url = (get_env_secret("SUPABASE_URL") or "").rstrip("/")
        sb_pk = get_env_secret("SUPABASE_PUBLISHABLE_KEY") or get_env_secret("SUPABASE_ANON_KEY") or ""
        sb_em = get_env_secret("SUPABASE_AGENT_EMAIL") or ""
        sb_pw = get_env_secret("SUPABASE_AGENT_PASSWORD") or ""
        if not (sb_url and sb_pk and sb_em and sb_pw):
            return None
        try:
            with new_httpx_client(timeout=8.0) as client:
                ar = client.post(
                    f"{sb_url}/auth/v1/token?grant_type=password",
                    headers={"apikey": sb_pk, "Content-Type": "application/json"},
                    json={"email": sb_em, "password": sb_pw},
                )
                if ar.status_code != 200:
                    return None
                jwt = ar.json().get("access_token")
                if not jwt:
                    return None
                rr = client.post(
                    f"{sb_url}/rest/v1/rpc/{fn_name}",
                    headers={
                        "apikey": sb_pk,
                        "Authorization": f"Bearer {jwt}",
                        "Content-Type": "application/json",
                    },
                    json=payload or {},
                )
                if rr.status_code == 200 and rr.content:
                    data = rr.json()
                    return data if isinstance(data, dict) else None
        except Exception as exc:
            logger.debug("MoviOdds quota RPC %s no disponible: %s", fn_name, exc)
        return None

    def fetch(self) -> List[OddsRecord]:
        self._last_bytes_transferred = 0
        api_key = get_env_secret("MOVIODDS_API_KEY")
        if not api_key:
            raise ConfigError("MOVIODDS_API_KEY absent de l'entorn o .env")

        allowed, reason = self.quota.can_spend(estimated_cost=1)
        if not allowed:
            raise RateLimitedError(f"Bet365/MoviOdds aturat per quota: {reason}")

        reservation = self._supabase_quota_rpc("reserve_moviodds_credit", {"p_estimated_cost": 1})
        if not reservation or not reservation.get("allowed") or reservation.get("interval_seconds") != 600:
            reason = (reservation or {}).get("reason", "reserva global de deu minuts no confirmada")
            raise RateLimitedError(f"Bet365/MoviOdds: {reason}")
        reserved = int(reservation["reserved_cost"])
        if reserved < 1:
            raise RateLimitedError("MoviOdds: cost de reserva invàlid")
        self.last_reservation_mono = time.monotonic()
        allowed, reason = self.quota.can_spend(estimated_cost=reserved)
        if not allowed:
            self._supabase_quota_rpc("reconcile_moviodds_credit", {"p_reserved_cost": reserved, "p_actual_cost": 0})
            raise RateLimitedError(reason)

        opts = self.scraper_config.options
        params: Dict[str, Any] = {"sport": str(opts.get("moviodds_sport", "all"))}
        groups = opts.get("groups")
        if groups == "lofish":
            params["groups"] = _LOFISH_GROUPS
        elif groups and groups != "all":
            params["groups"] = ",".join(map(str, groups)) if isinstance(groups, list) else str(groups)

        headers = {"X-API-Key": api_key, "Accept": "application/json", "Accept-Encoding": "gzip"}
        with new_httpx_client(headers=headers, timeout=30.0) as client:
            res = fetch_httpx(client, "GET", _MOVIODDS_URL, params=params)
        self._last_bytes_transferred += res.bytes_transferred or 0

        # Una resposta perduda o il·legible pot haver consumit crèdits.
        payload = None
        if res.status == 200 and not res.error:
            try:
                payload = json.loads(res.text)
            except (ValueError, TypeError):
                pass
        cost, reported_used = _extract_credit_cost_and_usage(dict(res.headers or {}), payload)
        if payload is None:
            cost = max(reserved, cost)
        exhausted = res.status in (402, 403)
        self.quota.record_usage(cost=cost, api_reported_used=reported_used, exhausted_by_server=exhausted)
        self._supabase_quota_rpc(
            "reconcile_moviodds_credit",
            {"p_reserved_cost": reserved, "p_actual_cost": cost,
             "p_api_reported_used": reported_used, "p_exhausted": exhausted},
        )
        if res.status in (401, 403):
            raise BlockedError(f"MoviOdds accés denegat (HTTP {res.status})")
        if res.status in (402, 429):
            exc = RateLimitedError(f"MoviOdds límit/quota esgotada (HTTP {res.status})")
            exc.retry_after = res.retry_after
            raise exc
        if res.error or res.status != 200:
            raise NetworkError(f"MoviOdds error HTTP {res.status} ({res.error})")
        if payload is None:
            raise ParseError("MoviOdds JSON invàlid")
        raw_ref = hashlib.sha256(res.text.encode("utf-8")).hexdigest()
        return self.parse_feed(payload, raw_ref=raw_ref, strict_freshness=True)
