"""Backend rotating file logging: ``<data_root>/logs/backend.log``."""

from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

_MARK = "_live_cut_file_handler"


def setup_file_logging(data_root: Path, level: int = logging.INFO) -> Path:
    """Attach an idempotent rotating file handler to the root logger."""
    log_dir = data_root / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    path = log_dir / "backend.log"
    root = logging.getLogger()
    for h in root.handlers:
        if getattr(h, _MARK, None) == str(path):
            return path
    handler = RotatingFileHandler(path, maxBytes=5_000_000, backupCount=3, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    setattr(handler, _MARK, str(path))
    root.addHandler(handler)
    if root.level == logging.NOTSET or root.level > level:
        root.setLevel(level)
    return path
