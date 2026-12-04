"""Tests d'integració per a SupabasePublisher, orquestrador concurrent i tolerància a fallades."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
from types import SimpleNamespace

import httpx

import agent_runner
import main as monitor_main
from core import normalizer as N
from core.config import AppConfig, ScraperConfig
from core.errors import BlockedError, RateLimitedError
from core.schemas import OddsRecord, OddsStatus, Phase
from engine.calculator import calculate_surebet
from scrapers.base import BaseScraper, ScraperRunResult
from storage.database import Database
from storage.supabase_publisher import SupabasePublisher, serialize_opportunity


def _make_opp():
    return calculate_surebet(
        event_title="Valencia vs Sevilla",
        sport="soccer",
        market_key="1X2:ft",
        phase="prematch",
        start_time_utc="2026-11-29T20:00:00+00:00",
        best_odds=[
            {"bookmaker": "winamax", "selection": "HOME", "outcome_label": "1 (Valencia)", "odd": 2.90, "url": "https://winamax.es/m/1"},
            {"bookmaker": "paf", "selection": "DRAW", "outcome_label": "DRAW", "odd": 3.50, "url": "https://paf.es/m/1"},
            {"bookmaker": "jokerbet", "selection": "AWAY", "outcome_label": "2 (Sevilla)", "odd": 3.10, "url": "https://jokerbet.es/m/1"},
        ],
    )


class TestSupabasePublisher:
    def test_unconfigured_returns_false_safely(self, monkeypatch):
        monkeypatch.setattr("storage.supabase_publisher.get_env_secret", lambda k: None)
        pub = SupabasePublisher()
        assert pub.is_configured is False
        assert pub.publish_cycle(bookmakers_status={}, moviodds_quota=None, summary={}, opportunities=[]) is False

    def test_serialize_and_publish_ok_and_network_failure_resilient(self):
        opp = _make_opp()
        assert opp is not None
        now = datetime(2026, 11, 28, 20, 0, tzinfo=timezone.utc)
        ser = serialize_opportunity(opp, competition="LaLiga", now_utc=now)
        assert ser["opportunity_key"] == opp.id
        assert ser["opportunity_type"] == "SUREBET"
        assert ser["sport"] == "soccer"
        assert len(ser["bookmakers"]) == 3
        assert ser["expires_at"] > ser["calculated_at"]

        calls = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request.url.path)
            if request.url.path.endswith("/auth/v1/token"):
                return httpx.Response(200, json={"access_token": "jwt_ok", "expires_in": 3600})
            if request.url.path.endswith("/rpc/publish_monitor_cycle"):
                return httpx.Response(200, json={"upserted": 1})
            return httpx.Response(404)

        pub = SupabasePublisher(
            url="https://example.supabase.co",
            publishable_key="sb_pub_test",
            agent_email="agent@test.local",
            agent_password="secret",
        )
        pub._client = httpx.Client(transport=httpx.MockTransport(handler))
        ok = pub.publish_cycle(
            bookmakers_status={"winamax": {"status": "active"}},
            moviodds_quota={"local_monthly_used": 1, "preventive_global_stop": 480},
            summary={"opportunities_count": 1},
            opportunities=[ser],
        )
        assert ok is True
        assert "/rest/v1/rpc/publish_monitor_cycle" in calls

        # Simular Supabase caigut temporalment -> retorna False sense excepció
        def failing_handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("network down")

        pub._client = httpx.Client(transport=httpx.MockTransport(failing_handler))
        assert pub.publish_cycle(bookmakers_status={}, moviodds_quota=None, summary={}, opportunities=[ser]) is False
        pub.close()


class TestWinamaxRawPayloadPipeline:
    def test_apply_scraper_result_persists_sanitized_raw_and_keeps_reference(self, tmp_path):
        now = datetime.now(timezone.utc)
        payload = '{"matches":{},"bets":{},"outcomes":{},"odds":{}}'
        raw_ref = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        record = OddsRecord(
            bookmaker="winamax", sport="soccer", market_type="1X2", selection="HOME",
            decimal_odds=2.1, event_id="raw-event", competition="test",
            participants=("Equip A", "Equip B"), start_time_utc=now,
            phase=Phase.PREMATCH, market_period="ft", raw_ref=raw_ref,
        )
        scraper = SimpleNamespace(
            key="winamax", take_raw_payloads=lambda: {raw_ref: (payload, now)}
        )
        result = ScraperRunResult(
            bookmaker="winamax", started_at=now, finished_at=now, status="ok",
            records=1, events_seen=1, records_list=[record],
        )
        db = Database(tmp_path / "production.db")
        try:
            assert monitor_main._apply_scraper_result(
                scraper, result, db, True, monitor_main.MonitorState()
            )
            row = db.conn.execute("SELECT sha256 FROM raw_payloads").fetchone()
            assert row["sha256"] == raw_ref
            assert result.records_list[0].raw_ref == raw_ref
        finally:
            db.close()

    def test_unpersisted_raw_reference_is_cleared(self):
        now = datetime.now(timezone.utc)
        raw_ref = "a" * 64
        record = OddsRecord(
            bookmaker="winamax", sport="soccer", market_type="1X2", selection="HOME",
            decimal_odds=2.1, event_id="raw-event", competition="test",
            participants=("Equip A", "Equip B"), start_time_utc=now,
            phase=Phase.PREMATCH, market_period="ft", raw_ref=raw_ref,
        )
        scraper = SimpleNamespace(key="winamax", take_raw_payloads=lambda: {})
        result = ScraperRunResult(
            bookmaker="winamax", started_at=now, finished_at=now, status="ok",
            records=1, events_seen=1, records_list=[record],
        )
        assert monitor_main._apply_scraper_result(
            scraper, result, None, False, monitor_main.MonitorState()
        )
        assert result.records_list[0].raw_ref is None

    def test_raw_payload_persists_without_saving_odds_snapshots(self, tmp_path):
        now = datetime.now(timezone.utc)
        payload = '{"matches":{},"bets":{},"outcomes":{},"odds":{}}'
        raw_ref = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        record = OddsRecord(
            bookmaker="winamax", sport="soccer", market_type="1X2", selection="HOME",
            decimal_odds=2.1, event_id="raw-only-event", competition="test",
            participants=("Equip A", "Equip B"), start_time_utc=now,
            phase=Phase.PREMATCH, market_period="ft", raw_ref=raw_ref,
        )
        scraper = SimpleNamespace(
            key="winamax", take_raw_payloads=lambda: {raw_ref: (payload, now)}
        )
        result = ScraperRunResult(
            bookmaker="winamax", started_at=now, finished_at=now, status="ok",
            records=1, events_seen=1, records_list=[record],
        )
        db = Database(tmp_path / "raw-only.db")
        try:
            state = monitor_main.MonitorState()
            assert monitor_main._apply_scraper_result(scraper, result, db, False, state)
            assert db.stats()["raw_payloads"] == 1
            assert db.stats()["odds_snapshots"] == 0
            assert state.latest_records["winamax"][0].raw_ref == raw_ref
        finally:
            db.close()


class _FakeOkScraper(BaseScraper):
    def __init__(self, key: str, recs):
        self.key = key
        self.name = key
        super().__init__(AppConfig(), ScraperConfig(key=key, enabled=True, interval_seconds=60))
        self._recs = recs

    def fetch(self):
        return list(self._recs)


class _FakeBlockedScraper(BaseScraper):
    def __init__(self, key: str, exc):
        self.key = key
        self.name = key
        super().__init__(AppConfig(), ScraperConfig(key=key, enabled=True, interval_seconds=60))
        self._exc = exc

    def fetch(self):
        raise self._exc


def _sample_rec(bookie: str, sel: str, odd: float) -> OddsRecord:
    now = datetime.now(timezone.utc)
    return OddsRecord(
        bookmaker=bookie,
        sport="basketball",
        market_type=N.MARKET_MONEYLINE,
        market_variant="incl_ot",
        selection=sel,
        decimal_odds=odd,
        odds_status=OddsStatus.ACTIVE,
        event_id=f"e_{bookie}",
        market_id=f"m_{bookie}",
        selection_id=f"s_{sel}",
        competition="NBA",
        participants=("Boston Celtics", "New York Knicks"),
        start_time_utc=now + timedelta(hours=3),
        phase=Phase.PREMATCH,
        market_period="ft",
        captured_at=now,
    )


class TestConcurrentSchedulerIsolation:
    def test_blocked_and_quota_exhausted_clear_stale_odds_without_blocking_others(self):
        state = monitor_main.MonitorState()
        # Simulem que williamhill tenia quotes prèvies i ara queda bloquejada per 403
        state.latest_records["williamhill"] = [_sample_rec("williamhill", N.SEL_HOME, 2.50)]

        instances = {
            "paf": _FakeOkScraper("paf", [_sample_rec("paf", N.SEL_HOME, 2.15), _sample_rec("paf", N.SEL_AWAY, 1.80)]),
            "winamax": _FakeOkScraper("winamax", [_sample_rec("winamax", N.SEL_HOME, 1.80), _sample_rec("winamax", N.SEL_AWAY, 2.15)]),
            "williamhill": _FakeBlockedScraper("williamhill", BlockedError("HTTP 403 CloudFront")),
            "bet365": _FakeBlockedScraper("bet365", RateLimitedError("Quota MoviOdds esgotada")),
        }

        published_payloads = []

        class _FakePub:
            is_configured = True

            def publish_cycle(self, **kwargs):
                published_payloads.append(kwargs)
                return True

        ok_count = monitor_main.run_cycle(
            AppConfig(),
            None,
            False,
            instances=instances,
            evaluate_arbs=True,
            state=state,
            publisher=_FakePub(),
        )
        assert ok_count == 2
        assert "williamhill" not in state.latest_records
        assert "bet365" not in state.latest_records
        assert state.bookmakers_status["williamhill"]["status"] == "suspended"
        assert state.bookmakers_status["bet365"]["status"] == "error"
        assert len(published_payloads) == 1
        # Surebet real entre paf i winamax publicada sense bloquejar-se per WH/Bet365
        assert published_payloads[0]["summary"]["opportunities_count"] == 1


class TestLocalMonitorAgent:
    def test_claim_and_cancel_stops_child_cleanly(self, monkeypatch, tmp_path):
        monkeypatch.setattr(agent_runner, "_STOP_SENTINEL", tmp_path / "agent.stop")
        calls = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request.url.path)
            if request.url.path.endswith("/auth/v1/token"):
                return httpx.Response(200, json={"access_token": "jwt_agent", "expires_in": 3600})
            if request.url.path.endswith("/rpc/claim_next_pending_session"):
                return httpx.Response(200, json=[{"session_id": "sess-1", "duration_sec": 120}])
            if request.url.path.endswith("/rpc/send_session_heartbeat"):
                return httpx.Response(200, json={"alive": True, "cancel_requested": True})
            if request.url.path.endswith("/rpc/cancel_session"):
                return httpx.Response(200, json={})
            return httpx.Response(404)

        stopped = {"called": False}

        class _FakeProc:
            pid = 99999
            returncode = 0

            def poll(self):
                return None if not stopped["called"] else 0

            def terminate(self):
                stopped["called"] = True

            def wait(self, timeout=None):
                return 0

            def kill(self):
                stopped["called"] = True

        agent = agent_runner.LocalMonitorAgent(
            url="https://example.supabase.co",
            publishable_key="sb_pub_test",
            agent_email="agent@test.local",
            agent_password="secret",
            device_id="dev-test-1",
            display_name="PC-Test-1",
            remote_control_enabled=True,
            allow_continuous=False,
            poll_interval_seconds=5.0,
            heartbeat_interval_seconds=5.0,
        )
        agent._client = httpx.Client(transport=httpx.MockTransport(handler))
        monkeypatch.setattr(agent_runner.subprocess, "Popen", lambda *a, **kw: _FakeProc())
        monkeypatch.setattr(agent_runner.time, "sleep", lambda s: None)

        res = agent.poll_once()
        assert res == "CANCELLED"
        assert "/rest/v1/rpc/register_agent_device" in calls
        assert stopped["called"] is True
        assert "/rest/v1/rpc/cancel_session" in calls
        agent.shutdown()

    def test_remote_disabled_skips_claim(self):
        calls = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request.url.path)
            if request.url.path.endswith("/auth/v1/token"):
                return httpx.Response(200, json={"access_token": "jwt_agent", "expires_in": 3600})
            if request.url.path.endswith("/rpc/register_agent_device"):
                return httpx.Response(200, json={"id": "ag-2", "remote_control_enabled": False})
            return httpx.Response(404)

        agent = agent_runner.LocalMonitorAgent(
            url="https://example.supabase.co",
            publishable_key="sb_pub_test",
            agent_email="agent@test.local",
            agent_password="secret",
            device_id="dev-test-2",
            display_name="PC-Amic",
            remote_control_enabled=False,
            allow_continuous=False,
        )
        agent._client = httpx.Client(transport=httpx.MockTransport(handler))
        assert agent.poll_once() is None
        assert "/rest/v1/rpc/register_agent_device" in calls
        assert "/rest/v1/rpc/claim_next_pending_session" not in calls
        agent.shutdown()

    def test_continuous_session_requires_consent_and_local_stop_works(self, monkeypatch, tmp_path):
        calls = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request.url.path)
            if request.url.path.endswith("/auth/v1/token"):
                return httpx.Response(200, json={"access_token": "jwt_agent", "expires_in": 3600})
            if request.url.path.endswith("/rpc/register_agent_device"):
                return httpx.Response(200, json={"id": "ag-1"})
            if request.url.path.endswith("/rpc/claim_next_pending_session"):
                return httpx.Response(200, json=[{"session_id": "sess-cont", "duration_sec": 0, "is_continuous": True}])
            if request.url.path.endswith("/rpc/fail_session"):
                return httpx.Response(200, json={})
            if request.url.path.endswith("/rpc/cancel_session"):
                return httpx.Response(200, json={})
            return httpx.Response(404)

        # 1) Sense consentiment -> rebutja amb fail_session sense llançar monitor
        spawned = {"count": 0}
        monkeypatch.setattr(agent_runner.subprocess, "Popen", lambda *a, **kw: spawned.__setitem__("count", spawned["count"] + 1))

        ag_no = agent_runner.LocalMonitorAgent(
            url="https://example.supabase.co",
            publishable_key="sb_pub_test",
            agent_email="agent@test.local",
            agent_password="secret",
            device_id="dev-no",
            allow_continuous=False,
        )
        ag_no._client = httpx.Client(transport=httpx.MockTransport(handler))
        assert ag_no.poll_once() == "FAILED"
        assert spawned["count"] == 0
        assert "/rest/v1/rpc/fail_session" in calls
        ag_no.shutdown()

        # 2) Amb consentiment + fitxer local agent.stop -> s'atura netament
        stop_file = tmp_path / "agent.stop"
        monkeypatch.setattr(agent_runner, "_STOP_SENTINEL", stop_file)

        class _FakeProc:
            pid = 12345
            returncode = 0
            stopped = False

            def poll(self):
                return 0 if self.stopped else None

            def terminate(self):
                self.stopped = True

            def wait(self, timeout=None):
                return 0

            def kill(self):
                self.stopped = True

        ag_yes = agent_runner.LocalMonitorAgent(
            url="https://example.supabase.co",
            publishable_key="sb_pub_test",
            agent_email="agent@test.local",
            agent_password="secret",
            device_id="dev-yes",
            allow_continuous=True,
        )
        ag_yes._client = httpx.Client(transport=httpx.MockTransport(handler))
        monkeypatch.setattr(agent_runner.subprocess, "Popen", lambda *a, **kw: _FakeProc())
        stop_file.write_text("stop", encoding="utf-8")
        res = ag_yes.run_session("sess-cont", 0, is_continuous=True)
        assert res == "CANCELLED"
        assert not stop_file.exists()
        ag_yes.shutdown()


class TestMoviOddsCentralizedQuota:
    def test_supabase_quota_deny_blocks_http_call(self, monkeypatch, tmp_path):
        from scrapers.bet365 import Bet365Scraper

        monkeypatch.setattr(
            "scrapers.bet365.get_env_secret",
            lambda k: "mo_test_key" if k == "MOVIODDS_API_KEY" else None,
        )
        scraper = Bet365Scraper(AppConfig(), ScraperConfig(key="bet365", enabled=True))
        scraper.quota.quota_path = tmp_path / "q.json"
        rpc_calls = []

        def fake_rpc(fn_name, payload=None):
            rpc_calls.append((fn_name, payload))
            if fn_name == "reserve_moviodds_credit":
                return {"allowed": False, "reason": "aturada preventiva 480/480"}
            return None

        monkeypatch.setattr(scraper, "_supabase_quota_rpc", fake_rpc)
        http_called = {"flag": False}
        monkeypatch.setattr("scrapers.bet365.fetch_httpx", lambda *a, **kw: http_called.__setitem__("flag", True))

        import pytest
        with pytest.raises(RateLimitedError):
            scraper.fetch()
        assert http_called["flag"] is False
        assert rpc_calls[0][0] == "reserve_moviodds_credit"

    def test_supabase_quota_allow_and_reconcile(self, monkeypatch, tmp_path):
        from scrapers.bet365 import Bet365Scraper

        monkeypatch.setattr(
            "scrapers.bet365.get_env_secret",
            lambda k: "mo_test_key" if k == "MOVIODDS_API_KEY" else None,
        )
        scraper = Bet365Scraper(AppConfig(), ScraperConfig(key="bet365", enabled=True))
        scraper.quota.quota_path = tmp_path / "q.json"
        rpc_calls = []

        def fake_rpc(fn_name, payload=None):
            rpc_calls.append((fn_name, payload))
            if fn_name == "reserve_moviodds_credit":
                return {"allowed": True, "reserved_cost": 1, "interval_seconds": 600, "estimated_global_used": 2}
            if fn_name == "reconcile_moviodds_credit":
                return {"internal_used": 3}
            return None

        monkeypatch.setattr(scraper, "_supabase_quota_rpc", fake_rpc)
        fake_res = SimpleNamespace(
            status=200,
            error=None,
            retry_after=None,
            bytes_transferred=128,
            headers={"X-Credits-Cost": "2", "X-Credits-Used": "12"},
            text='{"matches": []}',
        )
        monkeypatch.setattr("scrapers.bet365.fetch_httpx", lambda *a, **kw: fake_res)
        recs = scraper.fetch()
        assert recs == []
        assert [c[0] for c in rpc_calls] == ["reserve_moviodds_credit", "reconcile_moviodds_credit"]
        assert rpc_calls[1][1]["p_actual_cost"] == 2
        assert rpc_calls[1][1]["p_api_reported_used"] == 12


