"""Tests offline del scraper Betway sobre una mostra real congelada.

Mostra: tests/fixtures/betway_laliga_rsc_20261125.html — retall literal de la
resposta real de la pàgina de grup de LaLiga de betway.es (25-11-2026): l'únic
fragment del flux RSC que conté `matchEmos` (22 esdeveniments, 110 mercats,
330 outcomes). Els valors esperats són els de la captura; si el format canvia,
cal congelar una mostra nova amb scripts/freeze_betway_fixture.py.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

import pytest

import scrapers.betway as betway_module
from core.config import AppConfig, ScraperConfig
from core.errors import BlockedError, NetworkError, ParseError, RateLimitedError, RequestTimeout
from core.http_client import FetchResult
from core.schemas import OddsStatus, Phase
from scrapers.betway import (BetwayScraper, MAIN_MARKET_CNAME, extract_rsc_chunks,
                             find_match_emos, _iso_to_utc)
from storage.database import Database

FIXTURES = Path(__file__).parent / "fixtures"
FIXTURE_HTML = (FIXTURES / "betway_laliga_rsc_20261125.html").read_text(encoding="utf-8")
LALIGA_URL = "https://betway.es/es/es/sports/grp/soccer/spain/la-liga"

# Partit de la mostra amb les cinc variants del 1X2 que ofereix la pàgina de grup.
RM_ALAVES = "17488240"
STRICT = {"HOME": 1.133, "DRAW": 9.0, "AWAY": 15.0}
PROMOS = {
    "win-draw-win-1up": {"HOME": 1.071, "DRAW": 9.0, "AWAY": 4.5},
    "win-draw-win-2up": {"HOME": 1.133, "DRAW": 9.0, "AWAY": 12.0},
    "win-draw-win-with-injury-time-protection": {"HOME": 1.133, "DRAW": 8.5, "AWAY": 13.0},
    "win-draw-win-2up-with-injury-time-protection": {"HOME": 1.111, "DRAW": 8.5, "AWAY": 12.0},
}


def _scraper(competitions: dict | None = None) -> BetwayScraper:
    app = AppConfig()
    app.http.max_attempts = 1          # els errors de transport no han d'esperar backoff
    cfg = ScraperConfig(key="betway",
                        competitions=competitions or {"soccer_laliga_es": {"url": LALIGA_URL}})
    return BetwayScraper(app, cfg)


def _serve(monkeypatch, text: str = FIXTURE_HTML, bytes_transferred: int = 928810,
           calls: list | None = None):
    """Substitueix el transport per una resposta fixa, sense tocar la xarxa."""
    def fake_fetch_text(session, url, *, timeout, headers=None):
        if calls is not None:
            calls.append(url)
        return FetchResult(url, status=200, text=text, bytes_transferred=bytes_transferred)
    monkeypatch.setattr(betway_module, "fetch_text", fake_fetch_text)


def _odds_by_selection(records, event_id):
    return {r.selection: r.decimal_odds for r in records if r.event_id == event_id}


class TestRscExtraction:
    def test_desescapa_el_fragment_amb_dades(self):
        # A l'HTML la cadena va escapada com a JavaScript; el parser l'ha de desescapar.
        assert '\\"matchEmos\\"' in FIXTURE_HTML and '"matchEmos"' not in FIXTURE_HTML
        chunks = extract_rsc_chunks(FIXTURE_HTML)
        assert len(chunks) == 1
        assert chunks[0].startswith("18:") and '"matchEmos":[' in chunks[0]

    def test_ignora_pushes_sense_text_i_continua(self):
        start = FIXTURE_HTML.index("<script>")
        end = FIXTURE_HTML.index("self.__next_f.push(")
        html = (FIXTURE_HTML[start:end] + "self.__next_f.push([0]);"
                + FIXTURE_HTML[end:FIXTURE_HTML.rindex("</script>")]
                + '<script>window.__next_f.push([1,"no es RSC"])</script>')
        assert len(extract_rsc_chunks(html)) == 1

    def test_bloc_trobat_a_la_mostra(self):
        data = find_match_emos(FIXTURE_HTML)
        assert (len(data["events"]), len(data["markets"]), len(data["outcomes"])) == (22, 110, 330)

    def test_resposta_200_sense_dades_es_error_de_parseig(self):
        # Un 200 no és una obtenció correcta: pàgina de bloqueig o format canviat.
        with pytest.raises(ParseError):
            find_match_emos("<html><title>Acceso denegado</title></html>")
        with pytest.raises(ParseError):
            find_match_emos("")

    def test_bloc_buit_no_es_error(self):
        html = '<script>self.__next_f.push([1,"3:[\\"$\\",\\"$L1\\",null,{\\"matchEmos\\":[]}]"])</script>'
        assert find_match_emos(html) == {}
        assert _scraper().parse_tournament(html, competition="c", url="u") == []


class TestTournamentParsing:
    @pytest.fixture
    def records(self):
        return _scraper().parse_tournament(FIXTURE_HTML, competition="soccer_laliga_es",
                                           url=LALIGA_URL)

    def test_un_1x2_complet_per_esdeveniment(self, records):
        by_event = defaultdict(set)
        for record in records:
            by_event[record.event_id].add(record.selection)
        assert len(records) == 66 and len(by_event) == 22
        assert all(selections == {"HOME", "DRAW", "AWAY"} for selections in by_event.values())

    def test_valors_d_un_partit(self, records):
        assert _odds_by_selection(records, RM_ALAVES) == STRICT
        home = next(r for r in records if r.event_id == RM_ALAVES and r.selection == "HOME")
        assert home.participants == ("Real Madrid", "Alaves")
        assert (home.market_id, home.selection_id) == ("660684909", "2705459920")
        assert home.start_time_utc == datetime(2026, 11, 28, 20, 0, tzinfo=timezone.utc)
        assert (home.bookmaker, home.sport, home.market_type) == ("betway", "soccer", "1X2")
        assert home.competition == "soccer_laliga_es" and home.event_url == LALIGA_URL
        assert home.market_key == "1X2:ft" and home.market_line is None
        assert home.phase == Phase.PREMATCH and home.odds_status == OddsStatus.ACTIVE
        assert home.scraper_version == "3.0"

    def test_les_promocions_no_es_barregen_amb_el_1x2(self, records):
        # Al mateix partit la mateixa selecció val 4,50 a la promo 1up i 15,00 al 1X2.
        data = find_match_emos(FIXTURE_HTML)
        by_cname = defaultdict(set)
        for market_id, market in data["markets"].items():
            by_cname[market["marketCName"]].add(market_id)
            if str(market["eventId"]) != RM_ALAVES:
                continue
            odds = {data["outcomes"][str(oid)]["name"]["coupon"]: data["outcomes"][str(oid)]["oddsDecimal"]
                    for oid in market["outcomes"]}
            expected = STRICT if market["marketCName"] == MAIN_MARKET_CNAME \
                else PROMOS[market["marketCName"]]
            assert odds == {"Local": expected["HOME"], "Empate": expected["DRAW"],
                            "Visitante": expected["AWAY"]}

        # Cada partit té cinc mercats: només l'estricte ha de produir registres.
        assert {cname: len(ids) for cname, ids in by_cname.items()} == {
            "win-draw-win": 22, **{cname: 22 for cname in PROMOS}}
        used = {r.market_id for r in records}
        assert used == by_cname[MAIN_MARKET_CNAME]
        assert not used & set().union(*(ids for cname, ids in by_cname.items()
                                        if cname != MAIN_MARKET_CNAME))

    def test_tots_els_registres_son_valids(self, records):
        assert all(r.validation_problems() == [] for r in records)
        assert all(r.competition == "soccer_laliga_es" and r.sport == "soccer" for r in records)
        assert all(r.phase == Phase.PREMATCH and r.market_period == "ft" for r in records)


class TestRecordStates:
    """Lògica d'estat sobre dicts: la mostra real no conté quotes suspeses."""

    EVENT = {"id": 1, "name": "Equip A - Equip B", "started": False, "suspended": False,
             "startsAt": "2026-11-27T20:00:00.000Z", "categoryCName": "soccer"}
    MARKET = {"id": 10, "marketCName": MAIN_MARKET_CNAME, "eventId": 1, "suspended": False}

    @staticmethod
    def _outcome(**overrides):
        outcome = {"id": 100, "name": {"coupon": "Local"}, "oddsDecimal": 2.0,
                   "suspended": False, "displayed": True}
        outcome.update(overrides)
        return outcome

    def _build(self, scraper, outcome=None, event=None, market=None):
        return scraper._build_record("1", event or self.EVENT, market or self.MARKET,
                                     outcome or self._outcome(), competition="c", url="u")

    def test_seleccions_per_coupon(self):
        scraper = _scraper()
        for coupon, selection in (("Local", "HOME"), ("Empate", "DRAW"), ("Visitante", "AWAY")):
            record = self._build(scraper, self._outcome(name={"coupon": coupon}))
            assert record.selection == selection
        assert self._build(scraper, self._outcome(name={"coupon": "Desconegut"})) is None
        assert self._build(scraper, self._outcome(name={})) is None
        assert self._build(scraper, event={**self.EVENT, "name": "Equip A"}) is None

    def test_suspens_a_qualsevol_nivell(self):
        scraper = _scraper()
        assert self._build(scraper).odds_status == OddsStatus.ACTIVE
        assert self._build(scraper, self._outcome(suspended=True)).odds_status == OddsStatus.SUSPENDED
        assert self._build(scraper, market={**self.MARKET, "suspended": True}).odds_status == OddsStatus.SUSPENDED
        assert self._build(scraper, event={**self.EVENT, "suspended": True}).odds_status == OddsStatus.SUSPENDED
        assert self._build(scraper, self._outcome(displayed=False)).odds_status == OddsStatus.REMOVED

    def test_quota_invalida(self):
        scraper = _scraper()
        for value in (None, "abc", 1.0, 0.0):
            record = self._build(scraper, self._outcome(oddsDecimal=value))
            assert record.decimal_odds is None and record.odds_status == OddsStatus.UNKNOWN

    def test_fase(self):
        scraper = _scraper()
        assert self._build(scraper).phase == Phase.PREMATCH
        assert self._build(scraper, event={**self.EVENT, "started": True}).phase == Phase.LIVE
        assert self._build(scraper, event={k: v for k, v in self.EVENT.items()
                                           if k != "started"}).phase == Phase.UNKNOWN

    def test_marca_iso(self):
        assert _iso_to_utc("2026-11-27T20:00:00.000Z") == datetime(2026, 11, 27, 20, 0,
                                                                   tzinfo=timezone.utc)
        assert _iso_to_utc("2026-11-27T21:00:00+01:00") == datetime(2026, 11, 27, 20, 0,
                                                                   tzinfo=timezone.utc)
        assert _iso_to_utc(None) is None and _iso_to_utc("abc") is None


class TestCycleOffline:
    def test_cicle_complet(self, monkeypatch):
        _serve(monkeypatch)
        result = _scraper().run_cycle()
        assert result.status == "ok" and result.error is None
        assert (result.records, result.events_seen) == (66, 22)
        assert result.bytes_transferred == 928810

    def test_una_peticio_per_competicio_i_volum_acumulat(self, monkeypatch):
        calls: list = []
        _serve(monkeypatch, calls=calls)
        scraper = _scraper({"a": {"url": "https://a"}, "b": {"url": "https://b"},
                            "c": {"url": ""}})
        # Cada URL retorna la mateixa mostra; la deduplicació consolidada manté els 66 registres únics
        assert len(scraper.fetch()) == 66
        assert calls == ["https://a", "https://b"] and scraper._last_bytes_transferred == 2 * 928810

    def test_el_volum_es_reinicia_a_cada_cicle(self, monkeypatch):
        _serve(monkeypatch, bytes_transferred=100)
        scraper = _scraper()
        assert scraper.run_cycle().bytes_transferred == 100
        assert scraper.run_cycle().bytes_transferred == 100

    def test_html_200_sense_dades_es_error(self, monkeypatch):
        _serve(monkeypatch, text="<html><title>Página no encontrada</title></html>")
        result = _scraper().run_cycle()
        assert result.status == "error" and "matchEmos absent" in result.error

    @pytest.mark.parametrize("error, status, exception", [
        ("blocked", "blocked", BlockedError),
        ("rate_limited", "error", RateLimitedError),
        ("timeout", "error", RequestTimeout),
        ("network", "error", NetworkError),
        ("http_error", "error", NetworkError),
    ])
    def test_errors_de_transport(self, monkeypatch, error, status, exception):
        monkeypatch.setattr(betway_module, "fetch_text", lambda *a, **k: FetchResult(
            LALIGA_URL, status=None, text="", bytes_transferred=None, error=error,
            retry_after=30.0))
        scraper = _scraper()
        with pytest.raises(exception):
            scraper._fetch_html(LALIGA_URL)
        assert scraper.run_cycle().status == status

    def test_el_rate_limit_respecta_retry_after(self, monkeypatch):
        monkeypatch.setattr(betway_module, "fetch_text", lambda *a, **k: FetchResult(
            LALIGA_URL, status=429, text="", error="rate_limited", retry_after=30.0))
        with pytest.raises(RateLimitedError) as info:
            _scraper()._fetch_html(LALIGA_URL)
        assert info.value.retry_after == 30.0

    def test_el_bloqueig_no_es_reintenta(self, monkeypatch):
        calls: list = []

        def blocked(session, url, **kwargs):
            calls.append(url)
            return FetchResult(url, status=403, text="", error="blocked")

        monkeypatch.setattr(betway_module, "fetch_text", blocked)
        result = _scraper().run_cycle()
        assert result.status == "blocked" and len(calls) == 1

    def test_persistencia_a_sqlite(self, monkeypatch, tmp_path):
        _serve(monkeypatch)
        result = _scraper().run_cycle()
        db = Database(tmp_path / "betway.db")
        try:
            assert db.save_records(result.records_list) == 66
            assert db.record_run(bookmaker="betway", started_at=result.started_at,
                                 finished_at=result.finished_at, status=result.status,
                                 events_seen=result.events_seen, records_saved=result.records,
                                 bytes_transferred=result.bytes_transferred,
                                 duration_ms=result.duration_ms)
            rows = db.latest_odds("betway", limit=100)
            assert len(rows) == 66 and {r["market_type"] for r in rows} == {"1X2"}
            assert db.stats()["events"] == 22
        finally:
            db.close()
