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
    event_id: str | None = None,
) -> OddsRecord:
    return OddsRecord(
        bookmaker=bookmaker,
        sport=sport,
        market_type=market_type,
        selection=selection,
        decimal_odds=odd,
        odds_status=OddsStatus.ACTIVE,
        event_id=event_id or f"ev_{bookmaker}",
        market_id=f"mk_{event_id or bookmaker}",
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


def test_bet365_quota_env_and_config_cannot_raise_main_limits(monkeypatch, tmp_path: Path):
    monkeypatch.setattr("scrapers.bet365.worktree_path", lambda rel: tmp_path / "q.json")
    env_map = {
        "MOVIODDS_HARD_MONTHLY_LIMIT": "9000",
        "MOVIODDS_PREVENTIVE_STOP": "8500",
        "MOVIODDS_LOCAL_MONTHLY_CAP": "9000",
    }
    monkeypatch.setattr("scrapers.bet365.get_env_secret", lambda name: env_map.get(name))
    scraper = Bet365Scraper(
        AppConfig(),
        ScraperConfig(
            key="bet365",
            options={
                "hard_monthly_limit": 9000,
                "preventive_global_stop": 8500,
                "local_monthly_cap": 9000,
            },
        ),
    )
    assert (scraper.quota.hard_limit, scraper.quota.preventive_global_stop, scraper.quota.local_monthly_cap) == (500, 480, 500)
    assert scraper.quota.can_spend(480, now_utc=NOW)[0] is True
    assert scraper.quota.can_spend(481, now_utc=NOW)[0] is False

    # Also clamp direct constructor callers, not only environment and JSON config.
    direct = MoviOddsQuotaGuard(
        tmp_path / "q2.json", hard_limit=9000, preventive_global_stop=8500, local_monthly_cap=9000,
    )
    assert (direct.hard_limit, direct.preventive_global_stop, direct.local_monthly_cap) == (500, 480, 500)


def test_williamhill_fetch_event_uses_cached_competition_and_handles_absence_and_403(monkeypatch, tmp_path: Path):
    breaker_file = tmp_path / "breaker.json"
    monkeypatch.setattr("scrapers.williamhill.worktree_path", lambda rel: breaker_file)
    monkeypatch.setattr("scrapers.williamhill.time.sleep", lambda s: None)
    wh = WilliamHillScraper(
        AppConfig(),
        ScraperConfig(key="williamhill", options={"sports": ["soccer"], "max_pages": 1, "request_delay_seconds": 0}),
    )

    sample_ev = {
        "id": "EV_WH_1",
        "name": "Sevilla - Real Betis",
        "startDateTime": "2026-12-06T20:00:00Z",
        "competitionId": "OB_TY_LALIGA",
        "isInPlay": False,
        "pathname": "sevilla-real-betis",
        "markets": [
            {
                "id": "M_WH_25",
                "marketGroupNameToken": "|Total Match Goals Over/Under 2.5|",
                "active": True,
                "displayed": True,
                "settled": False,
                "status": "A",
                "selections": [
                    {"id": "S_O", "name": "Más de 2.5", "selectionType": "over", "currentPriceNum": 1, "currentPriceDen": 1, "active": True, "displayed": True, "settled": False, "status": "A"},
                    {"id": "S_U", "name": "Menos de 2.5", "selectionType": "under", "currentPriceNum": 4, "currentPriceDen": 5, "active": True, "displayed": True, "settled": False, "status": "A"},
                ],
            }
        ],
    }

    calls = []
    mode = {"step": "fetch"}

    class _FakeResp:
        def __init__(self, status_code, payload=None):
            self.status_code = status_code
            self.content = b"{}"
            self.headers = {}
            self._payload = payload or {}

        def json(self):
            return self._payload

    class _FakeSess:
        def __init__(self, *a, **kw):
            self.headers = {}

        def get(self, url, params=None, timeout=None):
            calls.append((url, dict(params or {})))
            if url.endswith("/configuration"):
                return _FakeResp(200, {"competitionFilters": [{"competitions": [{"competition_id": "OB_TY_LALIGA", "name": "LaLiga", "hasMatches": True}]}]})
            if mode["step"] == "fetch":
                if params.get("marketType") == "Total de goles Más/Menos 2.5 goles":
                    return _FakeResp(200, {"events": [sample_ev], "hasMore": False})
                return _FakeResp(200, {"events": [], "hasMore": False})
            if mode["step"] == "verify_ok":
                assert params.get("competitions") == "OB_TY_LALIGA"
                assert params.get("state") == "PM"
                return _FakeResp(200, {"events": [{**sample_ev, "markets": [{**sample_ev["markets"][0], "selections": [
                    {**sample_ev["markets"][0]["selections"][0], "currentPriceNum": 6, "currentPriceDen": 5},
                    sample_ev["markets"][0]["selections"][1],
                ]}]}], "hasMore": False})
            if mode["step"] == "verify_absent":
                return _FakeResp(200, {"events": [], "hasMore": False})
            return _FakeResp(403)

    monkeypatch.setattr("scrapers.williamhill.creq", SimpleNamespace(Session=_FakeSess))
    base_recs = wh.fetch()
    assert len(base_recs) == 2

    # Cache hit avoids redundant calls and returns fresh EventOddsSnapshot
    calls.clear()
    mode["step"] = "verify_ok"
    refreshed = wh.fetch_event("EV_WH_1", market_id="M_WH_25", sport="soccer", phase=Phase.PREMATCH)
    assert refreshed is not None and len(refreshed) == 2
    assert {r.decimal_odds for r in refreshed} == {2.2, 1.8}
    assert len(calls) == 1
    # Immediate second check uses 5s cache (0 extra requests)
    refreshed_cached = wh.fetch_event("EV_WH_1", market_id="M_WH_25", sport="soccer", phase=Phase.PREMATCH)
    assert len(refreshed_cached) == 2
    assert len(calls) == 1

    # Confirmed absence returns empty EventOddsSnapshot ([])
    wh._verify_cache.clear()
    mode["step"] = "verify_absent"
    absent = wh.fetch_event("EV_WH_1", market_id="M_WH_25", sport="soccer", phase=Phase.PREMATCH)
    assert absent == [] and absent is not None

    # HTTP 403 returns None and persists cooldown
    wh._verify_cache.clear()
    mode["step"] = "verify_403"
    assert wh.fetch_event("EV_WH_1", market_id="M_WH_25", sport="soccer", phase=Phase.PREMATCH) is None
    assert wh._cooldown_store.get_remaining("williamhill") > 0


def test_verify_candidate_surebets_confirms_bet365_plus_williamhill_via_free_check(monkeypatch):
    import main as monitor
    from scrapers.base import BaseScraper, EventOddsSnapshot

    now = datetime(2026, 12, 4, 15, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(monitor, "utcnow", lambda: now)

    def _mk_pair(book, p_over, p_under, age_sec):
        t = now - timedelta(seconds=age_sec)
        return [
            OddsRecord(
                bookmaker=book, sport="soccer", market_type=N.MARKET_OVER_UNDER, market_period="ft",
                market_variant="goals", market_line="2.5", selection=sel, decimal_odds=odd,
                odds_status=OddsStatus.ACTIVE, event_id=f"ev-{book}", market_id=f"mk-{book}",
                selection_id=sel.lower(), competition="Tercera", participants=("Derio", "Alaves C"),
                start_time_utc=now + timedelta(hours=3), phase=Phase.PREMATCH, captured_at=t,
            )
            for sel, odd in ((N.SEL_OVER, p_over), (N.SEL_UNDER, p_under))
        ]

    class _MockWH(BaseScraper):
        key = "williamhill"
        def __init__(self):
            super().__init__(AppConfig(), ScraperConfig(key="williamhill"))
            self.calls = 0
        def fetch(self):
            return []
        def fetch_event(self, event_id, *, market_id=None, sport=None, phase=Phase.PREMATCH):
            self.calls += 1
            return EventOddsSnapshot(_mk_pair("williamhill", 1.70, 2.20, 0), now)

    class _MockB365(BaseScraper):
        key = "bet365"
        def __init__(self):
            super().__init__(AppConfig(), ScraperConfig(key="bet365"))
            self.calls = 0
        def fetch(self):
            self.calls += 1
            return []

    wh = _MockWH()
    b365 = _MockB365()
    state = monitor.MonitorState(latest_records={
        "bet365": _mk_pair("bet365", 1.90, 1.80, 25),
        "williamhill": _mk_pair("williamhill", 1.70, 2.20, 55),
    })
    confirmed = monitor._verify_candidate_surebets(state, {"bet365": b365, "williamhill": wh}, min_roi=0.01)
    assert len(confirmed) == 1
    assert wh.calls == 1
    assert b365.calls == 0  # Confirmed via William Hill refresh without spending MoviOdds credits
    assert list(state.last_verification.values()) == ["confirmed"]


def test_run_cycle_runs_free_bookmakers_before_bet365():
    import main as monitor
    from scrapers.base import BaseScraper

    order = []

    class _OrderedScraper(BaseScraper):
        def __init__(self, key):
            self.key = key
            self.name = key
            super().__init__(AppConfig(), ScraperConfig(key=key))

        def fetch(self):
            order.append(self.key)
            return [
                OddsRecord(
                    bookmaker=self.key, sport="soccer", market_type=N.MARKET_OVER_UNDER,
                    market_period="ft", market_variant="goals", market_line="2.5",
                    selection=sel, decimal_odds=1.95, odds_status=OddsStatus.ACTIVE,
                    event_id="ev1", market_id="mk1", selection_id=sel.lower(),
                    participants=("Alpha", "Beta"), start_time_utc=NOW + timedelta(hours=2),
                    phase=Phase.PREMATCH, captured_at=NOW,
                )
                for sel in (N.SEL_OVER, N.SEL_UNDER)
            ]

    instances = {"paf": _OrderedScraper("paf"), "bet365": _OrderedScraper("bet365")}
    ok = monitor.run_cycle(AppConfig(), None, False, instances=instances, evaluate_arbs=False)
    assert ok == 2
    assert order == ["paf", "bet365"]


def test_paf_live_mode_survives_detail_and_listview_errors_without_nameerror(monkeypatch):
    from scrapers.paf import PafScraper

    paf = PafScraper(
        AppConfig(),
        ScraperConfig(key="paf", options={"fetch_event_details": True, "max_event_details": 10, "include_live": True}),
    )
    monkeypatch.setattr(paf, "_get_http", lambda: None)

    football_list = {
        "events": [{
            "event": {
                "id": 5001, "sport": "FOOTBALL", "state": "NOT_STARTED",
                "homeName": "Sevilla", "awayName": "Real Betis",
                "start": "2026-12-06T20:00:00Z",
                "path": [{"termKey": "football", "name": "Futbol"}, {"name": "LaLiga"}],
            },
            "betOffers": [{
                "id": 6001,
                "criterion": {"englishLabel": "Full Time"},
                "betOfferType": {"id": 2},
                "outcomes": [
                    {"id": 1, "type": "OT_ONE", "odds": 2100, "status": "OPEN"},
                    {"id": 2, "type": "OT_CROSS", "odds": 3200, "status": "OPEN"},
                    {"id": 3, "type": "OT_TWO", "odds": 3500, "status": "OPEN"},
                ],
            }],
        }]
    }

    def fake_http_json(path, *, params=None):
        if path == "/group.json":
            return {"group": {"groups": [{"termKey": "football", "eventCount": 1}, {"termKey": "tennis", "eventCount": 1}]}}, "r0"
        if path.startswith("/listView/football"):
            return football_list, "r1"
        raise RuntimeError(f"transient error on {path}")

    monkeypatch.setattr(paf, "_http_json", fake_http_json)
    recs = paf._fetch_kambi_live()
    assert len(recs) == 3
    assert {r.selection for r in recs} == {N.SEL_HOME, N.SEL_DRAW, N.SEL_AWAY}


def test_jokerbet_discover_events_preserves_catalogue_when_details_capped(monkeypatch):
    jk = JokerbetScraper(
        AppConfig(),
        ScraperConfig(key="jokerbet", options={"fetch_event_details": True, "max_event_details": 80, "include_live": True}),
    )
    menu = {
        "sports": [{"id": 66, "count": 2, "catIds": [1]}],
        "categories": [{"id": 1, "champIds": [10]}],
    }
    upcoming = {
        "pageCount": 1,
        "sports": [{"id": 66, "name": "Futbol"}],
        "categories": [{"id": 1, "name": "Espana"}],
        "champs": [{"id": 10, "name": "LaLiga"}],
        "competitors": [{"id": 1, "name": "Sevilla"}, {"id": 2, "name": "Betis"}],
        "events": [{"id": 7001, "sportId": 66, "catId": 1, "champId": 10, "competitorIds": [1, 2], "marketIds": [8001], "startDate": "2026-12-06T20:00:00Z", "isLive": False}],
        "markets": [{"id": 8001, "typeId": 1, "name": "1x2", "oddIds": [9001, 9002, 9003]}],
        "odds": [
            {"id": 9001, "typeId": 1, "name": "1", "price": 2.1, "oddStatus": 0},
            {"id": 9002, "typeId": 2, "name": "X", "price": 3.2, "oddStatus": 0},
            {"id": 9003, "typeId": 3, "name": "2", "price": 3.4, "oddStatus": 0},
        ],
    }
    livenow = {**upcoming, "events": [{**upcoming["events"][0], "isLive": True, "marketIds": []}], "markets": [], "odds": []}

    seen_ts = []
    orig_parse_upcoming = jk.parse_upcoming

    def spy_parse_upcoming(payload, *, raw_ref=None, phase_override=None):
        recs = orig_parse_upcoming(payload, raw_ref=raw_ref, phase_override=phase_override)
        seen_ts.extend(r.captured_at for r in recs)
        return recs

    monkeypatch.setattr(jk, "parse_upcoming", spy_parse_upcoming)

    def fake_fetch(url):
        if "GetSportMenu" in url:
            return menu, "m"
        if "GetEvents" in url:
            return upcoming, "u"
        if "GetLivenow" in url:
            return livenow, "l"
        raise AssertionError(f"unexpected {url}")

    monkeypatch.setattr(jk, "_fetch_json", fake_fetch)
    phases, fallback = jk.discover_events()
    assert phases == {7001: Phase.LIVE}
    assert len(fallback) == 3 and len(seen_ts) == 3
    assert all(r.phase == Phase.LIVE for r in fallback)
    assert [r.captured_at for r in fallback] == seen_ts


def test_normalizer_blocks_womens_and_country_false_collisions_and_maps_es_en():
    # Regressió falsa surebet +46.58%: Irlanda (F) vs Polonia (F) en Winamax fusionat amb
    # Holanda Cat. Femenina vs Eslovenia Cat. Femenina en Betway per culpa del sufix "(f)".
    assert N.teams_similar(N.clean_team_name("Irlanda (F)"), N.clean_team_name("Holanda Cat. Femenina"), "soccer") is False
    assert N.teams_similar(N.clean_team_name("Polonia (F)"), N.clean_team_name("Eslovenia Cat. Femenina"), "soccer") is False
    assert N.teams_similar(N.clean_team_name("Irlanda"), N.clean_team_name("Islandia"), "soccer") is False
    assert N.teams_similar(N.clean_team_name("Austria (F)"), N.clean_team_name("Australia (F)"), "soccer") is False
    assert N.teams_similar(N.clean_team_name("Eslovaquia (F)"), N.clean_team_name("Eslovenia (F)"), "soccer") is False
    assert N.teams_similar(N.clean_team_name("Corea del Sur"), N.clean_team_name("Corea del Norte"), "soccer") is False
    assert N.teams_similar(N.clean_team_name("Congo"), N.clean_team_name("RD Congo"), "soccer") is False

    # Emparellaments legítims multi-idioma i caràcters no-NFKD
    assert N.teams_similar(N.clean_team_name("Irlanda (F)"), N.clean_team_name("Irlanda Cat. Femenina"), "soccer") is True
    assert N.teams_similar(N.clean_team_name("República de Irlanda (Fem)"), N.clean_team_name("Ireland (W)"), "soccer") is True
    assert N.teams_similar(N.clean_team_name("Denmark (W)"), N.clean_team_name("Dinamarca Cat. Femenina"), "soccer") is True
    assert N.teams_similar(N.clean_team_name("Holanda Cat. Femenina"), N.clean_team_name("Netherlands (W)"), "soccer") is True
    assert N.teams_similar(N.clean_team_name("ŁKS Łódź"), N.clean_team_name("LKS Lodz"), "soccer") is True

    # Escenari complet del matcher reproduint Irlanda/Polonia vs Holanda/Eslovenia -> []
    recs = [
        _rec("winamax", "soccer", N.MARKET_1X2, N.SEL_HOME, 1.78, home="Irlanda (F)", away="Polonia (F)", event_id="wm_irl"),
        _rec("winamax", "soccer", N.MARKET_1X2, N.SEL_DRAW, 3.40, home="Irlanda (F)", away="Polonia (F)", event_id="wm_irl"),
        _rec("winamax", "soccer", N.MARKET_1X2, N.SEL_AWAY, 4.10, home="Irlanda (F)", away="Polonia (F)", event_id="wm_irl"),
        _rec("betway", "soccer", N.MARKET_1X2, N.SEL_HOME, 1.77, home="Irlanda Cat. Femenina", away="Polonia Cat. Femenina", event_id="bw_irl"),
        _rec("betway", "soccer", N.MARKET_1X2, N.SEL_DRAW, 3.50, home="Irlanda Cat. Femenina", away="Polonia Cat. Femenina", event_id="bw_irl"),
        _rec("betway", "soccer", N.MARKET_1X2, N.SEL_AWAY, 4.20, home="Irlanda Cat. Femenina", away="Polonia Cat. Femenina", event_id="bw_irl"),
        _rec("betway", "soccer", N.MARKET_1X2, N.SEL_HOME, 1.05, home="Holanda Cat. Femenina", away="Eslovenia Cat. Femenina", event_id="bw_ned"),
        _rec("betway", "soccer", N.MARKET_1X2, N.SEL_DRAW, 13.00, home="Holanda Cat. Femenina", away="Eslovenia Cat. Femenina", event_id="bw_ned"),
        _rec("betway", "soccer", N.MARKET_1X2, N.SEL_AWAY, 23.00, home="Holanda Cat. Femenina", away="Eslovenia Cat. Femenina", event_id="bw_ned"),
    ]
    assert find_arbitrage_opportunities(recs, now_utc=NOW) == []

    # Selecció femenina ES vs EN legítima -> ha de trobar la surebet real
    valid_intl = [
        _rec("bet365", "soccer", N.MARKET_1X2, N.SEL_HOME, 2.20, home="Denmark (W)", away="Zambia (W)"),
        _rec("bet365", "soccer", N.MARKET_1X2, N.SEL_DRAW, 3.60, home="Denmark (W)", away="Zambia (W)"),
        _rec("bet365", "soccer", N.MARKET_1X2, N.SEL_AWAY, 3.10, home="Denmark (W)", away="Zambia (W)"),
        _rec("betway", "soccer", N.MARKET_1X2, N.SEL_HOME, 1.90, home="Dinamarca Cat. Femenina", away="Zambia Cat. Femenina"),
        _rec("betway", "soccer", N.MARKET_1X2, N.SEL_DRAW, 3.90, home="Dinamarca Cat. Femenina", away="Zambia Cat. Femenina"),
        _rec("betway", "soccer", N.MARKET_1X2, N.SEL_AWAY, 4.20, home="Dinamarca Cat. Femenina", away="Zambia Cat. Femenina"),
    ]
    assert len(find_arbitrage_opportunities(valid_intl, now_utc=NOW)) == 1


def test_normalizer_blocks_reserves_gamertags_and_table_tennis_siblings():
    # Reserves / filials
    assert N.teams_similar(N.clean_team_name("Olimpia Asuncion Reserves"), N.clean_team_name("Libertad Asuncion Reserves"), "soccer") is False
    assert N.teams_similar(N.clean_team_name("Hannover B"), N.clean_team_name("Hannover 96 II"), "soccer") is True

    # eSports handles entre parèntesis
    assert N.teams_similar(N.clean_team_name("Los Angeles Lakers (Tyler)"), N.clean_team_name("Los Angeles Lakers (Larry)"), "basketball") is False
    assert N.teams_similar(N.clean_team_name("Real Betis (Holis)"), N.clean_team_name("Real Madrid (Holis)"), "soccer") is False
    assert N.teams_similar(N.clean_team_name("Liverpool (why)"), N.clean_team_name("Liverpool (Eder)"), "efootball") is False

    # Detecció eSports i separació temporal de partits consecutius (14 min)
    assert N.extract_category_flags("Real Betis (Holis) || Real Sociedad (Bony)", "eSoccer - Valhalla Cup")[2] is True
    assert N.extract_category_flags("Liverpool (why) || Real Madrid (Frantsuz)", "E-battles - Champions League (2x6 mins)")[2] is True
    ko1 = NOW + timedelta(hours=3)
    ko2 = ko1 + timedelta(minutes=14)
    esoccer_seq = [
        OddsRecord(
            bookmaker="betway", sport="soccer", market_type=N.MARKET_1X2, selection=sel, decimal_odds=odd,
            odds_status=OddsStatus.ACTIVE, event_id="es1", market_id="m1", selection_id=sel,
            competition="eSoccer - Valkyrie Cup", participants=("Manchester City (Gigi)", "Spurs (Trinity)"),
            start_time_utc=ko1, phase=Phase.PREMATCH, market_period="ft", captured_at=NOW,
        )
        for sel, odd in ((N.SEL_HOME, 3.8), (N.SEL_DRAW, 3.5), (N.SEL_AWAY, 2.0))
    ] + [
        OddsRecord(
            bookmaker="jokerbet", sport="soccer", market_type=N.MARKET_1X2, selection=sel, decimal_odds=odd,
            odds_status=OddsStatus.ACTIVE, event_id="es2", market_id="m2", selection_id=sel,
            competition="eSoccer - Valkyrie Cup", participants=("Manchester City (Gigi)", "Spurs (Trinity)"),
            start_time_utc=ko2, phase=Phase.PREMATCH, market_period="ft", captured_at=NOW,
        )
        for sel, odd in ((N.SEL_HOME, 2.0), (N.SEL_DRAW, 3.8), (N.SEL_AWAY, 4.2))
    ]
    assert find_arbitrage_opportunities(esoccer_seq, now_utc=NOW) == []

    # Raqueta / ping-pong: germans amb el mateix cognom no han de creuar; inicials/diminutius vàlids sí
    assert N.teams_similar(N.clean_team_name("Daniel Vitasek"), N.clean_team_name("Adam Vitasek"), "table_tennis") is False
    assert N.teams_similar(N.clean_team_name("Lu Maxted"), N.clean_team_name("Lui Maxted"), "tennis") is True
    assert N.teams_similar(N.clean_team_name("S Zhang"), N.clean_team_name("Shuai Zhang"), "tennis") is True
    assert N.teams_similar(N.clean_team_name("Madeleine Brooks/Dalayna Hewitt"), N.clean_team_name("Brooks/Hewitt"), "tennis") is True


def test_database_save_records_batched_preserves_events_and_validation(tmp_path: Path):
    from core.errors import StorageError
    from storage.database import Database

    db = Database(tmp_path / "batch.db")
    try:
        t0 = NOW
        t1 = NOW + timedelta(seconds=10)
        recs = [
            OddsRecord(
                bookmaker="paf", sport="soccer", market_type=N.MARKET_1X2, selection=N.SEL_HOME,
                decimal_odds=2.10, odds_status=OddsStatus.ACTIVE, event_id="ev1", market_id="m1",
                selection_id="s1", competition="LaLiga", participants=("Sevilla", "Betis"),
                start_time_utc=NOW + timedelta(hours=3), phase=Phase.PREMATCH, market_period="ft",
                captured_at=t0,
            ),
            OddsRecord(
                bookmaker="paf", sport="soccer", market_type=N.MARKET_1X2, selection=N.SEL_AWAY,
                decimal_odds=3.40, odds_status=OddsStatus.ACTIVE, event_id="ev1", market_id="m1",
                selection_id="s2", competition="LaLiga", participants=("Sevilla", "Betis"),
                start_time_utc=NOW + timedelta(hours=3), phase=Phase.PREMATCH, market_period="ft",
                captured_at=t1,
            ),
        ]
        assert db.save_records(recs, save_events=True) == 2
        ev = db.conn.execute("SELECT COUNT(*) AS n, MIN(first_seen_at) AS fs, MAX(last_seen_at) AS ls FROM events").fetchone()
        assert (ev["n"], ev["fs"], ev["ls"]) == (1, t0.isoformat(), t1.isoformat())
        assert db.stats()["odds_snapshots"] == 2

        invalid = OddsRecord(
            bookmaker="paf", sport="soccer", market_type=N.MARKET_1X2, selection=N.SEL_HOME,
            decimal_odds=None, odds_status=OddsStatus.ACTIVE, event_id="ev2", market_id="m2",
            selection_id="s3", competition="LaLiga", participants=("Sevilla", "Betis"),
            start_time_utc=NOW + timedelta(hours=3), phase=Phase.PREMATCH, market_period="ft",
            captured_at=t0,
        )
        with pytest.raises(StorageError):
            db.save_records([recs[0], invalid], save_events=True)
        assert db.stats()["odds_snapshots"] == 2
    finally:
        db.close()


def test_confirmed_prematch_surebet_survives_in_flight_and_bet365_window_until_odds_move(monkeypatch):
    import main as monitor
    from scrapers.base import BaseScraper, EventOddsSnapshot

    clock = {"now": NOW, "mono": 100.0}
    monkeypatch.setattr(monitor, "utcnow", lambda: clock["now"])
    monkeypatch.setattr(monitor.time, "monotonic", lambda: clock["mono"])

    def _pair(book, p_over, p_under, cap):
        return [
            OddsRecord(
                bookmaker=book, sport="soccer", market_type=N.MARKET_OVER_UNDER, market_period="ft",
                market_variant="goals", market_line="2.5", selection=sel, decimal_odds=odd,
                odds_status=OddsStatus.ACTIVE, event_id=f"ev-{book}", market_id=f"mk-{book}",
                selection_id=sel.lower(), competition="Tercera", participants=("Medan", "Bekasi"),
                start_time_utc=NOW + timedelta(hours=5), phase=Phase.PREMATCH, captured_at=cap,
            )
            for sel, odd in ((N.SEL_OVER, p_over), (N.SEL_UNDER, p_under))
        ]

    class _MockFree(BaseScraper):
        def __init__(self, key_name, prices):
            super().__init__(AppConfig(), ScraperConfig(key=key_name))
            self.key = key_name
            self.prices = prices
            self.calls = 0

        def fetch(self):
            return []

        def fetch_event(self, event_id, *, market_id=None, sport=None, phase=Phase.PREMATCH):
            self.calls += 1
            return EventOddsSnapshot(_pair(self.key, *self.prices, clock["now"]), clock["now"])

    # Cas A: PAF + Betway confirmada en t=0, conserva confirmació amb Betway en vol en t=60s i caduca si cauen quotes
    t0 = clock["now"]
    state = monitor.MonitorState(latest_records={
        "paf": _pair("paf", 2.25, 1.55, t0),
        "betway": _pair("betway", 1.60, 2.20, t0),
    })
    paf_sc = _MockFree("paf", (2.25, 1.55))
    bw_sc = _MockFree("betway", (1.60, 2.20))
    instances = {"paf": paf_sc, "betway": bw_sc}
    opps0 = monitor._verify_candidate_surebets(state, instances, min_roi=0.01)
    assert len(opps0) == 1

    clock["now"] = t0 + timedelta(seconds=60)
    clock["mono"] += 60.0
    opps1 = monitor._verify_candidate_surebets(state, instances, min_roi=0.01, in_flight={"betway": object()})
    assert len(opps1) == 1
    bw_leg = next(l for l in opps1[0].legs if l.bookmaker == "betway")
    assert bw_leg.captured_at == t0.isoformat()  # timestamp original preservat sense renovar

    # Si PAF baixa quota i desapareix el ROI positiu, s'elimina immediatament
    paf_sc.prices = (1.70, 1.90)
    clock["now"] = t0 + timedelta(seconds=80)
    clock["mono"] += 20.0
    assert monitor._verify_candidate_surebets(state, instances, min_roi=0.01, in_flight={"betway": object()}) == []
    assert opps0[0].id not in state.confirmed_prematch_legs

    # Cas B: PAF + Bet365 confirmada en t=0; en t=120s segueix confirmada sense gastar crèdit extra,
    # mentre una candidata nova de Bet365 no confirmada prèviament continua en pending
    b365_calls = []

    class _MockBet365(BaseScraper):
        key = "bet365"

        def __init__(self):
            super().__init__(AppConfig(), ScraperConfig(key="bet365"))
            self.last_reservation_mono = None

        def fetch(self):
            b365_calls.append(1)
            return []

    t_b0 = clock["now"]
    state_b = monitor.MonitorState(latest_records={
        "paf": _pair("paf", 2.25, 1.55, t_b0),
        "bet365": _pair("bet365", 1.60, 2.20, t_b0 - timedelta(seconds=10)),
    })
    paf_b = _MockFree("paf", (2.25, 1.55))
    b365_sc = _MockBet365()
    confirmed_b0 = monitor._verify_candidate_surebets(state_b, {"paf": paf_b, "bet365": b365_sc}, min_roi=0.01)
    assert len(confirmed_b0) == 1

    clock["now"] = t_b0 + timedelta(seconds=120)
    clock["mono"] += 120.0
    confirmed_b1 = monitor._verify_candidate_surebets(
        state_b, {"paf": paf_b, "bet365": b365_sc}, min_roi=0.01, in_flight={"bet365": object()},
    )
    assert len(confirmed_b1) == 1
    assert b365_calls == []
    b365_leg = next(l for l in confirmed_b1[0].legs if l.bookmaker == "bet365")
    assert b365_leg.captured_at == (t_b0 - timedelta(seconds=10)).isoformat()

    fresh_unconfirmed = monitor.MonitorState(latest_records={
        "paf": _pair("paf", 2.25, 1.55, clock["now"]),
        "bet365": _pair("bet365", 1.60, 2.20, clock["now"] - timedelta(seconds=60)),
    })
    assert monitor._verify_candidate_surebets(
        fresh_unconfirmed, {"paf": paf_b, "bet365": b365_sc}, min_roi=0.01, in_flight={"bet365": object()},
    ) == []
    assert list(fresh_unconfirmed.last_verification.values()) == ["pending"]


def test_deferred_db_apply_updates_memory_before_disk_persistence(tmp_path: Path):
    import main as monitor
    from scrapers.base import ScraperRunResult
    from storage.database import Database

    db = Database(tmp_path / "defer.db")
    try:
        rec = OddsRecord(
            bookmaker="bet365", sport="soccer", market_type=N.MARKET_1X2, selection=N.SEL_HOME,
            decimal_odds=2.30, odds_status=OddsStatus.ACTIVE, event_id="evd", market_id="md",
            selection_id="sd", competition="LaLiga", participants=("A", "B"),
            start_time_utc=NOW + timedelta(hours=3), phase=Phase.PREMATCH, market_period="ft",
            captured_at=NOW,
        )
        sc = SimpleNamespace(key="bet365")
        res = ScraperRunResult(
            bookmaker="bet365", started_at=NOW, finished_at=NOW, status="ok",
            events_seen=1, records=1, records_list=[rec],
        )
        state = monitor.MonitorState()
        assert monitor._apply_scraper_result(sc, res, db, True, state, defer_db=True) is True
        assert state.latest_records["bet365"] == [rec]
        assert state.bookmakers_status["bet365"]["odds_count"] == 1
        assert db.stats()["odds_snapshots"] == 0
        assert monitor._persist_scraper_result(sc, res, db) == 1
        assert db.stats()["odds_snapshots"] == 1
        assert db.stats()["scraper_runs"] == 1
    finally:
        db.close()


def test_betfair_skip_other_prefilters_before_get_market_prices_and_paces_batches(monkeypatch):
    import json
    from core.errors import RateLimitedError
    from core.http_client import FetchResult

    sb_markets = {
        "m_1x2": {
            "marketType": "MATCH_ODDS",
            "marketName": "Cuotas de partido",
            "eventId": "ev1",
            "runners": [
                {"selectionId": 101, "runnerName": "Sevilla"},
                {"selectionId": 58805, "runnerName": "Empate"},
                {"selectionId": 102, "runnerName": "Betis"},
            ],
        },
        "m_cs": {
            "marketType": "CORRECT_SCORE",
            "marketName": "Marcador exacto",
            "eventId": "ev1",
            "runners": [{"selectionId": 201, "runnerName": "1 - 0"}],
        },
        "m_fgs": {
            "marketType": "FIRST_GOAL_SCORER",
            "marketName": "Primer goleador",
            "eventId": "ev1",
            "runners": [{"selectionId": 202, "runnerName": "Jugador"}],
        },
        "m_combo": {
            "marketType": "MATCH_ODDS_AND_OVER/UNDER_2.5_GOALS",
            "marketName": "Cuotas de partido y Más/Menos 2.5",
            "eventId": "ev1",
            "runners": [{"selectionId": 204, "runnerName": "Sevilla y Más de 2.5"}],
        },
        "m_promo": {
            "marketType": "TO_GET_PROMOTED_SGX",
            "marketName": "Ascenso 2026/27",
            "eventId": "ev1",
            "runners": [{"selectionId": 205, "runnerName": "Sevilla"}],
        },
        "m_boost": {
            "marketType": "ENHANCED_SPECIAL",
            "marketName": "Super Cuota Mejorada Sevilla",
            "eventId": "ev1",
            "runners": [{"selectionId": 203, "runnerName": "Sevilla gana"}],
        },
    }
    for idx in range(75):
        sb_markets[f"m_ou_{idx}"] = {
            "marketType": "OVER_UNDER_25",
            "marketName": "Más/Menos de 2.5 goles",
            "eventId": "ev1",
            "runners": [
                {"selectionId": 3000 + idx * 2, "runnerName": "Más de 2.5"},
                {"selectionId": 3001 + idx * 2, "runnerName": "Menos de 2.5"},
            ],
        }

    active_markets = dict(sb_markets)
    price_batches = []
    sleeps = []
    rate_limit_mode = {"enabled": False, "calls": 0}

    def fake_fetch(_client, _method, url, *, json_body=None):
        if "search" in url:
            facets = (json_body or {}).get("facets") or []
            if facets and facets[0].get("type") == "EVENT_TYPE":
                return FetchResult(url, status=200, text=json.dumps({"attachments": {"eventTypes": {"1": {"name": "Fútbol"}}}}))
            return FetchResult(url, status=200, text=json.dumps({
                "attachments": {
                    "events": {"ev1": {"name": "Sevilla - Betis", "competitionId": "c1", "openDate": "2026-12-08T20:00:00Z"}},
                    "competitions": {"c1": {"name": "LaLiga"}},
                    "sportsBookMarkets": active_markets,
                }
            }))
        if rate_limit_mode["enabled"]:
            rate_limit_mode["calls"] += 1
            return FetchResult(url, status=429, text="<html><title>Just a moment...</title></html>", error="rate_limited")
        mids = list((json_body or {}).get("marketIds") or [])
        price_batches.append(mids)
        docs = [
            {
                "marketId": mid,
                "inplay": False,
                "marketStatus": "OPEN",
                "runnerDetails": [
                    {
                        "selectionId": r["selectionId"],
                        "runnerStatus": "ACTIVE",
                        "winRunnerOdds": {"decimalDisplayOdds": {"decimalOdds": 2.1}},
                    }
                    for r in active_markets[mid]["runners"]
                ],
            }
            for mid in mids
        ]
        return FetchResult(url, status=200, text=json.dumps(docs))

    monkeypatch.setattr("scrapers.betfair_sportsbook.fetch_httpx", fake_fetch)
    monkeypatch.setattr("scrapers.betfair_sportsbook.time.sleep", lambda s: sleeps.append(s))

    bf = BetfairSportsbookScraper(
        AppConfig(),
        ScraperConfig(key="betfair_sportsbook", options={"skip_other": True, "request_delay_seconds": 0.25}),
    )
    recs = bf.fetch()
    queried_mids = {mid for batch in price_batches for mid in batch}
    assert len(price_batches) == 2
    assert sleeps == [0.25]
    assert {"m_1x2", "m_boost"} <= queried_mids
    assert all(m not in queried_mids for m in ("m_cs", "m_fgs", "m_combo", "m_promo"))
    assert {r.market_id for r in recs if r.market_type == N.MARKET_OTHER} == {"m_boost"}
    assert any(r.market_type == N.MARKET_1X2 for r in recs)

    # Priority + rotation within max_price_batches=1, price_batch_size=3
    active_markets = {
        k: sb_markets[k] for k in ("m_1x2", "m_boost")
    }
    for idx in range(4):
        active_markets[f"m_sec_{idx}"] = {
            "marketType": "OVER_UNDER_45",
            "marketName": "Más/Menos de 4.5 goles",
            "eventId": "ev1",
            "runners": [
                {"selectionId": 4000 + idx * 2, "runnerName": "Más de 4.5"},
                {"selectionId": 4001 + idx * 2, "runnerName": "Menos de 4.5"},
            ],
        }
    bf_rot = BetfairSportsbookScraper(
        AppConfig(),
        ScraperConfig(
            key="betfair_sportsbook",
            options={"skip_other": True, "max_price_batches": 1, "price_batch_size": 3, "request_delay_seconds": 0.0},
        ),
    )
    price_batches.clear()
    bf_rot.fetch()
    assert len(price_batches) == 1 and len(price_batches[0]) == 3
    cycle1 = set(price_batches[0])
    assert {"m_boost", "m_1x2"} < cycle1

    price_batches.clear()
    bf_rot.fetch()
    assert len(price_batches) == 1 and len(price_batches[0]) == 3
    cycle2 = set(price_batches[0])
    assert {"m_boost", "m_1x2"} < cycle2
    assert (cycle1 - {"m_boost", "m_1x2"}) != (cycle2 - {"m_boost", "m_1x2"})

    # HTTP 429 without Retry-After fails immediately (no retries) with 600s fallback cooldown
    rate_limit_mode["enabled"] = True
    rate_limit_mode["calls"] = 0
    with pytest.raises(RateLimitedError) as exc_info:
        bf_rot.fetch()
    assert rate_limit_mode["calls"] == 1
    assert exc_info.value.retry_after == 600.0


def test_jokerbet_20135_boosted_1x2_classified_and_skip_other_preserves_boosts():
    jk = JokerbetScraper(AppConfig(), ScraperConfig(key="jokerbet", options={"skip_other": True}))
    payload = {
        "sports": [{"id": 66, "name": "Futbol"}],
        "categories": [{"id": 1, "name": "Espana"}],
        "champs": [{"id": 10, "name": "LaLiga"}],
        "competitors": [{"id": 1, "name": "Sevilla"}, {"id": 2, "name": "Malaga"}],
        "events": [{
            "id": 8001, "sportId": 66, "catId": 1, "champId": 10,
            "competitorIds": [1, 2], "marketIds": [101, 102, 103],
            "startDate": "2026-12-08T20:00:00Z", "isLive": False,
        }],
        "markets": [
            {"id": 101, "typeId": 20135, "name": "1X2 Cuotas Mejoradas", "oddIds": [1001, 1002, 1003]},
            {"id": 102, "typeId": 46, "name": "Mitad/Final Marcador Exacto", "oddIds": [1004]},
            {"id": 103, "typeId": 99999, "name": "Cuota Mejorada Especial", "oddIds": [1005]},
        ],
        "odds": [
            {"id": 1001, "typeId": 991, "name": "Sevilla", "price": 1.55, "oddStatus": 0},
            {"id": 1002, "typeId": 992, "name": "Empate", "price": 4.40, "oddStatus": 0},
            {"id": 1003, "typeId": 993, "name": "Malaga", "price": 6.60, "oddStatus": 0},
            {"id": 1004, "typeId": 888, "name": "1-0 / 2-0", "price": 15.0, "oddStatus": 0},
            {"id": 1005, "typeId": 777, "name": "Promo Especial", "price": 5.0, "oddStatus": 0},
        ],
    }
    recs = jk.parse_upcoming(payload)
    assert [(r.market_id, r.market_type, r.selection, r.is_boosted, r.settlement_rule) for r in recs] == [
        ("101", N.MARKET_1X2, N.SEL_HOME, True, "jokerbet_boost"),
        ("101", N.MARKET_1X2, N.SEL_DRAW, True, "jokerbet_boost"),
        ("101", N.MARKET_1X2, N.SEL_AWAY, True, "jokerbet_boost"),
        ("103", N.MARKET_OTHER, "Promo Especial", True, "jokerbet_boost"),
    ]


def test_winamax_paf_skip_other_keeps_boosts_and_default_config_tuned(monkeypatch):
    import json
    from core.config import load_config
    from scrapers.paf import PafScraper
    from scrapers.winamax import WinamaxScraper

    cfg = load_config()
    assert cfg.scrapers["betfair_sportsbook"].interval_seconds == 240
    assert cfg.scrapers["betfair_sportsbook"].options["request_delay_seconds"] == 1.0
    assert cfg.scrapers["betfair_sportsbook"].options["price_batch_size"] == 75
    assert cfg.scrapers["betfair_sportsbook"].options["max_price_batches"] == 24
    assert cfg.scrapers["betfair_sportsbook"].options["rate_limit_cooldown_seconds"] == 600
    assert cfg.scrapers["jokerbet"].interval_seconds == 150
    assert cfg.scrapers["paf"].interval_seconds == 120
    assert cfg.scrapers["betway"].interval_seconds == 210
    assert cfg.scrapers["winamax"].interval_seconds == 180
    assert cfg.scrapers["williamhill"].interval_seconds == 600
    assert cfg.scrapers["bet365"].interval_seconds == 600
    for k in ("winamax", "paf", "jokerbet", "betfair_sportsbook", "williamhill", "bet365"):
        assert cfg.scrapers[k].options["skip_other"] is True

    wm_recs = [
        _rec("winamax", "soccer", N.MARKET_1X2, N.SEL_HOME, 2.1),
        _rec("winamax", "soccer", N.MARKET_OTHER, "Ganador", 5.0, event_id="w_other", is_boosted=False),
        _rec("winamax", "soccer", N.MARKET_OTHER, "Supercuota", 4.0, event_id="w_boost", is_boosted=True),
    ]
    wm = WinamaxScraper(cfg, ScraperConfig(key="winamax", options={"skip_other": True, "sport_ids": [1], "include_supercuotas": False, "fetch_event_details": False}))
    monkeypatch.setattr(wm, "_fetch_html", lambda url: "<html></html>")
    monkeypatch.setattr("scrapers.winamax.extract_preloaded_state", lambda html: {})
    monkeypatch.setattr(wm, "_capture_raw_state", lambda state, fetched_at=None: None)
    monkeypatch.setattr(wm, "parse_tournament", lambda *a, **kw: list(wm_recs))
    wm_out = wm.fetch()
    assert [(r.market_type, r.is_boosted) for r in wm_out] == [(N.MARKET_1X2, False), (N.MARKET_OTHER, True)]

    paf_recs = [
        _rec("paf", "soccer", N.MARKET_1X2, N.SEL_HOME, 2.1),
        _rec("paf", "soccer", N.MARKET_OTHER, "Exact Score", 8.0, event_id="p_other", is_boosted=False),
        _rec("paf", "soccer", N.MARKET_OTHER, "Promo", 3.5, event_id="p_boost", is_boosted=True),
    ]
    paf_sc = PafScraper(cfg, ScraperConfig(key="paf", options={"skip_other": True, "sports": ["football"], "include_live": False}))
    monkeypatch.setattr(paf_sc, "_get_http", lambda: None)
    def fake_paf_json(path, *, params=None):
        if path == "/group.json":
            return {"group": {"groups": [{"termKey": "football", "eventCount": 1}]}}, "r0"
        return {"events": [{"event": {"id": 1, "state": "NOT_STARTED"}, "betOffers": [{"id": 10}]}]}, "r1"
    monkeypatch.setattr(paf_sc, "_http_json", fake_paf_json)
    monkeypatch.setattr(paf_sc, "_records", lambda *a, **kw: iter(paf_recs))
    paf_out = paf_sc._fetch_kambi_live()
    assert [(r.market_type, r.is_boosted) for r in paf_out] == [(N.MARKET_1X2, False), (N.MARKET_OTHER, True)]


def test_williamhill_waf_pacing_config_cache_skip_unclassified_and_escalating_cooldown(monkeypatch, tmp_path: Path):
    import json
    from core.config import load_config
    from core.errors import BlockedError

    cfg = load_config()
    raw_wh = json.loads((Path(__file__).resolve().parents[1] / "config" / "default_config.json").read_text(encoding="utf-8"))["scrapers"]["williamhill"]
    assert "sports" not in raw_wh
    assert raw_wh["max_pages"] == 15
    assert cfg.scrapers["williamhill"].options["request_delay_seconds"] == 2.0
    assert cfg.scrapers["williamhill"].options["request_jitter_seconds"] == 0.5
    assert cfg.scrapers["williamhill"].options["verify_cache_ttl_seconds"] == 45
    assert cfg.scrapers["williamhill"].options["max_verify_requests_per_5min"] == 8
    assert cfg.scrapers["williamhill"].options["block_cooldown_seconds"] == 3600
    assert cfg.scrapers["williamhill"].options["block_cooldown_max_seconds"] == 14400

    breaker_file = tmp_path / "breaker_wh.json"
    monkeypatch.setattr("scrapers.williamhill.worktree_path", lambda rel: breaker_file)
    monkeypatch.setattr("scrapers.williamhill.time.sleep", lambda s: None)

    wh = WilliamHillScraper(
        AppConfig(),
        ScraperConfig(
            key="williamhill",
            options={
                "skip_other": True,
                "max_pages": 1,
                "request_delay_seconds": 0,
                "config_cache_ttl_seconds": 3600,
                "verify_cache_ttl_seconds": 45,
                "max_verify_requests_per_5min": 1,
                "block_cooldown_seconds": 3600,
                "block_cooldown_max_seconds": 14400,
            },
        ),
    )

    sample_ou = {
        "id": "EV_WH_A",
        "name": "Sevilla - Betis",
        "startDateTime": "2026-12-12T20:00:00Z",
        "competitionId": "C_ES",
        "isInPlay": False,
        "pathname": "sevilla-betis",
        "markets": [
            {
                "id": "M_OU",
                "marketGroupNameToken": "|Total Match Goals Over/Under 2.5|",
                "active": True,
                "displayed": True,
                "settled": False,
                "status": "A",
                "selections": [
                    {"id": "S_O", "name": "Más de 2.5", "selectionType": "over", "currentPriceNum": 1, "currentPriceDen": 1, "active": True, "displayed": True, "settled": False, "status": "A"},
                    {"id": "S_U", "name": "Menos de 2.5", "selectionType": "under", "currentPriceNum": 4, "currentPriceDen": 5, "active": True, "displayed": True, "settled": False, "status": "A"},
                ],
            }
        ],
    }
    sample_btts = {
        "id": "EV_WH_B",
        "name": "Madrid - Getafe",
        "startDateTime": "2026-12-12T21:00:00Z",
        "competitionId": "C_ES_2",
        "isInPlay": False,
        "pathname": "madrid-getafe",
        "markets": [
            {
                "id": "M_BTTS",
                "marketGroupNameToken": "|Both Teams To Score?|",
                "active": True,
                "displayed": True,
                "settled": False,
                "status": "A",
                "selections": [
                    {"id": "S_Y", "name": "Sí", "currentPriceNum": 1, "currentPriceDen": 1, "active": True, "displayed": True, "settled": False, "status": "A"},
                    {"id": "S_N", "name": "No", "currentPriceNum": 4, "currentPriceDen": 5, "active": True, "displayed": True, "settled": False, "status": "A"},
                ],
            }
        ],
    }
    sample_hb = {
        "id": "EV_WH_HB",
        "name": "Suiza (fem.) - Romania (fem.)",
        "startDateTime": "2026-12-12T18:00:00Z",
        "competitionId": "C_HB",
        "isInPlay": False,
        "pathname": "suiza-fem-romania-fem",
        "markets": [
            {
                "id": "M_HB",
                "marketGroupNameToken": "|Match Betting|",
                "active": True,
                "displayed": True,
                "settled": False,
                "status": "A",
                "selections": [
                    {"id": "S_HB1", "name": "Suiza (fem.)", "currentPriceNum": 3, "currentPriceDen": 1, "active": True, "displayed": True, "settled": False, "status": "A"},
                    {"id": "S_HBX", "name": "Empate", "currentPriceNum": 12, "currentPriceDen": 1, "active": True, "displayed": True, "settled": False, "status": "A"},
                    {"id": "S_HB2", "name": "Romania (fem.)", "currentPriceNum": 29, "currentPriceDen": 100, "active": True, "displayed": True, "settled": False, "status": "A"},
                ],
            }
        ],
    }
    sample_mma = {
        "id": "EV_WH_MMA",
        "name": "Charles Oliveira - Diego Lopes",
        "startDateTime": "2026-12-12T23:00:00Z",
        "competitionId": "C_UFC",
        "isInPlay": False,
        "pathname": "charles-oliveira-diego-lopes",
        "markets": [
            {
                "id": "M_MMA",
                "marketGroupNameToken": "|Bout Betting|",
                "active": True,
                "displayed": True,
                "settled": False,
                "status": "A",
                "selections": [
                    {"id": "S_M1", "name": "Charles Oliveira", "currentPriceNum": 4, "currentPriceDen": 5, "active": True, "displayed": True, "settled": False, "status": "A"},
                    {"id": "S_M2", "name": "Diego Lopes", "currentPriceNum": 1, "currentPriceDen": 1, "active": True, "displayed": True, "settled": False, "status": "A"},
                ],
            }
        ],
    }
    sample_ih_ml = {
        "id": "EV_WH_IH",
        "name": "Finlandia - Suecia",
        "startDateTime": "2026-12-12T17:00:00Z",
        "competitionId": "C_IH",
        "isInPlay": False,
        "pathname": "finlandia-suecia",
        "markets": [
            {
                "id": "M_IH_ML",
                "marketGroupNameToken": "|Money Line|",
                "active": True,
                "displayed": True,
                "settled": False,
                "status": "A",
                "selections": [
                    {"id": "S_IH1", "name": "Finlandia", "fbResult": "H", "currentPriceNum": 1, "currentPriceDen": 1, "active": True, "displayed": True, "settled": False, "status": "A"},
                    {"id": "S_IH2", "name": "Suecia", "fbResult": "A", "currentPriceNum": 4, "currentPriceDen": 5, "active": True, "displayed": True, "settled": False, "status": "A"},
                ],
            },
            {
                "id": "M_IH_TOT",
                "marketGroupNameToken": "|Total Match Goals Static|",
                "line": 5.5,
                "active": True,
                "displayed": True,
                "settled": False,
                "status": "A",
                "selections": [
                    {"id": "S_IHO", "name": "Más de 5.5 goles", "selectionType": "over", "currentPriceNum": 1, "currentPriceDen": 1, "active": True, "displayed": True, "settled": False, "status": "A"},
                    {"id": "S_IHU", "name": "Menos de 5.5 goles", "selectionType": "under", "currentPriceNum": 4, "currentPriceDen": 5, "active": True, "displayed": True, "settled": False, "status": "A"},
                ],
            },
        ],
    }
    sample_ih_60 = {
        "id": "EV_WH_IH",
        "name": "Finlandia - Suecia",
        "startDateTime": "2026-12-12T17:00:00Z",
        "competitionId": "C_IH",
        "isInPlay": False,
        "pathname": "finlandia-suecia",
        "markets": [
            {
                "id": "M_IH_60",
                "marketGroupNameToken": "|60 Minutes Betting|",
                "active": True,
                "displayed": True,
                "settled": False,
                "status": "A",
                "selections": [
                    {"id": "S_601", "name": "Finlandia", "fbResult": "H", "currentPriceNum": 6, "currentPriceDen": 5, "active": True, "displayed": True, "settled": False, "status": "A"},
                    {"id": "S_60X", "name": "Empate", "fbResult": "D", "currentPriceNum": 3, "currentPriceDen": 1, "active": True, "displayed": True, "settled": False, "status": "A"},
                    {"id": "S_602", "name": "Suecia", "fbResult": "A", "currentPriceNum": 7, "currentPriceDen": 5, "active": True, "displayed": True, "settled": False, "status": "A"},
                ],
            }
        ],
    }
    sample_vb = {
        "id": "EV_WH_VB",
        "name": "Galatasaray (W) - Afyon (W)",
        "startDateTime": "2026-12-12T16:00:00Z",
        "competitionId": "C_VB",
        "isInPlay": False,
        "pathname": "galatasaray-afyon",
        "markets": [
            {
                "id": "M_VB",
                "marketGroupNameToken": "|Match Betting|",
                "active": True,
                "displayed": True,
                "settled": False,
                "status": "A",
                "selections": [
                    {"id": "S_VB1", "name": "Galatasaray (W)", "fbResult": "H", "currentPriceNum": 1, "currentPriceDen": 2, "active": True, "displayed": True, "settled": False, "status": "A"},
                    {"id": "S_VB2", "name": "Afyon (W)", "fbResult": "A", "currentPriceNum": 2, "currentPriceDen": 1, "active": True, "displayed": True, "settled": False, "status": "A"},
                ],
            }
        ],
    }

    calls = []
    mode = {"status": 200}

    class _FakeResp:
        def __init__(self, status_code, payload=None):
            self.status_code = status_code
            self.content = b"{}"
            self.headers = {}
            self._payload = payload or {}

        def json(self):
            return self._payload

    class _FakeSess:
        def __init__(self, *a, **kw):
            self.headers = {}

        def get(self, url, params=None, timeout=None):
            calls.append((url, dict(params or {})))
            if mode["status"] == 403:
                return _FakeResp(403)
            if url.endswith("/configuration"):
                return _FakeResp(200, {"competitionFilters": [{"competitions": [
                    {"competition_id": "C_ES", "name": "LaLiga", "hasMatches": True},
                    {"competition_id": "C_ES_2", "name": "LaLiga", "hasMatches": True},
                    {"competition_id": "C_IH", "name": "International", "hasMatches": True},
                    {"competition_id": "C_HB", "name": "European Championship Women", "hasMatches": True},
                    {"competition_id": "C_VB", "name": "Turkey League", "hasMatches": True},
                    {"competition_id": "C_UFC", "name": "UFC 335", "hasMatches": True},
                ]}]})
            if "OB_SP9" in url and (params or {}).get("marketType") == "Total de goles Más/Menos 2.5 goles":
                return _FakeResp(200, {"events": [sample_ou], "hasMore": False})
            if "OB_SP9" in url and (params or {}).get("marketType") == "Ambos equipos marcarán":
                return _FakeResp(200, {"events": [sample_btts], "hasMore": False})
            if "OB_SP26" in url and (params or {}).get("marketType") == "Ganador del partido":
                return _FakeResp(200, {"events": [sample_ih_ml], "hasMore": False})
            if "OB_SP26" in url and (params or {}).get("marketType") == "Apuestas a los 60 minutos":
                return _FakeResp(200, {"events": [sample_ih_60], "hasMore": False})
            if "OB_SP12" in url:
                return _FakeResp(200, {"events": [sample_hb], "hasMore": False})
            if "OB_SP30" in url:
                return _FakeResp(200, {"events": [sample_vb], "hasMore": False})
            if "OB_SP25" in url:
                return _FakeResp(200, {"events": [sample_mma], "hasMore": False})
            return _FakeResp(200, {"events": [], "hasMore": False})

        def close(self):
            pass

    monkeypatch.setattr("scrapers.williamhill.creq", SimpleNamespace(Session=_FakeSess))

    # 1. skip_other=True queries all 7 classified real sports (OB_SP9, OB_SP27, OB_SP24, OB_SP26, OB_SP12, OB_SP30, OB_SP25) and skips dead OB_SP10
    recs1 = wh.fetch()
    assert len(recs1) == 16
    assert not any("OB_SP10" in u for (u, _) in calls)
    cfg_calls_1 = [u for (u, _) in calls if u.endswith("/configuration")]
    assert len(cfg_calls_1) == 7
    ih_recs = sorted((r.sport, r.market_type, r.selection) for r in recs1 if r.event_id == "EV_WH_IH")
    vb_recs = [(r.sport, r.market_type, r.selection) for r in recs1 if r.event_id == "EV_WH_VB"]
    hb_recs = [(r.sport, r.market_type, r.selection) for r in recs1 if r.event_id == "EV_WH_HB"]
    mma_recs = [(r.sport, r.market_type, r.selection) for r in recs1 if r.event_id == "EV_WH_MMA"]
    assert ih_recs == sorted([
        ("ice_hockey", N.MARKET_MONEYLINE, N.SEL_HOME),
        ("ice_hockey", N.MARKET_MONEYLINE, N.SEL_AWAY),
        ("ice_hockey", N.MARKET_1X2, N.SEL_HOME),
        ("ice_hockey", N.MARKET_1X2, N.SEL_DRAW),
        ("ice_hockey", N.MARKET_1X2, N.SEL_AWAY),
    ])
    assert vb_recs == [
        ("volleyball", N.MARKET_MONEYLINE, N.SEL_HOME),
        ("volleyball", N.MARKET_MONEYLINE, N.SEL_AWAY),
    ]
    assert hb_recs == [
        ("handball", N.MARKET_1X2, N.SEL_HOME),
        ("handball", N.MARKET_1X2, N.SEL_DRAW),
        ("handball", N.MARKET_1X2, N.SEL_AWAY),
    ]
    assert mma_recs == [
        ("mma", N.MARKET_MONEYLINE, N.SEL_HOME),
        ("mma", N.MARKET_MONEYLINE, N.SEL_AWAY),
    ]

    # 2. Second fetch reuses cached /configuration (0 extra /configuration requests)
    calls.clear()
    wh.fetch()
    assert [u for (u, _) in calls if u.endswith("/configuration")] == []

    # 3. fetch_event respects max_verify_requests_per_5min=1
    calls.clear()
    snap1 = wh.fetch_event("EV_WH_A", market_id="M_OU", sport="soccer", phase=Phase.PREMATCH)
    assert snap1 is not None and len(snap1) == 2 and len(calls) == 1
    snap2 = wh.fetch_event("EV_WH_B", market_id="M_BTTS", sport="soccer", phase=Phase.PREMATCH)
    assert snap2 is None and len(calls) == 1

    # 4. Consecutive 403 blocks escalate cooldown 3600 -> 7200 -> 14400 (capped)
    mode["status"] = 403
    observed_cds = []
    for _ in range(4):
        with pytest.raises(BlockedError):
            wh.fetch()
        observed_cds.append(round(wh._cooldown_store.get_remaining("williamhill"), -1))
        data = json.loads(breaker_file.read_text(encoding="utf-8"))
        data["williamhill"]["suspended_until_epoch"] = 0
        breaker_file.write_text(json.dumps(data), encoding="utf-8")

    assert observed_cds == [3600.0, 7200.0, 14400.0, 14400.0]
