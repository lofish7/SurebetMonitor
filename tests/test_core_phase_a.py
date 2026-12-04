"""Tests offline del nucli de Fase A: schemas, normalizer, backoff, breaker."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from core.circuit_breaker import CircuitBreaker
from core.config import StorageConfig, configure_raw_persistence
from core.errors import BlockedError, RateLimitedError
from core.backoff import compute_backoff_seconds, run_with_retries
from core.normalizer import (canonical_market_type, canonical_selection,
                             extract_line, normalize_team_name)
from core.schemas import OddsRecord, OddsStatus, Phase


def test_raw_payload_persistence_requires_explicit_save_mode():
    config_default = StorageConfig(keep_raw_payloads=True)
    assert not configure_raw_persistence(
        config_default, save_snapshots=False, save_raw_payloads=False
    )

    config_save = StorageConfig(keep_raw_payloads=True)
    assert configure_raw_persistence(config_save, save_snapshots=True, save_raw_payloads=False)

    config_raw_only = StorageConfig(keep_raw_payloads=False)
    assert configure_raw_persistence(
        config_raw_only, save_snapshots=False, save_raw_payloads=True
    )

    config_disabled = StorageConfig(keep_raw_payloads=False)
    assert not configure_raw_persistence(
        config_disabled, save_snapshots=True, save_raw_payloads=False
    )


# ------------------------------------------------------------------- schemas

def _record(i: int = 0, **overrides) -> OddsRecord:
    base = dict(
        bookmaker="winamax", sport="soccer", market_type="1X2", selection="HOME",
        decimal_odds=2.10 + i * 0.01,
        event_id=f"event_{i}", competition="soccer_laliga_es",
        participants=("Atletico Madrid", "FC Barcelona"),
        start_time_utc=datetime(2026, 11, 29, 20, 0, tzinfo=timezone.utc),
        phase=Phase.PREMATCH, market_period="ft",
        captured_at=datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc),
    )
    base.update(overrides)
    return OddsRecord(**base)


class TestOddsRecord:
    def test_record_valid_no_problems(self):
        assert _record().validation_problems() == []

    def test_invalid_odd_rejected(self):
        problems = _record(decimal_odds=1.0).validation_problems()
        assert any("quota" in p for p in problems)

    def test_active_without_odds_rejected(self):
        problems = _record(decimal_odds=None, odds_status=OddsStatus.ACTIVE).validation_problems()
        assert any("active" in p for p in problems)

    def test_market_key_composes_period_and_line(self):
        rec = _record(market_type="OVER_UNDER", market_period="ft", market_line="2.5")
        assert rec.market_key == "OVER_UNDER:ft:2.5"

    def test_naive_datetime_rejected(self):
        with pytest.raises(ValueError):
            _record(start_time_utc=datetime(2026, 11, 29, 20, 0))  # sense tz

    def test_unknown_fields_explicit(self):
        rec = OddsRecord(bookmaker="x", sport="soccer", market_type="1X2",
                         selection="HOME")
        assert rec.decimal_odds is None
        assert rec.source_updated_at is None
        assert rec.event_id is None
        assert rec.odds_status == OddsStatus.UNKNOWN


# ----------------------------------------------------------------- normalizer

class TestNormalizer:
    def test_team_name_accents_and_case(self):
        assert normalize_team_name("  Atlético   Madrid! ") == "atletico madrid"

    def test_market_label_over_under(self):
        assert canonical_market_type("Más/Menos de 2.5 goles") == "OVER_UNDER"
        assert canonical_market_type("Más de 2.5 goles") == "OVER_UNDER"
        assert canonical_market_type("Over 2.5") == "OVER_UNDER"
        assert extract_line("Over 2.5") == "2.5"

    def test_market_label_btts(self):
        assert canonical_market_type("Ambdós equips marquen") == "BTTS"

    def test_selection_1x2_spanish(self):
        assert canonical_selection("1", "1X2") == "HOME"
        assert canonical_selection("X", "1X2") == "DRAW"
        assert canonical_selection("N", "1X2") == "DRAW"
        assert canonical_selection("2", "1X2") == "AWAY"

    def test_selection_over_under(self):
        assert canonical_selection("Más de 2.5", "OVER_UNDER") == "OVER"
        assert canonical_selection("Menos de 2.5", "OVER_UNDER") == "UNDER"

    def test_selection_btts(self):
        assert canonical_selection("Sí", "BTTS") == "YES"
        assert canonical_selection("No", "BTTS") == "NO"

    def test_unknown_label_falls_back(self):
        assert canonical_market_type("Mercat extrany") == "OTHER"
        assert canonical_selection("Etiqueta nova", "OVER_UNDER") == "etiqueta nova"


# ------------------------------------------------------------------- backoff

class TestBackoff:
    def test_exponential_growth_capped(self):
        assert compute_backoff_seconds(1, base=2, jitter=False) == 2
        assert compute_backoff_seconds(3, base=2, jitter=False) == 8
        assert compute_backoff_seconds(10, base=2, jitter=False, max_seconds=60) == 60

    def test_blocked_never_retried(self):
        calls = []

        def op():
            calls.append(1)
            raise BlockedError("403")

        with pytest.raises(BlockedError):
            run_with_retries(op, max_attempts=3, sleep=lambda s: None)
        assert len(calls) == 1   # cap reintent

    def test_rate_limited_retries(self):
        waits = []
        excs = [RateLimitedError("429"), RateLimitedError("429")]
        for e in excs:
            e.retry_after = 0.5
        state = {"n": 0}

        def op():
            state["n"] += 1
            if state["n"] <= 2:
                raise excs[state["n"] - 1]
            return "ok"

        result = run_with_retries(op, max_attempts=3, sleep=lambda s: waits.append(s))
        assert result == "ok"
        assert len(waits) == 2

    def test_rate_limit_can_stop_follow_up_requests_for_detail_queue(self):
        calls = []
        exc = RateLimitedError("429")
        exc.retry_after = 12

        def op():
            calls.append(1)
            raise exc

        with pytest.raises(RateLimitedError):
            run_with_retries(op, max_attempts=3, retry_rate_limited=False, sleep=lambda _: None)
        assert calls == [1]

    def test_temporal_error_retries_then_raises(self):
        state = {"n": 0}

        def op():
            state["n"] += 1
            raise ConnectionError("xarxa caiguda")

        with pytest.raises(ConnectionError):
            run_with_retries(op, max_attempts=3, sleep=lambda s: None)
        assert state["n"] == 3


# ------------------------------------------------------------------- breaker

class TestCircuitBreaker:
    def test_opens_after_consecutive_failures(self):
        breaker = CircuitBreaker("test", max_consecutive_failures=3, cooldown_seconds=600)
        breaker.record_failure("e1"); breaker.record_failure("e2")
        assert breaker.is_available()
        breaker.record_failure("e3")
        assert breaker.status == "suspended"
        assert not breaker.is_available()

    def test_recovers_after_cooldown(self):
        breaker = CircuitBreaker("test", max_consecutive_failures=1, cooldown_seconds=10)
        breaker.record_failure("e1", now=100.0)
        assert not breaker.is_available(now=105.0)
        assert breaker.is_available(now=111.0)

    def test_success_resets(self):
        breaker = CircuitBreaker("test", max_consecutive_failures=2)
        breaker.record_failure("e1")
        breaker.record_success()
        breaker.record_failure("e2")
        assert breaker.status == "error"   # no suspès: només 1 fallada consecutiva
