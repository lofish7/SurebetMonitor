"""Proves de cobertura per Player Props NBA/Futbol, mercats profunds i cues prioritàries."""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from core import normalizer as N
from core.config import AppConfig, ScraperConfig, load_config
from core.schemas import OddsRecord, OddsStatus, Phase, utcnow
from engine.matcher import find_arbitrage_opportunities
from scrapers.bet365 import Bet365Scraper
from scrapers.betfair_sportsbook import (
    BetfairSportsbookScraper,
    _parse_betfair_nba_prop_cards,
    _parse_betfair_player_tab_selection_map,
)
from scrapers.jokerbet import JokerbetScraper
from scrapers.paf import PafScraper, _classify_kambi_offer
from scrapers.winamax import WinamaxScraper


def _now_iso(hours: float) -> str:
    return (utcnow() + timedelta(hours=hours)).isoformat()


def _rec(
    bookmaker: str,
    sport: str,
    market_type: str,
    selection: str,
    odd: float,
    *,
    home: str = "Memphis Grizzlies",
    away: str = "Milwaukee Bucks",
    line: str | None = None,
    variant: str | None = None,
    period: str = "ft",
    event_id: str = "ev1",
    market_id: str | None = None,
    settlement_rule: str | None = None,
    cap: datetime | None = None,
    start: datetime | None = None,
) -> OddsRecord:
    ts = cap or utcnow()
    st = start or (ts + timedelta(hours=4))
    return OddsRecord(
        bookmaker=bookmaker,
        sport=sport,
        market_type=market_type,
        selection=selection,
        decimal_odds=odd,
        odds_status=OddsStatus.ACTIVE,
        event_id=event_id,
        market_id=market_id or f"{bookmaker}:{market_type}:{variant}:{period}:{line}",
        selection_id=selection,
        competition="NBA" if sport == "basketball" else "LaLiga",
        participants=(home, away),
        start_time_utc=st,
        phase=Phase.PREMATCH,
        market_period=period,
        market_line=line,
        market_variant=variant,
        captured_at=ts,
        settlement_rule=settlement_rule,
    )


# ---------------------------------------------------------------------------
# 1. Betfair Sportsbook NBA Player Props
# ---------------------------------------------------------------------------


def test_betfair_nba_player_props_parsing_and_all_10_variants():
    player_tab_payload = {
        "SportsbookMarket": [
            {
                "marketId": "924.1001",
                "name": "Tyler Herro - Puntos",
                "runners": [
                    {"selectionId": 26611574, "name": "Tyler Herro Más", "resultType": "OVER", "handicap": 21.5},
                    {"selectionId": 26611575, "name": "Tyler Herro Menos", "resultType": "UNDER", "handicap": 21.5},
                ],
            },
            {
                # Incomplete: missing UNDER resultType -> must be ignored
                "marketId": "924.1002",
                "name": "Incomplete Player - Puntos",
                "runners": [
                    {"selectionId": 99999, "name": "Incomplete Player Más", "resultType": "OVER", "handicap": 10.5},
                ],
            },
        ]
    }
    html_jug = f'<html><script>window.__APOLLO__={json.dumps(player_tab_payload)};</script></html>'
    sel_map = _parse_betfair_player_tab_selection_map(html_jug)
    assert sel_map == {"tyler herro": {26611574: "OVER", 26611575: "UNDER"}}

    suffix_cases = [
        ("Puntos", "points", "924.2001", 21.5),
        ("Rebotes", "rebounds", "924.2002", 4.5),
        ("Asistencias", "assists", "924.2003", 5.5),
        ("Triples anotados", "threes", "924.2004", 2.5),
        ("Puntos + rebotes + asistencias", "pra", "924.2005", 31.5),
        ("Puntos + rebotes", "pr", "924.2006", 26.5),
        ("Puntos + asistencias", "pa", "924.2007", 27.5),
        ("Rebotes + asistencias", "ra", "924.2008", 10.5),
        ("Robos", "steals", "924.2009", 0.5),
        ("Tapones", "blocks", "924.2010", 0.5),
    ]
    cards = [
        {
            "urn": f"ppb:tbd:card:expandableMarket:{mid}|0|false|false|true|0||",
            "title": f"Tyler Herro - {suf}",
        }
        for suf, _, mid, _ in suffix_cases
    ] + [
        # Player missing from verified sel_map -> must be skipped
        {
            "urn": "ppb:tbd:card:expandableMarket:924.2999|0|false|false|true|0||",
            "title": "Unknown Player - Puntos",
        }
    ]
    html_all = json.dumps(cards)
    prop_meta = _parse_betfair_nba_prop_cards(html_all, sel_map, "36418357")
    assert set(prop_meta.keys()) == {mid for _, _, mid, _ in suffix_cases}
    assert "924.2999" not in prop_meta

    bf = BetfairSportsbookScraper(AppConfig(), ScraperConfig(key="betfair_sportsbook"))
    start_dt = utcnow() + timedelta(hours=3)
    meta_by_id = {
        mid: (m_meta, "36418357", "Memphis Grizzlies", "Milwaukee Bucks", "NBA", start_dt, "basketball", "baloncesto")
        for mid, m_meta in prop_meta.items()
    }
    price_docs = [
        {
            "marketId": mid,
            "marketStatus": "OPEN",
            "inplay": False,
            "runnerDetails": [
                {
                    "selectionId": 26611574,
                    "handicap": line_val,
                    "runnerStatus": "ACTIVE",
                    "winRunnerOdds": {"decimalDisplayOdds": {"decimalOdds": 1.85}},
                },
                {
                    "selectionId": 26611575,
                    "handicap": line_val,
                    "runnerStatus": "ACTIVE",
                    "winRunnerOdds": {"decimalDisplayOdds": {"decimalOdds": 1.95}},
                },
            ],
        }
        for _, _, mid, line_val in suffix_cases
    ]
    records = bf._parse_prices(price_docs, meta_by_id, raw_ref="fixture_bf")
    assert len(records) == 20
    by_variant = {r.market_variant: r for r in records if r.selection.endswith("|OVER")}
    for _, variant, _, line_val in suffix_cases:
        rec = by_variant[variant]
        assert rec.market_type == N.MARKET_PLAYER_PROP
        assert rec.selection == "Tyler Herro|OVER"
        assert rec.market_line == str(line_val)
        assert rec.market_period == "ft"


def test_betfair_nba_props_cache_priority_verify_and_soft_403_cooldown(monkeypatch):
    class _FakeResp:
        def __init__(self, status_code: int, text: str):
            self.status_code = status_code
            self.text = text
            self.content = text.encode("utf-8")

    class _FakeSess:
        calls: list[str] = []
        mode = "ok"

        def __init__(self, **kwargs):
            pass

        def get(self, url: str, timeout: float = 15.0):
            _FakeSess.calls.append(url)
            if _FakeSess.mode == "403":
                return _FakeResp(403, "Forbidden")
            if "tab=jugador" in url:
                return _FakeResp(
                    200,
                    json.dumps(
                        {
                            "SportsbookMarket": [
                                {
                                    "marketId": "924.500",
                                    "name": "Tyler Herro - Puntos",
                                    "runners": [
                                        {"selectionId": 26611574, "resultType": "OVER"},
                                        {"selectionId": 26611575, "resultType": "UNDER"},
                                    ],
                                }
                            ]
                        }
                    ),
                )
            return _FakeResp(
                200,
                json.dumps(
                    [
                        {
                            "urn": "ppb:tbd:card:expandableMarket:924.5001|0|false|false|true|0||",
                            "title": "Tyler Herro - Puntos",
                        }
                    ]
                ),
            )

        def close(self):
            pass

    monkeypatch.setattr("scrapers.betfair_sportsbook.creq", type("M", (), {"Session": _FakeSess}))
    monkeypatch.setattr("scrapers.betfair_sportsbook.time.sleep", lambda s: None)

    bf = BetfairSportsbookScraper(
        AppConfig(),
        ScraperConfig(
            key="betfair_sportsbook",
            options={
                "include_nba_player_props": True,
                "max_player_prop_events": 4,
                "player_props_max_hours": 36,
                "player_props_cache_ttl_seconds": 1800,
                "request_delay_seconds": 0.0,
                "event_type_ids": [7522],
                "skip_other": True,
                "max_price_batches": 1,
                "price_batch_size": 2,
            },
        ),
    )

    now_iso = _now_iso(4.0)
    far_iso = _now_iso(40.0)
    facet_payload = {
        "attachments": {
            "competitions": {"10": {"name": "NBA"}},
            "events": {
                "36418357": {
                    "name": "Milwaukee Bucks @ Memphis Grizzlies",
                    "competitionId": 10,
                    "openDate": now_iso,
                },
                "36418399": {
                    "name": "Boston Celtics @ New York Knicks",
                    "competitionId": 10,
                    "openDate": far_iso,
                },
            },
            "sportsBookMarkets": {
                "924.1": {"eventId": "36418357", "marketType": "OVER/UNDER_POINTS", "marketName": "Total", "runners": [{"selectionId": 1, "runnerName": "Más de", "handicap": 220.5}, {"selectionId": 2, "runnerName": "Menos de", "handicap": 220.5}]},
                "924.2": {"eventId": "36418399", "marketType": "MONEY_LINE", "marketName": "Ganador", "runners": [{"selectionId": 3, "runnerName": "New York Knicks", "handicap": 0.0}, {"selectionId": 4, "runnerName": "Boston Celtics", "handicap": 0.0}]},
                "924.3": {"eventId": "36418357", "marketType": "TOTAL_CORNERS_9.5", "marketName": "Total", "runners": [{"selectionId": 5, "runnerName": "Más de", "handicap": 0.0}, {"selectionId": 6, "runnerName": "Menos de", "handicap": 0.0}]},
            },
        }
    }

    class _DummyClient:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

    seen_batches: list[list[str]] = []

    def fake_post_json(client, url, body, *, verification=False):
        if "search" in url:
            return facet_payload, "raw_facet"
        if not verification:
            seen_batches.append(list(body["marketIds"]))
        docs = []
        for mid in body["marketIds"]:
            if mid == "924.5001":
                docs.append(
                    {
                        "marketId": "924.5001",
                        "marketStatus": "OPEN",
                        "inplay": False,
                        "runnerDetails": [
                            {"selectionId": 26611574, "handicap": 21.5, "runnerStatus": "ACTIVE", "winRunnerOdds": {"decimalDisplayOdds": {"decimalOdds": 1.92}}},
                            {"selectionId": 26611575, "handicap": 21.5, "runnerStatus": "ACTIVE", "winRunnerOdds": {"decimalDisplayOdds": {"decimalOdds": 1.88}}},
                        ],
                    }
                )
            elif mid == "924.2":
                docs.append(
                    {
                        "marketId": "924.2",
                        "marketStatus": "OPEN",
                        "inplay": False,
                        "runnerDetails": [
                            {"selectionId": 3, "handicap": 0.0, "runnerStatus": "ACTIVE", "winRunnerOdds": {"decimalDisplayOdds": {"decimalOdds": 1.85}}},
                            {"selectionId": 4, "handicap": 0.0, "runnerStatus": "ACTIVE", "winRunnerOdds": {"decimalDisplayOdds": {"decimalOdds": 1.95}}},
                        ],
                    }
                )
        return docs, "raw_prices"

    monkeypatch.setattr("scrapers.betfair_sportsbook.new_httpx_client", lambda **kw: _DummyClient())
    monkeypatch.setattr(bf, "_post_json", fake_post_json)

    # 1st fetch populates cache; max_price_batches=1 & batch_size=3 -> 924.5001 (prio 2) beats 924.2 (40h, prio 3) and 924.3 (prio 4)
    recs1 = bf.fetch()
    assert len(_FakeSess.calls) == 2
    assert seen_batches and "924.5001" in seen_batches[0]
    assert "924.2" not in seen_batches[0] and "924.3" not in seen_batches[0]
    assert any(r.market_type == N.MARKET_PLAYER_PROP and r.market_variant == "points" for r in recs1)

    # 2nd fetch reuses 30-min cache -> 0 new HTML calls
    recs2 = bf.fetch()
    assert len(_FakeSess.calls) == 2
    assert any(r.market_type == N.MARKET_PLAYER_PROP for r in recs2)

    # fetch_event live verification works for cached NBA player prop
    verified = bf.fetch_event("36418357", market_id="924.5001")
    assert verified is not None and len(verified) == 2
    assert {r.selection for r in verified} == {"Tyler Herro|OVER", "Tyler Herro|UNDER"}

    # HTTP 403 on uncached event triggers soft cooldown without raising BlockedError
    bf._nba_prop_meta_cache.clear()
    _FakeSess.mode = "403"
    recs3 = bf.fetch()
    assert bf._web_html_cooldown_until > 0
    assert isinstance(recs3, list)


# ---------------------------------------------------------------------------
# 2. Winamax Props, 1H Basketball Fix, Deep Markets & Priority Detail Queue
# ---------------------------------------------------------------------------


def test_winamax_nba_milestones_soccer_props_basketball_1h_and_q1():
    wm = WinamaxScraper(AppConfig(), ScraperConfig(key="winamax", options={"skip_other": True}))
    t_now = 1797112800

    nba_state = {
        "sports": {"2": {"sportName": "Baloncesto"}},
        "categories": {"20": {"categoryName": "Estados Unidos"}},
        "tournaments": {"200": {"tournamentName": "NBA"}},
        "matches": {
            "5001": {
                "matchId": 5001,
                "sportId": 2,
                "categoryId": 20,
                "tournamentId": 200,
                "status": "PREMATCH",
                "matchStart": t_now,
                "competitor1Name": "Memphis Grizzlies",
                "competitor2Name": "Milwaukee Bucks",
                "bets": [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12],
            }
        },
        "bets": {
            "1": {"betId": 1, "marketId": 9060, "betTypeName": "Número de puntos del jugador (logros) - Tyler Herro", "specialBetValue": "total=19.5", "outcomes": [101]},
            "2": {"betId": 2, "marketId": 9070, "betTypeName": "Total de triples del jugador (logros) - Tyler Herro", "specialBetValue": "total=1.5", "outcomes": [102]},
            "3": {"betId": 3, "marketId": 9182, "betTypeName": "Número de robos del jugador (logros) - Ryan Rollins", "specialBetValue": "total=0.5", "outcomes": [103]},
            "4": {"betId": 4, "marketId": 66, "betTypeName": "1ª mitad - Hándicap de puntos (handicap)", "specialBetValue": "handicap=-4.5", "outcomes": [104, 105]},
            "5": {"betId": 5, "marketId": 68, "betTypeName": "1ª mitad - Número total de puntos", "specialBetValue": "total=110.5", "outcomes": [106, 107]},
            "6": {"betId": 6, "marketId": 69, "betTypeName": "1ª mitad - Número total de puntos por Memphis Grizzlies", "specialBetValue": "total=56.5", "outcomes": [108, 109]},
            "7": {"betId": 7, "marketId": 70, "betTypeName": "1ª mitad - Número total de puntos por Milwaukee Bucks", "specialBetValue": "total=53.5", "outcomes": [110, 111]},
            "8": {"betId": 8, "marketId": 9127, "betTypeName": "Total de triples anotados", "specialBetValue": "total=29.5", "outcomes": [112, 113]},
            "9": {"betId": 9, "marketId": 236, "betTypeName": "1er cuarto - Número total de puntos", "specialBetValue": "quarternr=1|total=55.5", "outcomes": [114, 115]},
            "10": {"betId": 10, "marketId": 302, "betTypeName": "1er cuarto - Ganador sin empate", "outcomes": [116, 117]},
            "11": {"betId": 11, "marketId": 303, "betTypeName": "1er cuarto - Hándicap de puntos (handicap)", "specialBetValue": "quarternr=1|handicap=-2.5", "outcomes": [118, 119]},
            "12": {"betId": 12, "marketId": 9057, "betTypeName": "Doble posibilidad anotadores - T. Herro o C. Coward", "specialBetValue": "total=14.5", "outcomes": [120]},
        },
        "outcomes": {
            "101": {"label": "Más de 19,5"},
            "102": {"label": "Más de 1,5"},
            "103": {"label": "Más de 0,5"},
            "104": {"label": "Memphis Grizzlies -4.5"},
            "105": {"label": "Milwaukee Bucks +4.5"},
            "106": {"label": "Más de 110,5"},
            "107": {"label": "Menos de 110,5"},
            "108": {"label": "Más de 56,5"},
            "109": {"label": "Menos de 56,5"},
            "110": {"label": "Más de 53,5"},
            "111": {"label": "Menos de 53,5"},
            "112": {"label": "Más de 29,5"},
            "113": {"label": "Menos de 29,5"},
            "114": {"label": "Más de 55,5"},
            "115": {"label": "Menos de 55,5"},
            "116": {"label": "Memphis Grizzlies", "code": "1"},
            "117": {"label": "Milwaukee Bucks", "code": "2"},
            "118": {"label": "Memphis Grizzlies -2.5"},
            "119": {"label": "Milwaukee Bucks +2.5"},
            "120": {"label": "Más de 14,5"},
        },
        "odds": {str(k): 1.9 for k in range(101, 121)},
    }
    nba_recs = wm.parse_match_markets(nba_state, match_id="5001")
    nba_by_mid = {(r.market_id, r.selection): r for r in nba_recs}

    assert nba_by_mid[("1", "Tyler Herro|OVER")].market_type == N.MARKET_PLAYER_PROP
    assert nba_by_mid[("1", "Tyler Herro|OVER")].market_variant == "points"
    assert nba_by_mid[("1", "Tyler Herro|OVER")].market_line == "19.5"
    assert nba_by_mid[("2", "Tyler Herro|OVER")].market_variant == "threes"
    assert nba_by_mid[("3", "Ryan Rollins|OVER")].market_variant == "steals"

    # Bug fix: 1h basketball must emit "points"/"points_home"/"points_away", never "goals"/"asian_goals"
    assert nba_by_mid[("4", N.SEL_HOME)].market_type == N.MARKET_HANDICAP
    assert nba_by_mid[("4", N.SEL_HOME)].market_period == "1h"
    assert nba_by_mid[("4", N.SEL_HOME)].market_variant == "points"
    assert nba_by_mid[("5", N.SEL_OVER)].market_variant == "points"
    assert nba_by_mid[("6", N.SEL_OVER)].market_variant == "points_home"
    assert nba_by_mid[("7", N.SEL_OVER)].market_variant == "points_away"

    # Team triples & 1st quarter (q1)
    assert nba_by_mid[("8", N.SEL_OVER)].market_variant == "threes"
    assert nba_by_mid[("9", N.SEL_OVER)].market_period == "q1"
    assert nba_by_mid[("9", N.SEL_OVER)].market_variant == "points"
    assert nba_by_mid[("10", N.SEL_HOME)].market_type == N.MARKET_MONEYLINE
    assert nba_by_mid[("10", N.SEL_HOME)].market_period == "q1"
    assert nba_by_mid[("10", N.SEL_HOME)].market_variant == "dnb"
    assert nba_by_mid[("11", N.SEL_HOME)].market_period == "q1"
    assert nba_by_mid[("11", N.SEL_HOME)].market_variant == "points"

    # Guard: 9057 must NEVER be emitted as DOUBLE_CHANCE in basketball
    assert all(r.market_type != N.MARKET_DOUBLE_CHANCE for r in nba_recs)

    soccer_state = {
        "sports": {"1": {"sportName": "Fútbol"}},
        "categories": {"10": {"categoryName": "España"}},
        "tournaments": {"100": {"tournamentName": "LaLiga"}},
        "matches": {
            "6001": {
                "matchId": 6001,
                "sportId": 1,
                "categoryId": 10,
                "tournamentId": 100,
                "status": "PREMATCH",
                "matchStart": t_now,
                "competitor1Name": "Málaga",
                "competitor2Name": "FC Barcelona",
                "bets": [1, 2, 3, 4, 5, 6, 7],
            }
        },
        "bets": {
            "1": {"betId": 1, "marketId": 1677, "betTypeName": "Realiza 1 o más remates", "specialBetValue": "count=1", "outcomes": [201, 202]},
            "2": {"betId": 2, "marketId": 1678, "betTypeName": "Realiza 2 o más remates a puerta", "specialBetValue": "count=2", "outcomes": [203]},
            "3": {"betId": 3, "marketId": 40, "betTypeName": "Goleador", "specialBetValue": "type=prematch", "outcomes": [204]},
            "4": {"betId": 4, "marketId": 1680, "betTypeName": "El jugador recibe una o más tarjetas", "outcomes": [205]},
            "5": {"betId": 5, "marketId": 9226, "betTypeName": "Número de tiros a puerta", "specialBetValue": "total=8.5", "outcomes": [206, 207]},
            "6": {"betId": 6, "marketId": 9428, "betTypeName": "Número de fueras de juego", "specialBetValue": "total=4.5", "outcomes": [208, 209]},
            "7": {"betId": 7, "marketId": 9434, "betTypeName": "Número de faltas cometidas por FC Barcelona", "specialBetValue": "total=9.5", "outcomes": [210, 211]},
        },
        "outcomes": {
            "201": {"label": "Raphinha"},
            "202": {"label": "Ninguno"},
            "203": {"label": "Raphinha"},
            "204": {"label": "Raphinha"},
            "205": {"label": "Adam Aznou"},
            "206": {"label": "Más de 8,5"},
            "207": {"label": "Menos de 8,5"},
            "208": {"label": "Más de 4,5"},
            "209": {"label": "Menos de 4,5"},
            "210": {"label": "Más de 9,5"},
            "211": {"label": "Menos de 9,5"},
        },
        "odds": {str(k): 1.95 for k in range(201, 212)},
    }
    soc_recs = wm.parse_match_markets(soccer_state, match_id="6001")
    soc_by_mid = {(r.market_id, r.selection): r for r in soc_recs}
    assert ("1", "Raphinha|OVER") in soc_by_mid
    assert soc_by_mid[("1", "Raphinha|OVER")].market_variant == "shots"
    assert soc_by_mid[("1", "Raphinha|OVER")].market_line == "0.5"
    assert all("Ninguno" not in r.selection for r in soc_recs if r.market_type == N.MARKET_PLAYER_PROP)
    assert soc_by_mid[("1", "Ninguno")].market_type == N.MARKET_OTHER
    assert soc_by_mid[("2", "Raphinha|OVER")].market_variant == "shots_on_target"
    assert soc_by_mid[("2", "Raphinha|OVER")].market_line == "1.5"
    assert soc_by_mid[("3", "Raphinha|OVER")].market_variant == "goals"
    assert soc_by_mid[("3", "Raphinha|OVER")].market_line == "0.5"
    assert soc_by_mid[("4", "Adam Aznou|OVER")].market_variant == "cards"
    assert soc_by_mid[("5", N.SEL_OVER)].market_variant == "shots_on_target"
    assert soc_by_mid[("6", N.SEL_OVER)].market_variant == "offsides"
    assert soc_by_mid[("7", N.SEL_OVER)].market_variant == "fouls_away"


def test_winamax_priority_detail_queue_keeps_nba_and_laliga_first_without_duplicates():
    rel_q = f"data/tmp/winamax-prio-test-{uuid.uuid4().hex}.json"
    wm = WinamaxScraper(
        AppConfig(),
        ScraperConfig(
            key="winamax",
            options={
                "detail_queue_path": rel_q,
                "priority_competitions": ["nba", "laliga"],
                "priority_slots": 2,
                "priority_max_hours": 30,
            },
        ),
    )
    try:
        soon = utcnow() + timedelta(hours=3)
        recs = [
            OddsRecord("winamax", "soccer", N.MARKET_1X2, N.SEL_HOME, 2.0, OddsStatus.ACTIVE, event_id=f"minor_{i}", competition="Chile - Tercera", start_time_utc=soon, phase=Phase.PREMATCH, market_period="ft", participants=("A", "B"))
            for i in range(5)
        ] + [
            OddsRecord("winamax", "soccer", N.MARKET_1X2, N.SEL_HOME, 2.0, OddsStatus.ACTIVE, event_id="laliga_1", competition="España - LaLiga EA Sports", start_time_utc=soon + timedelta(hours=1), phase=Phase.PREMATCH, market_period="ft", participants=("Betis", "Racing")),
            OddsRecord("winamax", "basketball", N.MARKET_MONEYLINE, N.SEL_HOME, 1.9, OddsStatus.ACTIVE, event_id="nba_1", competition="Estados Unidos - NBA", start_time_utc=soon + timedelta(hours=2), phase=Phase.PREMATCH, market_period="ft", participants=("Grizzlies", "Bucks")),
        ]
        selected, checkpoints = wm._select_detail_events(recs, 4)
        assert selected[:2] == ["nba_1", "laliga_1"]
        assert len(selected) == 4
        assert len(set(selected)) == 4
        assert len(checkpoints) == len(selected)
    finally:
        wm._detail_queue_path.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# 3. PAF & Jokerbet Deep Markets + Priority Detail Queues
# ---------------------------------------------------------------------------


def test_paf_card_prop_q1_offsides_fouls_basketball_assists_and_detail_priority(monkeypatch):
    def classify(crit_en, bt_id, sel_type, line_val, *, sport="football", participant="Raphinha", home="Málaga", away="FC Barcelona"):
        offer = {"id": 99, "betOfferType": {"id": bt_id}, "criterion": {"englishLabel": crit_en}}
        out = {"type": sel_type, "line": line_val, "participant": participant}
        return _classify_kambi_offer(offer, out, sport=sport, participants=(home, away))

    assert classify("To Get a Card", 127, "OT_YES", 1000) == (N.MARKET_PLAYER_PROP, "Raphinha|OVER", "ft", "0.5", "cards")
    assert classify("Points Scored by the Player - Quarter 1", 127, "OT_OVER", 5500, sport="basketball", participant="Tyler Herro") == (N.MARKET_PLAYER_PROP, "Tyler Herro|OVER", "q1", "5.5", "points")
    assert classify("Total Offsides (Settled using Opta data)", 6, "OT_OVER", 4500, participant=None) == (N.MARKET_OVER_UNDER, N.SEL_OVER, "ft", "4.5", "offsides")
    assert classify("Total Fouls conceded by FC Barcelona (Settled using Opta data)", 6, "OT_UNDER", 11500, participant=None) == (N.MARKET_OVER_UNDER, N.SEL_UNDER, "ft", "11.5", "fouls_away")
    assert classify("Total Match Assists - Including Overtime", 6, "OT_OVER", 51500, sport="basketball", participant=None, home="Memphis Grizzlies", away="Milwaukee Bucks") == (N.MARKET_OVER_UNDER, N.SEL_OVER, "ft", "51.5", "assists")
    assert classify("Memphis Grizzlies Assists - Including Overtime", 6, "OT_UNDER", 26500, sport="basketball", participant=None, home="Memphis Grizzlies", away="Milwaukee Bucks") == (N.MARKET_OVER_UNDER, N.SEL_UNDER, "ft", "26.5", "assists_home")

    # Priority ordering: NBA beats earlier minor soccer
    paf = PafScraper(AppConfig(), ScraperConfig(key="paf", options={"fetch_event_details": True, "max_event_details": 1, "workers": 1, "sports": ["football", "basketball"], "include_live": False}))
    monkeypatch.setattr(paf, "_get_http", lambda: None)
    soon = (utcnow() + timedelta(hours=3)).isoformat()
    earlier = (utcnow() + timedelta(hours=1)).isoformat()
    fetched_details: list[str] = []

    def fake_http(path, *, params=None):
        if path == "/group.json":
            return {"group": {"groups": [{"termKey": "football", "eventCount": 1}, {"termKey": "basketball", "eventCount": 1}]}}, "r0"
        if "/listView/football/" in path:
            return {"events": [{"event": {"id": 111, "name": "Minor A - Minor B", "sport": "FOOTBALL", "group": "Segunda RFEF", "state": "NOT_STARTED", "start": earlier}, "betOffers": []}]}, "rf"
        if "/listView/basketball/" in path:
            return {"events": [{"event": {"id": 222, "name": "Bucks - Grizzlies", "sport": "BASKETBALL", "group": "NBA", "state": "NOT_STARTED", "start": soon}, "betOffers": []}]}, "rb"
        fetched_details.append(path)
        return {"events": [], "betOffers": []}, "rd"

    monkeypatch.setattr(paf, "_http_json", fake_http)
    paf._fetch_kambi_live()
    assert fetched_details == ["/betoffer/event/222.json"]


def test_jokerbet_steals_blocks_q1_and_detail_priority(monkeypatch):
    jb = JokerbetScraper(AppConfig(), ScraperConfig(key="jokerbet", options={"max_event_details": 1, "detail_workers": 1, "include_live": False}))
    det_payload = {
        "id": 18349028,
        "sport": {"id": 67, "name": "Baloncesto"},
        "category": {"id": 1, "name": "USA"},
        "champ": {"id": 2980, "name": "NBA"},
        "competitors": [{"name": "Memphis Grizzlies"}, {"name": "Milwaukee Bucks"}],
        "startDate": _now_iso(4.0),
        "markets": [
            {"id": 10, "typeId": 2268, "name": "Total de robos (incl. prórroga)", "oddIds": [1001, 1002]},
            {"id": 11, "typeId": 2274, "name": "Total de bloques MIL Bucks", "oddIds": [1003, 1004]},
            {"id": 12, "typeId": 236, "name": "Primer Cuarto - Totales", "oddIds": [1005, 1006]},
            {"id": 13, "typeId": 302, "name": "Primer cuarto - DNB", "oddIds": [1007, 1008]},
            {"id": 14, "typeId": 303, "name": "1° cuarto - Hándicap", "oddIds": [1009, 1010]},
            {"id": 15, "typeId": 304, "name": "Primer cuarto - Par/Impar", "oddIds": [1011, 1012]},
        ],
        "odds": [
            {"id": 1001, "typeId": 12, "name": "Más de 16.5", "sv": "16.5|nba", "price": 1.9, "oddStatus": 0},
            {"id": 1002, "typeId": 13, "name": "Menos de 16.5", "sv": "16.5|nba", "price": 1.9, "oddStatus": 0},
            {"id": 1003, "typeId": 12, "name": "Más de 4.5", "sv": "4.5|nba", "price": 1.9, "oddStatus": 0},
            {"id": 1004, "typeId": 13, "name": "Menos de 4.5", "sv": "4.5|nba", "price": 1.9, "oddStatus": 0},
            {"id": 1005, "typeId": 12, "name": "Más de 55.5", "sv": "55.5", "price": 1.9, "oddStatus": 0},
            {"id": 1006, "typeId": 13, "name": "Menos de 55.5", "sv": "55.5", "price": 1.9, "oddStatus": 0},
            {"id": 1007, "typeId": 1, "name": "Memphis Grizzlies", "price": 1.6, "oddStatus": 0},
            {"id": 1008, "typeId": 3, "name": "Milwaukee Bucks", "price": 2.3, "oddStatus": 0},
            {"id": 1009, "typeId": 1714, "name": "Memphis Grizzlies (-2.5)", "sv": "-2.5", "price": 1.9, "oddStatus": 0},
            {"id": 1010, "typeId": 1715, "name": "Milwaukee Bucks (+2.5)", "sv": "-2.5", "price": 1.9, "oddStatus": 0},
            {"id": 1011, "typeId": 70, "name": "Impar", "price": 1.9, "oddStatus": 0},
            {"id": 1012, "typeId": 72, "name": "Par", "price": 1.9, "oddStatus": 0},
        ],
    }
    recs = jb.parse_event_details(det_payload, raw_ref="jb_fix")
    by_sel = {(r.market_type, r.market_period, r.market_variant, r.selection): r for r in recs}
    assert by_sel[(N.MARKET_OVER_UNDER, "ft", "steals", N.SEL_OVER)].market_line == "16.5"
    assert by_sel[(N.MARKET_OVER_UNDER, "ft", "blocks_away", N.SEL_OVER)].market_line == "4.5"
    assert by_sel[(N.MARKET_OVER_UNDER, "q1", "points", N.SEL_OVER)].market_line == "55.5"
    assert by_sel[(N.MARKET_MONEYLINE, "q1", "dnb", N.SEL_HOME)].decimal_odds == 1.6
    assert by_sel[(N.MARKET_HANDICAP, "q1", "points", N.SEL_HOME)].market_line == "-2.5"
    assert by_sel[(N.MARKET_ODD_EVEN, "q1", "points", "ODD")].decimal_odds == 1.9

    # Priority ordering in fetch(): NBA event fetched ahead of default-order soccer event
    jb._event_meta = {
        111: ("soccer", "chile - tercera", utcnow() + timedelta(hours=1)),
        222: ("basketball", "usa - nba", utcnow() + timedelta(hours=4)),
    }
    monkeypatch.setattr(jb, "discover_events", lambda: ({111: Phase.PREMATCH, 222: Phase.PREMATCH}, []))
    seen_eids: list[int] = []

    def fake_det(eid: int, phase: Phase):
        seen_eids.append(eid)
        return []

    monkeypatch.setattr(jb, "_fetch_one_event_details", fake_det)
    jb.fetch()
    assert seen_eids == [222]


# ---------------------------------------------------------------------------
# 4. Cross-Bookmaker Matching Tests
# ---------------------------------------------------------------------------


def test_cross_bookmaker_arbitrage_across_new_props_and_deep_markets():
    now = utcnow()
    # Check Bet365 milestone prop produces canonical PLAYER_PROP Over record too
    b365 = Bet365Scraper(AppConfig(), ScraperConfig(key="bet365"))
    b365_cls = b365._classify_quote(
        {"group_id": "181446", "line": "Tyler Herro", "side": "22", "label": "22+"},
        "basketball",
        "Memphis Grizzlies",
        "Milwaukee Bucks",
    )
    assert b365_cls[:5] == (N.MARKET_PLAYER_PROP, "Tyler Herro|OVER", "ft", "21.5", "points")

    recs = [
        # 1) Betfair + Winamax NBA Player Prop Points
        _rec("betfair_sportsbook", "basketball", N.MARKET_PLAYER_PROP, "Tyler Herro|OVER", 2.20, line="21.5", variant="points", cap=now),
        _rec("betfair_sportsbook", "basketball", N.MARKET_PLAYER_PROP, "Tyler Herro|UNDER", 1.75, line="21.5", variant="points", cap=now),
        _rec("winamax", "basketball", N.MARKET_PLAYER_PROP, "Tyler Herro|OVER", 1.80, line="21.5", variant="points", cap=now),
        _rec("winamax", "basketball", N.MARKET_PLAYER_PROP, "Tyler Herro|UNDER", 2.15, line="21.5", variant="points", cap=now),
        # 2) Betfair + PAF NBA Player Prop Steals
        _rec("betfair_sportsbook", "basketball", N.MARKET_PLAYER_PROP, "Ryan Rollins|OVER", 2.10, line="0.5", variant="steals", cap=now),
        _rec("betfair_sportsbook", "basketball", N.MARKET_PLAYER_PROP, "Ryan Rollins|UNDER", 1.70, line="0.5", variant="steals", cap=now),
        _rec("paf", "basketball", N.MARKET_PLAYER_PROP, "Ryan Rollins|OVER", 1.75, line="0.5", variant="steals", cap=now),
        _rec("paf", "basketball", N.MARKET_PLAYER_PROP, "Ryan Rollins|UNDER", 2.15, line="0.5", variant="steals", cap=now),
        # 3) Bet365 milestone OVER + Betfair UNDER NBA Player Prop
        _rec("bet365", "basketball", N.MARKET_PLAYER_PROP, "Zach Edey|OVER", 2.10, line="9.5", variant="rebounds", cap=now),
        _rec("betfair_sportsbook", "basketball", N.MARKET_PLAYER_PROP, "Zach Edey|OVER", 1.70, line="9.5", variant="rebounds", cap=now),
        _rec("betfair_sportsbook", "basketball", N.MARKET_PLAYER_PROP, "Zach Edey|UNDER", 2.15, line="9.5", variant="rebounds", cap=now),
        # 4) Winamax milestone OVER + PAF UNDER NBA Player Prop
        _rec("winamax", "basketball", N.MARKET_PLAYER_PROP, "Cam Spencer|OVER", 2.12, line="1.5", variant="threes", cap=now),
        _rec("paf", "basketball", N.MARKET_PLAYER_PROP, "Cam Spencer|OVER", 1.72, line="1.5", variant="threes", cap=now),
        _rec("paf", "basketball", N.MARKET_PLAYER_PROP, "Cam Spencer|UNDER", 2.18, line="1.5", variant="threes", cap=now),
        # 5) Winamax + PAF Football shots_on_target
        _rec("winamax", "soccer", N.MARKET_OVER_UNDER, N.SEL_OVER, 2.10, home="Málaga", away="FC Barcelona", line="8.5", variant="shots_on_target", cap=now),
        _rec("winamax", "soccer", N.MARKET_OVER_UNDER, N.SEL_UNDER, 1.72, home="Málaga", away="FC Barcelona", line="8.5", variant="shots_on_target", cap=now),
        _rec("paf", "soccer", N.MARKET_OVER_UNDER, N.SEL_OVER, 1.75, home="Málaga", away="FC Barcelona", line="8.5", variant="shots_on_target", cap=now),
        _rec("paf", "soccer", N.MARKET_OVER_UNDER, N.SEL_UNDER, 2.12, home="Málaga", away="FC Barcelona", line="8.5", variant="shots_on_target", cap=now),
        # 6) Winamax + Jokerbet Football offsides, NBA threes, NBA q1
        _rec("winamax", "soccer", N.MARKET_OVER_UNDER, N.SEL_OVER, 2.15, home="Málaga", away="FC Barcelona", line="4.5", variant="offsides", cap=now),
        _rec("winamax", "soccer", N.MARKET_OVER_UNDER, N.SEL_UNDER, 1.70, home="Málaga", away="FC Barcelona", line="4.5", variant="offsides", cap=now),
        _rec("jokerbet", "soccer", N.MARKET_OVER_UNDER, N.SEL_OVER, 1.72, home="Málaga", away="FC Barcelona", line="4.5", variant="offsides", cap=now),
        _rec("jokerbet", "soccer", N.MARKET_OVER_UNDER, N.SEL_UNDER, 2.10, home="Málaga", away="FC Barcelona", line="4.5", variant="offsides", cap=now),
        _rec("winamax", "basketball", N.MARKET_OVER_UNDER, N.SEL_OVER, 2.10, line="29.5", variant="threes", cap=now),
        _rec("winamax", "basketball", N.MARKET_OVER_UNDER, N.SEL_UNDER, 1.72, line="29.5", variant="threes", cap=now),
        _rec("jokerbet", "basketball", N.MARKET_OVER_UNDER, N.SEL_OVER, 1.75, line="29.5", variant="threes", cap=now),
        _rec("jokerbet", "basketball", N.MARKET_OVER_UNDER, N.SEL_UNDER, 2.12, line="29.5", variant="threes", cap=now),
        _rec("winamax", "basketball", N.MARKET_OVER_UNDER, N.SEL_OVER, 2.08, period="q1", line="55.5", variant="points", cap=now),
        _rec("winamax", "basketball", N.MARKET_OVER_UNDER, N.SEL_UNDER, 1.74, period="q1", line="55.5", variant="points", cap=now),
        _rec("jokerbet", "basketball", N.MARKET_OVER_UNDER, N.SEL_OVER, 1.75, period="q1", line="55.5", variant="points", cap=now),
        _rec("jokerbet", "basketball", N.MARKET_OVER_UNDER, N.SEL_UNDER, 2.10, period="q1", line="55.5", variant="points", cap=now),
        # 7) Winamax + PAF NBA 1h points
        _rec("winamax", "basketball", N.MARKET_OVER_UNDER, N.SEL_OVER, 2.10, period="1h", line="110.5", variant="points", cap=now),
        _rec("winamax", "basketball", N.MARKET_OVER_UNDER, N.SEL_UNDER, 1.72, period="1h", line="110.5", variant="points", cap=now),
        _rec("paf", "basketball", N.MARKET_OVER_UNDER, N.SEL_OVER, 1.75, period="1h", line="110.5", variant="points", cap=now),
        _rec("paf", "basketball", N.MARKET_OVER_UNDER, N.SEL_UNDER, 2.12, period="1h", line="110.5", variant="points", cap=now),
    ]

    opps = find_arbitrage_opportunities(recs, min_roi=0.5, now_utc=now)
    keys = {o.market_key for o in opps}
    assert {
        "PLAYER_PROP:points:ft:21.5|Tyler Herro",
        "PLAYER_PROP:steals:ft:0.5|Ryan Rollins",
        "PLAYER_PROP:rebounds:ft:9.5|Zach Edey",
        "PLAYER_PROP:threes:ft:1.5|Cam Spencer",
        "OVER_UNDER:shots_on_target:ft:8.5",
        "OVER_UNDER:offsides:ft:4.5",
        "OVER_UNDER:threes:ft:29.5",
        "OVER_UNDER:points:q1:55.5",
        "OVER_UNDER:points:1h:110.5",
    } <= keys


def test_default_config_exposes_betfair_props_and_winamax_priority():
    cfg = load_config()
    bf_opts = cfg.scrapers["betfair_sportsbook"].options
    assert bf_opts["include_nba_player_props"] is True
    assert bf_opts["max_player_prop_events"] == 8
    assert bf_opts["player_props_max_hours"] == 36
    assert bf_opts["player_props_cache_ttl_seconds"] == 1800
    assert bf_opts["max_price_batches"] == 24

    wm_opts = cfg.scrapers["winamax"].options
    assert "nba" in wm_opts["priority_competitions"]
    assert wm_opts["priority_slots"] == 16
