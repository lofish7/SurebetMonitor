"""Verificació de candidates, frescor i reserva global amb transports offline."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from threading import Barrier, Lock
from types import SimpleNamespace

import pytest

import main as monitor
from core import normalizer as N
from core.config import AppConfig, ScraperConfig
from core.http_client import FetchResult
from core.schemas import OddsRecord, OddsStatus, Phase
from engine.matcher import find_arbitrage_opportunities
from scrapers.base import BaseScraper, EventOddsSnapshot
from scrapers.bet365 import Bet365Scraper, _LOFISH_GROUPS
from storage.supabase_publisher import serialize_opportunity

NOW = datetime(2026, 11, 29, 15, tzinfo=timezone.utc)
TEAMS = ("Deportivo Alpha", "Real Bravo")


def odds(book, prices, *, age=0, phase=Phase.PREMATCH, **changes):
    sample = OddsRecord(
        bookmaker=book, sport="soccer", market_type=N.MARKET_OVER_UNDER, market_period="ft",
        market_variant="goals", market_line="2.5", selection=N.SEL_OVER,
        odds_status=OddsStatus.ACTIVE, event_id=f"event-{book}", market_id=f"market-{book}",
        participants=TEAMS, start_time_utc=NOW + timedelta(hours=1),
        captured_at=NOW - timedelta(seconds=age), phase=phase,
    )
    sample = replace(sample, **changes)
    return [
        replace(sample, selection=selection, selection_id=selection.lower(), decimal_odds=price)
        for selection, price in zip((N.SEL_OVER, N.SEL_UNDER), prices)
    ]


class DetailScraper(BaseScraper):
    def __init__(self, key, response, *, barrier=None):
        self.key = key
        super().__init__(AppConfig(), ScraperConfig(key=key))
        self.response = response
        self.barrier = barrier
        self.calls = []

    def fetch(self):
        pytest.fail("Sondeig complet inesperat")

    def fetch_event(self, event_id, *, market_id=None, sport=None, phase=Phase.PREMATCH):
        self.calls.append((event_id, market_id, sport, phase))
        if self.barrier:
            self.barrier.wait(timeout=5)
        return self.response


@pytest.fixture
def clock(monkeypatch):
    clock = SimpleNamespace(mono=1000.0)
    monkeypatch.setattr(monitor, "time", SimpleNamespace(monotonic=lambda: clock.mono))
    monkeypatch.setattr(monitor, "utcnow", lambda: NOW)
    monkeypatch.setattr("scrapers.bet365.time", SimpleNamespace(monotonic=lambda: clock.mono))
    monkeypatch.setattr("scrapers.bet365.utcnow", lambda: NOW)
    return clock


def verify(state, instances, **kwargs):
    return monitor._verify_candidate_surebets(state, instances, min_roi=0.01, **kwargs)


def test_free_checks_eliminate_false_positive_without_bet365(clock):
    initial = {
        "winamax": odds("winamax", (2.25, 1.55), age=32),
        "jokerbet": odds("jokerbet", (1.65, 2.20), age=6),
        "bet365": odds("bet365", (1.4, 1.4), age=60, market_period="1h"),
    }
    instances = {
        "winamax": DetailScraper("winamax", odds("winamax", (1.60, 1.55))),
        "jokerbet": DetailScraper("jokerbet", odds("jokerbet", (1.65, 2.20))),
        "bet365": DetailScraper("bet365", None),
    }
    state = monitor.MonitorState(latest_records=initial)
    assert verify(state, instances) == []
    assert list(state.last_verification.values()) == ["discarded"]
    assert len(instances["winamax"].calls) == len(instances["jokerbet"].calls) == 1
    assert instances["bet365"].calls == []
    assert verify(state, instances) == []
    assert len(instances["winamax"].calls) == 1


@pytest.mark.parametrize(("skew", "confirmed"), [(8, True), (9, False), (16, False)])
def test_live_free_checks_use_parallel_clients_and_exact_capture_skew(clock, skew, confirmed):
    phase = Phase.LIVE
    initial = {
        "paf": odds("paf", (2.15, 1.6), age=20, phase=phase),
        "betfair_sportsbook": odds("betfair_sportsbook", (1.6, 2.18), age=10, phase=phase),
    }
    barrier = Barrier(2)
    instances = {
        "paf": DetailScraper("paf", odds("paf", (2.15, 1.6), age=skew, phase=phase), barrier=barrier),
        "betfair_sportsbook": DetailScraper(
            "betfair_sportsbook", odds("betfair_sportsbook", (1.6, 2.18), phase=phase), barrier=barrier,
        ),
    }
    state = monitor.MonitorState(latest_records=initial)
    opportunities = verify(state, instances)
    assert bool(opportunities) == confirmed
    assert list(state.last_verification.values()) == ["confirmed" if confirmed else "pending"]
    assert all(until == clock.mono + 4 for until in state.verify_cooldowns.values())
    if confirmed:
        assert opportunities[0].legs[0].captured_at == (NOW - timedelta(seconds=skew)).isoformat()


@pytest.mark.parametrize("result", [None, []])
def test_failure_preserves_quotes_while_confirmed_absence_removes_only_scope(clock, result):
    extra = odds("paf", (1.81, 1.91), market_id="other", market_period="1h")
    initial_paf = odds("paf", (2.25, 1.55), age=32)
    state = monitor.MonitorState(latest_records={
        "paf": [*initial_paf, *extra],
        "winamax": odds("winamax", (1.65, 2.20), age=6),
    })
    paf = DetailScraper("paf", result)
    winamax = DetailScraper("winamax", odds("winamax", (1.65, 2.20)))
    assert verify(state, {"paf": paf, "winamax": winamax}) == []
    assert list(state.last_verification.values()) == ["pending" if result is None else "discarded"]
    assert state.latest_records["paf"] == ([*initial_paf, *extra] if result is None else extra)


def test_unavailable_mandatory_check_stays_pending_when_other_leg_gets_fresh(clock):
    state = monitor.MonitorState(latest_records={
        "winamax": odds("winamax", (2.25, 1.55), age=29),
        "jokerbet": odds("jokerbet", (1.65, 2.20)),
    })
    instances = {
        "winamax": DetailScraper("winamax", odds("winamax", (2.25, 1.55))),
        "jokerbet": DetailScraper("jokerbet", None),
    }
    assert verify(state, instances) == []
    assert list(state.last_verification.values()) == ["pending"]


def test_no_duplicate_checks_for_in_flight_scraper_and_prematch_cooldown(clock):
    state = monitor.MonitorState(latest_records={
        "winamax": odds("winamax", (2.25, 1.55), age=26),
        "jokerbet": odds("jokerbet", (1.65, 2.20)),
    })
    instances = {book: DetailScraper(book, None) for book in state.latest_records}
    assert verify(state, instances, in_flight={"jokerbet": object()}) == []
    assert len(instances["winamax"].calls) == 1
    assert len(instances["jokerbet"].calls) == 0
    clock.mono += 14.99
    assert verify(state, instances) == []
    assert len(instances["winamax"].calls) == 1
    assert len(instances["jokerbet"].calls) == 1
    clock.mono += 0.01
    assert verify(state, instances) == []
    assert len(instances["winamax"].calls) == 2


def test_cache_with_older_capture_cannot_replace_or_erase_newer_records():
    current = odds("betway", (2.01, 1.75), age=1)
    older = odds("betway", (2.40, 1.91), age=12)
    state = monitor.MonitorState(latest_records={"betway": current})
    for response in (older, EventOddsSnapshot([], older[0].captured_at)):
        assert monitor._merge_verified_records(
            state, "betway", current[0].event_id, response,
            market_ids={current[0].market_id}, checked_at=NOW,
        ) == []
        assert state.latest_records["betway"] == current


class SharedReservation:
    """Simulació de la fila bloquejada per FOR UPDATE a la migració 009."""

    def __init__(self, clock, *, last_slot=None, used=12):
        self.clock = clock
        self.last_slot = last_slot
        self.used = used
        self.lock = Lock()
        self.reserved = self.reconciled = 0
        self.attempts = 0

    def rpc(self, name, args):
        with self.lock:
            if name == "reserve_moviodds_credit":
                self.attempts += 1
                if self.last_slot is not None and self.clock.mono - self.last_slot < 600:
                    return {"allowed": False, "reason": "interval global de 10 minuts"}
                estimate = args["p_estimated_cost"]
                if self.used + estimate > 480:
                    return {"allowed": False, "reason": "aturada preventiva"}
                self.used += estimate
                self.reserved += estimate
                self.last_slot = self.clock.mono
                return {"allowed": True, "reserved_cost": estimate, "interval_seconds": 600}
            assert name == "reconcile_moviodds_credit"
            self.used += args["p_actual_cost"] - args["p_reserved_cost"]
            self.reconciled += 1
            return {}


def b365_state(*, old_odd=2.25):
    return monitor.MonitorState(latest_records={
        "bet365": odds("bet365", (old_odd, 1.50), age=60),
        "paf": odds("paf", (1.6, 2.20)),
    })


def bet365_offline(monkeypatch, tmp_path, reservation, *, path="quota.json", local_used=0):
    config = AppConfig()
    config.scrapers["bet365"] = ScraperConfig(
        key="bet365", interval_seconds=600, options={"quota_path": path, "groups": "lofish"},
    )
    monkeypatch.setattr("scrapers.bet365.get_env_secret", lambda key: "test-key" if key == "MOVIODDS_API_KEY" else None)
    monkeypatch.setattr("scrapers.bet365.worktree_path", lambda relative: tmp_path / relative)
    scraper = Bet365Scraper(config, config.scrapers["bet365"])
    monkeypatch.setattr(scraper, "_supabase_quota_rpc", reservation.rpc)
    if local_used:
        scraper.quota.record_usage(cost=local_used, now_utc=NOW)
    return config, scraper


def mock_moviodds(monkeypatch, prices=(1.75, 1.70)):
    calls = []

    def request(_client, method, url, *, params):
        calls.append((method, url, params))
        fixture = {
            "generated_at": NOW.isoformat(),
            "matches": [{
                "id": "event-bet365", "sport": "soccer", "home": TEAMS[0], "away": TEAMS[1],
                "kickoff_utc": (NOW + timedelta(hours=1)).isoformat(), "polled_at": NOW.isoformat(),
                "quotes": [
                    {"group_id": "981", "market_id": "market-bet365", "sel_id": side.lower(),
                     "side": side, "handicap": "2.50", "odds_dec": odd}
                    for side, odd in zip(("Over", "Under"), prices)
                ],
            }],
        }
        return FetchResult(url, status=200, text=json.dumps(fixture), headers={"X-Credits-Cost": "1"})

    monkeypatch.setattr("scrapers.bet365.fetch_httpx", request)
    return calls


def test_bet365_phase2_eliminates_false_positive_and_advances_scheduler(monkeypatch, tmp_path, clock):
    reservation = SharedReservation(clock)
    cfg, bet365 = bet365_offline(monkeypatch, tmp_path, reservation, local_used=9)
    calls = mock_moviodds(monkeypatch)
    state = b365_state()
    paf = DetailScraper("paf", state.latest_records["paf"])
    next_due = {"bet365": clock.mono + 20}
    assert verify(state, {"bet365": bet365, "paf": paf}, config=cfg, next_due=next_due) == []
    assert list(state.last_verification.values()) == ["discarded"]
    assert next_due["bet365"] == clock.mono + 600
    assert len(calls) == reservation.reserved == reservation.reconciled == 1
    groups = calls[0][2]["groups"].split(",")
    assert len(set(groups)) == len(groups) == 69
    assert {"40", "4001", "181137", "182007", "130364"} <= set(groups)
    assert calls[0][2]["groups"] == _LOFISH_GROUPS
    assert bet365.quota.status()["local_monthly_used"] == 10
    assert reservation.used == 13


def test_global_interval_blocks_phase2_and_local_cooldown_prevents_duplicate_reservations(
    monkeypatch, tmp_path, clock,
):
    reservation = SharedReservation(clock, last_slot=clock.mono - 599)
    cfg, bet365 = bet365_offline(monkeypatch, tmp_path, reservation, local_used=479)
    calls = mock_moviodds(monkeypatch)
    state = b365_state()
    paf = DetailScraper("paf", state.latest_records["paf"])
    instances = {"bet365": bet365, "paf": paf}
    next_due = {"bet365": clock.mono + 2}

    assert verify(state, instances, config=cfg, next_due=next_due) == []
    assert list(state.last_verification.values()) == ["pending"]
    assert next_due["bet365"] == clock.mono + 2
    assert len(calls) == reservation.reserved == reservation.reconciled == 0
    clock.mono += 1
    assert verify(state, instances, config=cfg, next_due=next_due) == []
    assert reservation.attempts == 1
    assert bet365.quota.status()["local_monthly_used"] == 479
    assert state.latest_records["bet365"] == b365_state().latest_records["bet365"]


def test_two_agents_share_single_reservation_between_regular_and_phase2(monkeypatch, tmp_path, clock):
    reservation = SharedReservation(clock)
    _, fortia = bet365_offline(monkeypatch, tmp_path, reservation, path="fortia.json", local_used=4)
    cfg, lofish = bet365_offline(monkeypatch, tmp_path, reservation, path="lofish.json", local_used=7)
    calls = mock_moviodds(monkeypatch)
    state = b365_state()
    paf = DetailScraper("paf", state.latest_records["paf"])
    gate = Barrier(2)

    def sync_rpc(name, args):
        if name == "reserve_moviodds_credit":
            gate.wait(timeout=5)
        return reservation.rpc(name, args)

    monkeypatch.setattr(fortia, "_supabase_quota_rpc", sync_rpc)
    monkeypatch.setattr(lofish, "_supabase_quota_rpc", sync_rpc)
    with ThreadPoolExecutor(max_workers=2) as pool:
        regular = pool.submit(fortia.run_cycle)
        phase2 = pool.submit(verify, state, {"bet365": lofish, "paf": paf}, config=cfg)
        phase2.result(timeout=7)
        first_won = regular.result(timeout=7).status == "ok"
    assert reservation.attempts == 2
    assert len(calls) == reservation.reconciled == reservation.reserved == 1
    assert fortia.quota.status()["local_monthly_used"] == 4 + first_won
    assert lofish.quota.status()["local_monthly_used"] == 7 + (not first_won)
    assert reservation.used == 13
    assert list(state.last_verification.values()) == ["pending" if first_won else "discarded"]


@pytest.mark.parametrize(("local_used", "global_used", "in_flight", "old_odd", "rpc_attempts"), [
    (500, 12, False, 2.25, 0),
    (2, 480, False, 2.25, 1),
    (2, 12, True, 2.25, 0),
    (2, 12, False, 1.84, 0),  # ROI positiu, inferior a un punt percentual.
])
def test_phase2_guards_prevent_http_and_keep_counters(
    monkeypatch, tmp_path, clock, local_used, global_used, in_flight, old_odd, rpc_attempts,
):
    reservation = SharedReservation(clock, used=global_used)
    cfg, bet365 = bet365_offline(monkeypatch, tmp_path, reservation, local_used=local_used)
    calls = mock_moviodds(monkeypatch)
    state = b365_state(old_odd=old_odd)
    paf = DetailScraper("paf", state.latest_records["paf"])
    assert verify(
        state, {"bet365": bet365, "paf": paf}, config=cfg,
        in_flight={"bet365": object()} if in_flight else {},
    ) == []
    assert list(state.last_verification.values()) == ["pending"]
    assert reservation.attempts == rpc_attempts
    assert calls == [] and reservation.used == global_used
    assert bet365.quota.status()["local_monthly_used"] == local_used


@pytest.mark.parametrize(("changed", "phase", "confirmed"), [
    ({"market_variant": "goals_home"}, Phase.PREMATCH, False),
    ({"market_period": "1h"}, Phase.PREMATCH, False),
    ({"settlement_rule": "bet365_2up"}, Phase.PREMATCH, False),
    ({}, Phase.LIVE, False),
    ({}, Phase.PREMATCH, True),
])
def test_split_incompatible_markets_and_phases(changed, phase, confirmed):
    a = odds("paf", (2.25, 1.55))
    b = odds("winamax", (1.65, 2.20), phase=phase, **changed)
    assert bool(find_arbitrage_opportunities(a + b, now_utc=NOW)) == confirmed


def test_same_handicap_line_from_reversed_event_preserves_selection_and_signed_line():
    a = [
        replace(record, sport="basketball", market_type=N.MARKET_HANDICAP, selection=selection,
                market_line="+4.50", market_variant="points")
        for record, selection in zip(odds("paf", (2.25, 1.55)), (N.SEL_HOME, N.SEL_AWAY))
    ]
    b = [
        replace(record, sport="basketball", market_type=N.MARKET_HANDICAP, selection=selection,
                market_line="-4.5", market_variant="points", participants=TEAMS[::-1])
        for record, selection in zip(odds("winamax", (2.20, 1.65), age=5), (N.SEL_HOME, N.SEL_AWAY))
    ]
    # La millor primera selecció arriba d'un mercat equivalent posterior.
    better = replace(a[0], decimal_odds=2.45, selection_id="best", captured_at=NOW - timedelta(seconds=4))
    opp, = find_arbitrage_opportunities(a + b + [better], now_utc=NOW)
    payload = serialize_opportunity(opp, now_utc=NOW, leg_captured_at={"paf|HOME": "error"})
    home, away = payload["bookmakers"]
    assert home["selection_line"] == 4.5 and away["selection_line"] == -4.5
    assert away["original_selection"] == "HOME" and away["selection"] == "AWAY"
    assert home["selection_id"] == "best" and home["captured_at"] == better.captured_at.isoformat()
    assert away["market_id"] == b[0].market_id and away["event_id"] == b[0].event_id
    assert away["captured_at"] == b[0].captured_at.isoformat()

    wrongly_signed = [replace(r, market_line="4.5") for r in b]
    assert not find_arbitrage_opportunities(a + wrongly_signed, now_utc=NOW)
    quarter = [replace(r, market_line="4.25") for r in a] + [replace(r, market_line="-4.25") for r in b]
    assert not find_arbitrage_opportunities(quarter, now_utc=NOW)


def test_compatible_basketball_winner_and_tennis_set_but_not_retirement_or_2up():
    def moneyline(book, prices, **kwargs):
        return [
            replace(r, market_type=N.MARKET_MONEYLINE, market_line=None, selection=sel)
            for r, sel in zip(odds(book, prices, **kwargs), (N.SEL_HOME, N.SEL_AWAY))
        ]

    a = moneyline("betfair_sportsbook", (2.25, 1.55), sport="basketball", market_variant="incl_ot")
    b = moneyline("jokerbet", (1.65, 2.20), sport="basketball", market_variant="regulation")
    assert not find_arbitrage_opportunities(a + b, now_utc=NOW)
    assert find_arbitrage_opportunities(a + [replace(r, market_variant="incl_ot") for r in b], now_utc=NOW)

    tennis = [replace(r, sport="tennis", market_variant=None) for r in a + b]
    assert not find_arbitrage_opportunities(tennis, now_utc=NOW)
    set_winner = [replace(r, market_period="set_2") for r in tennis]
    assert find_arbitrage_opportunities(set_winner, now_utc=NOW)
    assert not find_arbitrage_opportunities(
        set_winner[:2] + [replace(r, market_period="set_3") for r in set_winner[2:]], now_utc=NOW,
    )

    assert not find_arbitrage_opportunities(
        odds("bet365", (2.25, 1.55), settlement_rule="bet365_2up") + odds("paf", (1.65, 2.20)), now_utc=NOW,
    )


def test_publication_only_contains_verified_legs_and_expires_at_oldest_leg_deadline(clock):
    def live(book, prices, age):
        return odds(book, prices, phase=Phase.LIVE, age=age)

    state = monitor.MonitorState(latest_records={
        "paf": live("paf", (2.15, 1.6), 9),
        "betfair_sportsbook": live("betfair_sportsbook", (1.6, 2.18), 5),
    })
    prices = {
        "paf": live("paf", (2.15, 1.6), 2),
        "betfair_sportsbook": live("betfair_sportsbook", (1.6, 2.18), 1),
    }
    pub = SimpleNamespace(is_configured=True, publish_cycle=lambda **kwargs: published.append(kwargs))
    published = []
    instances = {book: DetailScraper(book, response) for book, response in prices.items()}
    monitor._evaluate_and_publish(state, instances, pub, evaluate_arbs=False)
    data, = published
    assert data["summary"]["verification"] == {"detected": 1, "confirmed": 1, "pending": 0, "discarded": 0}
    opportunity, = data["opportunities"]
    assert opportunity["expires_at"] == (NOW + timedelta(seconds=13)).isoformat()
    assert {leg["verification_status"] for leg in opportunity["bookmakers"]} == {"confirmed"}
    assert opportunity["bookmakers"][0]["captured_at"] == (NOW - timedelta(seconds=2)).isoformat()

    monitor._evaluate_and_publish(state, instances, pub, evaluate_arbs=False, in_flight=instances)
    assert len(published) == 2


def test_phase2_rate_limit_reschedules_and_keeps_pending_snapshot(monkeypatch, tmp_path, clock):
    reservation = SharedReservation(clock)
    config, bet365 = bet365_offline(monkeypatch, tmp_path, reservation)
    calls = []

    def limited(_client, _method, url, *, params):
        calls.append(params)
        return FetchResult(url, status=429, error="rate_limited", retry_after=900.0)

    monkeypatch.setattr("scrapers.bet365.fetch_httpx", limited)
    state = b365_state()
    old_quotes = state.latest_records["bet365"].copy()
    paf = DetailScraper("paf", state.latest_records["paf"])
    due = {}
    assert verify(state, {"bet365": bet365, "paf": paf}, config=config, next_due=due) == []
    assert state.latest_records["bet365"] == old_quotes
    assert list(state.last_verification.values()) == ["pending"]
    assert due["bet365"] == clock.mono + 900
    assert len(calls) == reservation.reconciled == 1


@pytest.mark.parametrize(("age", "skew", "expected"), [
    (480, 300, True), (481, 300, False), (480, 301, False),
])
def test_prematch_final_freshness_boundaries(age, skew, expected):
    records = odds("paf", (2.15, 1.60), age=age) + odds("jokerbet", (1.65, 2.20), age=age - skew)
    assert bool(find_arbitrage_opportunities(records, now_utc=NOW)) == expected


def test_candidate_limit_does_not_verify_or_publish_unselected_matches(clock):
    records = {"paf": [], "jokerbet": []}
    for i in range(13):
        date = NOW + timedelta(hours=2 * i)
        teams = (f"Alpha City {i}", f"Bravo County {i}")
        records["paf"].extend(odds("paf", (2.25, 1.55), event_id=f"p{i}", start_time_utc=date, participants=teams))
        records["jokerbet"].extend(odds("jokerbet", (1.65, 2.20), event_id=f"j{i}", start_time_utc=date, participants=teams))
    state = monitor.MonitorState(latest_records=records)
    instances = {book: DetailScraper(book, None) for book in records}
    assert len(verify(state, instances)) == 12
    assert len(state.last_verification) == 12
    assert not any(scraper.calls for scraper in instances.values())
