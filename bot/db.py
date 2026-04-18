"""SQLite persistence with aiosqlite."""

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import aiosqlite

logger = logging.getLogger("kalshi_bot")


class Database:
    """Async SQLite database for bot state persistence."""

    def __init__(self, db_path: str = "kalshi_bot.db"):
        self.db_path = db_path
        self._db: Optional[aiosqlite.Connection] = None

    async def init(self):
        """Initialize database and run migrations."""
        self._db = await aiosqlite.connect(self.db_path)
        self._db.row_factory = aiosqlite.Row

        # Run migration
        migration_path = Path(__file__).parent.parent / "migrations" / "001_init.sql"
        if migration_path.exists():
            sql = migration_path.read_text()
            await self._db.executescript(sql)
            await self._db.commit()
            logger.info("Database initialized at %s", self.db_path)

        # Add columns for existing DBs (safe to call multiple times)
        for table, col, coldef in [
            ("orders", "event_ticker", "TEXT NOT NULL DEFAULT ''"),
            ("orders", "title", "TEXT NOT NULL DEFAULT ''"),
            ("fills", "event_ticker", "TEXT NOT NULL DEFAULT ''"),
            ("fills", "title", "TEXT NOT NULL DEFAULT ''"),
            ("positions", "event_ticker", "TEXT NOT NULL DEFAULT ''"),
            ("positions", "title", "TEXT NOT NULL DEFAULT ''"),
            ("positions", "avg_no_price_cents", "REAL NOT NULL DEFAULT 0"),
            ("positions", "opened_at", "TEXT NOT NULL DEFAULT ''"),
        ]:
            try:
                await self._db.execute(f"ALTER TABLE {table} ADD COLUMN {col} {coldef}")
                await self._db.commit()
            except Exception:
                pass  # Column already exists

    async def close(self):
        if self._db:
            await self._db.close()
            self._db = None

    def _now(self) -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

    # --- Config state (kill switch, etc.) ---

    async def get_config(self, key: str, default: str = "") -> str:
        async with self._db.execute(
            "SELECT value FROM config_state WHERE key = ?", (key,)
        ) as cursor:
            row = await cursor.fetchone()
            return row["value"] if row else default

    async def set_config(self, key: str, value: str):
        await self._db.execute(
            "INSERT OR REPLACE INTO config_state (key, value, updated_at) VALUES (?, ?, ?)",
            (key, value, self._now()),
        )
        await self._db.commit()

    async def is_kill_switch_active(self) -> bool:
        return (await self.get_config("kill_switch", "false")) == "true"

    async def set_kill_switch(self, active: bool):
        await self.set_config("kill_switch", "true" if active else "false")

    # --- Orders ---

    async def insert_order(
        self,
        order_id: Optional[str],
        ticker: str,
        strategy: str,
        side: str,
        action: str,
        price_cents: int,
        count: int,
        status: str = "pending",
        mode: str = "paper",
        event_ticker: str = "",
        title: str = "",
    ) -> int:
        now = self._now()
        cursor = await self._db.execute(
            """INSERT INTO orders (order_id, ticker, event_ticker, title, strategy, side, action, price_cents, count, status, mode, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (order_id, ticker, event_ticker, title, strategy, side, action, price_cents, count, status, mode, now, now),
        )
        await self._db.commit()
        return cursor.lastrowid

    async def update_order_status(self, order_id: str, status: str):
        await self._db.execute(
            "UPDATE orders SET status = ?, updated_at = ? WHERE order_id = ?",
            (status, self._now(), order_id),
        )
        await self._db.commit()

    async def get_orders(
        self,
        status: Optional[str] = None,
        strategy: Optional[str] = None,
        ticker: Optional[str] = None,
        limit: int = 50,
    ) -> list[dict]:
        query = "SELECT * FROM orders WHERE 1=1"
        params: list[Any] = []
        if status:
            query += " AND status = ?"
            params.append(status)
        if strategy:
            query += " AND strategy = ?"
            params.append(strategy)
        if ticker:
            query += " AND ticker = ?"
            params.append(ticker)
        query += " ORDER BY created_at DESC LIMIT ?"
        params.append(limit)

        async with self._db.execute(query, params) as cursor:
            rows = await cursor.fetchall()
            return [dict(row) for row in rows]

    async def get_resting_order_ids(self, strategy: Optional[str] = None, ticker: Optional[str] = None) -> list[str]:
        query = "SELECT order_id FROM orders WHERE status IN ('pending', 'resting')"
        params: list[Any] = []
        if strategy:
            query += " AND strategy = ?"
            params.append(strategy)
        if ticker:
            query += " AND ticker = ?"
            params.append(ticker)
        async with self._db.execute(query, params) as cursor:
            rows = await cursor.fetchall()
            return [row["order_id"] for row in rows if row["order_id"]]

    async def get_resting_orders(self, strategy: Optional[str] = None, ticker: Optional[str] = None) -> list[dict]:
        """Get full details of resting orders."""
        query = "SELECT * FROM orders WHERE status IN ('pending', 'resting')"
        params: list[Any] = []
        if strategy:
            query += " AND strategy = ?"
            params.append(strategy)
        if ticker:
            query += " AND ticker = ?"
            params.append(ticker)
        async with self._db.execute(query, params) as cursor:
            rows = await cursor.fetchall()
            return [dict(row) for row in rows]

    # --- Fills ---

    async def insert_fill(
        self,
        fill_id: Optional[str],
        order_id: Optional[str],
        ticker: str,
        strategy: Optional[str],
        side: str,
        action: str,
        price_cents: int,
        count: int,
        fee_cents: int = 0,
        event_ticker: str = "",
        title: str = "",
    ) -> int:
        cursor = await self._db.execute(
            """INSERT OR IGNORE INTO fills (fill_id, order_id, ticker, event_ticker, title, strategy, side, action, price_cents, count, fee_cents, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (fill_id, order_id, ticker, event_ticker, title, strategy, side, action, price_cents, count, fee_cents, self._now()),
        )
        await self._db.commit()
        return cursor.lastrowid

    async def get_fills(self, ticker: Optional[str] = None, limit: int = 50) -> list[dict]:
        if ticker:
            query = "SELECT * FROM fills WHERE ticker = ? ORDER BY created_at DESC LIMIT ?"
            params = (ticker, limit)
        else:
            query = "SELECT * FROM fills ORDER BY created_at DESC LIMIT ?"
            params = (limit,)
        async with self._db.execute(query, params) as cursor:
            rows = await cursor.fetchall()
            return [dict(row) for row in rows]

    async def fill_exists(self, fill_id: str) -> bool:
        async with self._db.execute(
            "SELECT 1 FROM fills WHERE fill_id = ?", (fill_id,)
        ) as cursor:
            return (await cursor.fetchone()) is not None

    async def fill_exists_for_order(self, order_id: str) -> bool:
        """Check if any fill exists for a given order_id."""
        async with self._db.execute(
            "SELECT 1 FROM fills WHERE order_id = ?", (order_id,)
        ) as cursor:
            return (await cursor.fetchone()) is not None

    async def get_order_by_id(self, order_id: str) -> Optional[dict]:
        """Get a single order by its order_id."""
        async with self._db.execute(
            "SELECT * FROM orders WHERE order_id = ?", (order_id,)
        ) as cursor:
            row = await cursor.fetchone()
            return dict(row) if row else None

    # --- Positions ---

    async def upsert_position(self, ticker: str, yes_count: int, no_count: int, avg_price_cents: float = 0, avg_no_price_cents: float = 0, realized_pnl_cents: int = 0, event_ticker: str = "", title: str = ""):
        now = self._now()
        await self._db.execute(
            """INSERT INTO positions (ticker, event_ticker, title, yes_count, no_count, avg_price_cents, avg_no_price_cents, realized_pnl_cents, updated_at, opened_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(ticker) DO UPDATE SET
                 event_ticker = excluded.event_ticker,
                 title = excluded.title,
                 yes_count = excluded.yes_count,
                 no_count = excluded.no_count,
                 avg_price_cents = excluded.avg_price_cents,
                 avg_no_price_cents = excluded.avg_no_price_cents,
                 realized_pnl_cents = excluded.realized_pnl_cents,
                 updated_at = excluded.updated_at,
                 opened_at = CASE
                   WHEN positions.yes_count = 0 AND positions.no_count = 0 THEN excluded.opened_at
                   ELSE positions.opened_at
                 END""",
            (ticker, event_ticker, title, yes_count, no_count, avg_price_cents, avg_no_price_cents, realized_pnl_cents, now, now),
        )
        await self._db.commit()

    async def get_position(self, ticker: str) -> Optional[dict]:
        async with self._db.execute(
            "SELECT * FROM positions WHERE ticker = ?", (ticker,)
        ) as cursor:
            row = await cursor.fetchone()
            return dict(row) if row else None

    async def get_all_positions(self) -> list[dict]:
        async with self._db.execute(
            "SELECT * FROM positions WHERE yes_count != 0 OR no_count != 0 ORDER BY updated_at DESC"
        ) as cursor:
            rows = await cursor.fetchall()
            return [dict(row) for row in rows]

    async def get_total_exposure_cents(self) -> int:
        """Sum of all position costs (approximate)."""
        async with self._db.execute(
            "SELECT COALESCE(SUM(yes_count * avg_price_cents + no_count * avg_no_price_cents), 0) as total FROM positions"
        ) as cursor:
            row = await cursor.fetchone()
            return int(row["total"]) if row else 0

    async def get_total_realized_pnl(self) -> int:
        """Sum of realized PnL across all positions (completed trades only)."""
        async with self._db.execute(
            "SELECT COALESCE(SUM(realized_pnl_cents), 0) as total FROM positions"
        ) as cursor:
            row = await cursor.fetchone()
            return int(row["total"]) if row else 0

    # --- PnL snapshots ---

    async def insert_pnl_snapshot(
        self,
        balance_cents: int,
        equity_cents: int,
        unrealized_pnl_cents: int = 0,
        realized_pnl_cents: int = 0,
        daily_pnl_cents: int = 0,
    ):
        await self._db.execute(
            """INSERT INTO pnl_snapshots (balance_cents, equity_cents, unrealized_pnl_cents, realized_pnl_cents, daily_pnl_cents, created_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (balance_cents, equity_cents, unrealized_pnl_cents, realized_pnl_cents, daily_pnl_cents, self._now()),
        )
        await self._db.commit()

    async def get_pnl_snapshots(self, limit: int = 100) -> list[dict]:
        async with self._db.execute(
            "SELECT * FROM pnl_snapshots ORDER BY created_at DESC LIMIT ?", (limit,)
        ) as cursor:
            rows = await cursor.fetchall()
            return [dict(row) for row in rows]

    async def get_daily_pnl(self) -> int:
        """Get today's PnL from the most recent snapshot."""
        async with self._db.execute(
            "SELECT daily_pnl_cents FROM pnl_snapshots ORDER BY created_at DESC LIMIT 1"
        ) as cursor:
            row = await cursor.fetchone()
            return row["daily_pnl_cents"] if row else 0

    async def get_start_of_day_equity(self) -> Optional[int]:
        """Get the first equity snapshot of today."""
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        async with self._db.execute(
            "SELECT equity_cents FROM pnl_snapshots WHERE created_at >= ? ORDER BY created_at ASC LIMIT 1",
            (today,),
        ) as cursor:
            row = await cursor.fetchone()
            return row["equity_cents"] if row else None

    # --- Strategy stats ---

    async def upsert_strategy_stats(self, strategy: str, **kwargs):
        existing = await self.get_strategy_stats(strategy)
        if existing:
            sets = ", ".join(f"{k} = ?" for k in kwargs)
            sets += ", updated_at = ?"
            vals = list(kwargs.values()) + [self._now(), strategy]
            await self._db.execute(
                f"UPDATE strategy_stats SET {sets} WHERE strategy = ?", vals
            )
        else:
            cols = ["strategy"] + list(kwargs.keys()) + ["updated_at"]
            placeholders = ", ".join("?" for _ in cols)
            vals = [strategy] + list(kwargs.values()) + [self._now()]
            await self._db.execute(
                f"INSERT INTO strategy_stats ({', '.join(cols)}) VALUES ({placeholders})", vals
            )
        await self._db.commit()

    async def increment_strategy_stat(self, strategy: str, field: str, amount: int = 1):
        await self._db.execute(
            f"UPDATE strategy_stats SET {field} = {field} + ?, updated_at = ? WHERE strategy = ?",
            (amount, self._now(), strategy),
        )
        if self._db.total_changes == 0:
            await self._db.execute(
                f"INSERT INTO strategy_stats (strategy, {field}, updated_at) VALUES (?, ?, ?)",
                (strategy, amount, self._now()),
            )
        await self._db.commit()

    async def get_strategy_stats(self, strategy: str) -> Optional[dict]:
        async with self._db.execute(
            "SELECT * FROM strategy_stats WHERE strategy = ?", (strategy,)
        ) as cursor:
            row = await cursor.fetchone()
            return dict(row) if row else None

    async def get_all_strategy_stats(self) -> list[dict]:
        async with self._db.execute("SELECT * FROM strategy_stats ORDER BY strategy") as cursor:
            rows = await cursor.fetchall()
            return [dict(row) for row in rows]

    # --- Risk events ---

    async def insert_risk_event(self, event_type: str, reason: str, details: str = ""):
        await self._db.execute(
            "INSERT INTO risk_events (event_type, reason, details, created_at) VALUES (?, ?, ?, ?)",
            (event_type, reason, details, self._now()),
        )
        await self._db.commit()

    async def get_risk_events(self, limit: int = 50) -> list[dict]:
        async with self._db.execute(
            "SELECT * FROM risk_events ORDER BY created_at DESC LIMIT ?", (limit,)
        ) as cursor:
            rows = await cursor.fetchall()
            return [dict(row) for row in rows]
