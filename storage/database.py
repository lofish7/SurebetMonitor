"""Emmagatzematge mínim amb SQLite (stdlib, mode WAL).

Disseny:
- `events`: catàleg d'esdeveniments vistos per casa (upsert).
- `odds_snapshots`: històric append-only de quotes amb timestamp de consulta.
- `raw_payloads`: payloads originals comprimits (zlib) per depuració,
  referenciats per sha256 (raw_ref a OddsRecord).
- `scraper_runs`: mètriques d'execució per cicle (latència, volum, errors).

Retenció: `prune()` esborra snapshots/raws/runs més vells que la política
configurada. Es pot desactivar posant retention_days <= 0.
"""
from __future__ import annotations

import hashlib
import sqlite3
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Optional

from core.errors import StorageError
from core.schemas import OddsRecord

_SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    bookmaker     TEXT NOT NULL,
    event_id      TEXT,
    sport         TEXT NOT NULL,
    competition   TEXT,
    participants  TEXT,
    start_time_utc TEXT,
    phase         TEXT,
    event_url     TEXT,
    first_seen_at TEXT NOT NULL,
    last_seen_at  TEXT NOT NULL,
    PRIMARY KEY (bookmaker, sport, event_id, competition)
);
CREATE TABLE IF NOT EXISTS odds_snapshots (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    bookmaker     TEXT NOT NULL,
    event_id      TEXT,
    sport         TEXT NOT NULL,
    competition   TEXT,
    market_type   TEXT NOT NULL,
    market_period TEXT,
    market_line   TEXT,
    market_variant TEXT,
    selection     TEXT NOT NULL,
    market_id     TEXT,
    selection_id  TEXT,
    decimal_odds  REAL,
    odds_status   TEXT NOT NULL,
    phase         TEXT,
    start_time_utc TEXT,
    captured_at   TEXT NOT NULL,
    source_updated_at TEXT,
    event_url     TEXT,
    liquidity     REAL,
    commission_rate REAL,
    raw_ref       TEXT,
    scraper_version TEXT,
    is_boosted    INTEGER DEFAULT 0,
    max_stake     REAL,
    boost_label   TEXT,
    settlement_rule TEXT
);
CREATE INDEX IF NOT EXISTS idx_odds_lookup
    ON odds_snapshots (bookmaker, sport, event_id, market_type, captured_at);
CREATE INDEX IF NOT EXISTS idx_odds_captured_at
    ON odds_snapshots (captured_at);
CREATE TABLE IF NOT EXISTS raw_payloads (
    sha256      TEXT PRIMARY KEY,
    bookmaker   TEXT NOT NULL,
    fetched_at  TEXT NOT NULL,
    size_bytes  INTEGER,
    content_zlib BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS scraper_runs (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    bookmaker     TEXT NOT NULL,
    started_at    TEXT NOT NULL,
    finished_at   TEXT,
    status        TEXT NOT NULL,
    events_seen   INTEGER DEFAULT 0,
    records_saved INTEGER DEFAULT 0,
    bytes_transferred INTEGER DEFAULT 0,
    duration_ms   INTEGER,
    cpu_seconds   REAL,
    error         TEXT
);
"""

_EXTRA_ODDS_COLUMNS = (
    ("is_boosted", "INTEGER DEFAULT 0"),
    ("max_stake", "REAL"),
    ("boost_label", "TEXT"),
    ("settlement_rule", "TEXT"),
)

_UPSERT_EVENT_SQL = (
    "INSERT INTO events (bookmaker, event_id, sport, competition, participants, "
    "start_time_utc, phase, event_url, first_seen_at, last_seen_at) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
    "ON CONFLICT (bookmaker, sport, event_id, competition) DO UPDATE SET "
    "participants=excluded.participants, start_time_utc=excluded.start_time_utc, "
    "phase=excluded.phase, event_url=excluded.event_url, last_seen_at=excluded.last_seen_at"
)

_INSERT_ODDS_SQL = (
    "INSERT INTO odds_snapshots (bookmaker, event_id, sport, competition, market_type, "
    "market_period, market_line, market_variant, selection, market_id, selection_id, "
    "decimal_odds, odds_status, phase, start_time_utc, captured_at, source_updated_at, "
    "event_url, liquidity, commission_rate, raw_ref, scraper_version, "
    "is_boosted, max_stake, boost_label, settlement_rule) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)


def _iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.astimezone(timezone.utc).isoformat() if dt else None


class Database:
    def __init__(
        self,
        db_path: str | Path,
        *,
        retention_days_raw: int = 7,
        max_raw_payload_bytes: int = 2 * 1024 * 1024,
        max_raw_payload_store_bytes: int = 25 * 1024 * 1024,
        max_raw_payload_count: int = 256,
    ):
        self.db_path = Path(db_path)
        self.retention_days_raw = int(retention_days_raw)
        self.max_raw_payload_bytes = max(1, int(max_raw_payload_bytes))
        self.max_raw_payload_store_bytes = max(1, int(max_raw_payload_store_bytes))
        self.max_raw_payload_count = max(1, int(max_raw_payload_count))
        try:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            self.conn = sqlite3.connect(str(self.db_path))
            self.conn.row_factory = sqlite3.Row
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA synchronous=NORMAL")
            self.conn.executescript(_SCHEMA)
            self._ensure_migrations()
            self.conn.commit()
            self._trim_raw_payloads()
        except sqlite3.Error as exc:
            raise StorageError(f"No s'ha pogut obrir la BD {db_path}: {exc}") from exc

    def _ensure_migrations(self) -> None:
        existing = {
            row["name"]
            for row in self.conn.execute("PRAGMA table_info(odds_snapshots)").fetchall()
        }
        for col, col_type in _EXTRA_ODDS_COLUMNS:
            if col not in existing:
                self.conn.execute(f"ALTER TABLE odds_snapshots ADD COLUMN {col} {col_type}")

    def close(self) -> None:
        try:
            self.conn.close()
        except sqlite3.Error:
            pass

    def _trim_raw_payloads(self) -> None:
        """Aplica retenció i topalls també a dades que ja existien en obrir."""
        try:
            if self.retention_days_raw <= 0:
                self.conn.execute("DELETE FROM raw_payloads")
            else:
                cutoff = _iso(datetime.now(timezone.utc) - timedelta(days=self.retention_days_raw))
                self.conn.execute("DELETE FROM raw_payloads WHERE fetched_at < ?", (cutoff,))
            count = int(self.conn.execute("SELECT COUNT(*) AS n FROM raw_payloads").fetchone()["n"])
            used = self._raw_storage_bytes()
            while count > self.max_raw_payload_count or used > self.max_raw_payload_store_bytes:
                oldest = self.conn.execute(
                    "SELECT sha256, length(sha256) + length(bookmaker) + length(fetched_at) "
                    "+ length(content_zlib) + 32 AS stored_bytes "
                    "FROM raw_payloads ORDER BY fetched_at ASC, sha256 ASC LIMIT 1"
                ).fetchone()
                if oldest is None:
                    break
                self.conn.execute("DELETE FROM raw_payloads WHERE sha256 = ?", (oldest["sha256"],))
                count -= 1
                used -= int(oldest["stored_bytes"])
            self.conn.commit()
        except sqlite3.Error as exc:
            self.conn.rollback()
            raise StorageError(f"Error aplicant els límits de raw_payloads: {exc}") from exc

    # ---------------------------------------------------------------- payloads

    def _raw_storage_bytes(self) -> int:
        row = self.conn.execute(
            "SELECT COALESCE(SUM(length(sha256) + length(bookmaker) + length(fetched_at) "
            "+ length(content_zlib) + 32), 0) AS n FROM raw_payloads"
        ).fetchone()
        return int(row["n"])

    def save_raw_payload(self, bookmaker: str, text: str, fetched_at: datetime) -> Optional[str]:
        """Desa un payload dins dels topalls locals; retorna None si no hi cap.

        El contingut rebut ha d'estar sanititzat abans d'arribar aquí. El límit
        de mida s'aplica al text UTF-8 i al magatzem comprimit, amb retenció i
        expulsió FIFO per mantenir acotat el volum de la taula.
        """
        if self.retention_days_raw <= 0:
            return None
        if fetched_at.astimezone(timezone.utc) < datetime.now(timezone.utc) - timedelta(days=self.retention_days_raw):
            return None
        encoded = text.encode("utf-8")
        if len(encoded) > self.max_raw_payload_bytes:
            return None
        digest = hashlib.sha256(encoded).hexdigest()
        blob = zlib.compress(encoded, level=6)
        fetched_at_text = _iso(fetched_at)
        entry_bytes = len(blob) + len(digest) + len(bookmaker.encode("utf-8")) + len(fetched_at_text or "") + 32
        if entry_bytes > self.max_raw_payload_store_bytes:
            return None
        try:
            cutoff = _iso(datetime.now(timezone.utc) - timedelta(days=self.retention_days_raw))
            self.conn.execute("DELETE FROM raw_payloads WHERE fetched_at < ?", (cutoff,))
            existing = self.conn.execute(
                "SELECT 1 FROM raw_payloads WHERE sha256 = ?", (digest,)
            ).fetchone()
            if existing:
                self.conn.commit()
                return digest

            count = int(self.conn.execute("SELECT COUNT(*) AS n FROM raw_payloads").fetchone()["n"])
            used = self._raw_storage_bytes()
            while count >= self.max_raw_payload_count or used + entry_bytes > self.max_raw_payload_store_bytes:
                oldest = self.conn.execute(
                    "SELECT sha256, length(sha256) + length(bookmaker) + length(fetched_at) "
                    "+ length(content_zlib) + 32 AS stored_bytes "
                    "FROM raw_payloads ORDER BY fetched_at ASC, sha256 ASC LIMIT 1"
                ).fetchone()
                if oldest is None:
                    break
                self.conn.execute("DELETE FROM raw_payloads WHERE sha256 = ?", (oldest["sha256"],))
                count -= 1
                used -= int(oldest["stored_bytes"])

            self.conn.execute(
                "INSERT OR IGNORE INTO raw_payloads (sha256, bookmaker, fetched_at, size_bytes, content_zlib) "
                "VALUES (?, ?, ?, ?, ?)",
                (digest, bookmaker, fetched_at_text, len(encoded), blob),
            )
            self.conn.commit()
        except sqlite3.Error as exc:
            self.conn.rollback()
            raise StorageError(f"Error guardant raw payload: {exc}") from exc
        return digest

    # ------------------------------------------------------------------ events

    def upsert_event(self, record: OddsRecord, seen_at: datetime) -> None:
        participants = "|".join(record.participants) if record.participants else None
        seen_iso = _iso(seen_at)
        try:
            self.conn.execute(
                _UPSERT_EVENT_SQL,
                (record.bookmaker, record.event_id, record.sport, record.competition,
                 participants, _iso(record.start_time_utc), record.phase.value,
                 record.event_url, seen_iso, seen_iso),
            )
        except sqlite3.Error as exc:
            raise StorageError(f"Error fent upsert d'event: {exc}") from exc

    # ------------------------------------------------------------------- odds

    def save_records(self, records: Iterable[OddsRecord], *, save_events: bool = True) -> int:
        """Inserta snapshots append-only en lot. Retorna quants s'han insertat."""
        snapshot_rows = []
        event_dedup = {}
        event_null_rows = []
        for rec in records:
            problems = rec.validation_problems()
            if problems:
                raise StorageError(f"OddsRecord invàlid: {problems}")
            cap_iso = _iso(rec.captured_at)
            start_iso = _iso(rec.start_time_utc)
            snapshot_rows.append((
                rec.bookmaker, rec.event_id, rec.sport, rec.competition, rec.market_type,
                rec.market_period, rec.market_line, rec.market_variant, rec.selection,
                rec.market_id, rec.selection_id, rec.decimal_odds, rec.odds_status.value,
                rec.phase.value, start_iso, cap_iso,
                _iso(rec.source_updated_at), rec.event_url, rec.liquidity,
                rec.commission_rate, rec.raw_ref, rec.scraper_version,
                1 if rec.is_boosted else 0, rec.max_stake, rec.boost_label, rec.settlement_rule,
            ))
            if save_events:
                participants = "|".join(rec.participants) if rec.participants else None
                ev_tuple = (
                    rec.bookmaker, rec.event_id, rec.sport, rec.competition,
                    participants, start_iso, rec.phase.value,
                    rec.event_url, cap_iso, cap_iso,
                )
                if rec.event_id is not None and rec.competition is not None:
                    ekey = (rec.bookmaker, rec.sport, rec.event_id, rec.competition)
                    prev = event_dedup.get(ekey)
                    if prev is None:
                        event_dedup[ekey] = ev_tuple
                    else:
                        first_seen = prev[8] if prev[8] <= cap_iso else cap_iso
                        last_seen = prev[9] if prev[9] >= cap_iso else cap_iso
                        event_dedup[ekey] = (
                            rec.bookmaker, rec.event_id, rec.sport, rec.competition,
                            participants, start_iso, rec.phase.value,
                            rec.event_url, first_seen, last_seen,
                        )
                else:
                    event_null_rows.append(ev_tuple)
        try:
            if save_events:
                event_rows = list(event_dedup.values()) + event_null_rows
                if event_rows:
                    self.conn.executemany(_UPSERT_EVENT_SQL, event_rows)
            if snapshot_rows:
                self.conn.executemany(_INSERT_ODDS_SQL, snapshot_rows)
            self.conn.commit()
        except sqlite3.Error as exc:
            self.conn.rollback()
            raise StorageError(f"Error guardant quotes: {exc}") from exc
        return len(snapshot_rows)

    def latest_odds(self, bookmaker: str, limit: int = 50) -> list:
        rows = self.conn.execute(
            "SELECT * FROM odds_snapshots WHERE bookmaker = ? ORDER BY captured_at DESC LIMIT ?",
            (bookmaker, limit),
        ).fetchall()
        return [dict(row) for row in rows]

    # ------------------------------------------------------------------- runs

    def record_run(self, bookmaker: str, started_at: datetime, finished_at: Optional[datetime],
                   status: str, *, events_seen: int = 0, records_saved: int = 0,
                   bytes_transferred: int = 0, duration_ms: Optional[int] = None,
                   cpu_seconds: Optional[float] = None, error: Optional[str] = None) -> int:
        try:
            cursor = self.conn.execute(
                "INSERT INTO scraper_runs (bookmaker, started_at, finished_at, status, events_seen, "
                "records_saved, bytes_transferred, duration_ms, cpu_seconds, error) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (bookmaker, _iso(started_at), _iso(finished_at), status, events_seen,
                 records_saved, bytes_transferred, duration_ms, cpu_seconds, error),
            )
            self.conn.commit()
            return int(cursor.lastrowid)
        except sqlite3.Error as exc:
            raise StorageError(f"Error registrant run: {exc}") from exc

    # ---------------------------------------------------------------- retenció

    def prune(self, *, odds_days: int = 30, runs_days: int = 90, raws_days: int = 7) -> dict:
        """Esborra dades més velles que la política de retenció (dies)."""
        now = datetime.now(timezone.utc)
        result = {}
        try:
            if odds_days > 0:
                cutoff = _iso(now - timedelta(days=odds_days))
                cur = self.conn.execute("DELETE FROM odds_snapshots WHERE captured_at < ?", (cutoff,))
                result["odds_deleted"] = cur.rowcount
            if runs_days > 0:
                cutoff = _iso(now - timedelta(days=runs_days))
                cur = self.conn.execute("DELETE FROM scraper_runs WHERE started_at < ?", (cutoff,))
                result["runs_deleted"] = cur.rowcount
            if raws_days > 0:
                cutoff = _iso(now - timedelta(days=raws_days))
                cur = self.conn.execute("DELETE FROM raw_payloads WHERE fetched_at < ?", (cutoff,))
                result["raws_deleted"] = cur.rowcount
            self.conn.commit()
        except sqlite3.Error as exc:
            self.conn.rollback()
            raise StorageError(f"Error en la retenció: {exc}") from exc
        return result

    def stats(self) -> dict:
        out = {}
        for table in ("events", "odds_snapshots", "raw_payloads", "scraper_runs"):
            row = self.conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()
            out[table] = row["n"]
        return out
