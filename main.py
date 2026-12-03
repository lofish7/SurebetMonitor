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
import sys
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

PROJECT_ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(PROJECT_ROOT))

from core.config import get_env_secret, load_config      # noqa: E402
from core.logging_setup import setup_logging             # noqa: E402
from core.schemas import OddsRecord, Phase, utcnow       # noqa: E402
from engine.calculator import SurebetOpportunity         # noqa: E402
from engine.matcher import find_arbitrage_opportunities  # noqa: E402
from scrapers import SCRAPERS, build_scraper             # noqa: E402
from scrapers.base import BaseScraper, ScraperRunResult  # noqa: E402
from storage.database import Database                    # noqa: E402
from storage.supabase_publisher import SupabasePublisher, serialize_opportunity  # noqa: E402


@dataclass
class MonitorState:
    """Estat en memòria de les últimes quotes fresques i estat operatiu per casa."""

    latest_records: Dict[str, List[OddsRecord]] = field(default_factory=dict)
    bookmakers_status: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    last_opportunities: List[SurebetOpportunity] = field(default_factory=list)
    verify_cooldowns: Dict[Tuple[str, str, str], float] = field(default_factory=dict)
    last_bet365_verify_mono: float = 0.0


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


def _apply_scraper_result(
    scraper: BaseScraper,
    result: ScraperRunResult,
    db: Optional[Database],
    save: bool,
    state: MonitorState,
) -> bool:
    saved_count = 0
    if save and db is not None:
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

    _update_bookie_status(state, scraper, result, saved_count=saved_count)

    if result.status == "ok":
        state.latest_records[scraper.key] = list(result.records_list)
        return True
    # Mai reutilitzar quotes velles d'una casa que ha fallat o s'ha bloquejat
    state.latest_records.pop(scraper.key, None)
    return False


def _parse_leg_ts(raw_iso: Optional[str]) -> Optional[float]:
    if not raw_iso:
        return None
    try:
        dt = datetime.fromisoformat(str(raw_iso).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def _merge_verified_records(
    state: MonitorState,
    bookmaker: str,
    event_id: str,
    market_id: Optional[str],
    fresh_records: List[OddsRecord],
) -> None:
    """Substitueix en memòria les quotes de l'esdeveniment (o mercat Betfair) verificat."""
    prev = state.latest_records.get(bookmaker, [])
    eid_str = str(event_id)
    mid_str = str(market_id or "")
    if bookmaker == "betfair_sportsbook" and mid_str:
        kept = [r for r in prev if not (str(r.event_id or "") == eid_str and str(r.market_id or "") == mid_str)]
    else:
        kept = [r for r in prev if str(r.event_id or "") != eid_str]
    kept.extend(fresh_records)
    state.latest_records[bookmaker] = kept


def _collect_records(state: MonitorState) -> List[OddsRecord]:
    out: List[OddsRecord] = []
    for recs in state.latest_records.values():
        out.extend(recs)
    return out


def _verify_candidate_surebets(
    state: MonitorState,
    instances: Dict[str, BaseScraper],
    *,
    config: Any = None,
    db: Optional[Database] = None,
    save: bool = False,
    in_flight: Optional[Dict[str, Future]] = None,
    next_due: Optional[Dict[str, float]] = None,
    prematch_stale_s: float = 25.0,
    live_stale_s: float = 3.0,
    bet365_stale_s: float = 45.0,
    bet365_cooldown_s: float = 90.0,
    max_candidates: int = 12,
) -> Dict[str, int]:
    """Doble verificació sota demanda (Stage 1 gratis + Stage 2 Bet365 protegit per cooldown)."""
    all_records = _collect_records(state)
    if not all_records:
        return {"before": 0, "free_checks": 0, "b365_check": 0, "after": 0}

    candidates = [
        o for o in find_arbitrage_opportunities(
            all_records,
            min_roi=0.01,
            max_live_age_seconds=90.0,
            max_live_skew_seconds=90.0,
        )
        if o.roi_percent > 0.0
    ][:max_candidates]
    if not candidates:
        return {"before": 0, "free_checks": 0, "b365_check": 0, "after": 0}

    now_epoch = utcnow().timestamp()
    now_mono = time.monotonic()
    running_keys = set(in_flight.keys()) if in_flight else set()

    # Stage 1: re-consulta quirúrgica gratuïta d'esdeveniment únic (PAF, Jokerbet, Winamax, Betfair, Betway)
    tasks: Dict[Tuple[str, str, str], Tuple[str, Optional[str], Phase]] = {}
    for opp in candidates:
        is_live = opp.phase == Phase.LIVE.value
        leg_times = [_parse_leg_ts(l.captured_at) for l in opp.legs]
        valid_times = [t for t in leg_times if t is not None]
        max_leg_ts = max(valid_times) if valid_times else now_epoch
        skew_s = (max_leg_ts - min(valid_times)) if len(valid_times) >= 2 else 0.0
        any_live_stale = is_live and (
            skew_s >= live_stale_s
            or any((now_epoch - t) >= live_stale_s for t in valid_times)
        )

        for leg, l_ts in zip(opp.legs, leg_times):
            bk = leg.bookmaker
            if bk == "bet365" or bk not in instances or bk in running_keys or not leg.event_id:
                continue
            age_s = (now_epoch - l_ts) if l_ts is not None else 9999.0
            rel_lag_s = (max_leg_ts - l_ts) if l_ts is not None else 0.0
            need_verify = (
                any_live_stale
                if is_live
                else (age_s >= prematch_stale_s or rel_lag_s >= prematch_stale_s)
            )
            if not need_verify:
                continue
            mkt_scope = str(leg.market_id or "") if bk == "betfair_sportsbook" else ""
            cd_key = (bk, str(leg.event_id), mkt_scope)
            cd_window = 4.0 if is_live else 15.0
            if (now_mono - state.verify_cooldowns.get(cd_key, 0.0)) < cd_window:
                continue
            state.verify_cooldowns[cd_key] = now_mono
            ph_enum = Phase.LIVE if is_live else Phase.PREMATCH
            tasks[cd_key] = (opp.sport, leg.market_id, ph_enum)

    free_checks = 0
    if tasks:
        def _run_one(item: Tuple[Tuple[str, str, str], Tuple[str, Optional[str], Phase]]):
            (bk, eid, mkt_scope), (sp, mid, ph_enum) = item
            recs = instances[bk].fetch_event(eid, market_id=mid or mkt_scope or None, sport=sp, phase=ph_enum)
            return bk, eid, (mid or mkt_scope or None), recs

        with ThreadPoolExecutor(max_workers=min(6, len(tasks))) as pool:
            for bk, eid, mid, recs in pool.map(_run_one, tasks.items()):
                if recs is not None:
                    _merge_verified_records(state, bk, eid, mid, recs)
                    free_checks += 1

    # Stage 2: només si sobreviu una surebet amb Bet365 i la foto té > bet365_stale_s, refresca MoviOdds sota cooldown
    b365_check = 0
    if "bet365" in instances and "bet365" not in running_keys:
        mid_records = _collect_records(state)
        surviving = [
            o for o in find_arbitrage_opportunities(mid_records, min_roi=0.01)
            if o.roi_percent > 0.0
        ]
        now_epoch2 = utcnow().timestamp()
        need_b365 = False
        for opp in surviving:
            for leg in opp.legs:
                if leg.bookmaker == "bet365":
                    l_ts = _parse_leg_ts(leg.captured_at)
                    if l_ts is None or (now_epoch2 - l_ts) >= bet365_stale_s:
                        need_b365 = True
                        break
            if need_b365:
                break

        if need_b365 and (time.monotonic() - state.last_bet365_verify_mono) >= bet365_cooldown_s:
            res = instances["bet365"].run_cycle()
            _apply_scraper_result(instances["bet365"], res, db, save, state)
            now_after = time.monotonic()
            state.last_bet365_verify_mono = now_after
            b365_check = 1
            if next_due is not None and config is not None and "bet365" in config.scrapers:
                next_due["bet365"] = now_after + max(10, int(config.scrapers["bet365"].interval_seconds))

    after_cnt = len([o for o in find_arbitrage_opportunities(_collect_records(state), min_roi=0.01) if o.roi_percent > 0.0])
    if free_checks or b365_check:
        print(f"[VERIFY] free_checks={free_checks} b365_check={b365_check} | candidatas={len(candidates)} -> confirmadas={after_cnt}")
    return {"before": len(candidates), "free_checks": free_checks, "b365_check": b365_check, "after": after_cnt}


def _evaluate_and_publish(
    state: MonitorState,
    instances: Dict[str, BaseScraper],
    publisher: Optional[SupabasePublisher],
    *,
    evaluate_arbs: bool,
    min_roi: float = -1.0,
    verify_candidates: bool = True,
    config: Any = None,
    db: Optional[Database] = None,
    save: bool = False,
    in_flight: Optional[Dict[str, Future]] = None,
    next_due: Optional[Dict[str, float]] = None,
) -> List[SurebetOpportunity]:
    if verify_candidates and (evaluate_arbs or (publisher is not None and publisher.is_configured)):
        _verify_candidate_surebets(
            state,
            instances,
            config=config,
            db=db,
            save=save,
            in_flight=in_flight,
            next_due=next_due,
        )

    all_records = _collect_records(state)

    opps: List[SurebetOpportunity] = []
    if (evaluate_arbs or (publisher is not None and publisher.is_configured)) and all_records:
        opps = find_arbitrage_opportunities(all_records, min_roi=min_roi)
    state.last_opportunities = opps

    pos_opps = [o for o in opps if o.roi_percent > 0.0]
    if evaluate_arbs and pos_opps:
        print(f"[ENGINE] {len(pos_opps)} surebets positives detectades (total finestra={len(opps)}):")
        for o in pos_opps[:10]:
            legs_txt = " | ".join(f"{l.bookmaker}:{l.outcome_label}@{l.odd}" for l in o.legs)
            print(f"  [+{o.roi_percent:.2f}%] {o.sport} {o.event_title} [{o.market_key}] -> {legs_txt}")

    if publisher is not None and publisher.is_configured:
        # Mapa auxiliar per capturar timestamp real i competició de cada cama
        cap_map: Dict[str, str] = {}
        for r in all_records:
            cap_map[f"{r.bookmaker}|{r.selection}"] = r.captured_at.isoformat()

        serialized = [
            serialize_opportunity(o, leg_captured_at=cap_map)
            for o in opps[:100]
        ]
        b365 = instances.get("bet365")
        quota_info = b365.quota.status() if (b365 is not None and hasattr(b365, "quota")) else None
        summary = {
            "total_records": len(all_records),
            "opportunities_count": len(pos_opps),
            "near_arbs_count": len(opps) - len(pos_opps),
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

    with ThreadPoolExecutor(max_workers=min(max_workers, len(target_keys))) as pool:
        futs: Dict[Future[ScraperRunResult], BaseScraper] = {
            pool.submit(scrapers_map[k].run_cycle): scrapers_map[k]
            for k in target_keys
        }
        for fut, scraper in futs.items():
            result = fut.result()
            if _apply_scraper_result(scraper, result, db, save, st):
                total_ok += 1

    _evaluate_and_publish(
        st,
        scrapers_map,
        publisher,
        evaluate_arbs=evaluate_arbs,
        config=config,
        db=db,
        save=save,
    )
    return total_ok


def main(argv: list | None = None) -> int:
    parser = argparse.ArgumentParser(description="Monitor de quotes multiesportiu 24/7")
    parser.add_argument("--once", action="store_true", help="un sol cicle concurrent i surt")
    parser.add_argument("--save", action="store_true", help="persistir a SQLite")
    parser.add_argument("--arbs", action="store_true", help="avaluar surebets en temps real")
    parser.add_argument("--supabase", action="store_true", help="publicar oportunitats i estat a Supabase")
    parser.add_argument("--bookmakers", type=str, default="", help="llista separada per comes de cases a executar")
    args = parser.parse_args(argv)

    config = load_config()
    setup_logging(config.logging)
    db = Database(config.storage.db_path) if args.save else None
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
    in_flight: Dict[str, Future[ScraperRunResult]] = {}
    last_prune = time.monotonic()

    with ThreadPoolExecutor(max_workers=max(1, min(7, len(instances)))) as pool:
        try:
            while True:
                now_mono = time.monotonic()
                dirty = False

                # 1. Recollir tasques acabades
                for k in list(in_flight.keys()):
                    fut = in_flight[k]
                    if fut.done():
                        del in_flight[k]
                        scraper = instances[k]
                        try:
                            res = fut.result()
                            _apply_scraper_result(scraper, res, db, args.save, state)
                            dirty = True
                        except Exception as exc:
                            state.latest_records.pop(k, None)
                            state.bookmakers_status[k] = {
                                "status": "error",
                                "last_attempt_status": "error",
                                "last_error": str(exc),
                            }
                        interval = max(10, int(config.scrapers[k].interval_seconds))
                        next_due[k] = time.monotonic() + interval

                # 2. Llançar només els scrapers deguts que NO estiguin ja en execució
                for k, t_due in next_due.items():
                    if k not in in_flight and now_mono >= t_due:
                        in_flight[k] = pool.submit(instances[k].run_cycle)

                # 3. Recàlcul incremental només quan hi ha resultats nous
                if dirty:
                    _evaluate_and_publish(
                        state,
                        instances,
                        publisher,
                        evaluate_arbs=args.arbs,
                        config=config,
                        db=db,
                        save=args.save,
                        in_flight=in_flight,
                        next_due=next_due,
                    )

                # 4. Retenció SQLite horària
                if db is not None and (now_mono - last_prune) >= 3600.0:
                    db.prune(
                        odds_days=config.storage.retention_days_odds,
                        runs_days=config.storage.retention_days_runs,
                        raws_days=config.storage.retention_days_odds,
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
