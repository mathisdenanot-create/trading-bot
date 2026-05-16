from __future__ import annotations

import asyncio
import json
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

import aiosqlite

from core.types import Position, TradeResult, PerformanceMetrics

DB_PATH = Path("trading_bot.db")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS trades (
    id TEXT PRIMARY KEY,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    status TEXT NOT NULL,
    entry_price REAL,
    exit_price REAL,
    quantity REAL,
    sl_price REAL,
    tp_price REAL,
    liq_price REAL,
    pnl_net REAL,
    pnl_gross REAL,
    fees REAL,
    funding REAL,
    slippage_entry REAL,
    slippage_exit REAL,
    hold_time_hours REAL,
    mae REAL,
    mfe REAL,
    exit_reason TEXT,
    entry_time TEXT,
    exit_time TEXT,
    created_at TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS paper_trades (
    id TEXT PRIMARY KEY,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    status TEXT NOT NULL,
    entry_price REAL,
    exit_price REAL,
    quantity REAL,
    pnl_net REAL,
    exit_reason TEXT,
    entry_time TEXT,
    exit_time TEXT,
    created_at TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS performance_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    total_trades INTEGER,
    winning_trades INTEGER,
    win_rate REAL,
    profit_factor REAL,
    expectancy REAL,
    sharpe_ratio REAL,
    sortino_ratio REAL,
    calmar_ratio REAL,
    max_drawdown REAL,
    recovery_factor REAL,
    computed_at TEXT
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    level TEXT NOT NULL,
    module TEXT,
    trade_id TEXT,
    event TEXT,
    payload TEXT,
    created_at TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS settings (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS capital_snapshots (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp    TEXT NOT NULL,
    balance_usdt REAL NOT NULL,
    is_paper     INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS shadow_trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    live_trade_id TEXT NOT NULL,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    live_pnl_net REAL NOT NULL,
    shadow_pnl_net REAL NOT NULL,
    execution_delta REAL NOT NULL,
    live_fees REAL,
    shadow_fees REAL,
    live_slippage REAL,
    shadow_slippage REAL,
    exit_reason TEXT,
    created_at TEXT DEFAULT (datetime('now'))
);
"""


class Database:
    def __init__(self, path: Path = DB_PATH) -> None:
        self._path = path
        self._conn: Optional[aiosqlite.Connection] = None

    async def connect(self) -> None:
        self._conn = await aiosqlite.connect(self._path)
        self._conn.row_factory = aiosqlite.Row
        await self._conn.executescript(_SCHEMA)
        await self._conn.commit()

    async def close(self) -> None:
        if self._conn:
            await self._conn.close()
            self._conn = None

    async def save_trade(self, result: TradeResult, is_paper: bool = False) -> None:
        if self._conn is None:
            raise RuntimeError("Database.save_trade called before connect()")
        if is_paper:
            await self._conn.execute(
                """INSERT OR REPLACE INTO paper_trades
                (id, symbol, side, status, pnl_net, exit_reason, exit_time)
                VALUES (?,?,?,?,?,?,?)""",
                (
                    result.position_id, result.symbol, result.side.value, "closed",
                    result.pnl_net, result.exit_reason.value, result.timestamp.isoformat(),
                ),
            )
        else:
            await self._conn.execute(
                """INSERT OR REPLACE INTO trades
                (id, symbol, side, status, pnl_net, pnl_gross, fees, funding,
                 slippage_entry, slippage_exit, hold_time_hours, mae, mfe,
                 exit_reason, exit_time)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    result.position_id, result.symbol, result.side.value, "closed",
                    result.pnl_net, result.pnl_gross, result.fees, result.funding,
                    result.slippage_entry, result.slippage_exit,
                    result.hold_time_hours, result.mae, result.mfe,
                    result.exit_reason.value, result.timestamp.isoformat(),
                ),
            )
        await self._conn.commit()

    async def save_performance_snapshot(self, metrics: PerformanceMetrics) -> None:
        if self._conn is None:
            raise RuntimeError("Database.save_performance_snapshot called before connect()")
        await self._conn.execute(
            """INSERT INTO performance_snapshots
            (total_trades, winning_trades, win_rate, profit_factor, expectancy,
             sharpe_ratio, sortino_ratio, calmar_ratio, max_drawdown,
             recovery_factor, computed_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (
                metrics.total_trades, metrics.winning_trades, metrics.win_rate,
                metrics.profit_factor, metrics.expectancy, metrics.sharpe_ratio,
                metrics.sortino_ratio, metrics.calmar_ratio, metrics.max_drawdown,
                metrics.recovery_factor, metrics.computed_at.isoformat(),
            ),
        )
        await self._conn.commit()

    async def fetch_recent_trades(
        self, limit: int = 100, is_paper: bool = False
    ) -> list[dict[str, Any]]:
        table = "paper_trades" if is_paper else "trades"
        if self._conn is None:
            raise RuntimeError("Database.fetch_recent_trades called before connect()")
        async with self._conn.execute(
            f"SELECT * FROM {table} ORDER BY created_at DESC LIMIT ?", (limit,)
        ) as cursor:
            rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    async def get_setting(self, key: str) -> Optional[str]:
        if self._conn is None:
            raise RuntimeError("Database.get_setting called before connect()")
        async with self._conn.execute(
            "SELECT value FROM settings WHERE key = ?", (key,)
        ) as cursor:
            row = await cursor.fetchone()
        return row["value"] if row else None

    async def set_setting(self, key: str, value: str) -> None:
        if self._conn is None:
            raise RuntimeError("Database.set_setting called before connect()")
        await self._conn.execute(
            """INSERT INTO settings (key, value, updated_at)
               VALUES (?, ?, datetime('now'))
               ON CONFLICT(key) DO UPDATE SET value=excluded.value,
                                              updated_at=excluded.updated_at""",
            (key, value),
        )
        await self._conn.commit()

    async def save_capital_snapshot(self, balance_usdt: float, is_paper: bool) -> None:
        if self._conn is None:
            raise RuntimeError("Database.save_capital_snapshot called before connect()")
        await self._conn.execute(
            "INSERT INTO capital_snapshots (timestamp, balance_usdt, is_paper) VALUES (datetime('now'), ?, ?)",
            (balance_usdt, int(is_paper)),
        )
        await self._conn.commit()

    async def fetch_capital_history(
        self, hours: int = 24, is_paper: bool = False
    ) -> list[dict[str, Any]]:
        if self._conn is None:
            raise RuntimeError("Database.fetch_capital_history called before connect()")
        async with self._conn.execute(
            """SELECT timestamp, balance_usdt FROM capital_snapshots
               WHERE is_paper = ? AND timestamp >= datetime('now', ? || ' hours')
               ORDER BY timestamp ASC""",
            (int(is_paper), f"-{hours}"),
        ) as cursor:
            rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    async def save_shadow_trade(self, row: dict[str, Any]) -> None:
        if self._conn is None:
            raise RuntimeError("Database.save_shadow_trade called before connect()")
        await self._conn.execute(
            """INSERT INTO shadow_trades
            (live_trade_id, symbol, side, live_pnl_net, shadow_pnl_net,
             execution_delta, live_fees, shadow_fees, live_slippage,
             shadow_slippage, exit_reason)
            VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (
                row["live_trade_id"], row["symbol"], row["side"],
                row["live_pnl_net"], row["shadow_pnl_net"],
                row["execution_delta"], row.get("live_fees"),
                row.get("shadow_fees"), row.get("live_slippage"),
                row.get("shadow_slippage"), row.get("exit_reason"),
            ),
        )
        await self._conn.commit()

    async def fetch_shadow_trades(self, limit: int = 100) -> list[dict[str, Any]]:
        if self._conn is None:
            raise RuntimeError("Database.fetch_shadow_trades called before connect()")
        async with self._conn.execute(
            "SELECT * FROM shadow_trades ORDER BY created_at DESC LIMIT ?",
            (limit,),
        ) as cursor:
            rows = await cursor.fetchall()
        return [dict(row) for row in rows]
