"""Tests offline consolidats per Bet365/MoviOdds, William Hill, Betfair SB i el motor de surebets."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from core import normalizer as N
from core.config import AppConfig, ScraperConfig
from core.errors import BlockedError, ConfigError, RateLimitedError
from core.http_client import FetchResult
from core.schemas import OddsRecord, OddsStatus, Phase
from engine.calculator import calculate_surebet
from engine.matcher import find_arbitrage_opportunities
from scrapers.bet365 import Bet365Scraper, MoviOddsQuotaGuard, _extract_credit_cost_and_usage
from scrapers.betfair_sportsbook import BetfairSportsbookScraper
from scrapers.williamhill import WilliamHillScraper, _frac_to_decimal


def _app_cfg() -> AppConfig:
    return AppConfig()


def _scraper_cfg(key: str, **options) -> ScraperConfig:
    return ScraperConfig(key=key, enabled=True, interval_seconds=60, options=options)


# ===================================================================== Bet365 / MoviOdds


class TestMoviOddsQuotaGuard:
    def test_persistence_preventive_stop_and_hard_limit(self, tmp_path: Path):
        qpath = tmp_path / "quota.json"
        now = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)

        guard1 = MoviOddsQuotaGuard(qpath, shared_used_offset=478)
        ok, _ = guard1.can_spend(1, now_utc=now)
        assert ok is True
        guard1.record_usage(cost=2, now_utc=now)

        # Reinici: ha de recordar que 478 + 2 = 480 i aturar-se preventivament
        guard2 = MoviOddsQuotaGuard(qpath, shared_used_offset=478)
        ok2, reason2 = guard2.can_spend(1, now_utc=now)
        assert ok2 is False
        assert "480/480" in reason2

    def test_conservative_local_cap_when_shared_quota_unknown(self, tmp_path: Path):
        qpath = tmp_path / "quota_unknown.json"
        now = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)
        guard = MoviOddsQuotaGuard(qpath)
        assert guard.can_spend(479, now_utc=now)[0]
        guard.record_usage(cost=479, now_utc=now)
        assert guard.can_spend(1, now_utc=now)[0]
        guard.record_usage(cost=1, now_utc=now)
        ok, reason = guard.can_spend(1, now_utc=now)
        assert ok is False
        assert "480/480" in reason

    def test_credit_cost_and_usage_extraction(self):
        cost, used = _extract_credit_cost_and_usage(
            {"X-Credits-Cost": "4", "X-Credits-Used": "120"}, None
        )
        assert cost == 4 and used == 120
        cost2, used2 = _extract_credit_cost_and_usage(
            None, {"credits_cost": 5, "credits_used": 250}
        )
        assert cost2 == 5 and used2 == 250

    def test_exhausted_by_server_blocks_subsequent_calls(self, tmp_path: Path):
        qpath = tmp_path / "quota_srv.json"
        now = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)
        guard = MoviOddsQuotaGuard(qpath)
        guard.record_usage(cost=0, exhausted_by_server=True, now_utc=now)
        ok, _ = guard.can_spend(1, now_utc=now)
        assert ok is False


class TestBet365Scraper:
    def test_missing_api_key_raises_config_error(self, monkeypatch, tmp_path: Path):
        monkeypatch.delenv("MOVIODDS_API_KEY", raising=False)
        monkeypatch.setattr("scrapers.bet365.get_env_secret", lambda name: None)
        monkeypatch.setattr("scrapers.bet365.worktree_path", lambda rel: tmp_path / "q.json")
        scraper = Bet365Scraper(_app_cfg(), _scraper_cfg("bet365"))
        with pytest.raises(ConfigError):
            scraper.fetch()

    def test_402_429_403_mark_quota_or_raise(self, monkeypatch, tmp_path: Path):
        monkeypatch.setattr("scrapers.bet365.get_env_secret", lambda name: "dummy_key" if name == "MOVIODDS_API_KEY" else None)
        monkeypatch.setattr("scrapers.bet365.worktree_path", lambda rel: tmp_path / "q.json")
        scraper = Bet365Scraper(_app_cfg(), _scraper_cfg("bet365"))

        monkeypatch.setattr(scraper, "_supabase_quota_rpc", lambda *args: {
            "allowed": True, "reserved_cost": 1, "interval_seconds": 600,
        })
        monkeypatch.setattr(
            "scrapers.bet365.fetch_httpx",
            lambda *a, **kw: FetchResult(url="https://moviodds.com/odds", text="", status=402, error="rate_limited"),
        )
        with pytest.raises(RateLimitedError):
            scraper.fetch()
        assert scraper.quota.status()["exhausted_by_server"] is True

    def test_freshness_validation_and_2up_rules(self, monkeypatch, tmp_path: Path):
        monkeypatch.setattr("scrapers.bet365.worktree_path", lambda rel: tmp_path / "q.json")
        now = datetime(2026, 11, 28, 18, 0, tzinfo=timezone.utc)
        fresh_iso = (now - timedelta(seconds=30)).isoformat()
        stale_iso = (now - timedelta(hours=30)).isoformat()
        future_iso = (now + timedelta(seconds=900)).isoformat()
        ko_iso = (now + timedelta(hours=3)).isoformat()

        payload = {
            "generated_at": fresh_iso,
            "matches": [
                {
                    "id": "m1",
                    "sport": "soccer",
                    "league": "LaLiga",
                    "home": "FC Barcelona",
                    "away": "Real Madrid",
                    "kickoff_utc": ko_iso,
                    "in_play": False,
                    "polled_at": fresh_iso,
                    "group_status": {
                        "40": {"stale": False, "polled_at": fresh_iso},
                        "4001": {"stale": False, "polled_at": fresh_iso},
                        "981": {"stale": True, "polled_at": fresh_iso},
                    },
                    "quotes": [
                        {"group_id": "40", "market_id": "40", "sel_id": "1", "label": "FC Barcelona", "odds_dec": 2.10, "ts": fresh_iso},
                        {"group_id": "40", "market_id": "40", "sel_id": "2", "label": "Draw", "odds_dec": 3.50, "ts": fresh_iso},
                        {"group_id": "40", "market_id": "40", "sel_id": "3", "label": "Real Madrid", "odds_dec": 3.40, "ts": fresh_iso},
                        # Boosted 4001 sense 2up
                        {"group_id": "4001", "market_id": "4001", "sel_id": "1b", "label": "FC Barcelona", "odds_dec": 2.25, "ts": fresh_iso},
                        # Grup marcat stale=True -> descartat
                        {"group_id": "981", "market_id": "981", "sel_id": "o25", "side": "Over", "handicap": "2.5", "odds_dec": 1.85, "ts": fresh_iso},
                        # Timestamp massa antic -> descartat
                        {"group_id": "10150", "market_id": "10150", "sel_id": "btts_y", "label": "Yes", "odds_dec": 1.70, "ts": stale_iso},
                        # Rellotge futur incoherent -> descartat
                        {"group_id": "10150", "market_id": "10150", "sel_id": "btts_n", "label": "No", "odds_dec": 2.05, "ts": future_iso},
                        # Mercat desconegut -> MARKET_OTHER conservat
                        {"group_id": "99999", "market_id": "99999", "group_name": "Special", "sel_id": "sp1", "label": "Sí", "odds_dec": 4.0, "ts": fresh_iso},
                    ],
                }
            ],
        }
        scraper = Bet365Scraper(_app_cfg(), _scraper_cfg("bet365"))
        recs = scraper.parse_feed(payload, now_utc=now)
        assert len(recs) == 5  # 3 de 1X2 (40) + 1 boosted (4001) + 1 MARKET_OTHER
        r_std = [r for r in recs if r.market_type == N.MARKET_1X2 and not r.is_boosted]
        r_boost = [r for r in recs if r.market_type == N.MARKET_1X2 and r.is_boosted]
        assert len(r_std) == 3 and all(r.settlement_rule == "bet365_2up" for r in r_std)
        assert len(r_boost) == 1 and r_boost[0].settlement_rule == "bet365_no_2up"
        assert any(r.market_type == N.MARKET_OTHER for r in recs)


# ===================================================================== William Hill


class TestWilliamHillScraper:
    def test_fractional_odds_and_parse_events(self):
        assert _frac_to_decimal(8, 13) == 1.61
        assert _frac_to_decimal(5, 2) == 3.5

        scraper = WilliamHillScraper(_app_cfg(), _scraper_cfg("williamhill"))
        payload = {
            "events": [
                {
                    "id": "OB_EV1",
                    "name": "Sevilla - Real Betis",
                    "startDateTime": "2026-11-29T20:00:00Z",
                    "competitionId": "C1",
                    "isInPlay": False,
                    "pathname": "sevilla-real-betis",
                    "markets": [
                        {
                            "id": "M1",
                            "marketGroupNameToken": "|Ganador del partido|",
                            "active": True,
                            "displayed": True,
                            "settled": False,
                            "status": "A",
                            "selections": [
                                {"id": "S1", "name": "Sevilla", "fbResult": "H", "currentPriceNum": 6, "currentPriceDen": 5, "active": True, "displayed": True, "settled": False, "status": "A"},
                                {"id": "S2", "name": "Empate", "fbResult": "D", "currentPriceNum": 11, "currentPriceDen": 5, "active": True, "displayed": True, "settled": False, "status": "A"},
                                {"id": "S3", "name": "Real Betis", "fbResult": "A", "currentPriceNum": 9, "currentPriceDen": 4, "active": False, "displayed": True, "settled": False, "status": "S"},
                            ],
                        },
                        {
                            "id": "M2",
                            "marketGroupNameToken": "|Primer Goleador|",
                            "active": True,
                            "displayed": True,
                            "settled": False,
                            "status": "A",
                            "selections": [
                                {"id": "S4", "name": "Jugador X", "currentPriceNum": 5, "currentPriceDen": 1, "active": True, "displayed": True, "settled": False, "status": "A"},
                            ],
                        },
                    ],
                }
            ]
        }
        recs = scraper.parse_events(payload, sport="soccer", sport_slug="futbol", comp_names={"C1": "LaLiga"})
        assert len(recs) == 4
        assert recs[0].decimal_odds == 2.2
        assert recs[0].selection == N.SEL_HOME
        assert recs[2].odds_status == OddsStatus.SUSPENDED
        assert recs[3].market_type == N.MARKET_OTHER

    def test_403_persists_cooldown_across_instances(self, monkeypatch, tmp_path: Path):
        breaker_file = tmp_path / "breaker_state.json"
        monkeypatch.setattr("scrapers.williamhill.worktree_path", lambda rel: breaker_file)

        class _FakeResp:
            status_code = 403
            content = b"blocked"
            headers = {}

        class _FakeSess:
            def __init__(self, *a, **kw):
                self.headers = {}
            def get(self, *a, **kw):
                return _FakeResp()

        monkeypatch.setattr("scrapers.williamhill.creq", SimpleNamespace(Session=_FakeSess))
        wh1 = WilliamHillScraper(_app_cfg(), _scraper_cfg("williamhill", sports=["soccer"]))
        with pytest.raises(BlockedError):
            wh1.fetch()

        # Nova instància ha de veure el cooldown persistent abans de fer cap petició HTTP
        wh2 = WilliamHillScraper(_app_cfg(), _scraper_cfg("williamhill", sports=["soccer"]))
        with pytest.raises(BlockedError, match="refredament persistent"):
            wh2.fetch()


# ===================================================================== Betfair Sportsbook


class TestBetfairSportsbookScraper:
    def test_classify_markets_and_other_fallback(self):
        runners_1x2 = [
            {"selectionId": 10, "runnerName": "Arsenal"},
            {"selectionId": 58805, "runnerName": "Empate"},
            {"selectionId": 20, "runnerName": "Chelsea"},
        ]
        res_1x2 = BetfairSportsbookScraper._classify_market(
            "soccer", {"marketType": "MATCH_ODDS"}, runners_1x2, "Arsenal", "Chelsea"
        )
        assert [(x[1], x[2]) for x in res_1x2] == [
            (N.MARKET_1X2, N.SEL_HOME),
            (N.MARKET_1X2, N.SEL_DRAW),
            (N.MARKET_1X2, N.SEL_AWAY),
        ]

        res_ou = BetfairSportsbookScraper._classify_market(
            "soccer",
            {"marketType": "OVER_UNDER_25"},
            [{"selectionId": 1, "runnerName": "Más de 2.5"}, {"selectionId": 2, "runnerName": "Menos de 2.5"}],
            "A",
            "B",
        )
        assert res_ou[0][1:5] == (N.MARKET_OVER_UNDER, N.SEL_OVER, "ft", "2.5")

        res_other = BetfairSportsbookScraper._classify_market(
            "soccer",
            {"marketType": "CORRECT_SCORE", "marketName": "Marcador exacto"},
            [{"selectionId": 99, "runnerName": "1-0"}],
            "A",
            "B",
        )
        assert res_other[0][1] == N.MARKET_OTHER

    def test_blocked_and_rate_limit(self, monkeypatch):
        scraper = BetfairSportsbookScraper(_app_cfg(), _scraper_cfg("betfair_sportsbook"))
        monkeypatch.setattr(
            "scrapers.betfair_sportsbook.fetch_httpx",
            lambda *a, **kw: FetchResult(url="https://scan-inbf.betfair.es", text="", status=403, error="blocked"),
        )
        with pytest.raises(BlockedError):
            scraper.fetch()


# ===================================================================== Engine (Matcher + Calculator)


def _rec(
    bookmaker: str,
    sport: str,
    market_type: str,
    selection: str,
    odd: float,
    *,
    home: str = "FC Barcelona",
    away: str = "Real Madrid",
    ko: Optional[datetime] = None,
    cap: Optional[datetime] = None,
    phase: Phase = Phase.PREMATCH,
    line: Optional[str] = None,
    variant: Optional[str] = None,
    rule: Optional[str] = None,
    commission: float = 0.0,
    is_boosted: bool = False,
    max_stake: Optional[float] = None,
    competition: str = "LaLiga",
) -> OddsRecord:
    now = datetime(2026, 11, 28, 18, 0, tzinfo=timezone.utc)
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
        competition=competition,
        participants=(home, away),
        start_time_utc=ko or (now + timedelta(hours=3)),
        phase=phase,
        market_period="ft",
        market_line=line,
        market_variant=variant,
        captured_at=cap or now,
        commission_rate=commission,
        is_boosted=is_boosted,
        max_stake=max_stake,
        settlement_rule=rule,
    )


class TestEngineCalculatorAndMatcher:
    def test_3way_surebet_and_max_stake_scaling(self):
        now = datetime(2026, 11, 28, 18, 0, tzinfo=timezone.utc)
        recs = [
            _rec("winamax", "soccer", N.MARKET_1X2, N.SEL_HOME, 3.30, cap=now),
            _rec("winamax", "soccer", N.MARKET_1X2, N.SEL_DRAW, 3.20, cap=now),
            _rec("winamax", "soccer", N.MARKET_1X2, N.SEL_AWAY, 2.20, cap=now),
            _rec("paf", "soccer", N.MARKET_1X2, N.SEL_HOME, 2.80, cap=now),
            _rec("paf", "soccer", N.MARKET_1X2, N.SEL_DRAW, 3.60, cap=now),
            _rec("paf", "soccer", N.MARKET_1X2, N.SEL_AWAY, 2.10, cap=now),
            _rec("betfair_sportsbook", "soccer", N.MARKET_1X2, N.SEL_HOME, 2.70, cap=now),
            _rec("betfair_sportsbook", "soccer", N.MARKET_1X2, N.SEL_DRAW, 3.10, cap=now),
            _rec("betfair_sportsbook", "soccer", N.MARKET_1X2, N.SEL_AWAY, 3.20, cap=now, is_boosted=True, max_stake=10.0),
        ]
        opps = find_arbitrage_opportunities(recs, now_utc=now)
        assert len(opps) == 1
        opp = opps[0]
        from storage.supabase_publisher import serialize_opportunity
        payload = serialize_opportunity(opp)
        assert (payload["sport"], payload["competition"], payload["phase"]) == ("soccer", "LaLiga", "prematch")
        assert payload["start_time_utc"] == recs[0].start_time_utc.isoformat()
        assert opp.roi_percent > 10.0
        # Betfair té max_stake=10.0 -> el total_stake ha d'estar reescalat per sota de 100
        assert opp.total_stake < 100.0
        assert any("tope màx. 10€" in w for w in opp.warnings)

    def test_exchange_commission_reduces_roi(self):
        opp = calculate_surebet(
            event_title="A vs B",
            sport="tennis",
            market_key="MONEYLINE:ft",
            phase="prematch",
            start_time_utc="2026-11-29T12:00:00+00:00",
            best_odds=[
                {"bookmaker": "paf", "selection": "HOME", "outcome_label": "A", "odd": 2.02, "commission_rate": 0.0},
                {"bookmaker": "betfair_exchange", "selection": "AWAY", "outcome_label": "B", "odd": 2.02, "commission_rate": 0.05},
            ],
        )
        assert opp is not None
        assert opp.roi_percent < 0.0  # 2.02 amb 5% comissió -> 1.969 efectiva (<0% ROI)

    def test_guards_reject_stale_skew_gender_and_incompatible_rules(self):
        now = datetime(2026, 11, 28, 18, 0, tzinfo=timezone.utc)
        old_cap = now - timedelta(seconds=3600)

        # 1. Quotes velles de memòria cau -> cap surebet
        stale_recs = [
            _rec("winamax", "tennis", N.MARKET_MONEYLINE, N.SEL_HOME, 2.20, cap=old_cap),
            _rec("winamax", "tennis", N.MARKET_MONEYLINE, N.SEL_AWAY, 1.70, cap=old_cap),
            _rec("paf", "tennis", N.MARKET_MONEYLINE, N.SEL_HOME, 1.70, cap=now),
            _rec("paf", "tennis", N.MARKET_MONEYLINE, N.SEL_AWAY, 2.20, cap=now),
        ]
        assert find_arbitrage_opportunities(stale_recs, now_utc=now) == []

        # 2. Femení vs Masculí -> cap surebet
        gender_recs = [
            _rec("winamax", "soccer", N.MARKET_1X2, N.SEL_HOME, 3.50, home="FC Barcelona (F)", away="Real Madrid (F)", cap=now),
            _rec("winamax", "soccer", N.MARKET_1X2, N.SEL_DRAW, 3.50, home="FC Barcelona (F)", away="Real Madrid (F)", cap=now),
            _rec("winamax", "soccer", N.MARKET_1X2, N.SEL_AWAY, 3.50, home="FC Barcelona (F)", away="Real Madrid (F)", cap=now),
            _rec("paf", "soccer", N.MARKET_1X2, N.SEL_HOME, 3.50, home="FC Barcelona", away="Real Madrid", cap=now),
            _rec("paf", "soccer", N.MARKET_1X2, N.SEL_DRAW, 3.50, home="FC Barcelona", away="Real Madrid", cap=now),
            _rec("paf", "soccer", N.MARKET_1X2, N.SEL_AWAY, 3.50, home="FC Barcelona", away="Real Madrid", cap=now),
        ]
        assert find_arbitrage_opportunities(gender_recs, now_utc=now) == []

        # 3. Regles de liquidació incompatibles (betway 1up vs bet365 2up) -> cap surebet
        rule_recs = [
            _rec("betway", "soccer", N.MARKET_1X2, N.SEL_HOME, 3.50, rule="betway_win-draw-win-1up", cap=now),
            _rec("betway", "soccer", N.MARKET_1X2, N.SEL_DRAW, 3.50, rule="betway_win-draw-win-1up", cap=now),
            _rec("betway", "soccer", N.MARKET_1X2, N.SEL_AWAY, 3.50, rule="betway_win-draw-win-1up", cap=now),
            _rec("bet365", "soccer", N.MARKET_1X2, N.SEL_HOME, 3.50, rule="bet365_2up", cap=now),
            _rec("bet365", "soccer", N.MARKET_1X2, N.SEL_DRAW, 3.50, rule="bet365_2up", cap=now),
            _rec("bet365", "soccer", N.MARKET_1X2, N.SEL_AWAY, 3.50, rule="bet365_2up", cap=now),
        ]
        assert find_arbitrage_opportunities(rule_recs, now_utc=now) == []

        # 4. Germans NBA (Jalen Williams vs Jaylin Williams) -> no han de creuar
        prop_recs = [
            _rec("winamax", "basketball", N.MARKET_PLAYER_PROP, "Jalen Williams|OVER", 2.20, home="OKC", away="LAL", line="19.5", variant="points", cap=now),
            _rec("winamax", "basketball", N.MARKET_PLAYER_PROP, "Jalen Williams|UNDER", 1.70, home="OKC", away="LAL", line="19.5", variant="points", cap=now),
            _rec("paf", "basketball", N.MARKET_PLAYER_PROP, "Jaylin Williams|OVER", 1.70, home="OKC", away="LAL", line="19.5", variant="points", cap=now),
            _rec("paf", "basketball", N.MARKET_PLAYER_PROP, "Jaylin Williams|UNDER", 2.20, home="OKC", away="LAL", line="19.5", variant="points", cap=now),
        ]
        assert find_arbitrage_opportunities(prop_recs, now_utc=now) == []

    def test_canonical_sport_aliases_match_across_bookmakers(self):
        now = datetime(2026, 11, 28, 18, 0, tzinfo=timezone.utc)
        recs = [
            _rec("paf", "football", N.MARKET_1X2, N.SEL_HOME, 3.40, cap=now),
            _rec("paf", "football", N.MARKET_1X2, N.SEL_DRAW, 3.40, cap=now),
            _rec("paf", "football", N.MARKET_1X2, N.SEL_AWAY, 2.20, cap=now),
            _rec("winamax", "soccer", N.MARKET_1X2, N.SEL_HOME, 2.80, cap=now),
            _rec("winamax", "soccer", N.MARKET_1X2, N.SEL_DRAW, 3.60, cap=now),
            _rec("winamax", "soccer", N.MARKET_1X2, N.SEL_AWAY, 3.20, cap=now),
        ]
        opps = find_arbitrage_opportunities(recs, now_utc=now)
        assert len(opps) == 1
        assert opps[0].sport == "soccer"


@pytest.mark.parametrize(("dc","single","key"), [
    ("HOME_OR_DRAW", "AWAY", "DOUBLE_CHANCE_1X_VS_2"),
    ("DRAW_OR_AWAY", "HOME", "DOUBLE_CHANCE_X2_VS_1"),
    ("HOME_OR_AWAY", "DRAW", "DOUBLE_CHANCE_12_VS_X"),
])
def test_complementary_legs_respect_period_rule_and_operator(dc, single, key):
    from dataclasses import replace
    from storage.supabase_publisher import serialize_opportunity

    left = _rec("paf", "soccer", N.MARKET_DOUBLE_CHANCE, dc, 2.15)
    right = _rec("jokerbet", "soccer", N.MARKET_1X2, single, 2.10)
    def matches(other):
        return find_arbitrage_opportunities([left, other], now_utc=left.captured_at)

    opp, = matches(right)
    payload = serialize_opportunity(opp)
    assert payload["market_key"] == key + "|ft"
    assert payload["market_period"] == "ft" and payload["market_line"] is None
    assert {leg["selection"] for leg in payload["bookmakers"]} == {dc,single}
    assert matches(replace(right, market_period="1h")) == []
    assert matches(replace(right, settlement_rule="bet365_2up")) == []
    assert matches(replace(right, bookmaker=left.bookmaker)) == []
    assert matches(replace(right, selection=dc)) == []
    assert matches(replace(right, captured_at=left.captured_at-timedelta(seconds=481))) == []


def test_paf_race_is_not_full_match_and_bet365_player_threshold():
    from scrapers.paf import _classify_kambi_offer

    offer = {"id": 42, "betOfferType":{"id":2}, "criterion":{"englishLabel":"Moneyline", "raceToValue":10}}
    result = _classify_kambi_offer(offer,{"id":7,"type":"OT_ONE"},sport="basketball",participants=("Alpha","Beta"))
    assert result[0] == N.MARKET_OTHER
    quote = {"group_id":"182007","line":"Donovan Clingan","side":"3"}
    assert Bet365Scraper._classify_quote(quote,"basketball","Alpha","Beta")[:5] == (
        N.MARKET_PLAYER_PROP,"Donovan Clingan|OVER","ft","2.5","stocks"
    )


def test_agent_once_uses_network_double_and_existing_device(monkeypatch, tmp_path):
    import agent_runner
    calls = []
    def rpc(agent, name, *args, **kwargs):
        calls.append(name)
        return []
    monkeypatch.setattr(agent_runner.LocalMonitorAgent, "_rpc", rpc)
    monkeypatch.setattr(agent_runner, "_STOP_SENTINEL", tmp_path/"stop")
    monkeypatch.setattr(agent_runner, "setup_logging", lambda cfg: None)
    for name,value in {"SUPABASE_URL":"https://example.invalid","SUPABASE_PUBLISHABLE_KEY":"fixture",
                       "SUPABASE_AGENT_EMAIL":"qa@example.invalid","SUPABASE_AGENT_PASSWORD":"fixture",
                       "SUREBET_DEVICE_ID":"fixture-device","SUREBET_REMOTE_CONTROL":"true"}.items():
        monkeypatch.setenv(name,value)
    assert agent_runner.main(["--once"]) == 0
    assert calls == ["register_agent_device","claim_next_pending_session"]


def test_default_scraper_config_keeps_broad_discovery_and_market_details():
    config_path = Path(__file__).resolve().parents[1] / "config" / "default_config.json"
    scrapers = json.loads(config_path.read_text(encoding="utf-8"))["scrapers"]
    assert scrapers["winamax"]["fetch_event_details"] is True
    assert scrapers["paf"]["fetch_event_details"] is True
    assert scrapers["paf"]["max_event_details"] == 120
    assert scrapers["betway"]["max_pages"] == 0
    assert scrapers["betway"]["only_main_football"] is False
    assert scrapers["betfair_sportsbook"]["max_markets_per_event"] == 30
    assert "sports" not in scrapers["williamhill"]
    assert scrapers["williamhill"]["max_pages"] == 15
    assert scrapers["bet365"]["groups"] == "lofish"
    assert scrapers["bet365"]["local_monthly_cap"] == 500
