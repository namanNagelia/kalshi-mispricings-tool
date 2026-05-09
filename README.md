# Kalshi Mispricings Tool

An async Python trading bot for [Kalshi](https://kalshi.com) prediction markets. It scans live markets for structural mispricings, trades them through a risk-checked order pipeline, and streams everything to a local dashboard. It runs in **paper mode** (simulated fills) or **live mode** (real orders).

```
                 ┌──────────────┐
 Kalshi REST ──▶ │    client    │  rate-limited, cached market + orderbook reads
                 └──────┬───────┘
                        ▼
                 ┌──────────────┐     ┌────────────┐
                 │  strategies  │ ──▶ │    risk    │  position caps, exposure,
                 └──────────────┘     └─────┬──────┘  daily loss, kill switch
                                            ▼
                 ┌──────────────┐     ┌────────────┐
                 │  dashboard   │ ◀── │   orders   │  paper or live execution,
                 │ FastAPI + SSE│     │  + SQLite  │  reconciliation, P&L
                 └──────────────┘     └────────────┘
```

## Strategies

**Ladder arbitrage** — `bot/strategies/ladder_arb.py`

Kalshi lists some events as a set of mutually exclusive brackets (for example, tomorrow's high temperature in NYC), where exactly one bracket settles at $1. The strategy reads every bracket's orderbook and looks for two conditions after taker fees:

- the YES asks sum to **less than 100¢** → buy YES on every bracket and lock in the difference
- the YES bids sum to **more than 100¢** → buy NO on every bracket

When the full set does not qualify it can fall back to the top N brackets. A partial sell is still riskless; a partial buy is a directional bet and is treated as one.

**Market maker** — `bot/strategies/market_maker.py`

Finds markets with a wide spread that close within a few days, posts a post-only bid one cent inside the best bid, and quotes the ask once filled. Orders are cancelled on timeout, when the spread closes, or when outbid. Post-only orders pay no maker fee.

**Spike fade** — `bot/strategies/spike_fade.py`

Polls a watchlist and fades sharp moves over a short window. Disabled by default.

## How it works

| Layer | File | What it does |
|---|---|---|
| Data | `bot/client.py` | Pulls markets through the nested events endpoint (far fewer pages than listing markets), caches them for 60 seconds, and throttles reads and writes with a token bucket. |
| Risk | `bot/risk.py` | Checks every order against per-market contract caps, total exposure, minimum balance and a daily loss limit. Breaching the loss limit trips a kill switch that persists across restarts. |
| Execution | `bot/order_manager.py`, `bot/scheduler.py` | Each strategy runs its own loop. Arbitrage legs are grouped by event and risk-checked as a unit. A profit-taking loop exits at a target multiple or after a time limit, and a reconciliation loop syncs orders and fills with the exchange. |
| Storage | `bot/db.py`, `migrations/` | SQLite holds orders, fills, positions, P&L snapshots, per-strategy stats and risk events. |
| Dashboard | `dashboard/` | FastAPI app with a server-sent-events stream. Shows positions, orders, fills, P&L and risk events, with start/stop and kill-switch controls. |

## Quick start

Requires Python 3.10+ and a Kalshi API key (key ID plus RSA private key).

```bash
pip install -r requirements.txt
cp .env.example .env              # set KALSHI_API_KEY_ID
```

In `config.yaml`, point `api.private_key_path` at your private key file and check `mode` and `api.environment` before you run anything. **Start with `mode: paper`.**

```bash
python run.py --mode paper        # pick a strategy at the prompt
```

Then open `http://127.0.0.1:8000` and press **Start Trading**.

Useful flags: `--config <path>` to use another config file, `--no-dashboard` to run headless.

## Configuration

Everything is in `config.yaml`:

- `capital`, `risk` — bankroll, per-market caps, exposure limit, daily loss limit, profit target
- `market_filters` — categories and the volume band to scan
- `strategies.*` — per-strategy thresholds such as minimum edge, minimum spread, scan interval and timeouts

## Tests

```bash
pytest
```

48 tests cover the ladder arbitrage maths, market-maker order logic, the order manager and the risk checks.

## Limitations

This is a working research bot, not a finished trading system. Known gaps:

- **Fee rounding.** The fee estimate truncates where Kalshi rounds up, so thin edges are overstated by up to a cent per leg.
- **Orphaned legs.** If one leg of an arbitrage fails to fill, the bot logs it for manual review instead of unwinding.
- **Top of book only.** Sizing is fixed at one contract and ignores depth.
- **Polling, not streaming.** Market data comes from REST on a 10–30 second cycle.
- **Optimistic paper fills.** Paper orders fill instantly at the quoted price.
- **Exhaustiveness.** Ladder arbitrage trusts Kalshi's mutually-exclusive flag and does not verify that the brackets cover every outcome.

## Roadmap

1. Correct fee rounding and automatic unwinding of orphaned legs
2. Depth-aware sizing
3. WebSocket orderbook feed
4. Cross-market consistency checks: flag threshold markets where a higher strike is priced above a lower one

## Disclaimer

For research and education. Live mode places real orders with real money; use it at your own risk.
