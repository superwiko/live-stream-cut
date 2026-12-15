"""Async SQLite (WAL) connection helper, serialized transactions, and migration runner."""

from __future__ import annotations

import asyncio
import os
import re
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from weakref import WeakKeyDictionary

import aiosqlite

from app.core.clock import Clock, format_utc_iso, get_clock
from app.core.paths import db_path, ensure_data_dirs

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"
_MIGRATION_FILE_RE = re.compile(r"^(\d+)_.*\.sql$")
_TX_LOCKS: WeakKeyDictionary[aiosqlite.Connection, asyncio.Lock] = WeakKeyDictionary()


def _tx_lock(conn: aiosqlite.Connection) -> asyncio.Lock:
    lock = _TX_LOCKS.get(conn)
    if lock is None:
        lock = asyncio.Lock()
        _TX_LOCKS[conn] = lock
    return lock


async def open_connection(database_file: Path) -> aiosqlite.Connection:
    """Open an aiosqlite connection configured with WAL, foreign keys, and busy timeout."""
    database_file.parent.mkdir(parents=True, exist_ok=True)
    conn = await aiosqlite.connect(database_file)
    conn.row_factory = aiosqlite.Row
    await conn.execute("PRAGMA journal_mode = WAL;")
    await conn.execute("PRAGMA synchronous = NORMAL;")
    await conn.execute("PRAGMA foreign_keys = ON;")
    await conn.execute("PRAGMA busy_timeout = 5000;")
    return conn


@asynccontextmanager
async def transaction(conn: aiosqlite.Connection) -> AsyncIterator[aiosqlite.Connection]:
    """Run SQL statements in an explicit serialized transaction with automatic rollback on error."""
    async with _tx_lock(conn):
        await conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except Exception:
            await conn.rollback()
            raise
        else:
            await conn.commit()


def migrations_dir() -> Path:
    """Return SQL migrations directory (supports active overlay and PyInstaller bundles)."""
    overlay_dir = os.environ.get("LIVE_CUT_OVERLAY_DIR", "").strip()
    if overlay_dir:
        overlay_candidate = (
            Path(overlay_dir).expanduser().resolve() / "backend" / "app" / "db" / "migrations"
        )
        if overlay_candidate.is_dir():
            return overlay_candidate
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            candidate = (Path(str(meipass)) / "app" / "db" / "migrations").resolve()
            if candidate.is_dir():
                return candidate
        resources_candidate = (
            Path(sys.executable).resolve().parent.parent
            / "Resources"
            / "app"
            / "db"
            / "migrations"
        ).resolve()
        if resources_candidate.is_dir():
            return resources_candidate
    return MIGRATIONS_DIR


def _discover_migrations() -> list[tuple[int, Path]]:
    found: list[tuple[int, Path]] = []
    target_dir = migrations_dir()
    if not target_dir.exists():
        return found
    for sql_file in sorted(target_dir.iterdir()):
        match = _MIGRATION_FILE_RE.match(sql_file.name)
        if match and sql_file.is_file():
            found.append((int(match.group(1)), sql_file))
    found.sort(key=lambda item: item[0])
    return found


async def _get_applied_versions(conn: aiosqlite.Connection) -> set[int]:
    async with conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'schema_version'"
    ) as cursor:
        if await cursor.fetchone() is None:
            return set()
    async with conn.execute("SELECT version FROM schema_version") as cursor:
        rows = await cursor.fetchall()
    return {int(row[0]) for row in rows}


async def run_migrations(
    conn: aiosqlite.Connection,
    *,
    clock: Clock | None = None,
) -> tuple[bool, list[int]]:
    """Apply pending SQL migrations in ascending numeric order.

    Returns ``(was_empty_schema, newly_applied_versions)``.
    """
    applied = await _get_applied_versions(conn)
    was_empty = len(applied) == 0
    newly_applied: list[int] = []
    clk = clock or get_clock()

    for version, sql_path in _discover_migrations():
        if version in applied:
            continue
        sql_text = sql_path.read_text(encoding="utf-8")
        await conn.executescript(sql_text)
        await conn.execute("PRAGMA foreign_keys = ON;")
        await conn.execute(
            "INSERT INTO schema_version (version, applied_at) VALUES (?, ?)",
            (version, format_utc_iso(clk.now())),
        )
        await conn.commit()
        newly_applied.append(version)

    return was_empty, newly_applied


class DatabaseManager:
    """Lifecycle manager for the local SQLite database file."""

    def __init__(self, data_root: Path | None = None, clock: Clock | None = None) -> None:
        self._data_root = data_root
        self._clock = clock
        self._conn: aiosqlite.Connection | None = None

    @property
    def path(self) -> Path:
        return db_path(self._data_root)

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("DatabaseManager is not connected")
        return self._conn

    async def connect(self) -> aiosqlite.Connection:
        ensure_data_dirs(self._data_root)
        if self._conn is None:
            self._conn = await open_connection(self.path)
        return self._conn

    async def migrate(self) -> tuple[bool, list[int]]:
        conn = await self.connect()
        return await run_migrations(conn, clock=self._clock)

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None
