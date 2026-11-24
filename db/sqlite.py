from __future__ import annotations

import time
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Optional

import aiosqlite

DEFAULT_CASE_TEXT = "Відкриття ресторану у стилі «Без меню» у спальному районі"

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS game_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    is_active INTEGER NOT NULL DEFAULT 0,
    stage INTEGER NOT NULL DEFAULT 0,
    phase TEXT NOT NULL DEFAULT 'LOBBY',
    active_pitch_id INTEGER DEFAULT NULL,
    active_duel_id INTEGER DEFAULT NULL,
    crisis_text TEXT DEFAULT '',
    crisis_confirmed INTEGER NOT NULL DEFAULT 0,
    case_text TEXT DEFAULT 'Відкриття ресторану у стилі «Без меню» у спальному районі',
    pitch_deposit INTEGER NOT NULL DEFAULT 500000,
    initial_balance INTEGER NOT NULL DEFAULT 1000000,
    synergy_resources_json TEXT DEFAULT '',
    synergy_penalties_applied INTEGER NOT NULL DEFAULT 0,
    board_mode TEXT NOT NULL DEFAULT 'OFFLINE',
    board_theme TEXT NOT NULL DEFAULT 'DARK',
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS syndicates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    code_4 TEXT NOT NULL UNIQUE,
    leader_tg_id INTEGER NOT NULL,
    resource_name TEXT DEFAULT NULL,
    synergy_token TEXT NOT NULL UNIQUE,
    is_test INTEGER NOT NULL DEFAULT 0,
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
    trade_message_id INTEGER DEFAULT NULL,
    legacy_mode INTEGER NOT NULL DEFAULT 0,
    is_test INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS pitch_sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    syndicate_id INTEGER NOT NULL REFERENCES syndicates(id),
    speaker_tg_id INTEGER NOT NULL REFERENCES players(tg_id),
    case_title TEXT DEFAULT '',
    stage INTEGER NOT NULL DEFAULT 1,
    duration_sec INTEGER NOT NULL DEFAULT 120,
    is_duel INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'RUNNING',
    start_price REAL NOT NULL DEFAULT 1.0,
    current_price REAL NOT NULL DEFAULT 1.0,
    deposit_amount INTEGER NOT NULL DEFAULT 0,
    escrow_pool INTEGER NOT NULL DEFAULT 0,
    net_margin_in INTEGER NOT NULL DEFAULT 0,
    total_volume INTEGER NOT NULL DEFAULT 0,
    royalty_paid INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    started_at REAL DEFAULT NULL,
    closed_at REAL DEFAULT NULL
);

CREATE TABLE IF NOT EXISTS positions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pitch_id INTEGER NOT NULL REFERENCES pitch_sessions(id),
    tg_id INTEGER NOT NULL REFERENCES players(tg_id),
    side TEXT NOT NULL CHECK (side IN ('LONG', 'SHORT')),
    margin INTEGER NOT NULL,
    net_margin INTEGER NOT NULL DEFAULT 0,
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

CREATE TABLE IF NOT EXISTS synergy_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    syndicate_a INTEGER NOT NULL REFERENCES syndicates(id),
    syndicate_b INTEGER NOT NULL REFERENCES syndicates(id),
    confirmed_a INTEGER NOT NULL DEFAULT 0,
    confirmed_b INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'PENDING',
    created_at REAL NOT NULL,
    UNIQUE(syndicate_a, syndicate_b)
);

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


async def _ensure_columns(db: aiosqlite.Connection, table: str, cols: dict[str, str]) -> None:
    cur = await db.execute(f"PRAGMA table_info({table})")
    existing = {row[1] for row in await cur.fetchall()}
    for col_name, col_def in cols.items():
        if col_name not in existing:
            await db.execute(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_def}")


class Database:
    """Async SQLite WAL persistence wrapper with explicit immediate transactions."""

    def __init__(self, path: str) -> None:
        self.path = path

    async def init(self, initial_balance: int = 1_000_000) -> None:
        async with self.connect() as db:
            await db.executescript(SCHEMA_SQL)
            await _ensure_columns(
                db,
                "game_state",
                {
                    "is_active": "INTEGER NOT NULL DEFAULT 0",
                    "stage": "INTEGER NOT NULL DEFAULT 0",
                    "crisis_confirmed": "INTEGER NOT NULL DEFAULT 0",
                    "case_text": f"TEXT DEFAULT '{DEFAULT_CASE_TEXT}'",
                    "pitch_deposit": "INTEGER NOT NULL DEFAULT 500000",
                    "initial_balance": "INTEGER NOT NULL DEFAULT 1000000",
                    "synergy_resources_json": "TEXT DEFAULT ''",
                    "synergy_penalties_applied": "INTEGER NOT NULL DEFAULT 0",
                    "board_theme": "TEXT NOT NULL DEFAULT 'DARK'",
                },
            )
            await _ensure_columns(
                db,
                "syndicates",
                {"is_test": "INTEGER NOT NULL DEFAULT 0"},
            )
            await _ensure_columns(
                db,
                "players",
                {
                    "trade_message_id": "INTEGER DEFAULT NULL",
                    "is_test": "INTEGER NOT NULL DEFAULT 0",
                },
            )
            await _ensure_columns(
                db,
                "pitch_sessions",
                {
                    "stage": "INTEGER NOT NULL DEFAULT 1",
                    "duration_sec": "INTEGER NOT NULL DEFAULT 120",
                    "is_duel": "INTEGER NOT NULL DEFAULT 0",
                    "started_at": "REAL DEFAULT NULL",
                    "escrow_pool": "INTEGER NOT NULL DEFAULT 0",
                    "net_margin_in": "INTEGER NOT NULL DEFAULT 0",
                },
            )
            await _ensure_columns(
                db,
                "positions",
                {
                    "net_margin": "INTEGER NOT NULL DEFAULT 0",
                },
            )

            cur = await db.execute("SELECT 1 FROM game_state WHERE id = 1")
            if not await cur.fetchone():
                await db.execute(
                    "INSERT INTO game_state (id, is_active, stage, phase, initial_balance, board_mode, updated_at) VALUES (1, 0, 0, 'LOBBY', ?, 'OFFLINE', ?)",
                    (int(initial_balance), time.time()),
                )
            await db.commit()

    async def reset_all(self, initial_balance: Optional[int] = None) -> None:
        now = time.time()
        async with self.tx() as db:
            await db.execute("DELETE FROM duel_bets")
            await db.execute("DELETE FROM duel_sessions")
            await db.execute("DELETE FROM synergy_requests")
            await db.execute("DELETE FROM synergy_alliances")
            await db.execute("DELETE FROM positions")
            await db.execute("DELETE FROM candles")
            await db.execute("DELETE FROM pitch_sessions")
            await db.execute("DELETE FROM ledger")
            await db.execute("DELETE FROM players")
            await db.execute("DELETE FROM syndicates")
            try:
                await db.execute("DELETE FROM sqlite_sequence")
            except Exception:
                pass

            if initial_balance is not None:
                await db.execute(
                    """
                    UPDATE game_state
                    SET is_active = 0,
                        stage = 0,
                        phase = 'OFFLINE',
                        active_pitch_id = NULL,
                        active_duel_id = NULL,
                        crisis_text = '',
                        crisis_confirmed = 0,
                        case_text = ?,
                        pitch_deposit = 500000,
                        initial_balance = ?,
                        synergy_resources_json = '',
                        synergy_penalties_applied = 0,
                        board_mode = 'OFFLINE',
                        board_theme = 'DARK',
                        updated_at = ?
                    WHERE id = 1
                    """,
                    (DEFAULT_CASE_TEXT, int(initial_balance), now),
                )
            else:
                await db.execute(
                    """
                    UPDATE game_state
                    SET is_active = 0,
                        stage = 0,
                        phase = 'OFFLINE',
                        active_pitch_id = NULL,
                        active_duel_id = NULL,
                        crisis_text = '',
                        crisis_confirmed = 0,
                        case_text = ?,
                        pitch_deposit = 500000,
                        synergy_resources_json = '',
                        synergy_penalties_applied = 0,
                        board_mode = 'OFFLINE',
                        board_theme = 'DARK',
                        updated_at = ?
                    WHERE id = 1
                    """,
                    (DEFAULT_CASE_TEXT, now),
                )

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
