"""Tests offline del scraper Jokerbet Espanya amb fixture real congelada."""
from __future__ import annotations

import copy
import json
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

from core.config import AppConfig, HttpConfig, ScraperConfig, load_config
from core.errors import BlockedError, NetworkError, ParseError
from core.http_client import FetchResult
from core.schemas import OddsStatus, Phase
from scrapers import SCRAPERS, build_scraper
from scrapers.jokerbet import JokerbetScraper

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "jokerbet_upcoming_football.json"
UPCOMING_FOOTBALL = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))


def _scraper(*, max_attempts: int = 1) -> JokerbetScraper:
    app = AppConfig(http=HttpConfig(max_attempts=max_attempts, backoff_base_seconds=0.0))
    cfg = ScraperConfig(
        key="jokerbet",
        competitions={"soccer_upcoming": {"sport_id": 66, "event_count": 50}},
    )
    return JokerbetScraper(app, cfg)


class TestRegistrationAndConfig:
    def test_registered_in_scrapers(self):
        assert "jokerbet" in SCRAPERS
        assert SCRAPERS["jokerbet"] is JokerbetScraper

    def test_build_scraper_from_default_config(self):
        cfg = load_config()
        scraper = build_scraper("jokerbet", cfg)
        assert isinstance(scraper, JokerbetScraper)
        assert scraper.key == "jokerbet"


class TestUpcomingFootballParsing:
    def test_parses_all_events_and_odds_without_validation_problems(self):
        records = _scraper().parse_upcoming(UPCOMING_FOOTBALL, raw_ref="abc123")
        assert len(records) == 346
        events = {r.event_id for r in records}
        assert len(events) == 50
        assert all(r.validation_problems() == [] for r in records)
        assert all(r.bookmaker == "jokerbet" for r in records)
        assert all(r.sport == "soccer" for r in records)
        assert all(r.phase == Phase.PREMATCH for r in records)
        assert all(r.raw_ref == "abc123" for r in records)

    def test_market_types_lines_and_selections(self):
        records = _scraper().parse_upcoming(UPCOMING_FOOTBALL)
        market_types = {r.market_type for r in records}
        assert market_types == {"1X2", "OVER_UNDER", "BTTS"}

        ou = [r for r in records if r.market_type == "OVER_UNDER"]
        assert {r.selection for r in ou} == {"OVER", "UNDER"}
        assert {r.market_line for r in ou} == {"1.5", "2.5", "3.5"}
        assert all(r.market_variant == "goals" for r in ou)
        assert all(r.market_period == "ft" for r in ou)

        btts = [r for r in records if r.market_type == "BTTS"]
        assert {r.selection for r in btts} == {"YES", "NO"}

    def test_known_sample_event_deportivo_tachira(self):
        records = _scraper().parse_upcoming(UPCOMING_FOOTBALL)
        sample = [r for r in records if r.event_id == "18477556"]
        assert len(sample) == 7
        first = sample[0]
        assert first.participants == ("Deportivo Tachira", "Carabobo")
        assert first.competition == "Venezuela - Copa Venezuela"
        assert first.start_time_utc == datetime(2026, 11, 25, 22, 30, tzinfo=timezone.utc)
        assert first.event_url == "https://www.jokerbet.es/apuestas-deportivas.html#/event/18477556"

        one_x_two = {r.selection: r.decimal_odds for r in sample if r.market_type == "1X2"}
        assert one_x_two == {"HOME": 2.1429, "DRAW": 3.0, "AWAY": 3.3334}


class TestSuspendedAndErrors:
    def test_suspended_odds_handled_cleanly(self):
        payload = copy.deepcopy(UPCOMING_FOOTBALL)
        payload["events"] = payload["events"][:1]
        # Marquem la primera quota com a suspesa (oddStatus != 0) i la segona sense preu vàlid
        first_mid = payload["events"][0]["marketIds"][0]
        first_market = next(m for m in payload["markets"] if m["id"] == first_mid)
        oid_0, oid_1 = first_market["oddIds"][0], first_market["oddIds"][1]
        for o in payload["odds"]:
            if o["id"] == oid_0:
                o["oddStatus"] = 2
            elif o["id"] == oid_1:
                o["oddStatus"] = 0
                o["price"] = 1.0

        records = _scraper().parse_upcoming(payload)
        by_id = {r.selection_id: r for r in records}
        assert by_id[str(oid_0)].odds_status == OddsStatus.SUSPENDED
        assert by_id[str(oid_1)].odds_status == OddsStatus.SUSPENDED
        assert by_id[str(oid_1)].decimal_odds is None
        assert all(r.validation_problems() == [] for r in records)

    def test_corrupt_json_raises_parse_error(self):
        scraper = _scraper()
        bad = FetchResult(url="https://example.test", status=200, text="{not-json", transport="curl")
        with patch("scrapers.jokerbet.fetch_text_curl", return_value=bad):
            with pytest.raises(ParseError):
                scraper.fetch()

    def test_blocked_raises_blocked_error(self):
        scraper = _scraper()
        blocked = FetchResult(url="https://example.test", status=200, text="Access Denied",
                              transport="curl", error="blocked")
        with patch("scrapers.jokerbet.fetch_text_curl", return_value=blocked):
            with pytest.raises(BlockedError):
                scraper.fetch()

    def test_network_error_raises_network_error(self):
        scraper = _scraper()
        net_err = FetchResult(url="https://example.test", transport="curl", error="timeout")
        with patch("scrapers.jokerbet.fetch_text_curl", return_value=net_err):
            with pytest.raises(NetworkError):
                scraper.fetch()


class TestBasketballAndTennisMarkets:
    def test_basketball_moneyline_totals_and_handicap(self):
        payload = {
            "sports": [{"id": 67, "name": "Baloncesto"}],
            "categories": [{"id": 1, "name": "EE.UU."}],
            "champs": [{"id": 10, "name": "NBA"}],
            "competitors": [
                {"id": 101, "name": "OKC Thunder"},
                {"id": 102, "name": "MIN Timberwolves"},
            ],
            "events": [{
                "id": 999001,
                "sportId": 67,
                "catId": 1,
                "champId": 10,
                "competitorIds": [101, 102],
                "marketIds": [2001, 2002, 2003],
                "startDate": "2026-11-26T01:00:00Z",
            }],
            "markets": [
                {"id": 2001, "typeId": 219, "name": "Ganador (incl. prórroga)", "oddIds": [3001, 3002]},
                {"id": 2002, "typeId": 225, "name": "Totales (incl. prórroga)", "sv": "222.5", "oddIds": [3003, 3004]},
                {"id": 2003, "typeId": 223, "name": "Hándicap Puntos (incl. prórroga)", "sv": "-2.5", "oddIds": [3005, 3006]},
            ],
            "odds": [
                {"id": 3001, "typeId": 1, "name": "OKC Thunder", "price": 1.65, "oddStatus": 0},
                {"id": 3002, "typeId": 3, "name": "MIN Timberwolves", "price": 2.25, "oddStatus": 0},
                {"id": 3003, "typeId": 12, "name": "Más de 222.5", "price": 1.85, "oddStatus": 0},
                {"id": 3004, "typeId": 13, "name": "Menos de 222.5", "price": 1.90, "oddStatus": 0},
                {"id": 3005, "typeId": 1714, "name": "OKC Thunder (-2.5)", "price": 1.83, "oddStatus": 0},
                {"id": 3006, "typeId": 1715, "name": "MIN Timberwolves (+2.5)", "price": 1.87, "oddStatus": 0},
            ],
        }
        records = _scraper().parse_upcoming(payload)
        assert len(records) == 6
        assert all(r.sport == "basketball" for r in records)
        assert all(r.validation_problems() == [] for r in records)

        by_key = {(r.market_type, r.selection): r for r in records}
        assert by_key[("MONEYLINE", "HOME")].decimal_odds == 1.65
        assert by_key[("MONEYLINE", "AWAY")].decimal_odds == 2.25
        assert by_key[("OVER_UNDER", "OVER")].market_variant == "points"
        assert by_key[("OVER_UNDER", "OVER")].market_line == "222.5"
        assert by_key[("HANDICAP", "HOME")].market_line == "-2.5"
        assert by_key[("HANDICAP", "AWAY")].market_variant == "points"

    def test_tennis_moneyline_totals_and_set_handicap(self):
        payload = {
            "sports": [{"id": 68, "name": "Tenis"}],
            "categories": [{"id": 2, "name": "ATP"}],
            "champs": [{"id": 20, "name": "Challenger"}],
            "competitors": [
                {"id": 201, "name": "Jason Kubler"},
                {"id": 202, "name": "Carl Emil Overbeck"},
            ],
            "events": [{
                "id": 999002,
                "sportId": 68,
                "catId": 2,
                "champId": 20,
                "competitorIds": [201, 202],
                "marketIds": [2101, 2102, 2103],
                "startDate": "2026-11-26T03:00:00Z",
            }],
            "markets": [
                {"id": 2101, "typeId": 186, "name": "Ganador", "oddIds": [3101, 3102]},
                {"id": 2102, "typeId": 189, "name": "Total de juegos", "sv": "22.5", "oddIds": [3103, 3104]},
                {"id": 2103, "typeId": 188, "name": "Hándicap de Set", "sv": "-1.5", "oddIds": [3105, 3106]},
            ],
            "odds": [
                {"id": 3101, "typeId": 1, "name": "Jason Kubler", "price": 1.35, "oddStatus": 0},
                {"id": 3102, "typeId": 3, "name": "Carl Emil Overbeck", "price": 3.00, "oddStatus": 0},
                {"id": 3103, "typeId": 12, "name": "Más de 22.5", "price": 1.91, "oddStatus": 0},
                {"id": 3104, "typeId": 13, "name": "Menos de 22.5", "price": 1.73, "oddStatus": 0},
                {"id": 3105, "typeId": 1714, "name": "Jason Kubler (-1.5)", "price": 2.05, "oddStatus": 0},
                {"id": 3106, "typeId": 1715, "name": "Carl Emil Overbeck (+1.5)", "price": 1.65, "oddStatus": 0},
            ],
        }
        records = _scraper().parse_upcoming(payload)
        assert len(records) == 6
        assert all(r.sport == "tennis" for r in records)
        assert all(r.validation_problems() == [] for r in records)

        by_key = {(r.market_type, r.selection): r for r in records}
        assert by_key[("MONEYLINE", "HOME")].decimal_odds == 1.35
        assert by_key[("MONEYLINE", "AWAY")].decimal_odds == 3.00
        assert by_key[("OVER_UNDER", "OVER")].market_variant == "games"
        assert by_key[("HANDICAP", "HOME")].market_variant == "sets"
