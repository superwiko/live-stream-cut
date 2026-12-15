"""Unit tests for LiveCut v0.1.1 two-phase macOS self-updater and UI window cleanup."""

from __future__ import annotations

import asyncio
import os
import shlex
import signal
import stat
import subprocess
import sys
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

import desktop_entry
from app.config import AppConfig
from app.core.events import EventBus
from app.main import create_app
from app.services.updater import (
    AppUpdater,
    DownloadProgressFn,
    HttpJsonResult,
    check_github_release,
    detect_updatable_app_bundle,
    render_apply_update_script,
    validate_update_download_url,
)

TRUSTED_DMG_URL = (
    "https://github.com/superwiko/live-stream-cut/releases/download/v0.1.2/LiveCut-v0.1.2-arm64.dmg"
)


# ---------------------------------------------------------------------------
# 1. Updatable macOS .app bundle detection
# ---------------------------------------------------------------------------


def test_detect_updatable_app_bundle_scenarios(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Non-macOS
    bundle, can_update, reason = detect_updatable_app_bundle(system_name="Linux", frozen=True)
    assert bundle is None
    assert can_update is False
    assert reason is not None and "macOS" in reason

    # Dev mode (not frozen, no env override)
    monkeypatch.delenv("LIVE_CUT_SELF_UPDATE_TARGET_APP", raising=False)
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    bundle, can_update, reason = detect_updatable_app_bundle(system_name="Darwin")
    assert bundle is None
    assert can_update is False
    assert reason is not None and "源码开发模式" in reason

    # Mounted DMG inside /Volumes/
    bundle, can_update, reason = detect_updatable_app_bundle(
        system_name="Darwin",
        frozen=True,
        executable="/Volumes/LiveCut/LiveCut.app/Contents/MacOS/LiveCut",
        env={},
    )
    assert bundle is not None
    assert bundle.name == "LiveCut.app"
    assert can_update is False
    assert reason is not None and "应用程序" in reason

    # Writable LiveCut.app via LIVE_CUT_SELF_UPDATE_TARGET_APP env override
    writable_app = tmp_path / "Applications" / "LiveCut.app"
    writable_app.mkdir(parents=True)
    bundle, can_update, reason = detect_updatable_app_bundle(
        system_name="Darwin",
        frozen=False,
        env={"LIVE_CUT_SELF_UPDATE_TARGET_APP": str(writable_app)},
    )
    assert bundle == writable_app.resolve()
    assert can_update is True
    assert reason is None

    # Read-only parent directory -> False
    ro_parent = tmp_path / "ReadOnlyApps"
    ro_app = ro_parent / "LiveCut.app"
    ro_app.mkdir(parents=True)
    ro_parent.chmod(stat.S_IRUSR | stat.S_IXUSR)
    try:
        # Root user ignores chmod read-only, so only assert if os.access actually sees non-writable
        if not os.access(ro_parent, os.W_OK):
            bundle, can_update, reason = detect_updatable_app_bundle(
                system_name="Darwin",
                frozen=False,
                env={"LIVE_CUT_SELF_UPDATE_TARGET_APP": str(ro_app)},
            )
            assert bundle == ro_app.resolve()
            assert can_update is False
            assert reason is not None and "不可写" in reason
    finally:
        ro_parent.chmod(stat.S_IRWXU)


async def test_check_github_release_populates_can_self_update(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app_bundle = tmp_path / "LiveCut.app"
    app_bundle.mkdir()
    monkeypatch.setenv("LIVE_CUT_SELF_UPDATE_TARGET_APP", str(app_bundle))

    async def fake_get(_url: str, _headers: Mapping[str, str], _timeout: float) -> HttpJsonResult:
        return HttpJsonResult(
            status_code=200,
            payload={
                "tag_name": "v0.1.2",
                "name": "v0.1.2",
                "assets": [
                    {
                        "name": "LiveCut-v0.1.2-arm64.dmg",
                        "size": 12345,
                        "browser_download_url": TRUSTED_DMG_URL,
                    }
                ],
            },
        )

    res = await check_github_release("superwiko/live-stream-cut", "0.1.1", http_get=fake_get)
    assert res.has_update is True
    assert res.can_self_update is True
    assert res.self_update_reason is None


# ---------------------------------------------------------------------------
# 2. Trusted download URL validation
# ---------------------------------------------------------------------------


def test_validate_update_download_url() -> None:
    valid_urls = (
        TRUSTED_DMG_URL,
        "https://objects.githubusercontent.com/github-production-release-asset-123/LiveCut.dmg",
        "https://release-assets.githubusercontent.com/assets/LiveCut-arm64.DMG",
        "https://uploads.github.com/releases/LiveCut.dmg",
        "https://sub.githubusercontent.com/path/App.dmg?token=abc",
    )
    for url in valid_urls:
        assert validate_update_download_url(url) == url

    invalid_urls = (
        "",
        "http://github.com/superwiko/live-stream-cut/releases/download/v0.1.2/LiveCut.dmg",
        "https://evil.com/LiveCut.dmg",
        "https://evilgithub.com/LiveCut.dmg",
        "https://github.com.evil.com/LiveCut.dmg",
        "https://user:pass@github.com/superwiko/live-stream-cut/LiveCut.dmg",
        "https://github.com/superwiko/live-stream-cut/releases/download/v0.1.2/LiveCut.zip",
        "https://github.com/superwiko/live-stream-cut/LiveCut.dmg;rm -rf /",
        "https://github.com/superwiko/live-stream-cut/Live Cut.dmg",
        "https://github.com/superwiko/live-stream-cut/LiveCut.dmg\n",
        "file:///Applications/LiveCut.dmg",
    )
    for bad in invalid_urls:
        with pytest.raises(ValueError):
            validate_update_download_url(bad)


# ---------------------------------------------------------------------------
# 3. Atomic shell script rendering + /bin/sh -n syntax check
# ---------------------------------------------------------------------------


def test_render_apply_update_script_quoting_and_syntax(tmp_path: Path) -> None:
    tricky_dir = tmp_path / "dir with spaces & $(echo pwn)"
    dmg_path = tricky_dir / "LiveCut-v0.1.2-arm64.dmg"
    target_app = tricky_dir / "LiveCut.app"
    log_file = tricky_dir / "logs" / "updater.log"
    script_file = tmp_path / "apply_update.sh"

    script = render_apply_update_script(
        pid=42424,
        dmg_path=dmg_path,
        target_app=target_app,
        log_file=log_file,
        script_path=script_file,
    )

    assert f"DMG_PATH={shlex.quote(str(dmg_path))}" in script
    assert f"TARGET_APP={shlex.quote(str(target_app))}" in script
    assert f"BACKUP_APP={shlex.quote(f'{target_app}.bak.42424')}" in script
    assert f"LOG_FILE={shlex.quote(str(log_file))}" in script
    assert 'ditto "$SRC_APP" "$TARGET_APP"' in script
    assert 'xattr -cr "$TARGET_APP"' in script
    assert "rollback_and_relaunch" in script
    assert 'mv "$TARGET_APP" "$BACKUP_APP"' in script
    assert 'mv "$BACKUP_APP" "$TARGET_APP"' in script
    assert 'hdiutil attach -nobrowse -readonly -mountpoint "$MOUNT_DIR" "$DMG_PATH"' in script
    assert 'hdiutil detach -force "$MOUNT_DIR"' in script
    assert 'open "$TARGET_APP"' in script
    assert 'kill -0 "$APP_PID"' in script

    script_file.write_text(script, encoding="utf-8")
    check = subprocess.run(["/bin/sh", "-n", str(script_file)], capture_output=True, text=True)
    assert check.returncode == 0, f"sh -n failed: {check.stderr}"


# ---------------------------------------------------------------------------
# 4. Two-phase API flow: install -> ready_to_restart, then apply -> restarting
# ---------------------------------------------------------------------------


def test_api_install_rejects_when_cannot_self_update_or_bad_url(tmp_path: Path) -> None:
    # Cannot self-update -> 409
    updater_disabled = AppUpdater(
        detect_bundle_fn=lambda: (None, False, "当前为源码开发模式，请使用正式安装的 LiveCut.app"),
    )
    app = create_app(
        config=AppConfig(mode="sim", data_root=tmp_path / "d1"),
        app_updater=updater_disabled,
    )
    with TestClient(app) as client:
        st = client.get("/api/app/update/status")
        assert st.status_code == 200
        assert st.json()["can_self_update"] is False
        assert st.json()["state"] == "idle"

        r_409 = client.post("/api/app/update/install", json={"download_url": TRUSTED_DMG_URL})
        assert r_409.status_code == 409
        assert "源码开发模式" in r_409.json()["detail"]

    # Can self-update, but untrusted URL -> 422
    fake_app = tmp_path / "LiveCut.app"
    fake_app.mkdir()
    updater_enabled = AppUpdater(detect_bundle_fn=lambda: (fake_app, True, None))
    app2 = create_app(
        config=AppConfig(mode="sim", data_root=tmp_path / "d2"),
        app_updater=updater_enabled,
    )
    with TestClient(app2) as client:
        r_422 = client.post(
            "/api/app/update/install",
            json={"download_url": "https://evil.example.com/LiveCut.dmg"},
        )
        assert r_422.status_code == 422


def test_api_two_phase_install_and_apply_with_recording_guard(tmp_path: Path) -> None:
    fake_app = tmp_path / "Apps" / "LiveCut.app"
    fake_app.mkdir(parents=True)

    verified_paths: list[Path] = []
    spawned_scripts: list[Path] = []
    quit_calls: list[bool] = []

    async def fake_download(
        _url: str,
        part_path: Path,
        on_progress: DownloadProgressFn,
        cancel_event: asyncio.Event,
    ) -> None:
        assert not cancel_event.is_set()
        part_path.parent.mkdir(parents=True, exist_ok=True)
        payload = b"FAKE-DMG-CONTENT" * 128
        part_path.write_bytes(payload[: len(payload) // 2])
        on_progress(len(payload) // 2, len(payload), 102400.0)
        await asyncio.sleep(0.01)
        part_path.write_bytes(payload)
        on_progress(len(payload), len(payload), 204800.0)

    async def fake_verify(dmg_path: Path, cancel_event: asyncio.Event) -> None:
        assert not cancel_event.is_set()
        assert dmg_path.is_file()
        verified_paths.append(dmg_path)
        await asyncio.sleep(0.01)

    def fake_spawn(script_path: Path) -> None:
        assert script_path.is_file()
        spawned_scripts.append(script_path)

    updater = AppUpdater(
        detect_bundle_fn=lambda: (fake_app, True, None),
        download_fn=fake_download,
        verify_fn=fake_verify,
        spawn_helper_fn=fake_spawn,
        restart_delay_sec=0.05,
        progress_emit_interval_sec=0.05,
    )
    app = create_app(
        config=AppConfig(mode="sim", data_root=tmp_path / "data"),
        app_updater=updater,
    )

    with TestClient(app) as client:
        # Wire mock quit hook on app.state (simulating desktop_entry.py)
        app.state.request_app_quit = lambda: quit_calls.append(True)

        # Calling /apply before Phase 1 download/verify -> 409
        r_early = client.post("/api/app/update/apply")
        assert r_early.status_code == 409

        # Phase 1: POST /api/app/update/install -> downloads & verifies, stops at ready_to_restart!
        r_install = client.post(
            "/api/app/update/install",
            json={
                "download_url": TRUSTED_DMG_URL,
                "target_version": "0.1.2",
                "asset_name": "LiveCut-v0.1.2-arm64.dmg",
            },
        )
        assert r_install.status_code == 200
        assert r_install.json()["state"] in ("downloading", "verifying", "ready_to_restart")

        # Poll status until Phase 1 reaches ready_to_restart
        deadline = time.monotonic() + 3.0
        status_payload: dict[str, Any] = {}
        while time.monotonic() < deadline:
            status_payload = client.get("/api/app/update/status").json()
            if status_payload["state"] == "ready_to_restart":
                break
            time.sleep(0.02)

        assert status_payload["state"] == "ready_to_restart"
        assert status_payload["percent"] == 100.0
        assert status_payload["target_version"] == "0.1.2"
        assert status_payload["asset_name"] == "LiveCut-v0.1.2-arm64.dmg"
        assert len(verified_paths) == 1
        assert verified_paths[0].is_file()
        # CRITICAL: Phase 1 MUST NOT spawn helper or force quit!
        assert spawned_scripts == []
        assert quit_calls == []

        # Phase 2 guard: while recording is active, /apply MUST return 409 and NOT spawn/quit!
        app.state.runtime._record_state = "recording"
        r_busy = client.post("/api/app/update/apply")
        assert r_busy.status_code == 409
        assert "录制或导出中" in r_busy.json()["detail"]
        assert spawned_scripts == []
        assert quit_calls == []

        # Phase 2 guard: while master export is active, /apply MUST also return 409!
        app.state.runtime._record_state = "stopped"
        app.state.runtime._master_exporting_sessions.add("sess_1")
        r_export_busy = client.post("/api/app/update/apply")
        assert r_export_busy.status_code == 409
        app.state.runtime._master_exporting_sessions.clear()

        # Phase 2: once idle, POST /api/app/update/apply spawns helper & triggers request_quit!
        r_apply = client.post("/api/app/update/apply")
        assert r_apply.status_code == 200
        apply_body = r_apply.json()
        assert apply_body["state"] == "restarting"
        assert "重启" in apply_body["message"]
        assert len(spawned_scripts) == 1
        assert spawned_scripts[0].name == "apply_update.sh"

        # Wait briefly for delayed quit callback to fire
        quit_deadline = time.monotonic() + 2.0
        while time.monotonic() < quit_deadline and not quit_calls:
            time.sleep(0.02)
        assert quit_calls == [True]


# ---------------------------------------------------------------------------
# 5. Cancellation and WS progress events
# ---------------------------------------------------------------------------


async def test_updater_cancel_deletes_part_file_and_emits_ws_events(tmp_path: Path) -> None:
    fake_app = tmp_path / "LiveCut.app"
    fake_app.mkdir()
    events = EventBus()
    started_gate = asyncio.Event()
    created_part: list[Path] = []

    async def slow_download(
        _url: str,
        part_path: Path,
        on_progress: DownloadProgressFn,
        cancel_event: asyncio.Event,
    ) -> None:
        part_path.parent.mkdir(parents=True, exist_ok=True)
        part_path.write_bytes(b"partial-bytes")
        created_part.append(part_path)
        on_progress(13, 1000, 130.0)
        started_gate.set()
        await asyncio.wait_for(cancel_event.wait(), timeout=5.0)

    updater = AppUpdater(
        events=events,
        detect_bundle_fn=lambda: (fake_app, True, None),
        download_fn=slow_download,
    )

    received: list[dict[str, Any]] = []
    async with events.subscribe() as queue:
        st = await updater.start_install(
            tmp_path / "data",
            download_url=TRUSTED_DMG_URL,
            target_version="0.1.2",
        )
        assert st.state == "downloading"
        await asyncio.wait_for(started_gate.wait(), timeout=2.0)
        assert len(created_part) == 1
        assert created_part[0].is_file()

        cancelled = await updater.cancel_install()
        assert cancelled.state == "cancelled"
        assert not created_part[0].exists()

        while not queue.empty():
            frame = queue.get_nowait()
            if frame.type == "app_update_progress":
                received.append(frame.data)

    states = [item["state"] for item in received]
    assert "downloading" in states
    assert states[-1] == "cancelled"


def test_api_cancel_endpoint_cancels_active_download(tmp_path: Path) -> None:
    fake_app = tmp_path / "LiveCut.app"
    fake_app.mkdir()
    part_holder: list[Path] = []

    async def hanging_download(
        _url: str,
        part_path: Path,
        on_progress: DownloadProgressFn,
        cancel_event: asyncio.Event,
    ) -> None:
        part_path.parent.mkdir(parents=True, exist_ok=True)
        part_path.write_bytes(b"in-progress")
        part_holder.append(part_path)
        on_progress(11, 100, 100.0)
        await cancel_event.wait()

    updater = AppUpdater(
        detect_bundle_fn=lambda: (fake_app, True, None),
        download_fn=hanging_download,
    )
    app = create_app(
        config=AppConfig(mode="sim", data_root=tmp_path / "data"),
        app_updater=updater,
    )
    with TestClient(app) as client:
        r_start = client.post("/api/app/update/install", json={"download_url": TRUSTED_DMG_URL})
        assert r_start.status_code == 200
        assert r_start.json()["state"] == "downloading"

        # Allow download task to create the .part file
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not part_holder:
            time.sleep(0.01)

        r_cancel = client.post("/api/app/update/cancel")
        assert r_cancel.status_code == 200
        assert r_cancel.json()["state"] == "cancelled"
        if part_holder:
            assert not part_holder[0].exists()


# ---------------------------------------------------------------------------
# 6. Desktop entry UI window cleanup & version bump check
# ---------------------------------------------------------------------------


def test_close_ui_windows_targets_only_dedicated_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile_dir = desktop_entry.ui_window_profile_dir(tmp_path)
    profile_dir.mkdir(parents=True)

    terminated_proc = False

    class FakeProc:
        def poll(self) -> int | None:
            return None

        def terminate(self) -> None:
            nonlocal terminated_proc
            terminated_proc = True

        def wait(self, timeout: float | None = None) -> int:
            return 0

        def kill(self) -> None:
            pass

    chrome_bin = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
    pgrep_stdout = "\n".join(
        [
            f"55001 {chrome_bin} --app=http://127.0.0.1:8790 "
            f"--user-data-dir={profile_dir} --new-window",
            f"55002 {chrome_bin} --user-data-dir={profile_dir}-other",
            f"55003 {chrome_bin} "
            "--user-data-dir=/Users/me/Library/Application Support/Google/Chrome",
        ]
    )

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert cmd[0] == "pgrep"
        return subprocess.CompletedProcess(cmd, returncode=0, stdout=pgrep_stdout, stderr="")

    killed: list[tuple[int, int]] = []

    def fake_kill(pid: int, sig: int) -> None:
        killed.append((pid, sig))

    monkeypatch.setattr("desktop_entry.subprocess.run", fake_run)
    monkeypatch.setattr("desktop_entry.os.kill", fake_kill)

    desktop_entry._close_ui_windows(profile_dir, FakeProc())  # type: ignore[arg-type]

    assert terminated_proc is True
    assert killed == [(55001, signal.SIGTERM)]


def test_app_version_bumped_to_0_1_2() -> None:
    assert AppConfig().app_version == "0.1.2"


def test_macos_dock_reopen_hook_triggers_callback() -> None:
    import desktop_entry

    called: list[str] = []
    ok = desktop_entry._install_macos_reopen_hook(lambda: called.append("reopened"))
    assert ok is True
    import rumps.rumps as rumps_mod  # type: ignore[import-untyped]

    delegate = rumps_mod.NSApp.alloc().init()
    assert delegate.respondsToSelector_("applicationShouldHandleReopen:hasVisibleWindows:")
    assert delegate.applicationShouldHandleReopen_hasVisibleWindows_(None, False) is True
    assert called == ["reopened"]


def test_close_app_window_endpoint_invokes_hook(tmp_path: Path) -> None:
    closed: list[bool] = []
    app = create_app(config=AppConfig(mode="sim", data_root=tmp_path))
    app.state.close_ui_window = lambda: closed.append(True)
    with TestClient(app) as client:
        resp = client.post("/api/app/window/close")
        assert resp.status_code == 200
        assert resp.json() == {"ok": True}
    assert closed == [True]
