"""Tests de regressió per col·lisions d'equips/mercats a PAF i Winamax."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from core import normalizer as N
from core.config import AppConfig, ScraperConfig
from core.schemas import OddsRecord, OddsStatus, Phase
from engine.matcher import find_arbitrage_opportunities
from scrapers.paf import MARKET_OTHER, PafScraper, _classify_kambi_offer
from scrapers.winamax import WinamaxScraper

NOW = datetime(2026, 12, 13, 18, 0, tzinfo=timezone.utc)


def _rec(
    bookmaker: str,
    sport: str,
    market_type: str,
    selection: str,
    odd: float,
    *,
    home: str = "Napoli",
    away: str = "AC Milan",
    line: str | None = None,
    variant: str | None = None,
    period: str = "ft",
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
        competition="Serie A",
        participants=(home, away),
        start_time_utc=NOW + timedelta(hours=3),
        phase=Phase.PREMATCH,
        market_period=period,
        market_line=line,
        market_variant=variant,
        captured_at=NOW,
    )


def test_paf_napoli_cards_team_aliases_and_no_false_positive():
    paf = PafScraper(AppConfig(), ScraperConfig(key="paf"))
    event = {
        "id": 1027911639,
        "sport": "FOOTBALL",
        "group": "Serie A",
        "homeName": "Nápoles",
        "awayName": "AC Milán",
        "englishName": "Napoli - AC Milan",
        "nameDelimiter": "-",
        "start": (NOW + timedelta(hours=3)).isoformat(),
        "state": "NOT_STARTED",
        "participants": [
            {"name": "AC Milán", "englishName": "AC Milan", "home": False},
            {"name": "Nápoles", "englishName": "Napoli", "home": True},
        ],
    }
    offers = [
        {
            "id": 1001,
            "betOfferType": {"id": 6},
            "criterion": {"englishLabel": "Total Cards"},
            "open": True,
            "outcomes": [
                {"id": 11, "type": "OT_OVER", "line": 2500, "odds": 1380, "status": "OPEN"},
                {"id": 12, "type": "OT_UNDER", "line": 2500, "odds": 2700, "status": "OPEN"},
            ],
        },
        {
            "id": 1002,
            "betOfferType": {"id": 6},
            "criterion": {"englishLabel": "Total Cards - Napoli"},
            "open": True,
            "outcomes": [
                {"id": 21, "type": "OT_OVER", "line": 2500, "odds": 3700, "status": "OPEN"},
                {"id": 22, "type": "OT_UNDER", "line": 2500, "odds": 1220, "status": "OPEN"},
            ],
        },
        {
            "id": 1003,
            "betOfferType": {"id": 6},
            "criterion": {"englishLabel": "Total Cards - AC Milan"},
            "open": True,
            "outcomes": [
                {"id": 31, "type": "OT_OVER", "line": 2500, "odds": 2630, "status": "OPEN"},
                {"id": 32, "type": "OT_UNDER", "line": 2500, "odds": 1410, "status": "OPEN"},
            ],
        },
        {
            "id": 1004,
            "betOfferType": {"id": 6},
            "criterion": {"englishLabel": "Total Corners by Napoli"},
            "open": True,
            "outcomes": [
                {"id": 41, "type": "OT_OVER", "line": 5500, "odds": 2140, "status": "OPEN"},
                {"id": 42, "type": "OT_UNDER", "line": 5500, "odds": 1610, "status": "OPEN"},
            ],
        },
    ]
    paf_recs = list(paf._records(event, offers, Phase.PREMATCH, NOW, "ref_napoli"))
    by_sel_id = {r.selection_id: r for r in paf_recs}

    assert (by_sel_id["11"].market_type, by_sel_id["11"].market_period, by_sel_id["11"].market_line, by_sel_id["11"].market_variant) == (
        N.MARKET_OVER_UNDER, "ft", "2.5", "cards"
    )
    assert (by_sel_id["21"].market_type, by_sel_id["21"].market_period, by_sel_id["21"].market_line, by_sel_id["21"].market_variant) == (
        N.MARKET_OVER_UNDER, "ft", "2.5", "cards_home"
    )
    assert (by_sel_id["31"].market_type, by_sel_id["31"].market_period, by_sel_id["31"].market_line, by_sel_id["31"].market_variant) == (
        N.MARKET_OVER_UNDER, "ft", "2.5", "cards_away"
    )
    assert (by_sel_id["41"].market_type, by_sel_id["41"].market_period, by_sel_id["41"].market_line, by_sel_id["41"].market_variant) == (
        N.MARKET_OVER_UNDER, "ft", "5.5", "corners_home"
    )

    bf_recs = [
        _rec("betfair_sportsbook", "soccer", N.MARKET_OVER_UNDER, N.SEL_OVER, 1.35, home="Napoli", away="AC Milan", line="2.5", variant="cards"),
        _rec("betfair_sportsbook", "soccer", N.MARKET_OVER_UNDER, N.SEL_UNDER, 3.10, home="Napoli", away="AC Milan", line="2.5", variant="cards"),
    ]
    opps = find_arbitrage_opportunities(paf_recs + bf_recs, min_roi=0.0, now_utc=NOW)
    assert opps == []


def test_paf_fail_closed_guards_and_localized_handball_aliases():
    unknown_team = _classify_kambi_offer(
        {"id": 5001, "betOfferType": {"id": 6}, "criterion": {"englishLabel": "Total Cards - Unknown Club"}},
        {"id": 1, "type": "OT_OVER", "line": 2500},
        sport="football",
        participants=("Nápoles", "AC Milán"),
    )
    assert unknown_team[0] == MARKET_OTHER

    tennis_game_pts = _classify_kambi_offer(
        {"id": 5002, "betOfferType": {"id": 6}, "criterion": {"englishLabel": "Total Points - Set 4, Game 1"}},
        {"id": 2, "type": "OT_OVER", "line": 5500},
        sport="tennis",
        participants=("Player A", "Player B"),
    )
    assert tennis_game_pts[0] == MARKET_OTHER

    sog_match = _classify_kambi_offer(
        {"id": 5003, "betOfferType": {"id": 6}, "criterion": {"englishLabel": "Total Shots on Goal - Including Overtime"}},
        {"id": 3, "type": "OT_OVER", "line": 60500},
        sport="ice_hockey",
        participants=("Toronto Maple Leafs", "Anaheim Ducks"),
    )
    sog_team = _classify_kambi_offer(
        {"id": 5004, "betOfferType": {"id": 6}, "criterion": {"englishLabel": "Total Shots on Goal by Toronto Maple Leafs - Including Overtime"}},
        {"id": 4, "type": "OT_OVER", "line": 30500},
        sport="ice_hockey",
        participants=("Toronto Maple Leafs", "Anaheim Ducks"),
    )
    assert sog_match[0] == MARKET_OTHER
    assert sog_team[0] == MARKET_OTHER

    btts_2_goals = _classify_kambi_offer(
        {"id": 5005, "betOfferType": {"id": 18}, "criterion": {"englishLabel": "Both Teams To Score at least 2 goals - Regular Time"}},
        {"id": 5, "type": "OT_YES"},
        sport="ice_hockey",
        participants=("Carolina Hurricanes", "Boston Bruins"),
    )
    btts_reg = _classify_kambi_offer(
        {"id": 5006, "betOfferType": {"id": 18}, "criterion": {"englishLabel": "Both Teams To Score - Regular Time"}},
        {"id": 6, "type": "OT_YES"},
        sport="ice_hockey",
        participants=("Carolina Hurricanes", "Boston Bruins"),
    )
    assert btts_2_goals[0] == MARKET_OTHER
    assert btts_reg[:4] == (N.MARKET_BTTS, N.SEL_YES, "ft", None)

    paf = PafScraper(AppConfig(), ScraperConfig(key="paf"))
    hb_event = {
        "id": 1030155105,
        "sport": "HANDBALL",
        "group": "Championship (W)",
        "homeName": "Holanda (F)",
        "awayName": "Suecia (F)",
        "englishName": "Netherlands (W) - Sweden (W)",
        "nameDelimiter": "-",
        "start": (NOW + timedelta(hours=3)).isoformat(),
        "state": "NOT_STARTED",
    }
    hb_offers = [
        {
            "id": 6001,
            "betOfferType": {"id": 6},
            "criterion": {"englishLabel": "Total Goals by Netherlands (W) - 1st Half"},
            "open": True,
            "outcomes": [
                {"id": 61, "type": "OT_OVER", "line": 14500, "odds": 1850, "status": "OPEN"},
                {"id": 62, "type": "OT_UNDER", "line": 14500, "odds": 1850, "status": "OPEN"},
            ],
        }
    ]
    hb_recs = list(paf._records(hb_event, hb_offers, Phase.PREMATCH, NOW, "ref_hb"))
    assert hb_recs[0].market_type == N.MARKET_OVER_UNDER
    assert hb_recs[0].market_period == "1h"
    assert hb_recs[0].market_variant == "goals_home"


def test_winamax_odd_even_double_chance_and_basketball_dnb_collisions():
    wm = WinamaxScraper(AppConfig(), ScraperConfig(key="winamax"))
    t_now = int(NOW.timestamp())
    state = {
        "sports": {"1": {"sportName": "Fútbol"}, "2": {"sportName": "Baloncesto"}},
        "categories": {"10": {"categoryName": "Italia"}, "20": {"categoryName": "EEUU"}},
        "tournaments": {"100": {"tournamentName": "Serie A"}, "200": {"tournamentName": "NBA"}},
        "matches": {
            "7001": {
                "matchId": 7001,
                "sportId": 1,
                "categoryId": 10,
                "tournamentId": 100,
                "status": "PREMATCH",
                "matchStart": t_now,
                "competitor1Name": "Nápoles",
                "competitor2Name": "AC Milán",
                "bets": [101, 102, 103, 104, 105, 106, 107, 108],
            },
            "7002": {
                "matchId": 7002,
                "sportId": 2,
                "categoryId": 20,
                "tournamentId": 200,
                "status": "PREMATCH",
                "matchStart": t_now,
                "competitor1Name": "Chicago Bulls",
                "competitor2Name": "Houston Rockets",
                "bets": [201, 202],
            },
        },
        "bets": {
            "101": {"betId": 101, "marketId": 26, "betTypeName": "Total de goles - Par/Impar", "outcomes": [1, 2]},
            "102": {"betId": 102, "marketId": 27, "betTypeName": "Total de goles marcados por Nápoles - Par/Impar", "outcomes": [3, 4]},
            "103": {"betId": 103, "marketId": 28, "betTypeName": "Total de goles marcados por AC Milán - Par/Impar", "outcomes": [5, 6]},
            "104": {"betId": 104, "marketId": 10, "betTypeName": "Doble oportunidad", "outcomes": [7, 8, 9]},
            "105": {"betId": 105, "marketId": 63, "betTypeName": "1ª mitad - Doble oportunidad", "outcomes": [10, 11, 12]},
            "106": {"betId": 106, "marketId": 9006, "betTypeName": "Doble oportunidad goleador", "outcomes": [13, 14]},
            "107": {"betId": 107, "marketId": 9237, "betTypeName": "Doble oportunidad asistente", "outcomes": [15, 16]},
            "108": {"betId": 108, "marketId": 9238, "betTypeName": "Doble oportunidad jugador decisivo", "outcomes": [17, 18]},
            "201": {"betId": 201, "marketId": 11, "betTypeName": "Ganador sin empate", "outcomes": [19, 20]},
            "202": {"betId": 202, "marketId": 219, "betTypeName": "Ganador", "outcomes": [21, 22]},
        },
        "outcomes": {
            "1": {"label": "Impar"}, "2": {"label": "Par"},
            "3": {"label": "Impar"}, "4": {"label": "Par"},
            "5": {"label": "Impar"}, "6": {"label": "Par"},
            "7": {"label": "Nápoles o Empate"}, "8": {"label": "Nápoles o AC Milán"}, "9": {"label": "Empate o AC Milán"},
            "10": {"label": "Nápoles o Empate"}, "11": {"label": "Nápoles o AC Milán"}, "12": {"label": "Empate o AC Milán"},
            "13": {"label": "Jugador A o Jugador B"}, "14": {"label": "Jugador C o Jugador D"},
            "15": {"label": "Jugador A o Jugador B"}, "16": {"label": "Jugador C o Jugador D"},
            "17": {"label": "Jugador A o Jugador B"}, "18": {"label": "Jugador C o Jugador D"},
            "19": {"label": "Chicago Bulls", "code": "1"}, "20": {"label": "Houston Rockets", "code": "2"},
            "21": {"label": "Chicago Bulls", "code": "1"}, "22": {"label": "Houston Rockets", "code": "2"},
        },
        "odds": {str(i): 1.9 for i in range(1, 23)},
    }
    fb_recs = wm.parse_match_markets(state, match_id="7001")
    fb_by_bet = {r.market_id: r for r in fb_recs}
    assert (fb_by_bet["101"].market_type, fb_by_bet["101"].market_variant) == (N.MARKET_ODD_EVEN, "goals")
    assert (fb_by_bet["102"].market_type, fb_by_bet["102"].market_variant) == (N.MARKET_ODD_EVEN, "goals_home")
    assert (fb_by_bet["103"].market_type, fb_by_bet["103"].market_variant) == (N.MARKET_ODD_EVEN, "goals_away")
    assert (fb_by_bet["104"].market_type, fb_by_bet["104"].market_period) == (N.MARKET_DOUBLE_CHANCE, "ft")
    assert (fb_by_bet["105"].market_type, fb_by_bet["105"].market_period) == (N.MARKET_DOUBLE_CHANCE, "1h")
    assert fb_by_bet["106"].market_type == N.MARKET_OTHER
    assert fb_by_bet["107"].market_type == N.MARKET_OTHER
    assert fb_by_bet["108"].market_type == N.MARKET_OTHER

    bk_recs = wm.parse_match_markets(state, match_id="7002")
    bk_by_bet = {r.market_id: r for r in bk_recs}
    assert (bk_by_bet["201"].market_type, bk_by_bet["201"].market_variant) == (N.MARKET_MONEYLINE, "dnb")
    assert bk_by_bet["202"].market_type == N.MARKET_MONEYLINE
    assert bk_by_bet["202"].market_variant != "dnb"
