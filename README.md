# kalshi mispricings tool

a python bot that scans [kalshi](https://kalshi.com) for prices that don't add up and shows them on a local dashboard. it never trades on its own. you hit trade or skip, and it only sends an order after a risk check.

no database. positions and resting orders are read straight from your kalshi account.

## strategies

### wide spreads (market maker)

`bot/strategies/market_maker.py`

looks for markets with a wide gap between the bid and the ask that close within 5 days.

- if you approve one, it posts a bid 1 cent above the best bid
- when that fills, it offers the contract back at the ask
- if the bid sits unfilled for 2 minutes, it cancels

both orders rest on the book, so neither pays a taker fee. the profit is the spread.

### ladders (arbitrage)

`bot/strategies/ladder_arb.py`

some events are a set of brackets where only one can win, like tomorrow's high temp in nyc. the winner pays $1, so the prices should add up to about $1. when they don't:

- yes on every bracket costs less than $1 total → buy them all
- the yes bids add up to more than $1 → buy no on each of those

the edge is counted after taker fees, and it needs at least 3 cents to show up. an event only counts if every bracket is open and tradable, so a missing bracket can't fake a mispricing.

## run it

needs python 3.10+ and a kalshi api key.

```bash
pip install -r requirements.txt
cp .env.example .env          # set KALSHI_API_KEY_ID
python run.py --mode paper    # dry run
python run.py --mode live     # real orders, real money
```

point `api.private_key_path` in `config.yaml` at your key file, then open `http://127.0.0.1:8000`. the risk limits and strategy thresholds live in `config.yaml` too.

`pytest` runs the tests. none of them touch the network.

## roadmap

- unwind a ladder when one leg doesn't fill. right now it stops and tells you
- check that a ladder's brackets cover every outcome instead of trusting kalshi's flag
- streaming prices over websocket instead of polling every 10 to 30 seconds
- exact sub-cent fees, so thin edges stop getting rounded away
- remember skipped opportunities and managed bids across restarts
- more strategies

## disclaimer

for research and learning. live mode uses real money, so use it at your own risk.
