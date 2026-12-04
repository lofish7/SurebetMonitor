"""Reproducció de captures i transport simulat dels cinc adaptadors de detall."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from core import normalizer as N
from core.config import AppConfig, ScraperConfig
from core.http_client import FetchResult, fetch_text_curl
from core.schemas import Phase
from scrapers.bet365 import Bet365Scraper
from scrapers.betfair_sportsbook import BetfairSportsbookScraper
from scrapers.betway import BetwayScraper
from scrapers.jokerbet import JokerbetScraper
from scrapers.paf import PafResponse, PafScraper, _classify_kambi_offer
from scrapers.williamhill import WilliamHillScraper
from scrapers.winamax import WinamaxScraper

FIXTURES = Path(__file__).with_name("fixtures")
NOW = datetime(2026, 11, 29, 15, tzinfo=timezone.utc)


def settings(key, **options):
    return AppConfig(), ScraperConfig(key=key, options=options)


@pytest.mark.parametrize(("raw", "negate", "expected"), [
    ("+4.5", False, "4.5"), ("−4,5", True, "4.5"), ("-0.0", True, "0.0"),
    ("2.50", False, "2.5"), ("-2.50", False, "-2.5"), ("0", False, "0.0"),
    ("NaN", False, None), ("+0.25", True, "-0.25"), ("-10.00", True, "10"),
])
def test_canonical_line(raw, negate, expected):
    assert N.canonical_line(raw, negate=negate) == expected


def test_paf_check_response_contract_and_scope():
    event = {
        "id": 11, "sport": "football", "state": "STARTED",
        "homeName": "Home Team", "awayName": "Away Team", "start": NOW.isoformat(),
    }
    offer = {
        "id": 21, "eventId": 11, "criterion": {"englishLabel": "First Half - Total Goals"},
        "betOfferType": {"id": 6}, "outcomes": [{"id": 32, "type": "OT_OVER", "odds": 2100, "line": 1500}],
    }
    payload = {"events": [event], "betOffers": [offer]}
    responses = iter((
        PafResponse(200, json.dumps(payload)),
        PafResponse(200, json.dumps({"events": [], "betOffers": []})),
        PafResponse(200, "{"),
        PafResponse(410, ""),
        PafResponse(403, "", access_denied=True),
    ))
    scraper = PafScraper(*settings("paf"), transport=lambda req: next(responses), clock=lambda: NOW)
    rec, = scraper.fetch_event("11", market_id="21")
    assert (rec.market_type, rec.market_period, rec.market_line) == (N.MARKET_OVER_UNDER, "1h", "1.5")
    assert rec.phase == Phase.LIVE and rec.captured_at == NOW
    assert scraper.fetch_event("11") == []
    assert scraper.fetch_event("11") is None
    assert scraper.fetch_event("11") == []
    assert scraper.fetch_event("11") is None
    assert scraper.fetch_event("11") is None  # no torna a entrar al transport després del 403


@pytest.mark.parametrize(("label", "sport", "offer_type", "outcome", "expected"), [
    ("Half Time", "football", 2, "OT_CROSS", (N.MARKET_1X2, "1h", None)),
    ("1st Half - Total Points", "basketball", 6, "OT_OVER", (N.MARKET_OVER_UNDER, "1h", "points")),
    ("2nd Set - Total Games", "tennis", 6, "OT_UNDER", (N.MARKET_OVER_UNDER, "set_2", "games")),
    ("Total Sets", "tennis", 6, "OT_UNDER", (N.MARKET_OVER_UNDER, "ft", "sets")),
    ("Total Shots on Target by Home Team", "football", 6, "OT_UNDER", (N.MARKET_OVER_UNDER, "ft", "shots_on_target_home")),
    ("2nd Half Total Cards", "football", 6, "OT_UNDER", (N.MARKET_OVER_UNDER, "2h", "cards")),
    ("2nd Half Both Teams To Score", "football", 6, "OT_YES", (N.MARKET_BTTS, "2h", None)),
    ("Both Teams To Score in Both Halves", "football", 6, "OT_YES", (N.MARKET_OTHER, None, "kambi-21")),
    ("Total Goals 0:00-4:59", "football", 6, "OT_UNDER", (N.MARKET_OTHER, None, "kambi-21")),
    ("Total Goals and to win", "football", 6, "OT_UNDER", (N.MARKET_OTHER, None, "kambi-21")),
])
def test_paf_period_team_and_combined_markets(label, sport, offer_type, outcome, expected):
    parsed = _classify_kambi_offer(
        {"id": 21, "criterion": {"englishLabel": label}, "betOfferType": {"id": offer_type}},
        {"type": outcome, "line": 4500}, sport=sport, participants=("Home Team", "Away Club"),
    )
    assert (parsed[0], parsed[2], parsed[4]) == expected


def test_winamax_original_fixture_sign_changes_and_detail_errors(monkeypatch):
    scraper = WinamaxScraper(*settings("winamax"))
    state_text = (FIXTURES / "winamax_match_71945378.json").read_text(encoding="utf-8")
    state = json.loads(state_text)
    no_match = {**state, "matches": {}}
    results = iter([
        FetchResult("test", status=200, text="var PRELOADED_STATE = " + state_text),
        FetchResult("test", status=200, text="var PRELOADED_STATE = " + json.dumps(no_match)),
        FetchResult("test", status=200, text="<html>broken</html>"),
        FetchResult("test", status=404, error="http_error"),
        FetchResult("test", error="timeout"),
    ])

    def transport(url, *, timeout, extra_headers):
        assert url.endswith("/71945378")
        assert timeout == 10.0
        return next(results)

    monkeypatch.setattr("scrapers.winamax.fetch_text_curl", transport)
    monkeypatch.setattr("scrapers.winamax.utcnow", lambda: NOW)
    records = scraper.fetch_event("71945378")
    assert records and {r.captured_at for r in records} == {NOW}
    handicaps = {}
    for rec in records:
        if rec.market_type == N.MARKET_HANDICAP and rec.market_variant == "asian_goals":
            handicaps.setdefault(rec.market_id, []).append(rec)
    assert len(handicaps) >= 3
    for quotes in handicaps.values():
        assert {q.selection for q in quotes} == {"HOME", "AWAY"}
        assert len({q.market_line for q in quotes}) == 1
    assert {"-1.5", "2.5"} <= {q.market_line for quotes in handicaps.values() for q in quotes}
    assert scraper.fetch_event("71945378") == []
    assert scraper.fetch_event("71945378") is None
    assert scraper.fetch_event("71945378") == []
    assert scraper.fetch_event("71945378") is None


def test_jokerbet_original_detail_live_skip_other_and_missing_odds(monkeypatch):
    scraper = JokerbetScraper(*settings("jokerbet", skip_other=True))
    payload = json.loads((FIXTURES / "jokerbet_event_details_sample.json").read_bytes())
    event_id = str(payload["id"])
    responses = iter((
        FetchResult("test", status=200, text=json.dumps({**payload, "isLive": True})),
        FetchResult("test", status=200, text=json.dumps({**payload, "odds": []})),
        FetchResult("test", status=200, text="{"),
        FetchResult("test", status=404, error="http_error"),
    ))

    def transport(url, *, timeout):
        assert "GetEventDetails" in url and event_id in url and timeout == 10
        return next(responses)

    monkeypatch.setattr("scrapers.jokerbet.fetch_text_curl", transport)
    monkeypatch.setattr("scrapers.jokerbet.utcnow", lambda: NOW)
    records = scraper.fetch_event(event_id)
    assert records and {r.phase for r in records} == {Phase.LIVE}
    assert {r.captured_at for r in records} == {NOW}
    assert all(r.market_type != N.MARKET_OTHER for r in records)
    assert scraper.fetch_event(event_id) is None
    assert scraper.fetch_event(event_id) is None
    assert scraper.fetch_event(event_id) == []


@pytest.mark.parametrize(("code", "sport", "name", "period", "variant"), [
    (219, "basketball", "Ganador del partido", "ft", "incl_ot"),
    (203, "tennis", "Ganador del 2º set", "set_2", None),
    (204, "tennis", "Ganador del tercer set", "set_3", None),
])
def test_jokerbet_tennis_set_ids_and_basketball_overtime(code, sport, name, period, variant):
    scraper = JokerbetScraper(*settings("jokerbet"))
    classification = scraper._resolve_market(
        {"id": 10, "typeId": code, "name": name}, {"typeId": 1, "name": "Home Team"},
        sport_slug=sport, participants=("Home Team", "Away Team"), raw_sha256=None,
    )
    assert classification[:5] == (N.MARKET_MONEYLINE, N.SEL_HOME, period, None, variant)


def test_jokerbet_keeps_catalogue_lines_alongside_details(monkeypatch):
    scraper = JokerbetScraper(*settings("jokerbet", fetch_event_details=True, max_event_details=80))
    summary = json.loads((FIXTURES / "jokerbet_upcoming_football.json").read_bytes())
    payload = json.loads((FIXTURES / "jokerbet_event_details_sample.json").read_bytes())
    detail = scraper.parse_event_details(payload)
    event_id = int(payload["id"])
    base = [r for r in scraper.parse_upcoming(summary) if r.event_id != str(event_id)]
    monkeypatch.setattr(scraper, "discover_events", lambda: ({event_id: Phase.PREMATCH}, base))
    monkeypatch.setattr(scraper, "_fetch_one_event_details", lambda *args: detail)
    results = scraper.fetch()
    assert len(results) == len(base) + len(detail)
    assert set(base) <= set(results)


def test_betfair_verifies_exact_market_identity_and_rejects_bad_shape(monkeypatch):
    scraper = BetfairSportsbookScraper(*settings("betfair_sportsbook"))
    runner_data = [{"selectionId": 55, "runnerName": "Team Alpha"}, {"selectionId": 66, "runnerName": "Team Bravo"}]
    metadata = {"marketType": "DRAW_NO_BET", "runners": runner_data}
    match = (metadata, "event", "Team Alpha", "Team Bravo", "League", NOW, "soccer", "futbol")
    scraper._market_meta_cache = {"m1": match, "m2": match}
    response = [
        {"marketId": "m2", "inplay": True, "runnerDetails": [
            {"selectionId": sid, "runnerStatus": "ACTIVE",
             "winRunnerOdds": {"decimalDisplayOdds": {"decimalOdds": odds}}}
            for sid, odds in [(66, 2.15), (55, 1.45)]
        ]},
    ]
    answers = iter((response, [{"marketId": "m1", "runnerDetails": []}], [], {"error": True}))
    calls = []

    def post(client, url, body, *, verification):
        calls.append(body["marketIds"])
        assert verification is True
        return next(answers), "fixture"

    monkeypatch.setattr(scraper, "_post_json", post)
    assert scraper.fetch_event("unknown", market_id="m2") is None
    records = scraper.fetch_event("event", market_id="m2")
    assert {(r.selection, r.selection_id, r.decimal_odds) for r in records} == {
        ("HOME", "55", 1.45), ("AWAY", "66", 2.15),
    }
    assert {r.market_variant for r in records} == {"dnb"}
    assert {r.phase for r in records} == {Phase.LIVE}
    assert scraper.fetch_event("event", market_id="m2") is None
    assert scraper.fetch_event("event", market_id="m2") == []
    assert scraper.fetch_event("event") is None
    assert calls == [["m2"], ["m2"], ["m2"], ["m1", "m2"]]


@pytest.mark.parametrize(("market", "sport", "selection_count", "period", "variant"), [
    ("HALF_TIME", "soccer", 3, "1h", None),
    ("OVER_UNDER_HALF_TIME_15", "soccer", 2, "1h", "goals"),
    ("SET_01_WINNER", "tennis", 2, "set_1", None),
    ("SET_2_WINNER", "tennis", 2, "set_2", None),
    ("TOTAL_GAMES", "tennis", 2, "ft", "games"),
    ("GAME_HANDICAP", "tennis", 2, "ft", "games"),
    ("SET_HANDICAP", "tennis", 2, "ft", "sets"),
])
def test_betfair_market_types(market, sport, selection_count, period, variant):
    if market.startswith("OVER") or market == "TOTAL_GAMES":
        runners = [
            {"selectionId": 1, "runnerName": "Más de 22.5", "handicap": 22.5},
            {"selectionId": 2, "runnerName": "Menos de 22.5", "handicap": 22.5},
        ]
    else:
        runners = [
            {"selectionId": 1, "runnerName": "Alpha", "handicap": -2.5},
            {"selectionId": 2, "runnerName": "Bravo", "handicap": 2.5},
        ]
    if selection_count == 3:
        runners.append({"selectionId": 58805, "runnerName": "Empate"})
    result = BetfairSportsbookScraper._classify_market(sport, {"marketType": market}, runners, "Alpha", "Bravo")
    assert len(result) == selection_count and all(r[3] == period and r[5] == variant for r in result)


def test_betway_calendar_cache_preserves_observed_time_and_rejects_bad_payload(monkeypatch):
    scraper = BetwayScraper(*settings("betway"))
    html = (FIXTURES / "betway_laliga_rsc_20261125.html").read_text(encoding="utf-8")
    initial = scraper.parse_tournament(html)
    event_id, market_id = initial[0].event_id, initial[0].market_id
    clock = SimpleNamespace(mono=10, now=NOW)
    calls = []

    def request(session, url, *, timeout, headers):
        calls.append(url)
        assert url.endswith("/cat/soccer/calendar") and session is not scraper._session and timeout == 10
        return FetchResult(url, status=200, text=html if len(calls) == 1 else "<html>Incomplete</html>")

    monkeypatch.setattr("scrapers.betway.time", SimpleNamespace(monotonic=lambda: clock.mono))
    monkeypatch.setattr("scrapers.betway.utcnow", lambda: clock.now)
    monkeypatch.setattr("scrapers.betway.fetch_text", request)
    first = scraper.fetch_event(event_id, sport="soccer", market_id=market_id)
    assert first and all(r.captured_at == NOW for r in first)
    clock.mono += 10
    clock.now += timedelta(seconds=10)
    assert scraper.fetch_event(event_id, sport="soccer", market_id=market_id) == first
    absence = scraper.fetch_event("absent", sport="soccer")
    assert absence == [] and absence.captured_at == NOW
    assert len(calls) == 1
    clock.mono += 5
    assert scraper.fetch_event(event_id, sport="soccer", market_id=market_id) is None
    assert len(calls) == 2


@pytest.mark.parametrize(("group", "sport", "variant"), [
    ("10127", "soccer", "goals_home"), ("10236", "soccer", "corners_home"),
    ("10242", "soccer", "cards_home"), ("50532", "soccer", "shots_home"),
    ("50530", "soccer", "shots_on_target_home"), ("181335", "basketball", "points_home"),
])
def test_bet365_team_totals_exact_rounding_and_no_created_timestamp(monkeypatch, group, sport, variant):
    monkeypatch.setattr("scrapers.bet365.get_env_secret", lambda *args: None)
    scraper = Bet365Scraper(*settings("bet365"))
    quote = {"group_id": group, "label": "Over 2.5", "side": "Home team", "line": "2.50", "odds_dec": 1.999, "sel_id": "q1"}
    event = {"id": "m", "sport": sport, "home": "Home Team", "away": "Away Team", "polled_at": NOW.isoformat(),
             "quotes": [quote, {**quote, "odds_dec": 1.019, "sel_id": "q2", "label": "Under 2.5"}]}
    record, = scraper.parse_feed({"matches": [event]}, now_utc=NOW)
    assert (record.market_variant, record.market_line, record.captured_at, record.decimal_odds) == (variant, "2.5", NOW, 1.99)
    assert scraper.parse_feed({"matches": [{**event, "polled_at": None}]}, now_utc=NOW) == []


@pytest.mark.parametrize(("mid", "kind", "side", "label", "line", "market", "selection", "expected_line"), [
    ("180019", "To Win", "Away Team", None, None, N.MARKET_MONEYLINE, "AWAY", None),
    ("928", "Line", "Away Team", "-4.5", "-4.5", N.MARKET_HANDICAP, "AWAY", "4.5"),
    ("929", "Total", "Over", "O 50.5", "50.5", N.MARKET_OVER_UNDER, "OVER", "50.5"),
])
def test_bet365_basketball_first_half(mid, kind, side, label, line, market, selection, expected_line):
    result = Bet365Scraper._classify_quote(
        {"group_id": "928", "market_id": mid, "line": kind, "handicap": line, "side": side, "label": label},
        "basketball", "Home Team", "Away Team",
    )
    assert result[:4] == (market, selection, "1h", expected_line)


def test_williamhill_basketball_spanish_spread_and_totals():
    spread = WilliamHillScraper._classify_market(
        "basketball", {"marketGroupNameToken": "|Hándicap|"}, {"selectionType": "away", "name": "Away −4,5"},
    )
    total = WilliamHillScraper._classify_market(
        "basketball", {"marketGroupNameToken": "|Total de puntos|"}, {"selectionType": "under", "name": "Menos de 161,5"},
    )
    assert spread == (N.MARKET_HANDICAP, "AWAY", "ft", "4.5", "points")
    assert total == (N.MARKET_OVER_UNDER, "UNDER", "ft", "161.5", "points")


def test_curl_verification_reads_retry_after_from_http_headers(monkeypatch):
    monkeypatch.setattr("core.http_client.subprocess.run", lambda *args, **kwargs: SimpleNamespace(
        returncode=0, stdout="HTTP/2 429\r\nRetry-After: 17\r\n\r\nerror\n__SBM_HTTP_STATUS__:429",
    ))
    response = fetch_text_curl("https://example.invalid")
    assert response.status == 429 and response.retry_after == 17 and response.text == "error"
