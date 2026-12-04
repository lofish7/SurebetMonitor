"""Tests del client HTTP (amb mocks explícits) i de la persistència SQLite."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

import requests

from core.http_client import FetchResult, fetch_text, new_session
from core.errors import ConfigError
from core.config import load_config
from storage.database import Database
from core.schemas import OddsRecord, Phase


# ------------------------------------------------------------- http client

class FakeResponse:
    def __init__(self, status=200, text="ok", headers=None):
        self.status_code = status
        self.text = text
        self.headers = headers or {}


class TestFetchText:
    def test_ok_response(self, monkeypatch):
        session = new_session()
        monkeypatch.setattr(session, "get", lambda url, timeout, headers=None:
                            FakeResponse(200, "contingut", {"Content-Length": "9"}))
        result = fetch_text(session, "https://example.com/x")
        assert result.ok and result.status == 200
        assert result.bytes_transferred == 9
        assert result.error is None

    def test_403_classified_blocked(self, monkeypatch):
        session = new_session()
        monkeypatch.setattr(session, "get", lambda url, timeout, headers=None:
                            FakeResponse(403, "Forbidden"))
        result = fetch_text(session, "https://example.com/x")
        assert result.error == "blocked"

    def test_429_with_retry_after(self, monkeypatch):
        session = new_session()
        monkeypatch.setattr(session, "get", lambda url, timeout, headers=None:
                            FakeResponse(429, "slow down", {"Retry-After": "7"}))
        result = fetch_text(session, "https://example.com/x")
        assert result.error == "rate_limited"
        assert result.retry_after == 7.0

    def test_timeout_classified(self, monkeypatch):
        session = new_session()
        def raise_timeout(url, timeout, headers=None):
            raise requests.Timeout()
        monkeypatch.setattr(session, "get", raise_timeout)
        result = fetch_text(session, "https://example.com/x")
        assert result.error == "timeout"

    def test_network_exception_classified(self, monkeypatch):
        session = new_session()
        def raise_net(url, timeout, headers=None):
            raise requests.ConnectionError("boom")
        monkeypatch.setattr(session, "get", raise_net)
        result = fetch_text(session, "https://example.com/x")
        assert result.error == "network"

    def test_session_ignores_env_proxies(self):
        session = new_session()
        assert session.trust_env is False


class TestFetchCurl:
    def test_curl_success(self, fake_curl):
        from core.http_client import fetch_text_curl
        fake_curl.responses.append({"returncode": 0, "stdout": "<html>PRELOADED</html>"})
        result = fetch_text_curl("https://example.com")
        assert result.ok
        assert fake_curl.calls[0]["url"] == "https://example.com"
        assert "-s" in fake_curl.calls[0]["cmd"]

    def test_curl_timeout(self, fake_curl):
        from core.http_client import fetch_text_curl
        fake_curl.responses.append({"returncode": 28, "stdout": ""})
        result = fetch_text_curl("https://example.com")
        assert result.error == "timeout"

    def test_curl_blocked_markers(self, fake_curl):
        from core.http_client import fetch_text_curl
        fake_curl.responses.append({"returncode": 0, "stdout": "<html>Access Denied</html>"})
        result = fetch_text_curl("https://example.com")
        assert result.error == "blocked"


# ----------------------------------------------------------------- config

class TestConfig:
    def test_load_default_config(self):
        config = load_config()
        assert "winamax" in config.scrapers
        assert "betway" in config.scrapers
        assert config.http.max_attempts >= 1
        assert config.storage.retention_days_odds > 0
        assert 0 < config.storage.retention_days_raw <= 7
        assert config.storage.max_raw_payload_bytes <= 2 * 1024 * 1024
        assert config.storage.max_raw_payload_store_bytes <= 25 * 1024 * 1024

    def test_missing_config_raises(self, tmp_path):
        with pytest.raises(ConfigError):
            load_config(tmp_path / "no_existeix.json")

    def test_invalid_json_raises(self, tmp_path):
        bad = tmp_path / "bad.json"
        bad.write_text("{invalid", encoding="utf-8")
        with pytest.raises(ConfigError):
            load_config(bad)


# ----------------------------------------------------------------- storage

def _record(i=0, **overrides) -> OddsRecord:
    base = dict(
        bookmaker="winamax", sport="soccer", market_type="1X2", selection="HOME",
        decimal_odds=2.10 + i * 0.01,
        event_id=f"event_{i}", competition="soccer_laliga_es",
        participants=("A", "B"),
        start_time_utc=datetime(2026, 11, 29, 20, 0, tzinfo=timezone.utc),
        phase=Phase.PREMATCH, market_period="ft",
        captured_at=datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc),
    )
    base.update(overrides)
    return OddsRecord(**base)


class TestDatabase:
    def test_save_and_query(self, tmp_path):
        db = Database(tmp_path / "test.db")
        try:
            later = datetime(2026, 11, 24, 12, 30, tzinfo=timezone.utc)
            saved = db.save_records([_record(0), _record(1, captured_at=later)])
            assert saved == 2
            rows = db.latest_odds("winamax")
            assert len(rows) == 2
            assert rows[0]["event_id"] == "event_1"   # més recent primer
            events = db.conn.execute("SELECT COUNT(*) n FROM events").fetchone()
            assert events["n"] == 2
        finally:
            db.close()

    def test_invalid_record_rejected(self, tmp_path):
        db = Database(tmp_path / "test.db")
        try:
            bad = _record(decimal_odds=0.5)
            with pytest.raises(Exception):
                db.save_records([bad])
        finally:
            db.close()

    def test_raw_payload_roundtrip(self, tmp_path):
        import zlib
        db = Database(tmp_path / "test.db")
        try:
            now = datetime.now(timezone.utc)
            ref = db.save_raw_payload("winamax", "payload-d proves", now)
            row = db.conn.execute("SELECT * FROM raw_payloads").fetchone()
            assert row["sha256"] == ref
            assert zlib.decompress(row["content_zlib"]).decode() == "payload-d proves"
        finally:
            db.close()

    def test_raw_payload_size_retention_and_store_caps(self, tmp_path):
        db = Database(
            tmp_path / "bounded.db", retention_days_raw=1, max_raw_payload_bytes=100,
            max_raw_payload_store_bytes=180, max_raw_payload_count=1,
        )
        try:
            now = datetime.now(timezone.utc)
            first = db.save_raw_payload("winamax", "first", now)
            second = db.save_raw_payload("winamax", "second", now)
            assert first and second and first != second
            assert db.save_raw_payload("winamax", "x" * 101, now) is None
            assert db.save_raw_payload("winamax", "stale", now - timedelta(days=2)) is None
            rows = db.conn.execute("SELECT sha256 FROM raw_payloads").fetchall()
            assert [row["sha256"] for row in rows] == [second]
            assert db._raw_storage_bytes() <= 180
        finally:
            db.close()

    def test_record_run_and_stats(self, tmp_path):
        db = Database(tmp_path / "test.db")
        try:
            now = datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc)
            db.record_run("winamax", now, now, "ok", records_saved=5, duration_ms=900)
            assert db.stats()["scraper_runs"] == 1
        finally:
            db.close()

    def test_prune_removes_old_rows(self, tmp_path):
        db = Database(tmp_path / "test.db")
        try:
            old = datetime(2020, 1, 1, tzinfo=timezone.utc)
            rec = _record()
            object.__setattr__(rec, "captured_at", old)   # frozen dataclass: forçar data vella
            db.save_records([rec])
            result = db.prune(odds_days=30, runs_days=0, raws_days=0)
            assert result.get("odds_deleted", 0) == 1
            assert db.stats()["odds_snapshots"] == 0
        finally:
            db.close()

    def test_upsert_event_idempotent(self, tmp_path):
        db = Database(tmp_path / "test.db")
        try:
            db.save_records([_record(0), _record(0)])   # mateix event dos cops
            events = db.conn.execute("SELECT COUNT(*) n FROM events").fetchone()
            assert events["n"] == 1
            assert db.stats()["odds_snapshots"] == 2    # snapshots sí append-only
        finally:
            db.close()
