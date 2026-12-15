"""Minimal Douyin selector loading and room reference parser (SPEC 1.2 & 4.1).

Only requires ``room_title`` and ``live_ended_marker`` selector keys.
"""

from __future__ import annotations

import json
import os
import re
import shutil
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, model_validator

from app.core.paths import (
    data_dir,
    default_selectors_resource,
    ensure_data_dirs,
    selectors_path,
)

REQUIRED_SELECTOR_KEYS: tuple[str, ...] = (
    "room_title",
    "live_ended_marker",
)

_URL_IN_TEXT_RE = re.compile(r"https?://[^\s<>'\"）)】，。！？、；]+", re.IGNORECASE)
_ANNOTATED_ROOM_RE = re.compile(r"^([A-Za-z0-9:_-]+)\s*[（(]([^）)]+)[）)]\s*$")


class SelectorConfig(BaseModel):
    """Validated minimal selector bundle loaded from ``douyin_selectors.json``."""

    version: str = Field(min_length=1)
    note: str = ""
    selectors: dict[str, list[str]]

    @model_validator(mode="after")
    def _validate_required_keys(self) -> SelectorConfig:
        missing = [k for k in REQUIRED_SELECTOR_KEYS if k not in self.selectors]
        if missing:
            raise ValueError(f"Missing required selector keys: {', '.join(missing)}")
        for key in REQUIRED_SELECTOR_KEYS:
            candidates = [
                s.strip() for s in self.selectors[key] if isinstance(s, str) and s.strip()
            ]
            if not candidates:
                raise ValueError(f"Selector key {key!r} must contain at least one CSS selector")
            self.selectors[key] = candidates
        return self

    def candidates(self, key: str) -> list[str]:
        return list(self.selectors.get(key, ()))


def _resolve_default_selectors_source() -> Path:
    """Prefer active overlay ``douyin_selectors.default.json`` when present."""
    overlay_dir = os.environ.get("LIVE_CUT_OVERLAY_DIR", "").strip()
    if overlay_dir:
        overlay_candidate = (
            Path(overlay_dir).expanduser().resolve()
            / "backend"
            / "resources"
            / "douyin_selectors.default.json"
        )
        if overlay_candidate.is_file():
            return overlay_candidate
    return default_selectors_resource()


def ensure_selectors_file(data_root: Path | None = None) -> Path:
    """Ensure ``<data_root>/config/douyin_selectors.json`` exists."""
    pre_target = selectors_path(data_dir(data_root))
    existed_before = pre_target.is_file()
    base = ensure_data_dirs(data_root)
    target = selectors_path(base)
    bundled_source = default_selectors_resource()
    source = _resolve_default_selectors_source()
    if source.is_file():
        should_copy = (not existed_before) or (not target.is_file())
        if (
            not should_copy
            and source != bundled_source
            and bundled_source.is_file()
            and target.is_file()
            and target.read_bytes() == bundled_source.read_bytes()
        ):
            should_copy = True
        if should_copy:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
    return target


def load_selectors(data_root: Path | None = None) -> SelectorConfig:
    """Load and validate ``douyin_selectors.json`` from ``data_root``."""
    target = ensure_selectors_file(data_root)
    raw = json.loads(target.read_text(encoding="utf-8"))
    return SelectorConfig.model_validate(raw)


def _extract_id_from_url(url: str) -> str:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if host == "live.douyin.com":
        segments = [seg for seg in parts.path.strip("/").split("/") if seg]
        if segments:
            return segments[0].strip()
    return url


def parse_room_ref(room_ref: str) -> tuple[str, str]:
    """Extract canonical ``(room_id_or_url, hint_name)`` from ID, URL, or share text.

    Supported formats:
    - ``"123456789"`` -> ``("123456789", "")``
    - ``"123456789 (主播名)"`` or ``"123456789（主播名）"`` -> ``("123456789", "主播名")``
    - ``"https://live.douyin.com/123456789?from=share"`` -> ``("123456789", "")``
    - Share copy containing ``https://live.douyin.com/123456789?a=1`` -> ``("123456789", "")``
    - Short link ``https://v.douyin.com/abc123/`` -> ``("https://v.douyin.com/abc123/", "")``
    """
    cleaned = room_ref.strip()
    if not cleaned:
        return "", ""

    url_match = _URL_IN_TEXT_RE.search(cleaned)
    if url_match:
        extracted_url = url_match.group(0).rstrip(".,;:!?")
        return _extract_id_from_url(extracted_url), ""

    annotated = _ANNOTATED_ROOM_RE.match(cleaned)
    if annotated:
        return annotated.group(1).strip(), annotated.group(2).strip()

    rid_only = cleaned.lstrip("/").split("?", 1)[0].split("#", 1)[0].strip("/")
    return rid_only, ""


def resolve_room_url(room_ref: str) -> str:
    """Normalize a Douyin room ID, URL, or share text into a navigable URL."""
    room_id, _ = parse_room_ref(room_ref)
    if room_id.startswith(("http://", "https://")):
        return room_id
    return f"https://live.douyin.com/{room_id}"


async def locate_first(
    page: Any,
    selectors: Sequence[str],
    *,
    timeout_ms: int = 1500,
    require_visible: bool = False,
) -> tuple[Any | None, str | None]:
    """Try candidate CSS selectors in order and return ``(locator, matched_selector)``."""
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            count = await loc.count()
            if count > 0 and (not require_visible or await loc.is_visible()):
                return loc, sel
        except Exception:  # noqa: BLE001
            continue

    if timeout_ms <= 0 or not selectors:
        return None, None

    per_sel_timeout = max(200, timeout_ms // len(selectors))
    state = "visible" if require_visible else "attached"
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            await loc.wait_for(state=state, timeout=per_sel_timeout)
            return loc, sel
        except Exception:  # noqa: BLE001
            continue
    return None, None
