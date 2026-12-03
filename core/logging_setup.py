"""Configuració de logging estructurat amb rotació i retenció configurable."""
from __future__ import annotations

import logging
import logging.handlers

from core.config import LoggingConfig, worktree_path

_configured = False


def setup_logging(config: LoggingConfig | None = None, *, level: str | None = None) -> None:
    global _configured
    if _configured:
        return
    cfg = config or LoggingConfig()
    log_dir = worktree_path(cfg.log_dir)
    log_dir.mkdir(parents=True, exist_ok=True)

    root = logging.getLogger()
    root.setLevel(getattr(logging, (level or cfg.level).upper(), logging.INFO))
    handler = logging.handlers.RotatingFileHandler(
        log_dir / "surebetmonitor.log",
        maxBytes=cfg.max_bytes, backupCount=cfg.backup_count, encoding="utf-8",
    )
    handler.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)s %(name)s %(message)s"))
    console = logging.StreamHandler()
    console.setFormatter(logging.Formatter("%(message)s"))
    root.addHandler(handler)
    root.addHandler(console)
    _configured = True
