from __future__ import annotations

import aiosqlite
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Optional

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS game_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    phase TEXT NOT NULL DEFAULT 'LOBBY',
    active_pitch_id INTEGER DEFAULT NULL,
    active_duel_id INTEGER DEFAULT NULL,
    crisis_text TEXT DEFAULT '',
    board_mode TEXT NOT NULL DEFAULT 'QR',
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS syndicates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    code_4 TEXT NOT NULL UNIQUE,
    leader_tg_id INTEGER NOT NULL,
    resource_name TEXT DEFAULT NULL,
    synergy_token TEXT NOT NULL UNIQUE,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS players (
    tg_id INTEGER PRIMARY KEY,
    username TEXT DEFAULT '',
    full_name TEXT NOT NULL,
    wallet INTEGER NOT NULL,
    syndicate_id INTEGER DEFAULT NULL REFERENCES syndicates(id) ON DELETE SET NULL,
    role TEXT NOT NULL DEFAULT 'MEMBER',
    widget_chat_id INTEGER DEFAULT NULL,
    widget_message_id INTEGER DEFAULT NULL,
    widget_kind TEXT DEFAULT NULL,
    legacy_mode INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS pitch_sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    syndicate_id INTEGER NOT NULL REFERENCES syndicates(id),
    speaker_tg_id INTEGER NOT NULL REFERENCES players(tg_id),
    case_title TEXT DEFAULT '',
    status TEXT NOT NULL DEFAULT 'RUNNING',
    start_price REAL NOT NULL DEFAULT 1.0,
    current_price REAL NOT NULL DEFAULT 1.0,
    deposit_amount INTEGER NOT NULL DEFAULT 0,
    total_volume INTEGER NOT NULL DEFAULT 0,
    royalty_paid INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    closed_at REAL DEFAULT NULL
);

CREATE TABLE IF NOT EXISTS positions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pitch_id INTEGER NOT NULL REFERENCES pitch_sessions(id),
    tg_id INTEGER NOT NULL REFERENCES players(tg_id),
    side TEXT NOT NULL CHECK (side IN ('LONG', 'SHORT')),
    margin INTEGER NOT NULL,
    leverage INTEGER NOT NULL,
    entry_price REAL NOT NULL,
    liq_price REAL NOT NULL,
    exit_price REAL DEFAULT NULL,
    pnl INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'OPEN',
    opened_at REAL NOT NULL,
    closed_at REAL DEFAULT NULL
);

CREATE INDEX IF NOT EXISTS idx_positions_pitch_status ON positions(pitch_id, status);
CREATE INDEX IF NOT EXISTS idx_positions_tg_status ON positions(tg_id, status);

CREATE TABLE IF NOT EXISTS candles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pitch_id INTEGER NOT NULL REFERENCES pitch_sessions(id),
    ts INTEGER NOT NULL,
    open REAL NOT NULL,
    high REAL NOT NULL,
    low REAL NOT NULL,
    close REAL NOT NULL,
    volume REAL NOT NULL DEFAULT 0.0
);

CREATE INDEX IF NOT EXISTS idx_candles_pitch_ts ON candles(pitch_id, ts);

CREATE TABLE IF NOT EXISTS synergy_alliances (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    syndicate_a INTEGER NOT NULL REFERENCES syndicates(id),
    syndicate_b INTEGER NOT NULL REFERENCES syndicates(id),
    bonus_each INTEGER NOT NULL DEFAULT 1000000,
    created_at REAL NOT NULL,
    UNIQUE(syndicate_a, syndicate_b)
);

CREATE TABLE IF NOT EXISTS duel_sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    syndicate_a INTEGER NOT NULL REFERENCES syndicates(id),
    syndicate_b INTEGER NOT NULL REFERENCES syndicates(id),
    choice_a TEXT DEFAULT NULL,
    choice_b TEXT DEFAULT NULL,
    deposit_each INTEGER NOT NULL DEFAULT 1000000,
    system_bonus INTEGER NOT NULL DEFAULT 1000000,
    status TEXT NOT NULL DEFAULT 'BETTING',
    outcome TEXT DEFAULT NULL,
    created_at REAL NOT NULL,
    resolved_at REAL DEFAULT NULL
);

CREATE TABLE IF NOT EXISTS duel_bets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    duel_id INTEGER NOT NULL REFERENCES duel_sessions(id),
    tg_id INTEGER NOT NULL REFERENCES players(tg_id),
    prediction TEXT NOT NULL,
    amount INTEGER NOT NULL,
    payout INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tg_id INTEGER DEFAULT NULL,
    syndicate_id INTEGER DEFAULT NULL,
    amount INTEGER NOT NULL,
    reason TEXT NOT NULL,
    ref_id TEXT DEFAULT '',
    created_at REAL NOT NULL
);
"""


class Database:
    """Async SQLite WAL persistence wrapper with explicit immediate transactions."""

    def __init__(self, path: str) -> None:
        self.path = path

    async def init(self) -> None:
        async with self.connect() as db:
            await db.executescript(SCHEMA_SQL)
            cur = await db.execute("SELECT 1 FROM game_state WHERE id = 1")
            if not await cur.fetchone():
                import time
                await db.execute(
                    "INSERT INTO game_state (id, phase, updated_at) VALUES (1, 'LOBBY', ?)",
                    (time.time(),),
                )
            await db.commit()

    @asynccontextmanager
    async def connect(self) -> AsyncIterator[aiosqlite.Connection]:
        db = await aiosqlite.connect(self.path, isolation_level=None)
        db.row_factory = aiosqlite.Row
        await db.execute("PRAGMA journal_mode=WAL")
        await db.execute("PRAGMA synchronous=NORMAL")
        await db.execute("PRAGMA foreign_keys=ON")
        await db.execute("PRAGMA busy_timeout=5000")
        try:
            yield db
        finally:
            await db.close()

    @asynccontextmanager
    async def tx(self) -> AsyncIterator[aiosqlite.Connection]:
        async with self.connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            try:
                yield db
            except Exception:
                await db.execute("ROLLBACK")
                raise
            else:
                await db.execute("COMMIT")


async def fetchone_dict(db: aiosqlite.Connection, sql: str, params: tuple[Any, ...] = ()) -> Optional[dict[str, Any]]:
    cur = await db.execute(sql, params)
    row = await cur.fetchone()
    return dict(row) if row else None


async def fetchall_dicts(db: aiosqlite.Connection, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    cur = await db.execute(sql, params)
    rows = await cur.fetchall()
    return [dict(r) for r in rows]
