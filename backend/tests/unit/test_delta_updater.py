"""Unit tests for LiveCut v0.1.3 hot-patch overlay, canary rollback, delta updater & mirrors."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

import overlay_bootstrap
from app.config import AppConfig, load_config
from app.db.database import DatabaseManager, migrations_dir
from app.main import create_app
from app.repositories import params_repo
from app.services.adapters.douyin_selectors import ensure_selectors_file
from app.services.updater import (
    AppUpdater,
    DownloadProgressFn,
    HttpJsonResult,
    build_release_download_candidates,
    check_github_release,
    render_relaunch_script,
    safe_extract_patch_archive,
    validate_update_download_url,
    verify_patch_archive,
)

TRUSTED_PATCH_URL = (
    "https://github.com/superwiko/live-stream-cut/releases/download/v0.1.4/"
    "LiveCut-v0.1.4-patch.tar.gz"
)
TRUSTED_DMG_URL = (
    "https://github.com/superwiko/live-stream-cut/releases/download/v0.1.4/"
    "LiveCut-v0.1.4-arm64.dmg"
)
TRUSTED_MANIFEST_URL = (
    "https://github.com/superwiko/live-stream-cut/releases/download/v0.1.4/"
    "LiveCut-v0.1.4-manifest.json"
)


_OVERLAY_ENV_KEYS = (
    "LIVE_CUT_FRONTEND_DIST",
    "LIVE_CUT_OVERLAY_DIR",
    "LIVE_CUT_OVERLAY_VERSION",
)


@pytest.fixture(autouse=True)
def _restore_overlay_env_and_sys_path() -> Iterator[None]:
    saved_path = list(sys.path)
    saved_env = {k: os.environ.get(k) for k in _OVERLAY_ENV_KEYS}
    for k in _OVERLAY_ENV_KEYS:
        os.environ.pop(k, None)
    try:
        yield
    finally:
        sys.path[:] = saved_path
        for k, val in saved_env.items():
            if val is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = val


def _create_overlay_dir(data_root: Path, version: str) -> Path:
    overlay_dir = data_root / "overlay" / f"v{version}"
    (overlay_dir / "backend" / "app" / "db" / "migrations").mkdir(parents=True, exist_ok=True)
    (overlay_dir / "backend" / "app" / "__init__.py").write_text(
        f'__version__ = "{version}"\n',
        encoding="utf-8",
    )
    (overlay_dir / "backend" / "resources").mkdir(parents=True, exist_ok=True)
    (overlay_dir / "backend" / "resources" / "douyin_selectors.default.json").write_text(
        json.dumps(
            {
                "version": version,
                "note": "overlay",
                "selectors": {
                    "room_title": ["h1.overlay-title"],
                    "live_ended_marker": [".overlay-ended"],
                },
            }
        ),
        encoding="utf-8",
    )
    (overlay_dir / "frontend_dist").mkdir(parents=True, exist_ok=True)
    (overlay_dir / "frontend_dist" / "index.html").write_text(
        f"<html><body>LiveCut v{version}</body></html>",
        encoding="utf-8",
    )
    return overlay_dir


def _build_valid_patch_tar_gz(dest: Path, version: str = "0.1.4") -> tuple[Path, str]:
    dest.parent.mkdir(parents=True, exist_ok=True)
    files = {
        "backend/app/__init__.py": f'__version__ = "{version}"\n'.encode(),
        "backend/resources/douyin_selectors.default.json": b'{"version": "1", "selectors": {}}',
        "frontend_dist/index.html": f"<html>v{version}</html>".encode(),
        "patch_info.json": json.dumps(
            {"version": version, "runtime_abi": overlay_bootstrap.CURRENT_RUNTIME_ABI}
        ).encode(),
    }
    with tarfile.open(dest, mode="w:gz") as tf:
        for arcname, content in files.items():
            info = tarfile.TarInfo(name=arcname)
            info.size = len(content)
            info.mode = 0o644
            tf.addfile(info, io.BytesIO(content))
    digest = hashlib.sha256(dest.read_bytes()).hexdigest()
    return dest, digest


# ---------------------------------------------------------------------------
# 1. Overlay bootstrap, canary rollback, DMG upgrade cleanup & ABI mismatch
# ---------------------------------------------------------------------------


def test_overlay_bootstrap_pending_to_healthy_and_env_wiring(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.delenv("LIVE_CUT_FRONTEND_DIST", raising=False)
    monkeypatch.delenv("LIVE_CUT_OVERLAY_DIR", raising=False)
    monkeypatch.delenv("LIVE_CUT_OVERLAY_VERSION", raising=False)

    overlay_dir = _create_overlay_dir(tmp_path, "0.1.4")
    state_path = overlay_bootstrap.stage_overlay_activation(
        tmp_path, version="0.1.4", overlay_dir=overlay_dir
    )
    assert state_path.is_file()
    initial = json.loads(state_path.read_text(encoding="utf-8"))
    assert initial["status"] == "pending"
    assert initial["boot_attempts"] == 0

    activated = overlay_bootstrap.bootstrap_overlay(tmp_path, bundled_version="0.1.3")
    assert activated == overlay_dir.resolve()
    assert sys.path[0] == str((overlay_dir / "backend").resolve())
    assert load_config().app_version == "0.1.4"
    assert migrations_dir() == (overlay_dir / "backend" / "app" / "db" / "migrations").resolve()

    selectors_target = ensure_selectors_file(tmp_path / "fresh-data")
    assert json.loads(selectors_target.read_text(encoding="utf-8"))["version"] == "0.1.4"

    after_boot = json.loads(state_path.read_text(encoding="utf-8"))
    assert after_boot["status"] == "pending"
    assert after_boot["boot_attempts"] == 1

    overlay_bootstrap.mark_overlay_healthy(tmp_path)
    healthy = json.loads(state_path.read_text(encoding="utf-8"))
    assert healthy["status"] == "healthy"
    assert healthy["boot_attempts"] == 0


def test_overlay_canary_rollback_to_previous_version_and_bundled_app(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.delenv("LIVE_CUT_FRONTEND_DIST", raising=False)
    monkeypatch.delenv("LIVE_CUT_OVERLAY_DIR", raising=False)
    monkeypatch.delenv("LIVE_CUT_OVERLAY_VERSION", raising=False)

    # First stage and mark v0.1.4 healthy
    v4_dir = _create_overlay_dir(tmp_path, "0.1.4")
    overlay_bootstrap.stage_overlay_activation(tmp_path, version="0.1.4", overlay_dir=v4_dir)
    boot_v4 = overlay_bootstrap.bootstrap_overlay(tmp_path, bundled_version="0.1.3")
    assert boot_v4 == v4_dir.resolve()
    overlay_bootstrap.mark_overlay_healthy(tmp_path)

    # Now stage v0.1.5 (records previous_version=0.1.4)
    v5_dir = _create_overlay_dir(tmp_path, "0.1.5")
    state_path = overlay_bootstrap.stage_overlay_activation(
        tmp_path, version="0.1.5", overlay_dir=v5_dir
    )
    staged = json.loads(state_path.read_text(encoding="utf-8"))
    assert staged["previous_version"] == "0.1.4"
    assert staged["status"] == "pending"
    assert staged["boot_attempts"] == 0

    # First boot with v0.1.5 increments boot_attempts=1, then simulate crash
    boot_v5 = overlay_bootstrap.bootstrap_overlay(tmp_path, bundled_version="0.1.3")
    assert boot_v5 == v5_dir.resolve()

    # Second boot detects pending + boot_attempts >= 1 -> rolls back to previous healthy v0.1.4!
    rolled = overlay_bootstrap.bootstrap_overlay(tmp_path, bundled_version="0.1.3")
    assert rolled == v4_dir.resolve()
    rolled_state = json.loads(state_path.read_text(encoding="utf-8"))
    assert rolled_state["active_version"] == "0.1.4"
    assert rolled_state["status"] == "healthy"
    assert rolled_state["boot_attempts"] == 0

    # Now test rollback when NO previous overlay exists -> falls back to bundled .app (None)
    data2 = tmp_path / "no-prev"
    bad_dir = _create_overlay_dir(data2, "0.1.4")
    state2 = overlay_bootstrap.stage_overlay_activation(data2, version="0.1.4", overlay_dir=bad_dir)
    assert overlay_bootstrap.bootstrap_overlay(data2, bundled_version="0.1.3") == bad_dir.resolve()
    # Second boot without mark_overlay_healthy -> clears state.json & returns None
    assert overlay_bootstrap.bootstrap_overlay(data2, bundled_version="0.1.3") is None
    assert not state2.exists()


def test_overlay_cleaned_up_on_full_dmg_upgrade_or_abi_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "path", list(sys.path))

    # Case A: Full DMG upgrade (bundled 0.1.4 >= active 0.1.4)
    data_dmg = tmp_path / "dmg-upgrade"
    v4_dir = _create_overlay_dir(data_dmg, "0.1.4")
    state_dmg = overlay_bootstrap.stage_overlay_activation(
        data_dmg, version="0.1.4", overlay_dir=v4_dir
    )
    assert overlay_bootstrap.bootstrap_overlay(data_dmg, bundled_version="0.1.4") is None
    assert not state_dmg.exists()
    assert not v4_dir.exists()

    # Case B: Runtime ABI mismatch
    data_abi = tmp_path / "abi-mismatch"
    v5_dir = _create_overlay_dir(data_abi, "0.1.5")
    state_abi = overlay_bootstrap.stage_overlay_activation(
        data_abi, version="0.1.5", overlay_dir=v5_dir, runtime_abi="1"
    )
    assert (
        overlay_bootstrap.bootstrap_overlay(data_abi, bundled_version="0.1.3", runtime_abi="2")
        is None
    )
    assert not state_abi.exists()
    assert not v5_dir.exists()


# ---------------------------------------------------------------------------
# 2. Manifest-aware delta release checks & ABI fallback
# ---------------------------------------------------------------------------


async def test_check_github_release_selects_patch_or_falls_back_on_abi_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert overlay_bootstrap.CURRENT_RUNTIME_ABI == "2"

    app_bundle = tmp_path / "LiveCut.app"
    app_bundle.mkdir()
    monkeypatch.setenv("LIVE_CUT_SELF_UPDATE_TARGET_APP", str(app_bundle))

    patch_sha = "a" * 64
    dmg_sha = "b" * 64

    release_payload = {
        "tag_name": "v0.2.1",
        "name": "v0.2.1",
        "assets": [
            {
                "name": "LiveCut-v0.2.1-arm64.dmg",
                "size": 250_000_000,
                "browser_download_url": TRUSTED_DMG_URL,
            },
            {
                "name": "LiveCut-v0.2.1-patch.tar.gz",
                "size": 1_200_000,
                "browser_download_url": TRUSTED_PATCH_URL,
            },
            {
                "name": "LiveCut-v0.2.1-manifest.json",
                "size": 512,
                "browser_download_url": TRUSTED_MANIFEST_URL,
            },
        ],
    }

    async def fake_get_matching_abi(
        url: str, _headers: Mapping[str, str], _timeout: float
    ) -> HttpJsonResult:
        if url.endswith("manifest.json"):
            return HttpJsonResult(
                status_code=200,
                payload={
                    "version": "0.2.1",
                    "runtime_abi": "2",
                    "patch": {
                        "name": "LiveCut-v0.2.1-patch.tar.gz",
                        "size": 1_200_000,
                        "sha256": patch_sha,
                    },
                    "dmg": {
                        "name": "LiveCut-v0.2.1-arm64.dmg",
                        "size": 250_000_000,
                        "sha256": dmg_sha,
                    },
                },
            )
        return HttpJsonResult(status_code=200, payload=release_payload)

    res_patch = await check_github_release(
        "superwiko/live-stream-cut", "0.2.0", http_get=fake_get_matching_abi
    )
    assert res_patch.has_update is True
    assert res_patch.update_kind == "patch"
    assert res_patch.patch_url == TRUSTED_PATCH_URL
    assert res_patch.patch_asset_name == "LiveCut-v0.2.1-patch.tar.gz"
    assert res_patch.patch_size_bytes == 1_200_000
    assert res_patch.patch_sha256 == patch_sha
    assert res_patch.dmg_sha256 == dmg_sha
    assert res_patch.runtime_abi == "2"

    # ABI "1" (legacy v0.1.x) must NOT match ABI "2" -> falls back to full DMG!
    async def fake_get_mismatched_abi(
        url: str, _headers: Mapping[str, str], _timeout: float
    ) -> HttpJsonResult:
        if url.endswith("manifest.json"):
            return HttpJsonResult(
                status_code=200,
                payload={
                    "version": "0.2.1",
                    "runtime_abi": "1",
                    "patch": {"sha256": patch_sha, "size": 1_200_000},
                    "dmg": {"sha256": dmg_sha, "size": 250_000_000},
                },
            )
        return HttpJsonResult(status_code=200, payload=release_payload)

    res_dmg = await check_github_release(
        "superwiko/live-stream-cut", "0.2.0", http_get=fake_get_mismatched_abi
    )
    assert res_dmg.has_update is True
    assert res_dmg.update_kind == "dmg"
    assert res_dmg.patch_url is None
    assert res_dmg.dmg_sha256 == dmg_sha
    assert res_dmg.runtime_abi == "1"


# ---------------------------------------------------------------------------
# 3. Auto-mirror tamper protection & staged artifact reuse
# ---------------------------------------------------------------------------


def test_build_release_download_candidates_and_url_validation() -> None:
    assert validate_update_download_url(TRUSTED_PATCH_URL) == TRUSTED_PATCH_URL
    assert build_release_download_candidates(TRUSTED_PATCH_URL, expected_sha256=None) == [
        ("GitHub 官方", TRUSTED_PATCH_URL)
    ]

    with_mirrors = build_release_download_candidates(TRUSTED_PATCH_URL, expected_sha256="f" * 64)
    assert [label for label, _ in with_mirrors] == [
        "国内加速线路 1",
        "国内加速线路 2",
        "GitHub 官方",
    ]
    assert with_mirrors[0][1] == f"https://ghfast.top/{TRUSTED_PATCH_URL}"
    assert with_mirrors[1][1] == f"https://gh-proxy.com/{TRUSTED_PATCH_URL}"
    assert with_mirrors[2][1] == TRUSTED_PATCH_URL


async def test_mirror_tamper_rejected_and_falls_back_to_valid_candidate(tmp_path: Path) -> None:
    fake_app = tmp_path / "LiveCut.app"
    fake_app.mkdir()
    src_patch, valid_sha = _build_valid_patch_tar_gz(tmp_path / "src.tar.gz", version="0.1.4")
    valid_bytes = src_patch.read_bytes()

    attempted_urls: list[str] = []

    async def fake_download(
        url: str,
        part_path: Path,
        on_progress: DownloadProgressFn,
        cancel_event: asyncio.Event,
    ) -> None:
        assert not cancel_event.is_set()
        attempted_urls.append(url)
        part_path.parent.mkdir(parents=True, exist_ok=True)
        if "ghfast.top" in url:
            # Tampered mirror payload -> SHA-256 mismatch!
            part_path.write_bytes(b"TAMPERED-MALICIOUS-BYTES")
            on_progress(24, 24, 1000.0)
        elif "gh-proxy.com" in url:
            # Valid mirror payload -> matching SHA-256!
            part_path.write_bytes(valid_bytes)
            on_progress(len(valid_bytes), len(valid_bytes), 5000.0)
        else:
            raise AssertionError("Should not reach third candidate after second succeeded")

    updater = AppUpdater(
        detect_bundle_fn=lambda: (fake_app, True, None),
        download_fn=fake_download,
    )
    await updater.start_install(
        tmp_path / "data",
        download_url=TRUSTED_PATCH_URL,
        target_version="0.1.4",
        asset_name="LiveCut-v0.1.4-patch.tar.gz",
        update_kind="patch",
        expected_sha256=valid_sha,
    )
    await updater.wait_idle(timeout_sec=5.0)

    status = updater.get_status()
    assert status.state == "ready_to_restart"
    assert status.update_kind == "patch"
    assert status.source_label == "国内加速线路 2"
    assert len(attempted_urls) == 2
    assert "ghfast.top" in attempted_urls[0]
    assert "gh-proxy.com" in attempted_urls[1]


async def test_staged_patch_reused_without_redownload(tmp_path: Path) -> None:
    fake_app = tmp_path / "LiveCut.app"
    fake_app.mkdir()
    data_root = tmp_path / "data"
    staged_path = data_root / "updates" / "LiveCut-v0.1.4-patch.tar.gz"
    _, valid_sha = _build_valid_patch_tar_gz(staged_path, version="0.1.4")

    download_called = False

    async def should_not_download(
        _url: str,
        _part_path: Path,
        _on_progress: DownloadProgressFn,
        _cancel_event: asyncio.Event,
    ) -> None:
        nonlocal download_called
        download_called = True

    updater = AppUpdater(
        detect_bundle_fn=lambda: (fake_app, True, None),
        download_fn=should_not_download,
    )
    await updater.start_install(
        data_root,
        download_url=TRUSTED_PATCH_URL,
        target_version="0.1.4",
        asset_name="LiveCut-v0.1.4-patch.tar.gz",
        update_kind="patch",
        expected_sha256=valid_sha,
    )
    await updater.wait_idle(timeout_sec=5.0)

    status = updater.get_status()
    assert status.state == "ready_to_restart"
    assert status.source_label == "本地缓存"
    assert download_called is False


# ---------------------------------------------------------------------------
# 4. Safe tar extraction rejects traversal & symlinks
# ---------------------------------------------------------------------------


def test_safe_tar_validation_rejects_traversal_and_symlinks(tmp_path: Path) -> None:
    # A. Path traversal using ..
    traversal_tar = tmp_path / "traversal.tar.gz"
    with tarfile.open(traversal_tar, mode="w:gz") as tf:
        info = tarfile.TarInfo(name="../evil.txt")
        data = b"pwned"
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))

    with pytest.raises(RuntimeError, match="越界"):
        verify_patch_archive(traversal_tar)
    with pytest.raises(RuntimeError, match="越界"):
        safe_extract_patch_archive(traversal_tar, tmp_path / "out1")

    # B. Symlink attack
    symlink_tar = tmp_path / "symlink.tar.gz"
    with tarfile.open(symlink_tar, mode="w:gz") as tf:
        sym = tarfile.TarInfo(name="backend/app/evil_link")
        sym.type = tarfile.SYMTYPE
        sym.linkname = "/etc/passwd"
        tf.addfile(sym)

    with pytest.raises(RuntimeError, match="符号链接"):
        verify_patch_archive(symlink_tar)
    with pytest.raises(RuntimeError, match="符号链接"):
        safe_extract_patch_archive(symlink_tar, tmp_path / "out2")

    # C. Absolute path attack
    abs_tar = tmp_path / "abs.tar.gz"
    with tarfile.open(abs_tar, mode="w:gz") as tf:
        info = tarfile.TarInfo(name="/tmp/evil.txt")
        data = b"pwned"
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))

    with pytest.raises(RuntimeError, match="绝对路径"):
        verify_patch_archive(abs_tar)


# ---------------------------------------------------------------------------
# 5. apply_update for patch stages overlay & relaunches WITHOUT touching .app
# ---------------------------------------------------------------------------


async def test_apply_patch_stages_overlay_and_never_touches_app_bundle(tmp_path: Path) -> None:
    fake_app = tmp_path / "Applications" / "LiveCut.app"
    (fake_app / "Contents" / "MacOS").mkdir(parents=True)
    sentinel = fake_app / "Contents" / "MacOS" / "LiveCut"
    sentinel.write_bytes(b"ORIGINAL-SIGNED-BINARY")

    data_root = tmp_path / "data"
    staged_patch = data_root / "updates" / "LiveCut-v0.1.4-patch.tar.gz"
    _, valid_sha = _build_valid_patch_tar_gz(staged_patch, version="0.1.4")

    spawned: list[Path] = []
    quit_called: list[bool] = []

    updater = AppUpdater(
        detect_bundle_fn=lambda: (fake_app, True, None),
        spawn_helper_fn=lambda p: spawned.append(p),
        restart_delay_sec=0.02,
    )
    await updater.start_install(
        data_root,
        download_url=TRUSTED_PATCH_URL,
        target_version="0.1.4",
        asset_name="LiveCut-v0.1.4-patch.tar.gz",
        update_kind="patch",
        expected_sha256=valid_sha,
    )
    await updater.wait_idle(timeout_sec=5.0)
    assert updater.get_status().state == "ready_to_restart"

    res = await updater.apply_update(data_root, request_quit=lambda: quit_called.append(True))
    assert res.state == "restarting"
    assert len(spawned) == 1
    script_path = spawned[0]
    assert script_path.name == "relaunch_overlay.sh"
    script_text = script_path.read_text(encoding="utf-8")
    assert "hdiutil" not in script_text
    assert "ditto" not in script_text
    assert 'open "$TARGET_APP"' in script_text

    # Syntax check the generated relaunch script
    sh_check = subprocess.run(["/bin/sh", "-n", str(script_path)], capture_output=True, text=True)
    assert sh_check.returncode == 0, f"sh -n failed: {sh_check.stderr}"

    # Verify overlay staged with status="pending", boot_attempts=0
    overlay_v4 = data_root / "overlay" / "v0.1.4"
    assert (overlay_v4 / "backend" / "app" / "__init__.py").is_file()
    assert (overlay_v4 / "frontend_dist" / "index.html").is_file()
    state = json.loads((data_root / "overlay" / "state.json").read_text(encoding="utf-8"))
    assert state["active_version"] == "0.1.4"
    assert state["active_path"] == str(overlay_v4.resolve())
    assert state["status"] == "pending"
    assert state["boot_attempts"] == 0

    # Verify .app bundle was NEVER touched!
    assert sentinel.read_bytes() == b"ORIGINAL-SIGNED-BINARY"

    await asyncio.sleep(0.06)
    assert quit_called == [True]

    # Direct helper syntax check
    direct_script = render_relaunch_script(12345, fake_app, data_root / "logs" / "updater.log")
    assert "APP_PID=12345" in direct_script
    assert "ditto" not in direct_script


# ---------------------------------------------------------------------------
# 6. auto_download_updates setting default & toggle + check-update sync
# ---------------------------------------------------------------------------


async def test_auto_download_updates_param_default_and_toggle(tmp_path: Path) -> None:
    db = DatabaseManager(data_root=tmp_path)
    await db.migrate()
    try:
        params = await params_repo.get_all_params(db.conn, data_root=tmp_path)
        assert params["auto_download_updates"] is True

        updated = await params_repo.set_params(
            db.conn,
            {"auto_download_updates": False},
            data_root=tmp_path,
        )
        assert updated["auto_download_updates"] is False

        with pytest.raises(ValueError, match="boolean"):
            await params_repo.set_params(
                db.conn,
                {"auto_download_updates": "yes"},
                data_root=tmp_path,
            )
    finally:
        await db.close()


def test_settings_api_and_check_update_syncs_latest_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_check(repo: str, current_version: str, **_kwargs: Any) -> Any:
        from app.schemas.models import UpdateCheckResponse

        return UpdateCheckResponse(
            configured=True,
            repo=repo or "superwiko/live-stream-cut",
            current_version=current_version,
            latest_version="0.1.4",
            has_update=True,
            update_kind="patch",
            patch_url=TRUSTED_PATCH_URL,
            patch_asset_name="LiveCut-v0.1.4-patch.tar.gz",
            patch_sha256="a" * 64,
            download_url=TRUSTED_DMG_URL,
            asset_name="LiveCut-v0.1.4-arm64.dmg",
            can_self_update=True,
            message="发现新版本 v0.1.4",
        )

    monkeypatch.setattr("app.api.routes_setup.check_github_release", fake_check)

    app = create_app(config=AppConfig(mode="sim", data_root=tmp_path))
    with TestClient(app) as client:
        s1 = client.get("/api/settings")
        assert s1.status_code == 200
        assert s1.json()["auto_download_updates"] is True

        s2 = client.put("/api/settings", json={"auto_download_updates": False})
        assert s2.status_code == 200
        assert s2.json()["auto_download_updates"] is False

        chk = client.get("/api/app/check-update?repo=superwiko/live-stream-cut")
        assert chk.status_code == 200
        assert chk.json()["update_kind"] == "patch"

        st = client.get("/api/app/update/status")
        assert st.status_code == 200
        latest = st.json()["latest_check"]
        assert latest is not None
        assert latest["latest_version"] == "0.1.4"
        assert latest["update_kind"] == "patch"


def test_bootstrap_overlay_scrubs_inherited_stale_env_after_dmg_upgrade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reproduce v0.1.5 -> v0.2.0 DMG relaunch where macOS `open` leaks old overlay env vars."""
    monkeypatch.setattr(sys, "path", list(sys.path))

    # Stage an old ABI=1 overlay v0.1.5 and simulate inherited env vars from the old process.
    old_overlay = _create_overlay_dir(tmp_path, "0.1.5")
    overlay_bootstrap.stage_overlay_activation(
        tmp_path,
        version="0.1.5",
        overlay_dir=old_overlay,
        runtime_abi="1",
    )
    monkeypatch.setenv("LIVE_CUT_OVERLAY_VERSION", "0.1.5")
    monkeypatch.setenv("LIVE_CUT_OVERLAY_DIR", str(old_overlay))
    monkeypatch.setenv("LIVE_CUT_FRONTEND_DIST", str(old_overlay / "frontend_dist"))

    # Booting bundled v0.2.0 (ABI=2) must discard the old overlay AND clear leaked env vars.
    activated = overlay_bootstrap.bootstrap_overlay(
        tmp_path,
        bundled_version="0.2.0",
        runtime_abi="2",
    )
    assert activated is None
    assert "LIVE_CUT_OVERLAY_VERSION" not in os.environ
    assert "LIVE_CUT_OVERLAY_DIR" not in os.environ
    assert "LIVE_CUT_FRONTEND_DIST" not in os.environ
    assert load_config().app_version == AppConfig.app_version

    # Even if state.json is already absent, leaked LIVE_CUT_OVERLAY_* must still be scrubbed.
    monkeypatch.setenv("LIVE_CUT_OVERLAY_VERSION", "0.1.5")
    monkeypatch.setenv("LIVE_CUT_OVERLAY_DIR", str(tmp_path / "overlay" / "v0.1.5"))
    monkeypatch.setenv(
        "LIVE_CUT_FRONTEND_DIST",
        str(tmp_path / "overlay" / "v0.1.5" / "frontend_dist"),
    )
    assert load_config().app_version == AppConfig.app_version  # config.py also ignores dead dir

    assert overlay_bootstrap.bootstrap_overlay(tmp_path, bundled_version="0.2.0") is None
    assert "LIVE_CUT_OVERLAY_VERSION" not in os.environ
    assert "LIVE_CUT_OVERLAY_DIR" not in os.environ
    assert "LIVE_CUT_FRONTEND_DIST" not in os.environ


def test_relaunch_and_apply_scripts_unset_stale_overlay_env(tmp_path: Path) -> None:
    from app.services.updater import render_apply_update_script

    fake_app = tmp_path / "LiveCut.app"
    log_file = tmp_path / "logs" / "updater.log"

    relaunch = render_relaunch_script(12345, fake_app, log_file)
    assert "unset LIVE_CUT_OVERLAY_VERSION LIVE_CUT_OVERLAY_DIR LIVE_CUT_FRONTEND_DIST" in relaunch
    relaunch_sh = tmp_path / "relaunch.sh"
    relaunch_sh.write_text(relaunch, encoding="utf-8")
    assert subprocess.run(["/bin/sh", "-n", str(relaunch_sh)], check=False).returncode == 0

    apply_script = render_apply_update_script(
        pid=12345,
        dmg_path=tmp_path / "LiveCut.dmg",
        target_app=fake_app,
        log_file=log_file,
    )
    assert (
        "unset LIVE_CUT_OVERLAY_VERSION LIVE_CUT_OVERLAY_DIR LIVE_CUT_FRONTEND_DIST"
        in apply_script
    )
    apply_sh = tmp_path / "apply.sh"
    apply_sh.write_text(apply_script, encoding="utf-8")
    assert subprocess.run(["/bin/sh", "-n", str(apply_sh)], check=False).returncode == 0
