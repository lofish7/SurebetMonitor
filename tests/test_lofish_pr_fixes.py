"""Tests offline per les correccions i millores aportades via PR."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from core import normalizer as N
from core.config import AppConfig, ScraperConfig
from core.schemas import OddsRecord, OddsStatus, Phase
from engine.matcher import find_arbitrage_opportunities
from scrapers.bet365 import Bet365Scraper, MoviOddsQuotaGuard
from scrapers.betfair_sportsbook import BetfairSportsbookScraper
from scrapers.betway import BetwayScraper
from scrapers.jokerbet import JokerbetScraper
from scrapers.paf import MARKET_OTHER, _classify_kambi_offer
from scrapers.williamhill import WilliamHillScraper


NOW = datetime(2026, 12, 4, 15, 0, tzinfo=timezone.utc)


def _rec(
    bookmaker: str,
    sport: str,
    market_type: str,
    selection: str,
    odd: float,
    *,
    home: str = "Milwaukee Bucks",
    away: str = "Boston Celtics",
    line: str | None = None,
    variant: str | None = None,
    period: str = "ft",
    rule: str | None = None,
    is_boosted: bool = False,
) -> OddsRecord:
    return OddsRecord(
        bookmaker=bookmaker,
        sport=sport,
        market_type=market_type,
        selection=selection,
        decimal_odds=odd,
        odds_status=OddsStatus.ACTIVE,
        event_id=f"ev_{bookmaker}",
        market_id=f"mk_{bookmaker}",
        selection_id=f"sl_{selection}",
        competition="NBA" if sport == "basketball" else "LaLiga",
        participants=(home, away),
        start_time_utc=NOW + timedelta(hours=3),
        phase=Phase.PREMATCH,
        market_period=period,
        market_line=line,
        market_variant=variant,
        captured_at=NOW,
        is_boosted=is_boosted,
        settlement_rule=rule,
    )


def test_matcher_allows_betway_super_cuota_and_blocks_bet365_2up():
    recs_boost = [
        _rec("betway", "soccer", N.MARKET_1X2, N.SEL_HOME, 4.20, rule="betway_super_cuota", is_boosted=True, home="Sevilla", away="Betis"),
        _rec("paf", "soccer", N.MARKET_1X2, N.SEL_HOME, 2.50, home="Sevilla", away="Betis"),
        _rec("paf", "soccer", N.MARKET_1X2, N.SEL_DRAW, 3.30, home="Sevilla", away="Betis"),
        _rec("paf", "soccer", N.MARKET_1X2, N.SEL_AWAY, 3.00, home="Sevilla", away="Betis"),
    ]
    opps = find_arbitrage_opportunities(recs_boost, allow_boosted_cross=True, now_utc=NOW)
    assert len(opps) == 1
    assert opps[0].roi_percent > 0.0

    recs_2up = [
        _rec("betway", "soccer", N.MARKET_1X2, N.SEL_HOME, 4.20, rule="betway_super_cuota", is_boosted=True, home="Sevilla", away="Betis"),
        _rec("bet365", "soccer", N.MARKET_1X2, N.SEL_HOME, 2.50, rule="bet365_2up", home="Sevilla", away="Betis"),
        _rec("bet365", "soccer", N.MARKET_1X2, N.SEL_DRAW, 3.30, rule="bet365_2up", home="Sevilla", away="Betis"),
        _rec("bet365", "soccer", N.MARKET_1X2, N.SEL_AWAY, 3.00, rule="bet365_2up", home="Sevilla", away="Betis"),
    ]
    assert find_arbitrage_opportunities(recs_2up, allow_boosted_cross=True, now_utc=NOW) == []


def test_matcher_pairs_one_way_player_prop_milestone_with_two_way_under():
    b365_only = [
        _rec(
            "bet365",
            "basketball",
            N.MARKET_PLAYER_PROP,
            "James Harden|OVER",
            2.30,
            line="22.5",
            variant="points",
            is_boosted=False,
        )
    ]
    assert find_arbitrage_opportunities(b365_only, now_utc=NOW) == []

    paired = b365_only + [
        _rec("paf", "basketball", N.MARKET_PLAYER_PROP, "J. Harden|OVER", 1.85, line="22.5", variant="points"),
        _rec("paf", "basketball", N.MARKET_PLAYER_PROP, "J. Harden|UNDER", 1.95, line="22.5", variant="points"),
    ]
    opps = find_arbitrage_opportunities(paired, now_utc=NOW)
    assert len(opps) == 1
    assert opps[0].roi_percent > 0.0
    assert {leg.bookmaker for leg in opps[0].legs} == {"bet365", "paf"}


def test_players_similar_accepts_single_letter_first_initial():
    assert N.players_similar("L. Yamal", "Lamine Yamal") is True
    assert N.players_similar("J. Harden", "James Harden") is True
    assert N.players_similar("M. Yamal", "Lamine Yamal") is False


def test_paf_prevents_three_way_half_leakage_and_handles_2nd_half_and_specials():
    three_way_bk_half = {
        "id": 9001,
        "criterion": {"englishLabel": "1st Half"},
        "betOfferType": {"id": 2},
        "outcomes": [{"type": "OT_ONE"}, {"type": "OT_CROSS"}, {"type": "OT_TWO"}],
    }
    assert _classify_kambi_offer(three_way_bk_half, {"type": "OT_ONE"}, sport="basketball", participants=("Alpha", "Beta"))[0] == MARKET_OTHER

    two_way_bk_half = {
        "id": 9002,
        "criterion": {"englishLabel": "1st Half"},
        "betOfferType": {"id": 2},
        "outcomes": [{"type": "OT_ONE"}, {"type": "OT_TWO"}],
    }
    assert _classify_kambi_offer(two_way_bk_half, {"type": "OT_ONE"}, sport="basketball", participants=("Alpha", "Beta"))[:3] == (
        N.MARKET_MONEYLINE, N.SEL_HOME, "1h"
    )

    soccer_2h = {
        "id": 9003,
        "criterion": {"englishLabel": "2nd Half"},
        "betOfferType": {"id": 2},
        "outcomes": [{"type": "OT_ONE"}, {"type": "OT_CROSS"}, {"type": "OT_TWO"}],
    }
    assert _classify_kambi_offer(soccer_2h, {"type": "OT_CROSS"}, sport="football", participants=("Alpha", "Beta"))[:3] == (
        N.MARKET_1X2, N.SEL_DRAW, "2h"
    )

    for label in ("Highest 3-Point Percentage", "Winning Margin"):
        spec = _classify_kambi_offer(
            {"id": 9004, "criterion": {"englishLabel": label}, "betOfferType": {"id": 2}},
            {"type": "OT_ONE"},
            sport="basketball",
            participants=("Alpha", "Beta"),
        )
        assert spec[0] == MARKET_OTHER


def test_williamhill_esports_tagging_and_global_sport_pagination(monkeypatch, tmp_path: Path):
    monkeypatch.setattr("scrapers.williamhill.worktree_path", lambda rel: tmp_path / "breaker.json")
    wh = WilliamHillScraper(AppConfig(), ScraperConfig(key="williamhill", options={"sports": ["soccer"], "max_pages": 2, "request_delay_seconds": 0}))

    esports_payload = {
        "events": [
            {
                "id": "EV_ESP",
                "name": "AC Milan (Crysis) - Inter (Vega)",
                "startDateTime": "2026-12-04T20:00:00Z",
                "competitionId": "C_ESP",
                "markets": [],
            },
            {
                "id": "EV_WOMEN",
                "name": "Barcelona (Women) - Real Madrid (Women)",
                "startDateTime": "2026-12-04T21:00:00Z",
                "competitionId": "C_WOM",
                "markets": [
                    {
                        "id": "M1",
                        "marketGroupNameToken": "|Full Time Result|",
                        "active": True, "displayed": True, "settled": False, "status": "A",
                        "selections": [{"id": "S1", "name": "Barcelona", "fbResult": "H", "currentPriceNum": 6, "currentPriceDen": 5, "active": True, "displayed": True, "settled": False, "status": "A"}],
                    }
                ],
            },
        ]
    }
    recs = wh.parse_events(esports_payload, sport="soccer", sport_slug="futbol", comp_names={})
    assert recs and recs[0].competition is None  # Women tag is NOT treated as Esports Virtual

    esports_with_mkt = {
        "events": [{
            **esports_payload["events"][0],
            "markets": esports_payload["events"][1]["markets"],
        }]
    }
    esp_recs = wh.parse_events(esports_with_mkt, sport="soccer", sport_slug="futbol", comp_names={})
    assert esp_recs[0].competition == "Esports Virtual"

    seen_calls = []

    class _FakeResp:
        def __init__(self, payload):
            self.status_code = 200
            self.content = b"{}"
            self.headers = {}
            self._payload = payload

        def json(self):
            return self._payload

    class _FakeSess:
        def __init__(self, *a, **kw):
            self.headers = {}

        def get(self, url, params=None, timeout=None):
            seen_calls.append((url, dict(params or {})))
            if url.endswith("/configuration"):
                return _FakeResp({"competitionFilters": [{"competitions": [{"competition_id": "1", "name": "LaLiga", "hasMatches": True}]}]})
            return _FakeResp({"events": [], "hasMore": False})

    monkeypatch.setattr("scrapers.williamhill.creq", SimpleNamespace(Session=_FakeSess))
    monkeypatch.setattr("scrapers.williamhill.time.sleep", lambda s: None)
    wh.fetch()
    event_calls = [p for u, p in seen_calls if not u.endswith("/configuration")]
    assert len(event_calls) == 7
    assert all("competitions" not in p for p in event_calls)


def test_betfair_cards_and_betway_dnb_btts_and_jokerbet_odd_even():
    cards = BetfairSportsbookScraper._classify_market(
        "soccer",
        {"marketType": "OVER/UNDER_4.5_CARDS"},
        [{"selectionId": 1, "runnerName": "Más de 4.5"}, {"selectionId": 2, "runnerName": "Menos de 4.5"}],
        "Sevilla",
        "Betis",
    )
    assert [(x[1], x[2], x[4], x[5]) for x in cards] == [
        (N.MARKET_OVER_UNDER, N.SEL_OVER, "4.5", "cards"),
        (N.MARKET_OVER_UNDER, N.SEL_UNDER, "4.5", "cards"),
    ]

    dnb = BetwayScraper._classify_market(
        {"marketCName": "draw-no-bet"}, "soccer", {"name": {"coupon": "Local"}},
    )
    btts = BetwayScraper._classify_market(
        {"marketCName": "both-teams-to-score"}, "soccer", {"name": {"coupon": "Sí"}},
    )
    assert dnb == (N.MARKET_MONEYLINE, N.SEL_HOME, "ft", None, "dnb", None)
    assert btts == (N.MARKET_BTTS, N.SEL_YES, "ft", None, None, None)

    jk = JokerbetScraper(AppConfig(), ScraperConfig(key="jokerbet", options={}))
    r_bk = jk._resolve_market(
        {"id": 1, "typeId": 229, "name": "Par/Impar"}, {"typeId": 70, "name": "Impar"},
        sport_slug="basketball", participants=("A", "B"), raw_sha256=None,
    )
    r_fb = jk._resolve_market(
        {"id": 2, "typeId": 94, "name": "2ª Mitad Par/Impar"}, {"typeId": 72, "name": "Par"},
        sport_slug="soccer", participants=("A", "B"), raw_sha256=None,
    )
    assert r_bk[:5] == (N.MARKET_ODD_EVEN, "ODD", "ft", None, "points")
    assert r_fb[:5] == (N.MARKET_ODD_EVEN, "EVEN", "2h", None, "goals")


def test_bet365_quota_defaults_and_env_override(monkeypatch, tmp_path: Path):
    monkeypatch.setattr("scrapers.bet365.worktree_path", lambda rel: tmp_path / "q.json")
    monkeypatch.setattr("scrapers.bet365.get_env_secret", lambda name: None)
    default_scraper = Bet365Scraper(AppConfig(), ScraperConfig(key="bet365", options={}))
    assert (default_scraper.quota.hard_limit, default_scraper.quota.preventive_global_stop) == (500, 480)

    env_map = {
        "MOVIODDS_HARD_MONTHLY_LIMIT": "5000",
        "MOVIODDS_PREVENTIVE_STOP": "4800",
        "MOVIODDS_LOCAL_MONTHLY_CAP": "5000",
    }
    monkeypatch.setattr("scrapers.bet365.get_env_secret", lambda name: env_map.get(name))
    paid_scraper = Bet365Scraper(AppConfig(), ScraperConfig(key="bet365", options={}))
    assert (paid_scraper.quota.hard_limit, paid_scraper.quota.preventive_global_stop, paid_scraper.quota.local_monthly_cap) == (5000, 4800, 5000)
    assert paid_scraper.quota.can_spend(600, now_utc=NOW)[0] is True
    assert MoviOddsQuotaGuard(tmp_path / "q2.json", hard_limit=5000, preventive_global_stop=4800).hard_limit == 5000
