"""Registre de scrapers disponibles (les 7 cases consolidades)."""
from __future__ import annotations

import importlib
from typing import Dict, Type

from core.config import AppConfig
from core.errors import ConfigError
from scrapers.base import BaseScraper

SCRAPERS: Dict[str, Type[BaseScraper]] = {}

_IMPLEMENTATIONS = (
    ("scrapers.winamax", "WinamaxScraper"),
    ("scrapers.betway", "BetwayScraper"),
    ("scrapers.paf", "PafScraper"),
    ("scrapers.jokerbet", "JokerbetScraper"),
    ("scrapers.betfair_sportsbook", "BetfairSportsbookScraper"),
    ("scrapers.williamhill", "WilliamHillScraper"),
    ("scrapers.bet365", "Bet365Scraper"),
)


def register(scraper_cls: Type[BaseScraper]) -> Type[BaseScraper]:
    SCRAPERS[scraper_cls.key] = scraper_cls
    return scraper_cls


def _load_implementations() -> None:
    for module_name, class_name in _IMPLEMENTATIONS:
        try:
            module = importlib.import_module(module_name)
            register(getattr(module, class_name))
        except (ImportError, AttributeError):
            pass


_load_implementations()


def build_scraper(key: str, app_config: AppConfig) -> BaseScraper:
    if key not in SCRAPERS:
        raise ConfigError(
            f"Scraper desconegut o no implementat: '{key}'. Disponibles: {sorted(SCRAPERS)}"
        )
    scraper_config = app_config.scrapers.get(key)
    if scraper_config is None:
        raise ConfigError(f"El scraper '{key}' no té configuració al fitxer de config")
    return SCRAPERS[key](app_config, scraper_config)
