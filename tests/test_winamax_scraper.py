"""Tests offline del scraper Winamax amb fixtures reals congelades.

Fixtures (capturades de pàgines reals de winamax.es):
- tests/fixtures/winamax_tournament_32_laliga.json  → PRELOADED_STATE de torneig
- tests/fixtures/winamax_match_71945378.json        → PRELOADED_STATE de partit
"""
from __future__ import annotations

import json
import hashlib
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest

from core.config import AppConfig, ScraperConfig
from core.errors import ParseError, RateLimitedError
from core.schemas import OddsStatus, Phase
from scrapers.winamax import (WinamaxScraper, extract_preloaded_state,
                              _line_from_special, _market_variant, _period_from_label,
                              _merge_latest_records)

FIXTURES = Path(__file__).parent / "fixtures"
TOURNAMENT = json.loads((FIXTURES / "winamax_tournament_32_laliga.json").read_text(encoding="utf-8"))
MATCH = json.loads((FIXTURES / "winamax_match_71945378.json").read_text(encoding="utf-8"))


def _scraper() -> WinamaxScraper:
    app = AppConfig()
    cfg = ScraperConfig(key="winamax", competitions={
        "soccer_laliga_es": {"url": "https://www.winamax.es/apuestas-deportivas/sports/1/32"}
    })
    return WinamaxScraper(app, cfg)


class TestExtractState:
    def test_extracts_valid_state(self):
        html = "abcd\nvar PRELOADED_STATE = " + json.dumps({"matches": {}}) + ";\nrest"
        state = extract_preloaded_state(html)
        assert state == {"matches": {}}

    def test_missing_state_raises(self):
        with pytest.raises(ParseError):
            extract_preloaded_state("<html>Access Denied</html>")

    def test_invalid_json_raises(self):
        with pytest.raises(ParseError):
            extract_preloaded_state("var PRELOADED_STATE = {broken")


class TestHelpers:
    def test_line_from_special(self):
        assert _line_from_special("total=1.5") == "1.5"
        assert _line_from_special("handicap=-1.5") == "-1.5"
        assert _line_from_special("type=prematch") is None
        assert _line_from_special(None) is None

    def test_market_variant(self):
        assert _market_variant("Número total de goles") == "goals"
        assert _market_variant("Número total córneres") == "corners"
        assert _market_variant("Número total de tarjetas") == "cards"
        assert _market_variant("Doble oportunidad") is None

    def test_period_from_label(self):
        assert _period_from_label("1ª mitad - Ambos equipos marcan") == "1h"
        assert _period_from_label("Ambos equipos marcan") is None


class TestTournamentParsing:
    def test_parses_all_prematch_main_bets(self):
        records = _scraper().parse_tournament(TOURNAMENT, competition="soccer_laliga_es")
        assert len(records) > 0
        # El recompte esperat es deriva del propi fixture: el mercat principal
        # pot tenir 2 o 3 vies segons l'esdeveniment.
        expected = 0
        for m in TOURNAMENT["matches"].values():
            if m.get("status") in ("PREMATCH", "LIVE"):
                bet = TOURNAMENT["bets"].get(str(m.get("mainBetId")))
                if bet:
                    expected += len(bet.get("outcomes") or [])
        assert len(records) == expected

    def test_record_fields_complete(self):
        records = _scraper().parse_tournament(TOURNAMENT, competition="soccer_laliga_es")
        rec = records[0]
        assert rec.bookmaker == "winamax"
        assert rec.market_type == "1X2"
        assert rec.phase == Phase.PREMATCH
        assert rec.start_time_utc is not None and rec.start_time_utc.tzinfo is not None
        assert rec.event_id and rec.event_id.isdigit()
        assert rec.event_url.endswith(f"/match/{rec.event_id}")
        assert rec.decimal_odds is not None and rec.decimal_odds > 1.0
        assert rec.odds_status == OddsStatus.ACTIVE
        assert rec.competition == "España - Segunda División"
        assert rec.sport == "soccer"

    def test_known_sample_values(self):
        records = _scraper().parse_tournament(TOURNAMENT, competition="soccer_laliga_es")
        sample = [r for r in records
                  if r.participants and r.participants[0] == "FC Andorra"
                  and r.participants[1] == "RCD Mallorca"]
        assert len(sample) == 3
        by_sel = {r.selection: r.decimal_odds for r in sample}
        assert by_sel == {"HOME": 2.95, "DRAW": 3.4, "AWAY": 2.15}

    def test_each_event_selections_consistent(self):
        records = _scraper().parse_tournament(TOURNAMENT, competition="soccer_laliga_es")
        by_event = {}
        for r in records:
            by_event.setdefault(r.event_id, set()).add(r.selection)
        assert by_event, "hi ha d'haver esdeveniments"
        assert all(sels and "" not in sels for sels in by_event.values())
        # hi ha d'haver com a mínim un esdeveniment amb 1X2 clàssic resolt
        standard = [sels for sels in by_event.values()
                    if {"HOME", "DRAW", "AWAY"} <= sels]
        assert standard, "almenys un esdeveniment amb HOME/DRAW/AWAY"


class TestMatchMarketsParsing:
    def test_full_markets_extracted(self):
        records = _scraper().parse_match_markets(
            MATCH, competition="soccer_seriea", match_id="71945378")
        assert len(records) > 100   # el fixture real té 282 bets
        types = {r.market_type for r in records}
        assert "1X2" in types
        assert "OVER_UNDER" in types
        assert "BTTS" in types
        assert "DOUBLE_CHANCE" in types

    def test_btts_sample(self):
        records = _scraper().parse_match_markets(
            MATCH, competition="soccer_seriea", match_id="71945378")
        btts = {(r.selection, r.decimal_odds) for r in records if r.market_type == "BTTS"}
        assert ("YES", 2.0) in btts and ("NO", 1.78) in btts

    def test_double_chance_resolved_with_names(self):
        records = _scraper().parse_match_markets(
            MATCH, competition="soccer_seriea", match_id="71945378")
        dc = {r.selection for r in records if r.market_type == "DOUBLE_CHANCE"
              and r.market_period == "ft" and r.market_variant is None
              and r.decimal_odds in (1.6, 1.42, 1.37)}
        assert dc == {"HOME_OR_DRAW", "HOME_OR_AWAY", "DRAW_OR_AWAY"}

    def test_totals_have_line_and_variant(self):
        records = _scraper().parse_match_markets(
            MATCH, competition="soccer_seriea", match_id="71945378")
        totals = [r for r in records if r.market_type == "OVER_UNDER"
                  and r.market_variant == "goals"]
        assert totals, "hi ha d'haver totals de goles amb línia"
        assert any(r.market_line for r in totals)
        assert {r.selection for r in totals} <= {"OVER", "UNDER"}

    def test_detail_fixture_contains_complete_requested_market_families(self):
        records = _scraper().parse_match_markets(
            MATCH, competition="soccer_seriea", match_id="71945378"
        )
        groups = {}
        for record in records:
            key = (
                record.market_id, record.market_type, record.market_period,
                record.market_line, record.market_variant,
            )
            groups.setdefault(key, set()).add(record.selection)
        complete_totals = [
            (key, selections) for key, selections in groups.items()
            if key[1] == "OVER_UNDER" and {"OVER", "UNDER"} <= selections
        ]
        assert any(
            key[4] == "goals" and key[3] == "2.5" for key, _ in complete_totals
        )
        assert any(
            key[4] == "cards" for key, _ in complete_totals
        )
        assert any(
            key[4] == "corners" for key, _ in complete_totals
        )
        assert any(
            key[1] == "BTTS" and {"YES", "NO"} <= selections
            for key, selections in groups.items()
        )
        double_chance = {
            record.selection for record in records if record.market_type == "DOUBLE_CHANCE"
        }
        assert {"HOME_OR_DRAW", "HOME_OR_AWAY", "DRAW_OR_AWAY"} <= double_chance

    def test_suspended_outcome(self):
        # Simula un outcome suspès a partir del fixture real
        state = json.loads(json.dumps(MATCH))
        match = state["matches"]["71945378"]
        bet_id = match["bets"][0]
        bet = state["bets"][str(bet_id)]
        outcome_id = bet["outcomes"][0]
        state["outcomes"][str(outcome_id)]["available"] = False
        state["odds"][str(outcome_id)] = None
        records = _scraper().parse_match_markets(
            state, competition="soccer_seriea", match_id="71945378")
        target = [r for r in records if r.selection_id == str(outcome_id)]
        assert target and target[0].odds_status == OddsStatus.SUSPENDED

    def test_removed_outcome_stays_removed_when_odd_is_invalid(self):
        state = json.loads(json.dumps(MATCH))
        bet_id = state["matches"]["71945378"]["bets"][0]
        outcome_id = state["bets"][str(bet_id)]["outcomes"][0]
        state["outcomes"][str(outcome_id)]["status"] = "REMOVED"
        state["odds"][str(outcome_id)] = None
        records = _scraper().parse_match_markets(state, match_id="71945378")
        target = [r for r in records if r.selection_id == str(outcome_id)]
        assert target and target[0].odds_status == OddsStatus.REMOVED

    def test_native_bet_and_selection_ids_and_capture_time_are_preserved(self):
        captured_at = datetime(2026, 12, 2, 10, 11, 12, tzinfo=timezone.utc)
        match = MATCH["matches"]["71945378"]
        bet_id = match["bets"][0]
        bet = MATCH["bets"][str(bet_id)]
        outcome_id = bet["outcomes"][0]
        records = _scraper().parse_match_markets(
            MATCH, match_id="71945378", captured_at=captured_at
        )
        record = next(r for r in records if r.selection_id == str(outcome_id))
        assert record.market_id == str(bet["betId"]) == str(bet_id)
        assert record.selection_id == str(outcome_id)
        assert record.captured_at == captured_at
        assert bet["marketId"] == 1  # ID de tipus natiu; betId identifica la instància del mercat.

    def test_listing_capture_time_is_per_response(self):
        captured_at = datetime(2026, 12, 2, 10, 11, 12, tzinfo=timezone.utc)
        records = _scraper().parse_tournament(TOURNAMENT, captured_at=captured_at)
        assert records
        assert {record.captured_at for record in records} == {captured_at}

    def test_detail_duplicate_replaces_surface_with_newer_capture(self):
        earlier = datetime(2026, 12, 2, 10, 0, tzinfo=timezone.utc)
        later = earlier + timedelta(seconds=30)
        surface = replace(_scraper().parse_tournament(TOURNAMENT)[0], captured_at=earlier, decimal_odds=2.0)
        detail = replace(surface, captured_at=later, decimal_odds=2.1)
        records = []
        indexes = {}
        _merge_latest_records(records, indexes, [surface])
        _merge_latest_records(records, indexes, [detail])
        assert records == [detail]

    def test_native_ids_with_different_market_semantics_are_not_merged(self):
        base = _scraper().parse_tournament(TOURNAMENT)[0]
        records = []
        indexes = {}
        variants = [
            base,
            replace(base, market_period="1h"),
            replace(base, market_line="2.5"),
            replace(base, market_variant="corners"),
            replace(base, settlement_rule="different_settlement"),
        ]
        for variant in variants:
            _merge_latest_records(records, indexes, [variant])
        assert records == variants

    def test_429_stops_after_current_batch_and_keeps_cursor_for_retry(self, monkeypatch):
        relative_path = f"data/tmp/winamax-429-test-{uuid4().hex}.json"
        scraper = WinamaxScraper(
            AppConfig(), ScraperConfig(key="winamax", options={"detail_queue_path": relative_path})
        )
        base = _scraper().parse_tournament(TOURNAMENT)[0]
        records = [replace(base, event_id=str(i)) for i in range(10)]
        selected_before, _ = scraper._select_detail_events(records, 4)
        calls = []

        def limited(url, *, retry_rate_limited):
            calls.append(url)
            error = RateLimitedError("429")
            error.retry_after = 12
            raise error

        monkeypatch.setattr(scraper, "_fetch_html", limited)
        try:
            _, requests, pages_ok, _ = scraper._fetch_event_details(records, 80, 8)
            assert requests == len(calls) == 4
            assert pages_ok == 0
            assert scraper._verify_retry_until > 0
            first_batch, _ = scraper._select_detail_events(records, 4)
            assert first_batch == selected_before
            assert set(url.rsplit("/", 1)[-1] for url in calls) == set(selected_before)
        finally:
            scraper._detail_queue_path.unlink(missing_ok=True)
            scraper._detail_queue_path.with_name(scraper._detail_queue_path.name + ".lock").unlink(missing_ok=True)

    def test_missing_match_raises(self):
        with pytest.raises(ParseError):
            _scraper().parse_match_markets(MATCH, competition="x", match_id="999")

    def test_unknown_market_keeps_native_selection_and_market_label(self):
        state = {
            "matches": {"1": {
                "matchId": 1, "sportId": 1, "status": "PREMATCH", "matchStart": 1790000000,
                "competitor1Name": "Equip A", "competitor2Name": "Equip B", "bets": [12],
            }},
            "bets": {"12": {
                "betId": 12, "marketId": 999, "betTypeName": "Mercat experimental local",
                "outcomes": [34],
            }},
            "outcomes": {"34": {"label": "Selecció À: Sí", "code": "x"}},
            "odds": {"34": 2.4},
        }
        record = _scraper().parse_match_markets(state, match_id="1")[0]
        assert record.market_type == "OTHER"
        assert record.market_variant == "winamax_999:mercat experimental local"
        assert record.selection == "Selecció À: Sí"

    def test_raw_market_projection_excludes_unrelated_sensitive_fields(self):
        state = json.loads(json.dumps(MATCH))
        state["sessionToken"] = "never-store-this"
        state["matches"]["71945378"]["customerEmail"] = "private@example.invalid"
        state["matches"]["71945378"]["bets"].append("private@example.invalid")
        first_bet = next(iter(state["bets"].values()))
        first_bet["betTitle"] = "api_key=never-store-this-either"
        scraper = _scraper()
        raw_ref = scraper._capture_raw_state(state)
        payloads = scraper.take_raw_payloads()
        assert raw_ref in payloads
        payload, _ = payloads[raw_ref]
        assert hashlib.sha256(payload.encode("utf-8")).hexdigest() == raw_ref
        assert "never-store-this" not in payload
        assert "never-store-this-either" not in payload
        assert "private@example.invalid" not in payload
        assert "marketId" in payload and "specialBetValue" in payload

    def test_detail_cursor_rotates_past_per_cycle_limit_for_63_events(self):
        relative_path = f"data/tmp/winamax-queue-test-{uuid4().hex}.json"
        scraper = WinamaxScraper(
            AppConfig(),
            ScraperConfig(key="winamax", options={"detail_queue_path": relative_path}),
        )
        try:
            base = scraper.parse_tournament(
                TOURNAMENT, competition="fixture", include_all_loaded_bets=True
            )[0]
            records = [replace(base, event_id=f"{index:03d}") for index in range(63)]
            first, first_checkpoints = scraper._select_detail_events(records, 40)
            assert len(first) == 40
            scraper._save_detail_cursors(first_checkpoints[-1])

            restarted = WinamaxScraper(
                AppConfig(),
                ScraperConfig(key="winamax", options={"detail_queue_path": relative_path}),
            )
            second, _ = restarted._select_detail_events(records, 40)
            event_ids = {record.event_id for record in records}
            assert len(second) == 40
            assert set(second) != set(first)
            assert set(first) | set(second) == event_ids
            assert restarted._select_detail_events(records, 0) == ([], [])
        finally:
            scraper._detail_queue_path.unlink(missing_ok=True)

    def test_detail_queue_rotates_sport_priority_when_budget_is_smaller_than_sports(self):
        relative_path = f"data/tmp/winamax-sports-test-{uuid4().hex}.json"
        scraper = WinamaxScraper(
            AppConfig(),
            ScraperConfig(key="winamax", options={"detail_queue_path": relative_path}),
        )
        try:
            base = _scraper().parse_tournament(
                TOURNAMENT, competition="fixture", include_all_loaded_bets=True
            )[0]
            records = [
                replace(base, event_id=sport, sport=sport)
                for sport in ("soccer", "basketball", "ice_hockey")
            ]
            selected_sports = []
            for _ in range(3):
                selected, checkpoints = scraper._select_detail_events(records, 1)
                selected_sports.append(selected[0])
                scraper._save_detail_cursors(checkpoints[-1])
            assert selected_sports == ["basketball", "ice_hockey", "soccer"]
        finally:
            scraper._detail_queue_path.unlink(missing_ok=True)

    @pytest.mark.parametrize(
        ("event_count", "expected_cycles"),
        [(63, 2), (500, 13), (1000, 25), (2524, 64)],
    )
    def test_detail_rotation_simulation_scales_without_starvation(self, tmp_path, event_count, expected_cycles):
        relative_path = f"data/tmp/winamax-load-{event_count}-{uuid4().hex}.json"
        scraper = WinamaxScraper(
            AppConfig(), ScraperConfig(key="winamax", options={"detail_queue_path": relative_path})
        )
        base = _scraper().parse_tournament(TOURNAMENT)[0]
        records = [replace(base, event_id=f"{i:05d}") for i in range(event_count)]
        seen = set()
        cycles = 0
        try:
            while len(seen) < event_count:
                selected, checkpoints = scraper._select_detail_events(records, 40)
                assert len(selected) <= 40
                if checkpoints:
                    scraper._save_detail_cursors(checkpoints[-1])
                seen.update(selected)
                cycles += 1
            assert len(seen) == event_count
            assert cycles == expected_cycles
        finally:
            scraper._detail_queue_path.unlink(missing_ok=True)

    def test_detail_queue_lock_rejects_concurrent_writer(self):
        relative_path = f"data/tmp/winamax-lock-test-{uuid4().hex}.json"
        first = WinamaxScraper(
            AppConfig(), ScraperConfig(key="winamax", options={"detail_queue_path": relative_path})
        )
        second = WinamaxScraper(
            AppConfig(), ScraperConfig(key="winamax", options={"detail_queue_path": relative_path})
        )
        lock_path = first._detail_queue_path.with_name(first._detail_queue_path.name + ".lock")
        try:
            with first._detail_queue_lock():
                with pytest.raises(TimeoutError):
                    with second._detail_queue_lock():
                        pass
        finally:
            lock_path.unlink(missing_ok=True)


class TestEndToEndOffline:
    def test_cycle_with_fake_curl(self, fake_curl):
        scraper = _scraper()
        html = "x var PRELOADED_STATE = " + json.dumps(TOURNAMENT)
        fake_curl.responses.append({"returncode": 0, "stdout": html})
        result = scraper.run_cycle()
        assert result.status == "ok"
        assert result.records > 0
        assert result.events_seen > 0
        assert result.bytes_transferred > 0
        assert len(fake_curl.calls) == 1
        assert scraper.last_coverage_metrics["detail_requests"] == 0
        assert scraper.last_coverage_metrics["market_type_counts"]["1X2"] > 0

    def test_detail_enabled_fetches_one_rotated_event_and_reports_cost(self, fake_curl):
        relative_path = f"data/tmp/winamax-e2e-test-{uuid4().hex}.json"
        config = ScraperConfig(
            key="winamax",
            competitions={"fixture": {"url": "https://example.invalid/list"}},
            options={
                "fetch_event_details": True,
                "max_event_details": 1,
                "detail_workers": 1,
                "detail_queue_path": relative_path,
            },
        )
        scraper = WinamaxScraper(AppConfig(), config)
        html = "var PRELOADED_STATE = " + json.dumps(MATCH)
        fake_curl.responses.extend([
            {"returncode": 0, "stdout": html},
            {"returncode": 0, "stdout": html},
        ])
        try:
            records = scraper.fetch()
            metrics = scraper.last_coverage_metrics
            assert len(fake_curl.calls) == 2
            assert len(records) > 1000
            assert metrics["detail_requests"] == 1
            assert metrics["detail_pages_ok"] == 1
            assert metrics["detail_bytes_transferred"] > 0
            assert metrics["market_type_counts"]["DOUBLE_CHANCE"] > 0
            assert metrics["market_type_counts"]["OVER_UNDER"] > 0
        finally:
            scraper._detail_queue_path.unlink(missing_ok=True)
            scraper._detail_queue_path.with_name(scraper._detail_queue_path.name + ".lock").unlink(missing_ok=True)

    def test_cycle_blocked_stops(self, fake_curl):
        scraper = _scraper()
        fake_curl.responses.append({"returncode": 0, "stdout": "<html>Access Denied</html>"})
        result = scraper.run_cycle()
        assert result.status == "blocked"

    def test_cycle_empty_tournament_is_partial(self, fake_curl):
        scraper = _scraper()
        empty = {"matches": {}, "bets": {}, "odds": {}, "outcomes": {}}
        fake_curl.responses.append({"returncode": 0,
                                    "stdout": "var PRELOADED_STATE = " + json.dumps(empty)})
        result = scraper.run_cycle()
        assert result.status == "partial"

    def test_cycle_registers_bytes_transferred(self, fake_curl):
        scraper = _scraper()
        html = "x var PRELOADED_STATE = " + json.dumps(TOURNAMENT)
        fake_curl.responses.append({"returncode": 0, "stdout": html})
        result = scraper.run_cycle()
        # Verificar que bytes_transferred és major que 0 quan hi ha resposta real
        assert result.bytes_transferred > 0, "bytes_transferred no registrat correctament"
