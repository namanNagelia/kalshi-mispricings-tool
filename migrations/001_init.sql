-- Kill switch and runtime config
CREATE TABLE IF NOT EXISTS config_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

INSERT OR IGNORE INTO config_state (key, value) VALUES ('kill_switch', 'false');

-- Orders placed by the bot
CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id TEXT UNIQUE,
    ticker TEXT NOT NULL,
    event_ticker TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    strategy TEXT NOT NULL,
    side TEXT NOT NULL,          -- 'yes' or 'no'
    action TEXT NOT NULL,        -- 'buy' or 'sell'
    price_cents INTEGER NOT NULL,
    count INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',  -- pending, resting, filled, canceled, partial
    mode TEXT NOT NULL DEFAULT 'paper',      -- paper or live
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_orders_ticker ON orders(ticker);
CREATE INDEX IF NOT EXISTS idx_orders_status ON orders(status);
CREATE INDEX IF NOT EXISTS idx_orders_strategy ON orders(strategy);

-- Fills (executions)
CREATE TABLE IF NOT EXISTS fills (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    fill_id TEXT UNIQUE,
    order_id TEXT,
    ticker TEXT NOT NULL,
    event_ticker TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    strategy TEXT,
    side TEXT NOT NULL,
    action TEXT NOT NULL,
    price_cents INTEGER NOT NULL,
    count INTEGER NOT NULL,
    fee_cents INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    FOREIGN KEY (order_id) REFERENCES orders(order_id)
);

CREATE INDEX IF NOT EXISTS idx_fills_ticker ON fills(ticker);

-- Position tracking
CREATE TABLE IF NOT EXISTS positions (
    ticker TEXT PRIMARY KEY,
    event_ticker TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    yes_count INTEGER NOT NULL DEFAULT 0,
    no_count INTEGER NOT NULL DEFAULT 0,
    avg_price_cents REAL NOT NULL DEFAULT 0,
    avg_no_price_cents REAL NOT NULL DEFAULT 0,
    realized_pnl_cents INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    opened_at TEXT NOT NULL DEFAULT ''
);

-- PnL snapshots for equity curve
CREATE TABLE IF NOT EXISTS pnl_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    balance_cents INTEGER NOT NULL,
    equity_cents INTEGER NOT NULL,
    unrealized_pnl_cents INTEGER NOT NULL DEFAULT 0,
    realized_pnl_cents INTEGER NOT NULL DEFAULT 0,
    daily_pnl_cents INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Per-strategy stats
CREATE TABLE IF NOT EXISTS strategy_stats (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    strategy TEXT NOT NULL,
    signals_generated INTEGER NOT NULL DEFAULT 0,
    orders_placed INTEGER NOT NULL DEFAULT 0,
    orders_filled INTEGER NOT NULL DEFAULT 0,
    gross_pnl_cents INTEGER NOT NULL DEFAULT 0,
    fees_cents INTEGER NOT NULL DEFAULT 0,
    net_pnl_cents INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_strategy_stats_strategy ON strategy_stats(strategy);

-- Risk events log
CREATE TABLE IF NOT EXISTS risk_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_type TEXT NOT NULL,   -- kill_switch, position_limit, loss_limit, balance_limit
    reason TEXT NOT NULL,
    details TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
