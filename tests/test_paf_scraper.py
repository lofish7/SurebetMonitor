"""Totes les respostes d'aquesta suite són sintètiques i no provenen de Paf."""
import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import pytest

from core.config import AppConfig, ScraperConfig
from core.errors import BlockedError, ParseError, RateLimitedError
from core.schemas import OddsStatus, Phase
from scrapers import SCRAPERS
from scrapers.paf import PafRequest, PafResponse, PafScraper


@dataclass
class SyntheticOffering:
    now: datetime = datetime(2026, 11, 26, 9, tzinfo=timezone.utc)
    calls: list[PafRequest] = field(default_factory=list)
    responses: dict = field(default_factory=dict)

    def __call__(self, request: PafRequest) -> PafResponse:
        self.calls.append(request)
        response = self.responses[(request.resource, request.identifier)]
        return response(request) if callable(response) else response

    def reply(self, resource, identifier, payload, *, etag=None):
        self.responses[resource, identifier] = PafResponse(
            200, json.dumps(payload, ensure_ascii=False), etag=etag,
        )

    def tick(self, seconds):
        self.now += timedelta(seconds=seconds)


def event(event_id, sport, competition, **fields):
    return {
        "id": event_id,
        "path": [{"termKey": sport}, {"name": competition}],
        "start": "2026-11-26T20:30:00+01:00",
        **fields,
    }


def listing(*events):
    return [{"event": item, "mainBetOffer": {"id": 999}} for item in events]


def offer(market_id, *outcomes, **fields):
    return {"id": market_id, "outcomes": list(outcomes), **fields}


def outcome(selection_id, raw_odds=None, **fields):
    return {"id": selection_id, "odds": raw_odds, **fields}


@pytest.fixture
def offering():
    source = SyntheticOffering()
    # Els nodes i els imports d'aquesta mostra són exemples inventats.
    source.reply("catalogue", None, {"groups": [
        {"id": 1, "groups": [
            {"id": 2, "groups": [{"id": 3}]},
            {"id": 3},
        ]},
        {"id": 4},
    ]})
    football = event(100, "football", "Lliga de prova", homeName="A", awayName="B")
    outright = event(101, "football", "Torneig de prova", type="ET_COMPETITION")
    live = event(102, "volleyball", "Vol esports", openForLiveBetting=True)
    source.reply("group_events", "1", {"events": listing(outright)})
    source.reply("group_events", "2", {"events": listing(football)})
    source.reply("group_events", "3", {"events": listing(football)})
    source.reply("group_events", "4", {"events": listing(live)})
    source.reply("live_events", None, {"liveEvents": listing(live)})
    source.reply("prematch_detail", "100", {"events": [football], "betoffers": [
        offer(10, outcome(1, 2050, type="OT_OVER", line=2500, status="OPEN"),
              outcome(2, 1900, type="OT_UNDER", line=2500, status="OPEN"),
              criterion={"id": 80, "label": "Total"}, period="règim", rule="90min"),
        offer(11, outcome(3, 2100, type="OT_OVER", line=2500),
              criterion={"id": 80, "label": "Total"}, period="règim", rule="amb pròrroga"),
        offer(12, outcome(4, 5000, type="OT_NOU", line=-1250, extension={"a": True}),
              suspended=True, provider_extension={"novetat": [1, 2]}),
        offer(13, provider_extension={"sense seleccions": True}),
    ]}, etag='"football-1"')
    source.reply("prematch_detail", "101", {"events": [outright], "betoffers": [
        offer(20, outcome(5, 9150, label="Guanyador")),
    ]})
    source.reply("live_detail", "102", {"events": [live], "betoffers": [
        offer(30, outcome(6, 1750, type="OT_ONE"), outcome(7, status="REMOVED"), open=True),
    ]}, etag='"live-1"')
    return source


@pytest.fixture
def scraper(offering):
    return PafScraper(
        AppConfig(), ScraperConfig("paf"), transport=offering, odds_scale=1000,
        clock=lambda: offering.now,
    )


def test_discovers_groups_matches_outrights_and_live_details(offering, scraper):
    result = scraper.run_cycle()
    assert result.status == "ok"
    assert result.events_seen == 3
    assert result.records == 7
    assert result.bytes_transferred == sum(
        len(response.body.encode()) for response in offering.responses.values()
    )
    assert [(call.resource, call.identifier) for call in offering.calls] == [
        ("catalogue", None), ("group_events", "1"), ("group_events", "2"),
        ("group_events", "3"), ("group_events", "4"), ("live_events", None),
        ("prematch_detail", "101"), ("prematch_detail", "100"), ("live_detail", "102"),
    ]
    records = result.records_list
    assert {record.sport for record in records} == {"football", "volleyball"}
    assert {record.phase for record in records if record.event_id == "102"} == {Phase.LIVE}
    assert {record.phase for record in records if record.event_id == "101"} == {Phase.PREMATCH}
    assert {record.market_id for record in records} == {"10", "11", "12", "20", "30"}
    assert records[1].start_time_utc.hour == 19
    assert all(record.source_updated_at is None for record in records)
    assert all(not record.validation_problems() for record in records)
    assert "paf" in SCRAPERS


def test_keeps_original_data_and_separates_identical_looking_markets(offering, scraper):
    records = {record.selection_id: record for record in scraper.fetch()}
    assert records["1"].decimal_odds == 2.05
    assert records["1"].market_line == "2.5"
    assert records["1"].market_period == "règim"
    assert records["1"].competition == "Lliga de prova"
    assert records["1"].participants == ("A", "B")
    assert records["1"].odds_status is OddsStatus.ACTIVE
    assert records["1"].market_key != records["3"].market_key
    assert records["4"].market_line == "-1.25"
    assert records["4"].market_type == "OTHER"
    assert records["4"].selection == "OT_NOU"
    assert records["4"].odds_status is OddsStatus.SUSPENDED
    assert records["5"].selection == "5"
    assert records["7"].odds_status is OddsStatus.REMOVED
    original = offering.responses["prematch_detail", "100"].body
    assert records["4"].raw_ref == hashlib.sha256(original.encode()).hexdigest()
    assert scraper.raw_payloads[records["4"].raw_ref] == original
    assert len(scraper.raw_payloads) == 3


def test_live_only_event_requires_detail_even_without_catalogue_presence(offering, scraper):
    extra = event(103, "hurling", "Copa de prova")
    existing = json.loads(offering.responses["live_events", None].body)["liveEvents"]
    offering.reply("live_events", None, {"liveEvents": existing + listing(extra)})
    offering.reply("live_detail", "103", {"events": [extra], "betoffers": [
        offer(40, outcome(8, 2900)),
    ]})
    live_only = [record for record in scraper.fetch() if record.event_id == "103"]
    assert [(record.sport, record.phase) for record in live_only] == [("hurling", Phase.LIVE)]


def test_reuses_fresh_resources_and_preserves_observation_time(offering, scraper):
    first = scraper.fetch()
    offering.calls.clear()
    offering.tick(2)
    assert scraper.fetch() == first
    assert offering.calls == []
    assert scraper._last_bytes_transferred == 0

    def unchanged(request):
        assert request.if_none_match == '"live-1"'
        return PafResponse(304, etag='"live-1"', bytes_transferred=81)

    offering.responses["live_detail", "102"] = unchanged
    offering.tick(3)
    assert scraper.fetch() == first
    assert offering.calls == [PafRequest("live_detail", "102", '"live-1"')]
    assert scraper._last_bytes_transferred == 81
    offering.calls.clear()
    offering.tick(1)
    assert scraper.fetch() == first
    assert offering.calls == []


def test_refreshes_new_prices_and_switches_phase(offering, scraper):
    first = scraper.fetch()
    initial_live = next(record for record in first if record.event_id == "102")
    offering.tick(11)
    current_live = event(102, "volleyball", "Vol esports")
    offering.reply("live_events", None, {"liveEvents": listing({"id": 100}, current_live)})
    offering.reply("live_detail", "100", {"events": [{"id": 100}], "betoffers": [
        offer(10, outcome(1, 2150)),
    ]})
    offering.reply("live_detail", "102", {"events": [current_live], "betoffers": [
        offer(30, outcome(6, 1940)),
    ]}, etag='"live-2"')

    fresh = {record.selection_id: record for record in scraper.fetch()}
    assert fresh["1"].phase is Phase.LIVE
    assert fresh["1"].decimal_odds == 2.15
    assert fresh["1"].sport == "football"
    assert fresh["1"].competition == "Lliga de prova"
    assert fresh["6"].decimal_odds == 1.94
    assert fresh["6"].captured_at == offering.now
    assert initial_live.raw_ref not in scraper.raw_payloads
    assert "2" not in fresh  # les seleccions desaparegudes del detall ja no s'exposen


@pytest.mark.parametrize("denial", [PafResponse(403), PafResponse(200, access_denied=True)])
def test_denial_latches_and_stops_following_requests(denial, offering, scraper):
    offering.responses["group_events", "2"] = denial
    with pytest.raises(BlockedError, match="accés denegat"):
        scraper.fetch()
    count = len(offering.calls)
    offering.tick(2000)
    with pytest.raises(BlockedError, match="denegació prèvia"):
        scraper.fetch()
    assert len(offering.calls) == count


def test_honors_retry_after_without_treating_rate_limit_as_denial(offering, scraper):
    offering.responses["live_events", None] = PafResponse(429, retry_after_seconds=12)
    with pytest.raises(RateLimitedError, match="12 s"):
        scraper.fetch()
    count = len(offering.calls)
    offering.tick(11)
    with pytest.raises(RateLimitedError, match="Retry-After"):
        scraper.fetch()
    assert len(offering.calls) == count
    offering.reply("live_events", None, {"liveEvents": []})
    offering.tick(1)
    assert len(scraper.fetch()) == 7


@pytest.mark.parametrize("bad_detail", [
    {"events": [{"id": 999}], "betoffers": []},
    {"events": [{"id": 100}], "betoffers": None},
    {"events": [{"id": 100}], "betoffers": [{"id": 9, "eventId": 999, "outcomes": []}]},
])
def test_invalid_detail_does_not_report_a_partial_catalogue_as_success(bad_detail, offering, scraper):
    offering.reply("prematch_detail", "100", bad_detail)
    with pytest.raises(ParseError):
        scraper.fetch()
    assert scraper.raw_payloads == {}


def test_malformed_update_does_not_poison_the_cache(offering, scraper):
    original = scraper.fetch()
    last_raw_payloads = scraper.raw_payloads.copy()
    offering.tick(5)
    offering.reply("live_detail", "102", {"events": [{"id": 102}]})
    with pytest.raises(ParseError):
        scraper.fetch()
    assert scraper.raw_payloads == last_raw_payloads

    offering.reply("live_detail", "102", {"events": [{"id": 102}], "betoffers": [
        offer(30, outcome(6, 2300)),
    ]})
    updated = {record.selection_id: record for record in scraper.fetch()}
    assert updated["6"].decimal_odds == 2.3
    assert updated["6"].captured_at == offering.now
    assert updated["1"] in original


def test_catalogue_refresh_discovers_new_sport_and_expires_old_events(offering, scraper):
    scraper.fetch()
    original_refs = set(scraper.raw_payloads)
    offering.calls.clear()
    offering.tick(300)
    new_event = event(104, "snooker", "Competició incorporada", type="ET_COMPETITION")
    offering.reply("catalogue", None, {"groups": [{"id": 5}]})
    offering.reply("group_events", "5", {"events": listing(new_event)})
    offering.reply("live_events", None, {"liveEvents": []})
    offering.reply("prematch_detail", "104", {"events": [new_event], "betoffers": [
        offer(50, outcome(9, 6000)),
    ]})

    refreshed = scraper.fetch()
    assert [(record.event_id, record.sport) for record in refreshed] == [("104", "snooker")]
    assert original_refs.isdisjoint(scraper.raw_payloads)
    assert [(call.resource, call.identifier) for call in offering.calls] == [
        ("catalogue", None), ("group_events", "5"), ("live_events", None),
        ("prematch_detail", "104"),
    ]
