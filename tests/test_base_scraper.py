"""Tests de la classe base: mètriques, aïllament d'errors i circuit breaker."""
from __future__ import annotations

import pytest

from core.config import AppConfig, ScraperConfig
from core.errors import BlockedError, NetworkError
from core.schemas import OddsRecord
from scrapers.base import BaseScraper


class FakeScraper(BaseScraper):
    key = "fake"
    name = "Fake"
    version = "1.0"

    def __init__(self, app_config, scraper_config, behavior):
        super().__init__(app_config, scraper_config)
        self.behavior = behavior

    def fetch(self):
        action = self.behavior
        if action == "ok":
            rec = OddsRecord(bookmaker=self.key, sport="soccer", market_type="1X2",
                             selection="HOME", decimal_odds=1.5, event_id="e1")
            self._last_bytes_transferred = 5000
            return [rec]
        if action == "empty":
            return []
        if action == "blocked":
            raise BlockedError("403 Forbidden")
        if action == "network":
            raise NetworkError("DNS")
        if action == "unexpected":
            raise RuntimeError("boom")


def _make(behavior):
    app = AppConfig()
    cfg = ScraperConfig(key="fake")
    return FakeScraper(app, cfg, behavior)


class TestRunCycle:
    def test_ok_cycle_metrics(self):
        result = _make("ok").run_cycle()
        assert result.status == "ok"
        assert result.records == 1
        assert result.events_seen == 1
        assert result.bytes_transferred == 5000
        assert result.duration_ms >= 0
        assert result.cpu_seconds >= 0

    def test_empty_cycle_is_partial(self):
        result = _make("empty").run_cycle()
        assert result.status == "partial"
        assert "sense quotes" in (result.error or "")

    def test_blocked_stops_and_opens_breaker(self):
        scraper = _make("blocked")
        result = scraper.run_cycle()
        assert result.status == "blocked"
        assert scraper.breaker.status == "suspended"
        # el següent cicle es salta sense cridar fetch
        result = scraper.run_cycle()
        assert result.status == "skipped"

    def test_unexpected_exception_isolated(self):
        result = _make("unexpected").run_cycle()
        assert result.status == "error"
        assert "inesperat" in (result.error or "")

    def test_network_failure_counts(self):
        scraper = _make("network")
        result = scraper.run_cycle()
        assert result.status == "error"
        assert scraper.breaker.consecutive_failures == 1
