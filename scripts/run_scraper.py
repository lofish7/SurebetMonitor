#!/usr/bin/env python3
"""Execució individual d'un scraper des de la terminal.

Ús:
    python scripts/run_scraper.py winamax --once [--save | --save-raw-payloads] [--dry-run]
    python scripts/run_scraper.py betway --once [--save]

- --once    un sol cicle (mode default)
- --save    persisteix snapshots i execucions; també raws si la config els habilita
- --save-raw-payloads persisteix només projeccions raw segures, explícitament
- sense aquestes opcions no s'obre SQLite ni s'hi escriuen payloads
- --dry-run no toca xarxa ni disc: només carrega configuració i valida
"""
from __future__ import annotations

import argparse
import logging
import sys
from dataclasses import replace
from pathlib import Path

# Permetre executar des d'arrel o des de scripts/
PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from core.config import configure_raw_persistence, load_config  # noqa: E402
from core.errors import ConfigError              # noqa: E402
from storage.database import Database            # noqa: E402
from storage.local_prediccions_hook import trigger_local_prediccions_winamax_refresh  # noqa: E402
from scrapers import SCRAPERS, build_scraper     # noqa: E402
from core.logging_setup import setup_logging     # noqa: E402


def main(argv: list | None = None) -> int:
    parser = argparse.ArgumentParser(description="Executa un scraper de casa d'apostes")
    parser.add_argument("scraper", help=f"clau del scraper: {sorted(SCRAPERS) or '(cap implementat)'}")
    parser.add_argument("--once", action="store_true", default=True, help="un sol cicle (default)")
    parser.add_argument("--save", action="store_true", help="guarda els resultats a SQLite")
    parser.add_argument(
        "--save-raw-payloads", action="store_true",
        help="guarda només projeccions raw segures a SQLite (opt-in explícit)",
    )
    parser.add_argument("--dry-run", action="store_true", help="valida config sense accedir a xarxa")
    parser.add_argument("--config", help="ruta alternativa del fitxer de configuració")
    args = parser.parse_args(argv)

    try:
        config = load_config(args.config)
    except ConfigError as exc:
        print(f"[CONFIG ERROR] {exc}")
        return 2

    if args.dry_run:
        print(f"[DRY-RUN] config OK: {config.config_path}; scrapers configurats: {sorted(config.scrapers)}")
        return 0

    configure_raw_persistence(
        config.storage, save_snapshots=args.save, save_raw_payloads=args.save_raw_payloads
    )

    setup_logging(config.logging, level="INFO")

    if args.scraper not in SCRAPERS:
        print(f"[ERROR] scraper '{args.scraper}' no implementat. Disponibles: {sorted(SCRAPERS)}")
        return 2

    scraper = build_scraper(args.scraper, config)
    result = scraper.run_cycle()
    print(result.summary())

    if args.save or args.save_raw_payloads:
        db = Database(
            config.storage.db_path,
            retention_days_raw=config.storage.retention_days_raw,
            max_raw_payload_bytes=config.storage.max_raw_payload_bytes,
            max_raw_payload_store_bytes=config.storage.max_raw_payload_store_bytes,
            max_raw_payload_count=config.storage.max_raw_payload_count,
        )
        try:
            take_raw_payloads = getattr(scraper, "take_raw_payloads", None)
            pending_raws = take_raw_payloads() if callable(take_raw_payloads) else None
            saved_raw_refs = set()
            saved_raw_count = 0
            if pending_raws:
                for expected_ref, (payload, fetched_at) in pending_raws.items():
                    try:
                        stored_ref = db.save_raw_payload(scraper.key, payload, fetched_at)
                    except Exception as exc:
                        logging.getLogger(__name__).warning(
                            "Winamax: no s'ha pogut persistir un payload segur (%s)", type(exc).__name__
                        )
                        continue
                    if stored_ref == expected_ref:
                        saved_raw_refs.add(stored_ref)
                        saved_raw_count += 1
            if pending_raws is not None:
                result.records_list = [
                    replace(record, raw_ref=record.raw_ref if record.raw_ref in saved_raw_refs else None)
                    for record in result.records_list
                ]
            if saved_raw_count:
                print(f"[DB] {saved_raw_count} projeccions segures guardades a {config.storage.db_path}")
            if args.save:
                saved = db.save_records(result.records_list, save_events=True)
                print(f"[DB] {saved} snapshots guardats a {config.storage.db_path}")

                # Registrar la run a scraper_runs
                db.record_run(
                    bookmaker=scraper.key,
                    started_at=result.started_at,
                    finished_at=result.finished_at,
                    status=result.status,
                    events_seen=result.events_seen,
                    records_saved=saved,
                    bytes_transferred=result.bytes_transferred,
                    duration_ms=result.duration_ms,
                    cpu_seconds=result.cpu_seconds,
                )
        finally:
            db.close()
        if args.save and scraper.key == "winamax" and result.status == "ok":
            trigger_local_prediccions_winamax_refresh(
                config.storage.db_path,
                bookmaker=scraper.key,
                status=result.status,
                wait_seconds=20.0,
            )
    return 0 if result.status in ("ok", "partial") else 1


if __name__ == "__main__":
    raise SystemExit(main())
