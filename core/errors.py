"""Taxonomia d'errors compartida per tots els scrapers.

Cada scraper ha de traduir els errors de transport o parseig a aquestes
classes perquè l'orquestrador pugui decidir: reintent temporal, backoff,
aturar consultes (bloqueig explícit) o marcar el scraper en error.
"""
from __future__ import annotations


class ScraperError(Exception):
    """Classe base de tots els errors del projecte."""


class ConfigError(ScraperError):
    """Configuració absent, malformada o incoherent."""


class NetworkError(ScraperError):
    """Error temporal de connexió (DNS, connexió trencada, SSL...).

    És reintetable amb backoff.
    """


class RequestTimeout(NetworkError):
    """La petició va superar el timeout configurat. Reintetable."""


class RateLimitedError(ScraperError):
    """El servidor respon 429. Reintetable respectant Retry-After."""


class BlockedError(ScraperError):
    """Denegació explícita d'accés (403/405, CAPTCHA, pàgina de bloqueig).

    NO es reintenta. El scraper s'atura i ho reporta; mai s'intenta eludir.
    """


class ParseError(ScraperError):
    """La resposta no té l'estructura esperada (canvi de format, contingut buit)."""


class StorageError(ScraperError):
    """Error escrivint o llegint SQLite."""
