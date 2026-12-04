"""Scraper consolidat de Betway Espanya (betway.es).

Implementació híbrida:
- Transport: `requests` (compatible amb tots els tests existents i `Retry-After`)
  llegint el flux RSC de Next.js (`self.__next_f.push(...)`).
- Cobertura: descoberta dinàmica d'esports i grups des de `/es/es/sports` i
  `/cat/{sport}/calendar` + `/grp/...` (prematch + live).
- Diferencia estrictament les variants promocionals (`1up`, `2up`, protecció de
  temps de descompte) amb `settlement_rule` propi, i extrau `Super Cuotas` de
  `/hub/betway-boosts` amb `is_boosted=True` sense barrejar-les amb mercats estàndard.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from dataclasses import replace
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

from core import normalizer as N
from core.backoff import run_with_retries
from core.config import AppConfig, ScraperConfig
from core.errors import BlockedError, NetworkError, ParseError, RateLimitedError, RequestTimeout
from core.http_client import fetch_text, new_session
from core.supercuota_parser import parse_supercuota_event_and_sport, parse_supercuota_market
from core.schemas import OddsRecord, OddsStatus, Phase, utcnow
from scrapers.base import BaseScraper, EventOddsSnapshot

logger = logging.getLogger(__name__)

# Mercat de resultat estàndard. Les variants promocionals (win-draw-win-1up,
# -2up, -with-injury-time-protection...) tenen altres normes de liquidació.
MAIN_MARKET_CNAME = "win-draw-win"

_PUSH_PREFIX = "self.__next_f.push("
_SCRIPT_RE = re.compile(r"<script([^>]*)>(.*?)</script>", re.DOTALL)
_JSON = json.JSONDecoder()
_BASE_SPORTS = "https://betway.es/es/es/sports"
_BOOSTS_URL = f"{_BASE_SPORTS}/hub/betway-boosts"
_CAT_PATH_RE = re.compile(r"/sports/cat/([a-z0-9-]+)")
_GRP_PATH_RE = re.compile(r"/sports/grp/([a-z0-9-]+/[a-z0-9-]+/[a-z0-9-]+)")

_DEFAULT_CATS = (
    "soccer", "basketball", "tennis", "ice-hockey", "handball", "volleyball",
    "table-tennis", "darts", "snooker", "baseball", "american-football", "rugby-union",
)

# gzip i deflate els descomprimeix qualsevol client; amb "br" el text depèn
# d'una dependència opcional (brotli) que pot faltar a ARM64.
_HEADERS = {"Accept-Encoding": "gzip, deflate"}


def extract_rsc_chunks(html: str) -> List[str]:
    """Desescapa els fragments de text del flux RSC de Next.js."""
    chunks: List[str] = []
    for _, body in _SCRIPT_RE.findall(html):
        pos = 0
        while True:
            start = body.find(_PUSH_PREFIX, pos)
            if start == -1:
                break
            try:
                value, end = _JSON.raw_decode(body, start + len(_PUSH_PREFIX))
            except json.JSONDecodeError:
                break
            pos = end
            if isinstance(value, list) and len(value) == 2 and isinstance(value[1], str):
                chunks.append(value[1])
    return chunks


def _first_under(obj: Any, key: str) -> Optional[Any]:
    if isinstance(obj, dict):
        if key in obj:
            return obj[key]
        for value in obj.values():
            found = _first_under(value, key)
            if found is not None:
                return found
    elif isinstance(obj, list):
        for item in obj:
            found = _first_under(item, key)
            if found is not None:
                return found
    return None


def _all_match_emos(obj: Any, found: Optional[List[Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
    if found is None:
        found = []
    if isinstance(obj, dict):
        if (
            isinstance(obj.get("events"), dict)
            and isinstance(obj.get("markets"), dict)
            and isinstance(obj.get("outcomes"), dict)
        ):
            found.append(obj)
        else:
            for v in obj.values():
                _all_match_emos(v, found)
    elif isinstance(obj, list):
        for it in obj:
            _all_match_emos(it, found)
    return found


def find_match_emos(html: str) -> Dict[str, Any]:
    """Extreu el bloc `matchEmos` (events, markets, outcomes) del flux RSC.

    Retorna `{}` si el bloc hi és però no porta cap esdeveniment. Llença
    ParseError si no hi és: la resposta no és la pàgina esperada.
    """
    for chunk in extract_rsc_chunks(html):
        if "matchEmos" not in chunk:
            continue
        for line in chunk.split("\n"):
            if "matchEmos" not in line:
                continue
            colon = line.find(":")
            if colon == -1:
                continue
            try:
                payload = json.loads(line[colon + 1:])
            except json.JSONDecodeError:
                continue
            found = _first_under(payload, "matchEmos")
            if isinstance(found, list):
                if found and not isinstance(found[0], dict):
                    raise ParseError("matchEmos amb un bloc invàlid")
                return found[0] if found else {}
    raise ParseError("matchEmos absent del flux RSC: canvi de format o bloqueig silenciós")


def find_all_event_blocks(html: str) -> List[Dict[str, Any]]:
    """Extreu tots els blocs `{events, markets, outcomes}` presents al flux RSC."""
    blocks: List[Dict[str, Any]] = []
    for chunk in extract_rsc_chunks(html):
        if '"events":' not in chunk or '"outcomes":' not in chunk:
            continue
        for line in chunk.split("\n"):
            if '"events":' in line and '"outcomes":' in line and ":" in line:
                try:
                    payload = json.loads(line[line.find(":") + 1:])
                    blocks.extend(_all_match_emos(payload))
                except json.JSONDecodeError:
                    continue
    return blocks


def _iso_to_utc(value: Any) -> Optional[datetime]:
    """Marca ISO 8601 de Betway ('2026-11-27T20:00:00.000Z') a datetime UTC."""
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return parsed.astimezone(timezone.utc) if parsed.tzinfo else None


def _parse_teams(name: str) -> Optional[Tuple[str, str]]:
    if " @ " in name:
        away, home = name.split(" @ ", 1)
        return home.strip(), away.strip()
    parts = [p.strip() for p in name.split(" - ") if p.strip()]
    if len(parts) == 2:
        return parts[0], parts[1]
    return None


class BetwayScraper(BaseScraper):
    key = "betway"
    name = "Betway Espanya"
    version = "3.0"

    def __init__(self, app_config: AppConfig, scraper_config: ScraperConfig):
        super().__init__(app_config, scraper_config)
        self._session = new_session()
        self._last_bytes_transferred = 0
        self._verify_cal_cache: Dict[str, Tuple[float, EventOddsSnapshot]] = {}

    # ---------------------------------------------------------------- transport

    def _fetch_html(self, url: str) -> str:
        http_cfg = self.config.http

        def attempt() -> str:
            result = fetch_text(self._session, url, timeout=http_cfg.timeout_seconds, headers=_HEADERS)
            self._last_bytes_transferred += result.bytes_transferred or 0
            if result.error == "blocked":
                raise BlockedError(f"Betway ha denegat l'accés (bloqueig explícit) a {url}")
            if result.error == "rate_limited":
                exc = RateLimitedError(f"rate limit a {url}")
                exc.retry_after = result.retry_after
                raise exc
            if result.error == "timeout":
                raise RequestTimeout(f"timeout a {url}")
            if result.error is not None:
                raise NetworkError(f"{result.error} a {url}")
            return result.text

        return run_with_retries(
            attempt,
            max_attempts=http_cfg.max_attempts,
            base=http_cfg.backoff_base_seconds,
            max_backoff=http_cfg.backoff_max_seconds,
            on_retry=lambda attempt, msg, wait: logger.warning(
                "Betway retry %d: %s (esperant %.1fs)", attempt, msg, wait
            ),
        )

    # ------------------------------------------------------------------ parsing

    @staticmethod
    def _classify_market(
        market: Dict[str, Any],
        sport: str,
        outcome: Dict[str, Any],
        *,
        include_promo_variants: bool = False,
        is_boost_hub: bool = False,
    ) -> Optional[Tuple[str, str, Optional[str], Optional[str], Optional[str], Optional[str]]]:
        """Retorna (market_type, selection, period, line, variant, settlement_rule) o None si descartat."""
        cname = str(market.get("marketCName") or "").strip().lower()
        name_obj = outcome.get("name") or {}
        coupon = str((name_obj.get("coupon") if isinstance(name_obj, dict) else name_obj) or "").strip()
        coupon_low = coupon.lower()

        if is_boost_hub:
            return (
                N.MARKET_OTHER,
                coupon or f"outcome_{outcome.get('id')}",
                "ft",
                None,
                f"betway_boost:{cname or 'promo'}",
                "betway_super_cuota",
            )

        # Variants promocionals de futbol: si no es demanen explícitament, es descarten
        # (garanteix compatibilitat estricta amb 1X2 estricte).
        if cname != MAIN_MARKET_CNAME and cname.startswith("win-draw-win"):
            if not include_promo_variants:
                return None
            sel = N.canonical_selection(coupon_low, N.MARKET_1X2)
            if sel not in (N.SEL_HOME, N.SEL_DRAW, N.SEL_AWAY):
                return None
            return N.MARKET_1X2, sel, "ft", None, None, f"betway_{cname}"

        if cname == MAIN_MARKET_CNAME:
            sel = N.canonical_selection(coupon_low, N.MARKET_1X2)
            if sel not in (N.SEL_HOME, N.SEL_DRAW, N.SEL_AWAY):
                return None
            return N.MARKET_1X2, sel, "ft", None, None, None

        if cname in ("money-line", "basketball-match-winner", "match-winner", "head-to-head"):
            if coupon_low in ("local", "1", "home", "jugador 1", "player 1"):
                sel = N.SEL_HOME
            elif coupon_low in ("visitante", "2", "away", "jugador 2", "player 2"):
                sel = N.SEL_AWAY
            else:
                return None
            variant = None
            if sport == "basketball":
                label = N._clean_label(str(market.get("name") or ""))
                if "sin prorroga" in label or "tiempo reglamentario" in label:
                    variant = "regulation"
                elif cname in ("money-line", "basketball-match-winner") or "prorroga incluida" in label:
                    variant = "incl_ot"
            return N.MARKET_MONEYLINE, sel, "ft", None, variant, None

        if cname == "draw-no-bet" and sport == "soccer":
            if coupon_low in ("local", "1", "home"):
                sel = N.SEL_HOME
            elif coupon_low in ("visitante", "2", "away"):
                sel = N.SEL_AWAY
            else:
                return None
            return N.MARKET_MONEYLINE, sel, "ft", None, "dnb", None

        if cname == "both-teams-to-score" and sport == "soccer":
            if coupon_low in ("sí", "si", "yes"):
                sel = N.SEL_YES
            elif coupon_low == "no":
                sel = N.SEL_NO
            else:
                return None
            return N.MARKET_BTTS, sel, "ft", None, None, None

        if cname in ("-point-spread---0", "-basketball-handicap---0", "handicap"):
            if coupon_low in ("local", "1", "home"):
                sel = N.SEL_HOME
            elif coupon_low in ("visitante", "2", "away"):
                sel = N.SEL_AWAY
            else:
                return None
            variant = "points" if sport == "basketball" else ("games" if sport == "tennis" else None)
            line = N.home_handicap_line(sel, outcome.get("handicap"))
            return N.MARKET_HANDICAP, sel, "ft", line, variant, None

        if cname in ("-total-points---0", "total-points"):
            line = N.canonical_line(market.get("handicap"))
            if any(k in coupon_low for k in ("más", "mas", "over")):
                sel = N.SEL_OVER
            elif any(k in coupon_low for k in ("menos", "under")):
                sel = N.SEL_UNDER
            else:
                return None
            return N.MARKET_OVER_UNDER, sel, "ft", line, "points", None

        return None

    def _build_record(
        self,
        event_id: str,
        event: Dict[str, Any],
        market: Dict[str, Any],
        outcome: Dict[str, Any],
        *,
        competition: Optional[str],
        url: Optional[str],
        raw_ref: Optional[str] = None,
        include_promo_variants: bool = False,
        is_boost_hub: bool = False,
    ) -> Optional[OddsRecord]:
        """Converteix un outcome a OddsRecord preservant estats i normes de liquidació."""
        name = str(event.get("name") or "")
        promo = parse_supercuota_event_and_sport(name, event.get("groupName"), name, is_betway=True) if is_boost_hub else None
        if promo:
            sport, teams, description = promo
            market_info = parse_supercuota_market(description, sport, *teams)
            market_type, selection, market_period, market_line, market_variant = market_info or (
                N.MARKET_OTHER, description, None, None, "betway_boost"
            )
            settlement_rule = "betway_super_cuota"
        else:
            teams = _parse_teams(str(event.get("name") or ""))
            if not teams:
                return None
            sport = str(event.get("categoryCName") or "unknown").lower()

            classified = self._classify_market(
                market,
                sport,
                outcome,
                include_promo_variants=include_promo_variants,
                is_boost_hub=is_boost_hub,
            )
            if classified is None:
                return None
            market_type, selection, market_period, market_line, market_variant, settlement_rule = classified

        cap = re.search(r"(?:apuesta\s+m[áa]xima|m[áa]x\.?)\s*[:=]?\s*(\d+(?:[.,]\d+)?)\s*€", name, re.I) if is_boost_hub else None
        status = OddsStatus.ACTIVE
        decimal_odds: Optional[float] = None
        try:
            value = float(outcome.get("oddsDecimal"))
            if value > 1.0:
                decimal_odds = value
            else:
                status = OddsStatus.UNKNOWN
        except (TypeError, ValueError):
            status = OddsStatus.UNKNOWN
        if event.get("suspended") or market.get("suspended") or outcome.get("suspended"):
            status = OddsStatus.SUSPENDED
        if outcome.get("displayed") is False:
            status = OddsStatus.REMOVED

        started = event.get("started")
        phase = (
            Phase.LIVE if started is True
            else Phase.PREMATCH if started is False else Phase.UNKNOWN
        )

        sub = str(event.get("subcategoryName") or "").strip()
        grp = str(event.get("groupName") or "").strip()
        comp_resolved = competition or (f"{sub} - {grp}".strip(" -") or None)

        return OddsRecord(
            bookmaker=self.key,
            sport=sport,
            market_type=market_type,
            selection=selection,
            decimal_odds=decimal_odds,
            odds_status=status,
            event_id=event_id,
            market_id=str(market.get("id") or ""),
            selection_id=str(outcome.get("id") or ""),
            competition=comp_resolved,
            participants=teams,
            start_time_utc=_iso_to_utc(event.get("startsAt")),
            phase=phase,
            market_period=market_period,
            market_line=market_line,
            market_variant=market_variant,
            event_url=url or f"{_BASE_SPORTS}/event/{event_id}",
            raw_ref=raw_ref,
            scraper_version=self.version,
            is_boosted=is_boost_hub,
            max_stake=float(cap[1].replace(",", ".")) if cap else None,
            boost_label="Betway Super Cuota" if is_boost_hub else None,
            settlement_rule=settlement_rule,
        )

    def parse_tournament(
        self,
        html: str,
        *,
        competition: Optional[str] = None,
        url: Optional[str] = None,
        raw_ref: Optional[str] = None,
        only_main_football: bool = True,
        include_promo_variants: bool = False,
        is_boost_hub: bool = False,
        strict: bool = False,
    ) -> List[OddsRecord]:
        """Parseja els esdeveniments d'una pàgina RSC de Betway."""
        if only_main_football and not is_boost_hub:
            data = find_match_emos(html)
            blocks = [data] if data else []
        else:
            blocks = find_all_event_blocks(html)
            if strict and not blocks:
                # Un calendari explícitament buit conserva el contenidor matchEmos.
                empty = find_match_emos(html)
                if empty:
                    blocks = [empty]

        records: List[OddsRecord] = []
        seen_keys: Set[Tuple[str, str, str]] = set()
        for data in blocks:
            events, markets, outcomes = (data.get(key) for key in ("events", "markets", "outcomes"))
            if not all(isinstance(section, dict) for section in (events, markets, outcomes)):
                if only_main_football or strict:
                    raise ParseError("matchEmos sense events/markets/outcomes: format canviat")
                continue

            markets_by_event: Dict[str, List[dict]] = {}
            for market in markets.values():
                if not isinstance(market, dict):
                    if strict:
                        raise ParseError("Betway: mercat invàlid al calendari")
                    continue
                markets_by_event.setdefault(str(market.get("eventId")), []).append(market)
            for event_id, event in events.items():
                if not isinstance(event, dict):
                    if strict:
                        raise ParseError("Betway: esdeveniment invàlid al calendari")
                    continue
                if event.get("outright"):
                    continue
                for market in markets_by_event.get(str(event_id), []):
                    if only_main_football and market.get("marketCName") != MAIN_MARKET_CNAME and not include_promo_variants:
                        continue
                    for outcome_id in market.get("outcomes") or []:
                        outcome = outcomes.get(str(outcome_id))
                        if strict and not isinstance(outcome, dict):
                            raise ParseError("Betway: falta una selecció al calendari")
                        if isinstance(outcome, dict):
                            rec = self._build_record(
                                str(event_id),
                                event,
                                market,
                                outcome,
                                competition=competition,
                                url=url,
                                raw_ref=raw_ref,
                                include_promo_variants=include_promo_variants,
                                is_boost_hub=is_boost_hub,
                            )
                            if rec is not None:
                                dk = (str(rec.event_id), str(rec.market_id), str(rec.selection_id))
                                if dk not in seen_keys:
                                    seen_keys.add(dk)
                                    records.append(rec)
        return records

    def fetch_event(
        self, event_id: str, *, market_id: Optional[str] = None,
        sport: Optional[str] = None, phase: Phase = Phase.PREMATCH,
    ) -> Optional[list[OddsRecord]]:
        if not sport or not re.fullmatch(r"[a-z0-9]+(?:[-_][a-z0-9]+)*", sport):
            return None
        calendar = {"football": "soccer"}.get(sport, sport.replace("_", "-"))

        def check() -> list[OddsRecord]:
            cached = self._verify_cal_cache.get(calendar)
            if cached is None or time.monotonic() >= cached[0]:
                url = f"{_BASE_SPORTS}/cat/{calendar}/calendar"
                with new_session() as session:
                    response = fetch_text(session, url, timeout=10.0, headers=_HEADERS)
                captured_at = utcnow()
                captured_mono = time.monotonic()
                if response.error == "blocked":
                    raise BlockedError("Betway: accés denegat al calendari")
                if response.error == "rate_limited":
                    exc = RateLimitedError("Betway: límit de peticions al calendari")
                    exc.retry_after = response.retry_after
                    raise exc
                if not response.ok:
                    raise NetworkError("Betway: calendari no disponible")
                raw_ref = hashlib.sha256(response.text.encode("utf-8")).hexdigest()
                records = self.parse_tournament(
                    response.text, url=url, raw_ref=raw_ref, only_main_football=False, strict=True,
                    include_promo_variants=bool(self.scraper_config.options.get("include_promo_variants", False)),
                )
                snapshot = EventOddsSnapshot([replace(r, captured_at=captured_at) for r in records], captured_at)
                cached = (captured_mono + 15.0, snapshot)
                self._verify_cal_cache[calendar] = cached
            records = [
                r for r in cached[1]
                if r.event_id == event_id and (market_id is None or r.market_id == market_id)
            ]
            return EventOddsSnapshot(records, cached[1].captured_at)

        return self._run_event_check(check)

    # ---------------------------------------------------------------- discovery

    def _discover_urls(self) -> Tuple[List[str], Dict[str, str]]:
        """Descobreix dinàmicament categories i grups en paral·lel, reaprofitant l'HTML ja descarregat."""
        urls: List[str] = []
        seen: Set[str] = set()
        prefetched: Dict[str, str] = {}

        def add_url(u: str) -> None:
            if u not in seen:
                seen.add(u)
                urls.append(u)

        cats: List[str] = list(_DEFAULT_CATS)
        root_groups: List[str] = []
        try:
            home_html = self._fetch_html(_BASE_SPORTS)
            prefetched[_BASE_SPORTS] = home_html
            found_cats = sorted(set(_CAT_PATH_RE.findall(home_html + "\n" + "\n".join(extract_rsc_chunks(home_html)))))
            if found_cats:
                cats = found_cats
            root_groups = sorted(set(_GRP_PATH_RE.findall(home_html)))
        except BlockedError:
            raise
        except Exception as exc:
            logger.warning("Betway descoberta arrel fallida, usant categories base: %s", exc)

        workers = max(1, int(self.scraper_config.options.get("workers", 4)))

        cats = list(dict.fromkeys([*_DEFAULT_CATS[:3], *cats]))
        for cat in cats:
            add_url(f"{_BASE_SPORTS}/cat/{cat}/calendar")
        for group in root_groups:
            add_url(f"{_BASE_SPORTS}/grp/{group}")

        def _fetch_cat(cat: str) -> Tuple[str, str, Optional[str]]:
            cat_url = f"{_BASE_SPORTS}/cat/{cat}"
            try:
                html = self._fetch_html(cat_url)
                return cat, cat_url, html
            except BlockedError:
                raise
            except Exception:
                return cat, cat_url, None

        with ThreadPoolExecutor(max_workers=workers) as pool:
            for cat, cat_url, cat_html in pool.map(_fetch_cat, cats):
                if not cat_html:
                    continue
                prefetched[cat_url] = cat_html
                add_url(cat_url)
                dec = "\n".join(extract_rsc_chunks(cat_html))
                for g in sorted(set(_GRP_PATH_RE.findall(cat_html + "\n" + dec))):
                    if g.startswith(f"{cat}/"):
                        add_url(f"https://betway.es/es/es/sports/grp/{g}")
        return urls, prefetched

    # ------------------------------------------------------------------- cicle

    def fetch(self) -> List[OddsRecord]:
        self._last_bytes_transferred = 0
        opts = self.scraper_config.options
        records: List[OddsRecord] = []
        seen_keys: Set[Tuple[str, str, str]] = set()

        def _append_unique(chunk: List[OddsRecord]) -> None:
            for r in chunk:
                dk = (str(r.event_id), str(r.market_id), str(r.selection_id))
                if dk not in seen_keys:
                    seen_keys.add(dk)
                    records.append(r)

        if self.scraper_config.competitions:
            for comp_key, comp_cfg in self.scraper_config.competitions.items():
                url = comp_cfg.get("url")
                if not url:
                    logger.warning("Betway: competició %s sense URL; ignorada", comp_key)
                    continue
                html = self._fetch_html(url)
                raw_ref = hashlib.sha256(html.encode("utf-8", errors="replace")).hexdigest()
                _append_unique(
                    self.parse_tournament(
                        html,
                        competition=comp_key,
                        url=url,
                        raw_ref=raw_ref,
                        only_main_football=bool(opts.get("only_main_football", True)),
                        include_promo_variants=bool(opts.get("include_promo_variants", False)),
                    )
                )
            return records

        urls, prefetched = self._discover_urls()
        workers = max(1, int(opts.get("workers", 4)))
        max_pages = int(opts.get("max_pages", 60))
        pending_urls = [u for u in urls if u not in prefetched]
        if max_pages > 0:
            pending_urls = pending_urls[:max_pages]

        for u, html in prefetched.items():
            try:
                raw_ref = hashlib.sha256(html.encode("utf-8", errors="replace")).hexdigest()
                _append_unique(
                    self.parse_tournament(
                        html,
                        competition=None,
                        url=u,
                        raw_ref=raw_ref,
                        only_main_football=False,
                        include_promo_variants=bool(opts.get("include_promo_variants", False)),
                    )
                )
            except Exception as exc:
                logger.debug("Betway prefetch %s sense bloc RSC complet: %s", u, exc)

        def _fetch_one(u: str) -> List[OddsRecord]:
            html = self._fetch_html(u)
            raw_ref = hashlib.sha256(html.encode("utf-8", errors="replace")).hexdigest()
            return self.parse_tournament(
                html,
                competition=None,
                url=u,
                raw_ref=raw_ref,
                only_main_football=False,
                include_promo_variants=bool(opts.get("include_promo_variants", False)),
            )

        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = {pool.submit(_fetch_one, u): u for u in pending_urls}
            for fut in as_completed(futs):
                try:
                    _append_unique(fut.result())
                except BlockedError:
                    raise
                except Exception as exc:
                    logger.debug("Betway pàgina %s sense bloc RSC complet: %s", futs[fut], exc)

        if opts.get("include_boosts", True):
            try:
                b_html = self._fetch_html(_BOOSTS_URL)
                b_ref = hashlib.sha256(b_html.encode("utf-8", errors="replace")).hexdigest()
                _append_unique(
                    self.parse_tournament(
                        b_html,
                        competition="Betway Super Cuotas",
                        url=_BOOSTS_URL,
                        raw_ref=b_ref,
                        only_main_football=False,
                        is_boost_hub=True,
                    )
                )
            except BlockedError:
                raise
            except Exception as exc:
                logger.warning("Betway boosts error: %s", exc)

        return records

    def close(self) -> None:
        self._session.close()
