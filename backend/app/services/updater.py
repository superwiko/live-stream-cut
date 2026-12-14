"""GitHub Releases update checker with SemVer comparison and macOS arm64 DMG asset selection."""

from __future__ import annotations

import logging
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import httpx

from app.schemas.models import UpdateCheckResponse

log = logging.getLogger("updater")

_SEMVER_RE = re.compile(r"^[vV]?(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:[-+].*)?$")
_GITHUB_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


@dataclass(frozen=True)
class HttpJsonResult:
    """Lightweight HTTP response container for injectable update checks."""

    status_code: int
    payload: Any = None
    text: str = ""


HttpGetFn = Callable[[str, Mapping[str, str], float], Awaitable[HttpJsonResult]]


def parse_semver(tag: str) -> tuple[int, int, int]:
    """Parse ``v1.2.3`` or ``1.2.3`` into a comparable ``(major, minor, patch)`` tuple."""
    cleaned = tag.strip()
    match = _SEMVER_RE.match(cleaned)
    if not match:
        raise ValueError(f"无法解析语义化版本号：{tag!r}")
    major = int(match.group(1))
    minor = int(match.group(2)) if match.group(2) is not None else 0
    patch = int(match.group(3)) if match.group(3) is not None else 0
    return (major, minor, patch)


def select_macos_dmg_asset(assets: Sequence[Any]) -> Mapping[str, Any] | None:
    """Pick the best macOS ``.dmg`` asset (preferring ``arm64``, falling back to any ``.dmg``)."""
    dmg_assets: list[Mapping[str, Any]] = []
    for item in assets:
        if not isinstance(item, Mapping):
            continue
        name = str(item.get("name") or "").strip()
        download_url = str(item.get("browser_download_url") or "").strip()
        if name.lower().endswith(".dmg") and download_url:
            dmg_assets.append(item)

    if not dmg_assets:
        return None

    for asset in dmg_assets:
        lower_name = str(asset.get("name") or "").lower()
        if "arm64" in lower_name or "aarch64" in lower_name:
            return asset

    return dmg_assets[0]


async def _default_http_get(
    url: str,
    headers: Mapping[str, str],
    timeout_sec: float,
) -> HttpJsonResult:
    """GET JSON via httpx while preserving system proxy settings (``trust_env=True``)."""
    timeout = httpx.Timeout(timeout_sec)
    async with httpx.AsyncClient(follow_redirects=True, timeout=timeout, trust_env=True) as client:
        resp = await client.get(url, headers=dict(headers))
        payload: Any = None
        if resp.content:
            try:
                payload = resp.json()
            except ValueError:
                payload = None
        return HttpJsonResult(status_code=resp.status_code, payload=payload, text=resp.text)


def _safe_int_or_none(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = int(value)
        return num if num >= 0 else None
    except (TypeError, ValueError):
        return None


async def check_github_release(
    repo: str,
    current_version: str,
    *,
    timeout_sec: float = 10.0,
    http_get: HttpGetFn | None = None,
) -> UpdateCheckResponse:
    """Query GitHub Releases ``/latest`` and report update availability without raising 500."""
    cleaned_repo = repo.strip()
    if not cleaned_repo:
        return UpdateCheckResponse(
            configured=False,
            repo="",
            current_version=current_version,
            has_update=False,
            message="尚未配置 GitHub 更新仓库",
        )

    if ".." in cleaned_repo or not _GITHUB_REPO_RE.match(cleaned_repo):
        return UpdateCheckResponse(
            configured=False,
            repo=cleaned_repo,
            current_version=current_version,
            has_update=False,
            message="GitHub 更新仓库格式无效（应为 owner/repo）",
            error="invalid_repo",
        )

    url = f"https://api.github.com/repos/{cleaned_repo}/releases/latest"
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": f"live-stream-cut/{current_version}",
    }
    getter = http_get or _default_http_get

    try:
        res = await getter(url, headers, max(0.5, float(timeout_sec)))
    except (httpx.TimeoutException, TimeoutError):
        return UpdateCheckResponse(
            configured=True,
            repo=cleaned_repo,
            current_version=current_version,
            has_update=False,
            message="检查更新超时，请检查网络连接或代理设置",
            error="timeout",
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("GitHub release check failed for %s: %s", cleaned_repo, exc)
        return UpdateCheckResponse(
            configured=True,
            repo=cleaned_repo,
            current_version=current_version,
            has_update=False,
            message=f"检查更新失败：{exc}",
            error=str(exc),
        )

    if res.status_code == 404:
        return UpdateCheckResponse(
            configured=True,
            repo=cleaned_repo,
            current_version=current_version,
            has_update=False,
            message="该仓库尚未发布 Release 版本",
        )

    if res.status_code == 403:
        return UpdateCheckResponse(
            configured=True,
            repo=cleaned_repo,
            current_version=current_version,
            has_update=False,
            message="GitHub API 访问受限（可能触发频率限制或仓库为私有）",
            error="forbidden_or_rate_limited",
        )

    if res.status_code != 200 or not isinstance(res.payload, Mapping):
        return UpdateCheckResponse(
            configured=True,
            repo=cleaned_repo,
            current_version=current_version,
            has_update=False,
            message=f"检查更新失败（GitHub API 返回 HTTP {res.status_code}）",
            error=f"http_{res.status_code}",
        )

    payload: Mapping[str, Any] = res.payload
    raw_tag = str(payload.get("tag_name") or "").strip()
    latest_version = raw_tag.lstrip("vV") if raw_tag else None
    release_name = str(payload.get("name") or raw_tag or "").strip()
    release_notes = str(payload.get("body") or "").strip()
    release_url = str(payload.get("html_url") or "").strip() or None
    published_at = str(payload.get("published_at") or "").strip() or None

    raw_assets = payload.get("assets")
    selected_asset = (
        select_macos_dmg_asset(raw_assets) if isinstance(raw_assets, Sequence) else None
    )
    download_url = (
        str(selected_asset.get("browser_download_url") or "").strip()
        if selected_asset is not None
        else None
    ) or None
    asset_name = (
        str(selected_asset.get("name") or "").strip() if selected_asset is not None else None
    ) or None
    asset_size = (
        _safe_int_or_none(selected_asset.get("size")) if selected_asset is not None else None
    )

    has_update = False
    if raw_tag:
        try:
            has_update = parse_semver(raw_tag) > parse_semver(current_version)
        except ValueError:
            has_update = (
                latest_version is not None and latest_version != current_version.lstrip("vV")
            )

    if has_update:
        message = f"发现新版本 {raw_tag or latest_version}"
    elif latest_version:
        message = f"当前已是最新版本（v{current_version.lstrip('vV')}）"
    else:
        message = "未读取到最新版本号"

    return UpdateCheckResponse(
        configured=True,
        repo=cleaned_repo,
        current_version=current_version,
        latest_version=latest_version,
        has_update=has_update,
        release_name=release_name,
        release_notes=release_notes,
        release_url=release_url,
        download_url=download_url,
        asset_name=asset_name,
        asset_size_bytes=asset_size,
        published_at=published_at,
        message=message,
        error=None,
    )
