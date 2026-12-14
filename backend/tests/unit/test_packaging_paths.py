"""Unit tests for PyInstaller frozen path resolution and desktop launcher helpers."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from app.core.paths import (
    backend_root,
    default_selectors_resource,
    ensure_data_dirs,
    resources_dir,
    selectors_path,
)
from app.db.database import DatabaseManager, migrations_dir
from app.services.adapters.douyin_selectors import ensure_selectors_file


def test_frozen_resources_and_selectors_resolution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    meipass = tmp_path / "meipass"
    res_dir = meipass / "resources"
    res_dir.mkdir(parents=True)
    frozen_selectors = res_dir / "douyin_selectors.default.json"
    frozen_payload = {
        "version": "frozen-test-1",
        "note": "from meipass",
        "selectors": {
            "room_title": ["h1.title"],
            "live_ended_marker": [".ended"],
        },
    }
    frozen_selectors.write_text(json.dumps(frozen_payload), encoding="utf-8")

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(meipass), raising=False)

    assert backend_root() == meipass.resolve()
    assert resources_dir() == res_dir.resolve()
    assert default_selectors_resource() == frozen_selectors.resolve()

    data_root = tmp_path / "user_data"
    ensure_data_dirs(data_root)
    copied = selectors_path(data_root)
    assert copied.is_file()
    assert json.loads(copied.read_text(encoding="utf-8"))["version"] == "frozen-test-1"

    copied.unlink()
    copied_again = ensure_selectors_file(data_root)
    assert copied_again.is_file()
    assert json.loads(copied_again.read_text(encoding="utf-8"))["version"] == "frozen-test-1"


async def test_frozen_migrations_dir_and_migrate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    meipass = tmp_path / "meipass"
    mig_dir = meipass / "app" / "db" / "migrations"
    mig_dir.mkdir(parents=True)
    (mig_dir / "0001_test.sql").write_text(
        """
        CREATE TABLE IF NOT EXISTS schema_version (
            version INTEGER PRIMARY KEY,
            applied_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS frozen_probe (
            id INTEGER PRIMARY KEY
        );
        """,
        encoding="utf-8",
    )

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(meipass), raising=False)

    assert migrations_dir() == mig_dir.resolve()

    db = DatabaseManager(data_root=tmp_path / "db_data")
    try:
        was_empty, applied = await db.migrate()
        assert was_empty is True
        assert applied == [1]
        async with db.conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'frozen_probe'"
        ) as cur:
            row = await cur.fetchone()
        assert row is not None
    finally:
        await db.close()


def test_desktop_entry_configure_runtime_env_respects_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import desktop_entry

    meipass = tmp_path / "bundle_meipass"
    (meipass / "frontend_dist").mkdir(parents=True)
    (meipass / "frontend_dist" / "index.html").write_text("<html>ok</html>", encoding="utf-8")
    (meipass / "bin").mkdir(parents=True)
    (meipass / "bin" / "ffmpeg").write_bytes(b"#!/bin/sh\n")

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(meipass), raising=False)
    # Register keys with monkeypatch first so teardown always restores/deletes them
    for key in (
        "LIVE_CUT_FRONTEND_DIST",
        "LIVE_CUT_BUNDLED_BIN_DIR",
        "LIVE_CUT_MODE",
        "LIVE_CUT_HOST",
        "LIVE_CUT_PORT",
    ):
        monkeypatch.setenv(key, "")
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("LIVE_CUT_PORT", "19999")

    desktop_entry.configure_runtime_env()

    assert desktop_entry.os.environ["LIVE_CUT_MODE"] == "real"
    assert desktop_entry.os.environ["LIVE_CUT_PORT"] == "19999"
    assert desktop_entry.os.environ["LIVE_CUT_FRONTEND_DIST"] == str(
        (meipass / "frontend_dist").resolve()
    )
    assert desktop_entry.os.environ["LIVE_CUT_BUNDLED_BIN_DIR"] == str((meipass / "bin").resolve())
