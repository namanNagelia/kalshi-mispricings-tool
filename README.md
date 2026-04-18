# Kalshi Trading Bot

An async Python bot that scans Kalshi markets, runs small trading strategies, and shows everything on a local web dashboard. It runs in **paper mode** (simulated fills, no API orders) or **live mode** (real orders on Kalshi).

> Current `config.yaml` is set to `mode: live` on `production` with a $5 bankroll. Change `mode` to `paper` before experimenting.

## What it does

| Strategy | Status | What it does |
|---|---|---|
| **Ladder arb** (`bot/strategies/ladder_arb.py`) | Built and tested. Hidden in the `run.py` menu | Looks at mutually exclusive events (for example "NYC high temp" brackets). If the sum of every bracket's YES ask is below 100¢ after taker fees, it buys every bracket. If the sum of YES bids is above 100¢, it buys NO on every bracket. If the full set doesn't qualify, it falls back to a **partial** set (the top N brackets). A partial *sell* is still riskless. A partial *buy* is **not**: you lose everything if an uncovered bracket wins. Only scans `Climate and Weather` by default. |
| **Market maker** (`bot/strategies/market_maker.py`) | Active (the only choice in `run.py`) | Finds markets with a spread of at least 3¢ that close within 5 days. Posts a post-only bid 1¢ above the best bid. Once it fills, it posts a sell at the ask. Cancels after a 2-minute timeout, when the spread narrows, or when it's outbid. Maker fee is 0. |
| **Spike fade** (`bot/strategies/spike_fade.py`) | Disabled | Polls 20 markets every 5 seconds and fades any move of 10¢ or more within 30 seconds. |

### Supporting pieces

- **Data** (`bot/client.py`): REST only. Reads markets through `GET /events?with_nested_markets=true`, which is about 50× fewer pages than `/markets`, and caches them for 60 seconds. Orderbooks come over direct HTTP because the SDK's orderbook call is broken. A token-bucket limiter keeps it at 20 reads/s and 10 writes/s.
- **Risk** (`bot/risk.py`): checks per-ticker contract caps, total exposure, the daily loss limit (which trips a kill switch saved in SQLite), the minimum balance, and that the price is valid.
- **Execution** (`bot/order_manager.py`, `bot/scheduler.py`): each strategy runs its own loop. Arb legs are grouped by event and checked by risk as a group before submission. The profit-taking loop exits positions at 2× the entry price or after a 1-hour TTL. Reconciliation syncs orders and fills with Kalshi, and P&L snapshots go to SQLite.
- **Dashboard** (`dashboard/`): FastAPI with SSE on `127.0.0.1:8000`. It shows positions, orders, fills, P&L, strategy stats and risk events. It has start/stop and kill-switch controls, and you can give it manual tickers for the market maker.

## Running

```bash
pip install -r requirements.txt
cp .env.example .env            # set KALSHI_API_KEY_ID
# private key path: config.yaml → api.private_key_path
python run.py --mode paper      # pick a strategy, then click "Start Trading" in the dashboard
pytest
```

---

## Does this match the "mispricing arbitrage engine" design?

Partly. The bot has the "mutually exclusive outcome" detector and the scaffolding around it (risk, paper trading, dashboard). Most of what makes the proposed design an *engine* is missing.

| Proposed component | Here? | Notes |
|---|---|---|
| **A. YES + NO binary arb** | ❌ Not built, and not needed | Kalshi runs a single book per market: the YES ask is defined as 100 − the best NO bid. So YES ask + NO ask on the same market is always exactly 100¢ and can't drop below $1. This opportunity doesn't exist on Kalshi. |
| **B. Cross-market logical arb** (e.g. BTC > 110k ≤ BTC > 105k) | ❌ | Nothing builds a relationship graph or enforces monotonicity across threshold markets. This is the biggest gap and the most interesting thing to build next. |
| **C. Mutually exclusive set arb** | ✅ (weather only) | `ladder_arb` does exactly this, including the sell side. It relies on Kalshi's `mutually_exclusive` event flag. It doesn't check that the event is also *exhaustive*, so a missing bracket breaks the guarantee. |
| 1. Data ingestion | ⚠️ REST polling only | `websockets` is in `requirements.txt` but never used. Scans run every 10–30 seconds, so latency is high. No historical price storage. |
| 2. Relationship engine | ❌ | The only relationship it understands is "same event + `mutually_exclusive`". No LLM or rule-based classifier, and no settlement-criteria comparison. |
| 3. Mispricing detection | ⚠️ | Uses executable orderbook prices and subtracts fees. But it only reads the **top of book**, never depth, and always trades 1 contract. |
| 4. Risk & execution | ⚠️ | Limits, kill switch and limit orders exist. **Partial fills are not unwound.** If one arb leg fails, the bot only logs `"partial fill risk! Manual review needed"` (`bot/scheduler.py`). |
| 5. Portfolio & performance | ✅ | SQLite tracks positions, fills, P&L snapshots and strategy stats, and the dashboard shows them. Uses SQLite and vanilla JS rather than the proposed Postgres, Redis and Next.js, which is fine at this scale. |
| Paper trading | ✅ | Paper fills are instant and always succeed, so paper P&L is optimistic for taker arbs. |
| Approve-before-trade mode | ❌ | Trading is either fully on or off. There's no queue of opportunities to approve one by one. |
| Statistical / model-driven trading | ❌ | No fair-probability model or external data. The market maker and spike fade are heuristics, not models. |
| Scan all markets | ❌ | Filtered to 6 categories with volume between 30k and 500k. Ladder arb is weather-only. |

### Known issues found while writing this

- **Fees are underestimated.** `calculate_taker_fee` in `bot/utils.py` truncates with `int()`, but Kalshi rounds **up**. For example, 1 contract at 50¢ is 1.75¢, which Kalshi charges as 2¢ and the bot counts as 1¢. Across an 8-bracket ladder the edge can be several cents smaller than the bot thinks. It also applies a 1.75¢/contract cap that isn't part of Kalshi's formula.
- **Partial buy arbs are labeled "arb" but are directional bets.** Treat them as statistical trades, not riskless ones.

### Suggested next steps (in order)

1. Fix fee rounding (`math.ceil` on the order total).
2. Unwind or hedge orphaned arb legs automatically.
3. Size by orderbook depth instead of always using 1 contract.
4. Switch orderbooks to the WebSocket feed.
5. Add threshold-ladder monotonicity checks. Group markets by `series_ticker` and close date, parse the strike, and flag any case where P(> higher strike) > P(> lower strike). That's design item **B**.
