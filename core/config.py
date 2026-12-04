"""Carregador de configuració (JSON, stdlib) i lectura segura de .env local.

La configuració viu a config/default_config.json i es pot sobreescriure amb
la variable d'entorn SUREBETMONITOR_CONFIG. Els secrets (com MOVIODDS_API_KEY)
viuen exclusivament a .env (ignorat per Git) o variables d'entorn.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Optional

from core.errors import ConfigError

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config" / "default_config.json"


@dataclass
class HttpConfig:
    timeout_seconds: float = 15.0
    curl_timeout_seconds: float = 20.0
    max_attempts: int = 3
    backoff_base_seconds: float = 2.0
    backoff_max_seconds: float = 60.0


@dataclass
class BreakerConfig:
    max_consecutive_failures: int = 3
    cooldown_seconds: float = 600.0


@dataclass
class StorageConfig:
    db_path: str = "data/surebetmonitor.db"
    retention_days_odds: int = 30
    retention_days_runs: int = 90
    retention_days_raw: int = 7
    keep_raw_payloads: bool = True
    max_raw_payload_bytes: int = 2 * 1024 * 1024
    max_raw_payload_store_bytes: int = 25 * 1024 * 1024
    max_raw_payload_count: int = 256


def configure_raw_persistence(
    storage: StorageConfig, *, save_snapshots: bool, save_raw_payloads: bool
) -> bool:
    """Habilita captura raw només quan l'execució demana persistència explícita."""
    if save_raw_payloads:
        storage.keep_raw_payloads = True
    elif not save_snapshots:
        storage.keep_raw_payloads = False
    return storage.keep_raw_payloads


@dataclass
class LoggingConfig:
    level: str = "INFO"
    log_dir: str = "logs"
    max_bytes: int = 5 * 1024 * 1024
    backup_count: int = 5
    retention_days: int = 30


@dataclass
class ScraperConfig:
    key: str
    enabled: bool = True
    interval_seconds: int = 300
    competitions: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    options: Dict[str, Any] = field(default_factory=dict)


@dataclass
class AppConfig:
    http: HttpConfig = field(default_factory=HttpConfig)
    breaker: BreakerConfig = field(default_factory=BreakerConfig)
    storage: StorageConfig = field(default_factory=StorageConfig)
    logging: LoggingConfig = field(default_factory=LoggingConfig)
    scrapers: Dict[str, ScraperConfig] = field(default_factory=dict)
    config_path: Path = DEFAULT_CONFIG_PATH


_RESERVED_SCRAPER_KEYS = {"enabled", "interval_seconds", "competitions", "options"}


def _build_scraper(key: str, raw: Dict[str, Any]) -> ScraperConfig:
    opts: Dict[str, Any] = dict(raw.get("options") or {})
    for k, v in raw.items():
        if k not in _RESERVED_SCRAPER_KEYS:
            opts[k] = v
    return ScraperConfig(
        key=key,
        enabled=bool(raw.get("enabled", True)),
        interval_seconds=int(raw.get("interval_seconds", 300)),
        competitions=dict(raw.get("competitions", {})),
        options=opts,
    )


def worktree_path(path: str | os.PathLike) -> Path:
    resolved = (PROJECT_ROOT / path).resolve()
    if not resolved.is_relative_to(PROJECT_ROOT):
        raise ConfigError(f"La ruta ha de quedar dins de la worktree: {path}")
    return resolved


def get_env_secret(name: str, *, env_path: Optional[Path] = None) -> Optional[str]:
    """Llegeix una variable secreta d'entorn o de `.env` sense imprimir-la mai."""
    val = os.environ.get(name, "").strip()
    if val:
        return val
    target = env_path or (PROJECT_ROOT / ".env")
    if not target.exists():
        return None
    try:
        for raw_line in target.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            if k.strip() == name:
                cleaned = v.strip().strip('"').strip("'").strip()
                if cleaned:
                    return cleaned
    except OSError:
        return None
    return None


def load_config(path: str | os.PathLike | None = None) -> AppConfig:
    env_path = os.environ.get("SUREBETMONITOR_CONFIG")
    config_path = worktree_path(path or env_path or DEFAULT_CONFIG_PATH)
    if not config_path.exists():
        raise ConfigError(f"No s'ha trobat el fitxer de configuració: {config_path}")
    try:
        raw = json.loads(config_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ConfigError(f"Configuració JSON invàlida a {config_path}: {exc}") from exc

    config = AppConfig(config_path=config_path)
    http = raw.get("http", {})
    config.http = HttpConfig(
        timeout_seconds=float(http.get("timeout_seconds", 15.0)),
        curl_timeout_seconds=float(http.get("curl_timeout_seconds", 20.0)),
        max_attempts=int(http.get("max_attempts", 3)),
        backoff_base_seconds=float(http.get("backoff_base_seconds", 2.0)),
        backoff_max_seconds=float(http.get("backoff_max_seconds", 60.0)),
    )
    breaker = raw.get("circuit_breaker", {})
    config.breaker = BreakerConfig(
        max_consecutive_failures=int(breaker.get("max_consecutive_failures", 3)),
        cooldown_seconds=float(breaker.get("cooldown_seconds", 600.0)),
    )
    storage = raw.get("storage", {})
    config.storage = StorageConfig(
        db_path=str(worktree_path(storage.get("db_path", "data/surebetmonitor.db"))),
        retention_days_odds=int(storage.get("retention_days_odds", 30)),
        retention_days_runs=int(storage.get("retention_days_runs", 90)),
        retention_days_raw=int(storage.get("retention_days_raw", 7)),
        keep_raw_payloads=bool(storage.get("keep_raw_payloads", True)),
        max_raw_payload_bytes=max(1, int(storage.get("max_raw_payload_bytes", 2 * 1024 * 1024))),
        max_raw_payload_store_bytes=max(1, int(storage.get("max_raw_payload_store_bytes", 25 * 1024 * 1024))),
        max_raw_payload_count=max(1, int(storage.get("max_raw_payload_count", 256))),
    )
    logging = raw.get("logging", {})
    config.logging = LoggingConfig(
        level=str(logging.get("level", "INFO")),
        log_dir=str(worktree_path(logging.get("log_dir", "logs"))),
        max_bytes=int(logging.get("max_bytes", 5 * 1024 * 1024)),
        backup_count=int(logging.get("backup_count", 5)),
        retention_days=int(logging.get("retention_days", 30)),
    )
    config.scrapers = {k: _build_scraper(k, v) for k, v in raw.get("scrapers", {}).items()}
    return config
