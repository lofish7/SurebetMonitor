#!/usr/bin/env python3
"""Orquestrador 24/7 concurrent: executa les 7 cases sense solapaments ni bloquejos creuats.

Característiques:
- Execució concurrent controlada amb un `ThreadPoolExecutor` dedicat i prevenció
  estricta de solapaments (un scraper mai s'executa en paral·lel amb ell mateix).
- Intervals independents per casa (`interval_seconds`): una casa lenta o bloquejada
  (ex: William Hill en 403 o Bet365 sense quota) no bloqueja la resta.
- Aïllament i frescor: si una casa falla o entra en cooldown, les seves quotes
  anteriors s'esborren de la memòria activa per no generar falses surebets.
- Recàlcul del motor només quan arriben dades noves (`dirty=True`).
- Publicació resilient a Supabase (`--supabase`): només envia oportunitats i estat,
  mai quotes brutes; si Supabase falla, el monitor continua operant localment.
"""
from __future__ import annotations

import argparse
import logging
from collections import defaultdict
import sys
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

PROJECT_ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(PROJECT_ROOT))

from core.config import configure_raw_persistence, get_env_secret, load_config  # noqa: E402
from core.logging_setup import setup_logging             # noqa: E402
from core.schemas import OddsRecord, OddsStatus, Phase, utcnow              # noqa: E402
from engine.calculator import BetLeg, SurebetOpportunity         # noqa: E402
from engine.matcher import find_arbitrage_opportunities  # noqa: E402
from scrapers import SCRAPERS, build_scraper             # noqa: E402
from scrapers.base import BaseScraper, ScraperRunResult  # noqa: E402
from storage.database import Database                    # noqa: E402
from storage.local_prediccions_hook import trigger_local_prediccions_winamax_refresh  # noqa: E402
from storage.supabase_publisher import SupabasePublisher, serialize_opportunity  # noqa: E402


logger = logging.getLogger(__name__)
_FREE_CHECK_BOOKS = {"paf", "jokerbet", "winamax", "betfair_sportsbook", "betway", "williamhill"}
_MAX_CANDIDATES = 12
_BET365_MIN_ROI_PERCENT = 1.0
_BET365_LOCAL_VERIFY_SECONDS = 90.0
_BET365_GLOBAL_INTERVAL_SECONDS = 600.0


@dataclass
class MonitorState:
    """Estat en memòria de les últimes quotes fresques i estat operatiu per casa."""

    latest_records: Dict[str, List[OddsRecord]] = field(default_factory=dict)
    bookmakers_status: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    last_opportunities: List[SurebetOpportunity] = field(default_factory=list)
    verify_cooldowns: Dict[Tuple[str, str, str], float] = field(default_factory=dict)
    last_bet365_verify_mono: float = 0.0
    last_verification: Dict[str, str] = field(default_factory=dict)
    confirmed_prematch_legs: Dict[str, Dict[str, Tuple[tuple, datetime]]] = field(default_factory=dict)


def build_active_scrapers(config) -> Dict[str, BaseScraper]:
    instances: Dict[str, BaseScraper] = {}
    for key in sorted(SCRAPERS):
        sc_cfg = config.scrapers.get(key)
        if sc_cfg is None or not sc_cfg.enabled:
            continue
        instances[key] = build_scraper(key, config)
    return instances


def _update_bookie_status(
    state: MonitorState,
    scraper: BaseScraper,
    result: ScraperRunResult,
    *,
    saved_count: int,
) -> None:
    prev = state.bookmakers_status.get(scraper.key, {})
    is_ok = result.status == "ok"
    is_blocked = result.status == "blocked" or (result.error and "403" in result.error)
    status_label = "active" if is_ok else ("suspended" if is_blocked else "error")

    extra: Dict[str, Any] = {}
    if scraper.key == "bet365" and hasattr(scraper, "quota"):
        try:
            extra["moviodds_quota"] = scraper.quota.status()
        except Exception:
            pass

    state.bookmakers_status[scraper.key] = {
        "status": status_label,
        "last_attempt_status": "success" if is_ok else "error",
        "events_count": result.events_seen,
        "odds_count": len(result.records_list) if is_ok else 0,
        "records_saved": saved_count,
        "duration_ms": result.duration_ms,
        "bytes_transferred": result.bytes_transferred,
        "query_start": result.started_at.isoformat(),
        "query_end": result.finished_at.isoformat(),
        "last_success": result.finished_at.isoformat() if is_ok else prev.get("last_success"),
        "last_error": None if is_ok else result.error,
        **extra,
    }


def _persist_scraper_result(
    scraper: BaseScraper,
    result: ScraperRunResult,
    db: Database,
) -> int:
    saved_count = 0
    if result.records_list:
        saved_count = db.save_records(result.records_list, save_events=True)
        result.records = saved_count
    db.record_run(
        bookmaker=scraper.key,
        started_at=result.started_at,
        finished_at=result.finished_at,
        status=result.status,
        events_seen=result.events_seen,
        records_saved=saved_count,
        bytes_transferred=result.bytes_transferred,
        duration_ms=result.duration_ms,
        cpu_seconds=result.cpu_seconds,
        error=result.error,
    )
    if scraper.key == "winamax" and result.status == "ok":
        trigger_local_prediccions_winamax_refresh(
            db.db_path, bookmaker=scraper.key, status=result.status
        )
    return saved_count


def _apply_scraper_result(
    scraper: BaseScraper,
    result: ScraperRunResult,
    db: Optional[Database],
    save: bool,
    state: MonitorState,
    *,
    preserve_on_failure: bool = False,
    defer_db: bool = False,
) -> bool:
    saved_count = 0
    take_raw_payloads = getattr(scraper, "take_raw_payloads", None)
    raw_payloads = take_raw_payloads() if callable(take_raw_payloads) else None
    persisted_raw_refs: set[str] = set()
    if raw_payloads and db is not None:
        for expected_ref, (payload, fetched_at) in raw_payloads.items():
            try:
                stored_ref = db.save_raw_payload(scraper.key, payload, fetched_at)
            except Exception as exc:
                logger.warning("Winamax: no s'ha pogut persistir un payload segur (%s)", type(exc).__name__)
                continue
            if stored_ref == expected_ref:
                persisted_raw_refs.add(stored_ref)
    if raw_payloads is not None:
        result.records_list = [
            replace(record, raw_ref=record.raw_ref if record.raw_ref in persisted_raw_refs else None)
            for record in result.records_list
        ]

    if save and db is not None:
        if defer_db:
            saved_count = len(result.records_list) if result.status == "ok" else 0
        else:
            saved_count = _persist_scraper_result(scraper, result, db)

    _update_bookie_status(state, scraper, result, saved_count=saved_count)

    if result.status == "ok":
        state.latest_records[scraper.key] = list(result.records_list)
        return True
    # El sondeig ordinari substitueix la mostra. Una verificació fallida és inconclusa.
    if not preserve_on_failure:
        state.latest_records.pop(scraper.key, None)
    return False


def _merge_verified_records(
    state: MonitorState,
    bookmaker: str,
    event_id: str,
    verified_records: Optional[list[OddsRecord]],
    *,
    market_ids: Optional[set[str]] = None,
    checked_at: datetime,
) -> list[OddsRecord]:
    """Aplica una resposta vàlida dins del seu abast, respectant captures posteriors."""
    if verified_records is None:
        return []

    def in_scope(record: OddsRecord) -> bool:
        return (
            record.bookmaker == bookmaker and record.event_id == event_id
            and (market_ids is None or record.market_id in market_ids)
        )

    def quote_key(record: OddsRecord) -> tuple:
        return record.market_id, record.selection_id or record.selection, record.market_key, record.compatibility_key

    previous = state.latest_records.get(bookmaker, [])
    incoming = {}
    captured_by_market = {}
    for record in verified_records:
        if record.bookmaker != bookmaker or record.event_id != event_id:
            return []
        if not in_scope(record):
            continue
        key = quote_key(record)
        if key not in incoming or incoming[key].captured_at <= record.captured_at:
            incoming[key] = record
        first = captured_by_market.get(record.market_id)
        captured_by_market[record.market_id] = min(first, record.captured_at) if first else record.captured_at

    snapshot_at = getattr(verified_records, "captured_at", checked_at)
    remaining = []
    for record in previous:
        if not in_scope(record):
            remaining.append(record)
            continue
        key = quote_key(record)
        updated = incoming.get(key)
        watermark = updated.captured_at if updated else captured_by_market.get(record.market_id, snapshot_at)
        if record.captured_at > watermark:
            remaining.append(record)
            incoming.pop(key, None)
    applied = list(incoming.values())
    state.latest_records[bookmaker] = remaining + applied
    return applied


def _capture_time(leg: BetLeg) -> Optional[datetime]:
    return datetime.fromisoformat(leg.captured_at) if leg.captured_at else None


def _needs_free_check(opp: SurebetOpportunity, now: datetime) -> bool:
    threshold = 3.0 if opp.phase == Phase.LIVE.value else 25.0
    captures = [_capture_time(leg) for leg in opp.legs]
    if any(captured is None for captured in captures):
        return True
    oldest, newest = min(captures), max(captures)
    return max((now - oldest).total_seconds(), (newest - oldest).total_seconds()) >= threshold


def _needs_bet365_check(opp: SurebetOpportunity, now: datetime) -> bool:
    for leg in opp.legs:
        if leg.bookmaker == "bet365":
            cap = _capture_time(leg)
            if cap is None or (now - cap).total_seconds() >= 45.0:
                return True
    return False


def _verification_candidates(state: MonitorState, now: datetime) -> list[SurebetOpportunity]:
    return [
        opp for opp in find_arbitrage_opportunities(
            [record for records in state.latest_records.values() for record in records],
            min_roi=0.01, max_live_age_seconds=90.0, max_live_skew_seconds=90.0,
            now_utc=now,
        )
        if opp.roi_percent > 0
    ][:_MAX_CANDIDATES]


def _verify_candidate_surebets(
    state: MonitorState,
    instances: Dict[str, BaseScraper],
    *,
    min_roi: float,
    config=None,
    db: Optional[Database] = None,
    save: bool = False,
    in_flight=None,
    next_due: Optional[Dict[str, float]] = None,
) -> List[SurebetOpportunity]:
    started = utcnow()
    # Purga referències prematch caducades (> 8 min) abans de reavaluar.
    for opp_id in list(state.confirmed_prematch_legs):
        kept = {
            bk: entry
            for bk, entry in state.confirmed_prematch_legs[opp_id].items()
            if (started - entry[1]).total_seconds() <= 480.0
        }
        if kept:
            state.confirmed_prematch_legs[opp_id] = kept
        else:
            state.confirmed_prematch_legs.pop(opp_id, None)

    def _leg_sig(opp: SurebetOpportunity, leg: BetLeg) -> tuple:
        return (leg.bookmaker, leg.event_id, leg.market_id, leg.selection_id, opp.phase, leg.captured_at)

    def _is_prev_confirmed(opp: SurebetOpportunity, leg: BetLeg) -> bool:
        if opp.phase != Phase.PREMATCH.value:
            return False
        entry = state.confirmed_prematch_legs.get(opp.id, {}).get(leg.bookmaker)
        return entry is not None and entry[0] == _leg_sig(opp, leg)

    def _unconfirmed_bet365_needs_check(opp: SurebetOpportunity, now: datetime) -> bool:
        for leg in opp.legs:
            if leg.bookmaker == "bet365":
                cap = _capture_time(leg)
                if (cap is None or (now - cap).total_seconds() >= 45.0) and not _is_prev_confirmed(opp, leg):
                    return True
        return False

    initial = _verification_candidates(state, started)
    initial_ids = {opp.id for opp in initial}
    free_required_ids = {opp.id for opp in initial if _needs_free_check(opp, started)}
    active = in_flight if in_flight is not None else {}
    now_mono = time.monotonic()
    state.verify_cooldowns = {
        key: until for key, until in state.verify_cooldowns.items() if until > now_mono
    }

    requests_by_book = defaultdict(dict)
    for opp in sorted(initial, key=lambda opp: opp.phase != Phase.LIVE.value):
        if opp.id not in free_required_ids:
            continue
        for leg in opp.legs:
            book = leg.bookmaker
            if (book not in _FREE_CHECK_BOOKS or book not in instances or book in active
                    or not leg.event_id or not leg.market_id):
                continue
            scraper = instances[book]
            if type(scraper).fetch_event is BaseScraper.fetch_event or not scraper.breaker.is_available():
                continue
            key = (book, leg.event_id, opp.phase)
            if key in state.verify_cooldowns:
                continue
            request = requests_by_book[book].setdefault(key, (opp.sport, set()))
            request[1].add(leg.market_id)

    def check_provider(book, requests):
        results = []
        scraper = instances[book]
        for key, (sport, markets) in requests.items():
            _, event_id, phase_name = key
            phase = Phase(phase_name)
            # Betfair i William Hill poden comprovar un únic mercat de manera inequívoca.
            scopes = [{mid} for mid in sorted(markets)] if book in ("betfair_sportsbook", "williamhill") else [markets]
            for scope in scopes:
                if not scraper.breaker.is_available():
                    break
                market_id = next(iter(scope)) if len(scope) == 1 else None
                checked_at = utcnow()
                try:
                    records = scraper.fetch_event(event_id, market_id=market_id, sport=sport, phase=phase)
                except Exception:
                    logger.debug("No s'ha pogut verificar el detall de %s", book, exc_info=True)
                    records = None
                results.append((key, scope, checked_at, time.monotonic(), records))
        return results

    checked = set()
    failed_checks = set()
    free_checks = 0
    if requests_by_book:
        with ThreadPoolExecutor(max_workers=min(6, len(requests_by_book))) as pool:
            futures = [pool.submit(check_provider, book, requests) for book, requests in requests_by_book.items()]
            for future in futures:
                for key, scope, checked_at, ended_mono, records in future.result():
                    book, event_id, phase = key
                    cooldown = 4.0 if phase == Phase.LIVE.value else 15.0
                    state.verify_cooldowns[key] = ended_mono + cooldown
                    free_checks += 1
                    if records is None:
                        failed_checks.add(key)
                    applied = _merge_verified_records(
                        state, book, event_id, records, market_ids=scope, checked_at=checked_at,
                    )
                    if applied and save and db is not None:
                        db.save_records(applied, save_events=True)
                    checked.update(
                        (r.bookmaker, r.event_id, r.market_id, r.selection_id, r.phase.value, r.captured_at.isoformat())
                        for r in applied if r.odds_status == OddsStatus.ACTIVE
                    )

    after_free = utcnow()
    remaining = _verification_candidates(state, after_free) if free_checks else initial
    bet365 = instances.get("bet365")
    bet365_check = "no"
    now_mono = time.monotonic()
    old_reservation = getattr(bet365, "last_reservation_mono", None)
    needs_bet365 = any(
        opp.id in initial_ids and opp.roi_percent >= _BET365_MIN_ROI_PERCENT and _unconfirmed_bet365_needs_check(opp, after_free)
        for opp in remaining
    )
    if (
        needs_bet365 and bet365 is not None and "bet365" not in active
        and bet365.breaker.is_available()
        and (not state.last_bet365_verify_mono or now_mono - state.last_bet365_verify_mono >= _BET365_LOCAL_VERIFY_SECONDS)
        and (old_reservation is None or now_mono - old_reservation >= _BET365_GLOBAL_INTERVAL_SECONDS)
    ):
        state.last_bet365_verify_mono = now_mono
        result = bet365.run_cycle()  # La reserva i el consum es gestionen exclusivament dins del scraper.
        success = _apply_scraper_result(bet365, result, db, save, state, preserve_on_failure=True)
        bet365_check = "ok" if success else result.status
        new_reservation = getattr(bet365, "last_reservation_mono", None)
        if next_due is not None:
            retry_after = result.retry_after_seconds or 0.0
            if success or new_reservation != old_reservation:
                cfg = config.scrapers.get("bet365") if config is not None else None
                interval = (cfg or bet365.scraper_config).interval_seconds
                next_due["bet365"] = time.monotonic() + max(_BET365_GLOBAL_INTERVAL_SECONDS, interval, retry_after)
            elif retry_after:
                next_due["bet365"] = max(next_due.get("bet365", 0.0), time.monotonic() + retry_after)
        if success:
            remaining = _verification_candidates(state, utcnow())

    final_time = utcnow()
    strict = find_arbitrage_opportunities(
        [record for records in state.latest_records.values() for record in records],
        min_roi=min_roi, now_utc=final_time,
    )
    strict_pos_ids = {opp.id for opp in strict if opp.roi_percent > 0}
    for opp_id in list(state.confirmed_prematch_legs):
        if opp_id not in strict_pos_ids:
            state.confirmed_prematch_legs.pop(opp_id, None)

    pending_ids = {opp.id for opp in remaining}
    state.last_verification = {
        opp.id: "pending" if opp.id in pending_ids else "discarded" for opp in initial
    }
    confirmed = []
    for opp in strict:
        if opp.roi_percent <= 0:
            confirmed.append(opp)
            continue
        if opp.id not in initial_ids or _unconfirmed_bet365_needs_check(opp, final_time):
            continue
        if opp.id in free_required_ids or _needs_free_check(opp, final_time):
            missing = False
            threshold = 3.0 if opp.phase == Phase.LIVE.value else 25.0
            for leg in opp.legs:
                signature = _leg_sig(opp, leg)
                captured = _capture_time(leg)
                if leg.bookmaker in _FREE_CHECK_BOOKS:
                    key = (leg.bookmaker, leg.event_id, opp.phase)
                    in_cooldown_or_busy = (
                        leg.bookmaker in active
                        or (key in state.verify_cooldowns and key not in failed_checks)
                    )
                    missing |= (signature not in checked) and not (
                        _is_prev_confirmed(opp, leg) and in_cooldown_or_busy
                    )
                elif leg.bookmaker != "bet365":
                    missing |= captured is None or (final_time - captured).total_seconds() >= threshold
            if missing:
                continue
        state.last_verification[opp.id] = "confirmed"
        if opp.phase == Phase.PREMATCH.value:
            state.confirmed_prematch_legs[opp.id] = {
                leg.bookmaker: (_leg_sig(opp, leg), cap)
                for leg in opp.legs
                if (cap := _capture_time(leg)) is not None
            }
        confirmed.append(opp)

    if initial:
        logger.info(
            "[VERIFY] free_checks=%d b365_check=%s | candidatas=%d -> confirmadas=%d",
            free_checks, bet365_check, len(initial), sum(v == "confirmed" for v in state.last_verification.values()),
        )
    return confirmed


def _evaluate_and_publish(
    state: MonitorState,
    instances: Dict[str, BaseScraper],
    publisher: Optional[SupabasePublisher],
    *,
    evaluate_arbs: bool,
    min_roi: float = -1.0,
    config=None,
    db: Optional[Database] = None,
    save: bool = False,
    in_flight=None,
    next_due: Optional[Dict[str, float]] = None,
) -> List[SurebetOpportunity]:
    opps: List[SurebetOpportunity] = []
    if evaluate_arbs or (publisher is not None and publisher.is_configured):
        opps = _verify_candidate_surebets(
            state, instances, min_roi=min_roi, config=config, db=db, save=save,
            in_flight=in_flight, next_due=next_due,
        )
    state.last_opportunities = opps

    pos_opps = [o for o in opps if o.roi_percent > 0.0]
    if evaluate_arbs and pos_opps:
        print(f"[ENGINE] {len(pos_opps)} surebets positives confirmades (total finestra={len(opps)}):")
        for o in pos_opps[:10]:
            legs_txt = " | ".join(f"{l.bookmaker}:{l.outcome_label}@{l.odd}" for l in o.legs)
            print(f"  [+{o.roi_percent:.2f}%] {o.sport} {o.event_title} [{o.market_key}] -> {legs_txt}")

    if publisher is not None and publisher.is_configured:
        now = utcnow()
        serialized = []
        for opp in opps[:100]:
            captures = [_capture_time(leg) for leg in opp.legs]
            if not captures or any(cap is None for cap in captures):
                continue
            max_age = 15 if opp.phase == Phase.LIVE.value else 480
            remaining_ttl = max_age - (now - min(captures)).total_seconds()
            if remaining_ttl > 0:
                payload = serialize_opportunity(opp, ttl_seconds=remaining_ttl, now_utc=now)
                if opp.roi_percent > 0.0:
                    for leg in payload["bookmakers"]:
                        leg["verification_status"] = "confirmed"
                serialized.append(payload)
        b365 = instances.get("bet365")
        quota_info = b365.quota.status() if (b365 is not None and hasattr(b365, "quota")) else None
        summary = {
            "total_records": sum(len(records) for records in state.latest_records.values()),
            "opportunities_count": sum(item["opportunity_type"] == "SUREBET" for item in serialized),
            "near_arbs_count": sum(item["opportunity_type"] == "NEAR_ARB" for item in serialized),
            "verification": {
                "detected": len(state.last_verification),
                **{
                    status: sum(value == status for value in state.last_verification.values())
                    for status in ("confirmed", "pending", "discarded")
                },
            },
            "active_bookmakers": sum(1 for v in state.bookmakers_status.values() if v.get("status") == "active"),
            "last_generation": utcnow().isoformat(),
        }
        publisher.publish_cycle(
            bookmakers_status=state.bookmakers_status,
            moviodds_quota=quota_info,
            summary=summary,
            opportunities=serialized,
        )

    return opps


def run_cycle(
    config,
    db: Database | None,
    save: bool,
    *,
    instances: Optional[Dict[str, BaseScraper]] = None,
    due_keys: Optional[List[str]] = None,
    evaluate_arbs: bool = False,
    state: Optional[MonitorState] = None,
    publisher: Optional[SupabasePublisher] = None,
    max_workers: int = 6,
) -> int:
    """Executa en paral·lel els scrapers deguts i avalua/publica el cicle."""
    scrapers_map = instances if instances is not None else build_active_scrapers(config)
    target_keys = [k for k in scrapers_map if due_keys is None or k in due_keys]
    if not target_keys:
        return 0

    st = state if state is not None else MonitorState()
    total_ok = 0

    if due_keys is None and "bet365" in target_keys and len(target_keys) > 1:
        phases = [[k for k in target_keys if k != "bet365"], ["bet365"]]
    else:
        phases = [target_keys]

    for phase_keys in phases:
        with ThreadPoolExecutor(max_workers=min(max_workers, len(phase_keys))) as pool:
            futs: Dict[Future[ScraperRunResult], BaseScraper] = {
                pool.submit(scrapers_map[k].run_cycle): scrapers_map[k]
                for k in phase_keys
            }
            for fut, scraper in futs.items():
                result = fut.result()
                if _apply_scraper_result(scraper, result, db, save, st):
                    total_ok += 1

    _evaluate_and_publish(
        st, scrapers_map, publisher, evaluate_arbs=evaluate_arbs, config=config, db=db, save=save,
    )
    return total_ok


def main(argv: list | None = None) -> int:
    parser = argparse.ArgumentParser(description="Monitor de quotes multiesportiu 24/7")
    parser.add_argument("--once", action="store_true", help="un sol cicle concurrent i surt")
    parser.add_argument("--save", action="store_true", help="persistir snapshots i execucions a SQLite; també raws si estan habilitats")
    parser.add_argument(
        "--save-raw-payloads", action="store_true",
        help="persistir només projeccions raw segures a SQLite (opt-in explícit)",
    )
    parser.add_argument("--arbs", action="store_true", help="avaluar surebets en temps real")
    parser.add_argument("--supabase", action="store_true", help="publicar oportunitats i estat a Supabase")
    parser.add_argument("--bookmakers", type=str, default="", help="llista separada per comes de cases a executar")
    args = parser.parse_args(argv)

    config = load_config()
    setup_logging(config.logging)
    configure_raw_persistence(
        config.storage, save_snapshots=args.save, save_raw_payloads=args.save_raw_payloads
    )
    db = Database(
        config.storage.db_path,
        retention_days_raw=config.storage.retention_days_raw,
        max_raw_payload_bytes=config.storage.max_raw_payload_bytes,
        max_raw_payload_store_bytes=config.storage.max_raw_payload_store_bytes,
        max_raw_payload_count=config.storage.max_raw_payload_count,
    ) if args.save or args.save_raw_payloads else None
    publisher = SupabasePublisher() if args.supabase else None
    instances = build_active_scrapers(config)
    raw_bm = (args.bookmakers or get_env_secret("SUREBET_BOOKMAKERS") or "").strip()
    if raw_bm:
        wanted = {b.strip().lower() for b in raw_bm.split(",") if b.strip()}
        for k in list(instances.keys()):
            if k not in wanted:
                sc = instances.pop(k)
                if callable(getattr(sc, "close", None)):
                    sc.close()
    state = MonitorState()

    if args.once:
        try:
            run_cycle(
                config,
                db,
                args.save,
                instances=instances,
                evaluate_arbs=args.arbs,
                state=state,
                publisher=publisher,
            )
        finally:
            for sc in instances.values():
                if callable(getattr(sc, "close", None)):
                    sc.close()
            if publisher is not None:
                publisher.close()
            if db is not None:
                db.close()
        return 0

    # Bucle 24/7 no bloquejant amb prevenció de solapaments
    next_due: Dict[str, float] = {k: 0.0 for k in instances}
    initial_free_pending: Set[str] = {k for k in instances if k != "bet365"}
    bet365_warmup_deadline = (time.monotonic() + 90.0) if ("bet365" in instances and initial_free_pending) else 0.0
    in_flight: Dict[str, Future[ScraperRunResult]] = {}
    last_prune = time.monotonic()

    with ThreadPoolExecutor(max_workers=max(1, min(7, len(instances)))) as pool:
        try:
            while True:
                now_mono = time.monotonic()
                dirty = False
                pending_db_saves: List[Tuple[BaseScraper, ScraperRunResult]] = []

                # 1. Recollir tasques acabades (memòria immediata; escriptura a SQLite després de publicar)
                for k in list(in_flight.keys()):
                    fut = in_flight[k]
                    if fut.done():
                        del in_flight[k]
                        initial_free_pending.discard(k)
                        scraper = instances[k]
                        res = None
                        try:
                            res = fut.result()
                            _apply_scraper_result(scraper, res, db, args.save, state, defer_db=True)
                            if args.save and db is not None:
                                pending_db_saves.append((scraper, res))
                        except Exception as exc:
                            state.latest_records.pop(k, None)
                            state.bookmakers_status[k] = {
                                "status": "error",
                                "last_attempt_status": "error",
                                "last_error": str(exc),
                            }
                        dirty = True
                        interval = max(10, int(config.scrapers[k].interval_seconds))
                        retry_after = res.retry_after_seconds if res is not None else None
                        next_due[k] = time.monotonic() + max(interval, retry_after or 0.0)

                # 2. Llançar només els scrapers deguts que NO estiguin ja en execució
                for k, t_due in next_due.items():
                    if k == "bet365" and initial_free_pending and now_mono < bet365_warmup_deadline:
                        continue
                    if k not in in_flight and now_mono >= t_due:
                        if k == "bet365":
                            bet365_warmup_deadline = 0.0
                        in_flight[k] = pool.submit(instances[k].run_cycle)

                # 3. Recàlcul incremental només quan hi ha resultats nous
                if dirty:
                    _evaluate_and_publish(
                        state, instances, publisher, evaluate_arbs=args.arbs,
                        config=config, db=db, save=args.save, in_flight=in_flight, next_due=next_due,
                    )

                # 3b. Persistència diferida a SQLite (no caduca la finestra de 45 s de Bet365)
                for sc, res in pending_db_saves:
                    try:
                        _persist_scraper_result(sc, res, db)
                    except Exception as exc:
                        logger.warning("SQLite: error persistint cicle de %s: %s", sc.key, exc)

                # 4. Retenció SQLite horària
                if db is not None and (now_mono - last_prune) >= 3600.0:
                    db.prune(
                        odds_days=config.storage.retention_days_odds,
                        runs_days=config.storage.retention_days_runs,
                        raws_days=config.storage.retention_days_raw,
                    )
                    last_prune = now_mono

                time.sleep(1.0)
        except KeyboardInterrupt:
            print("Aturada manual.")
        finally:
            for sc in instances.values():
                if callable(getattr(sc, "close", None)):
                    sc.close()
            if publisher is not None:
                publisher.close()
            if db is not None:
                db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
