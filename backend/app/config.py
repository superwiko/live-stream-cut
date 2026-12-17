"""Application configuration and runtime environment helpers."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from app.core.paths import data_dir

RunMode = Literal["real", "sim"]

PROXY_ENV_KEYS: tuple[str, ...] = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
)


@dataclass(frozen=True)
class AppConfig:
    """Process-level configuration loaded from environment variables."""

    mode: RunMode = "real"
    host: str = "127.0.0.1"
    port: int = 8790
    data_root: Path = Path(".")
    app_version: str = "0.2.0"

    @property
    def is_sim(self) -> bool:
        return self.mode == "sim"


def load_config(env: Mapping[str, str] | None = None) -> AppConfig:
    """Build AppConfig from environment variables without mutating process env."""
    source = env if env is not None else os.environ
    raw_mode = source.get("LIVE_CUT_MODE", "real").strip().lower()
    mode: RunMode = "sim" if raw_mode == "sim" else "real"
    host = source.get("LIVE_CUT_HOST", "127.0.0.1").strip() or "127.0.0.1"
    raw_port = source.get("LIVE_CUT_PORT", "8790").strip()
    port = int(raw_port) if raw_port.isdigit() else 8790
    raw_data = source.get("LIVE_CUT_DATA_DIR")
    override = Path(raw_data).expanduser() if raw_data else None
    overlay_version = source.get("LIVE_CUT_OVERLAY_VERSION", "").strip()
    overlay_dir = source.get("LIVE_CUT_OVERLAY_DIR", "").strip()
    if overlay_version and overlay_dir and not Path(overlay_dir).expanduser().is_dir():
        overlay_version = ""
    app_version = overlay_version or AppConfig.app_version
    return AppConfig(
        mode=mode,
        host=host,
        port=port,
        data_root=data_dir(override),
        app_version=app_version,
    )


def detect_proxy_env_vars(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return any proxy environment variables currently set in the process."""
    source = env if env is not None else os.environ
    return {k: v for k, v in source.items() if k in PROXY_ENV_KEYS and v.strip()}


def strip_proxy_env(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return a clean copy of env with all proxy variables removed for subprocesses."""
    source = env if env is not None else os.environ
    return {k: v for k, v in source.items() if k not in PROXY_ENV_KEYS}
