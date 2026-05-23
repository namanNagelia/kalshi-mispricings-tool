"""Kalshi REST client: request signing, rate limiting and retries.

Kalshi's API uses fixed-point dollar strings ("0.5600") and a single order
book quoted in YES prices with bid/ask sides. The rest of the bot works in
whole cents and "buy YES" / "buy NO". All translation happens in this file.
"""

import asyncio
import base64
import logging
import time
import uuid
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

import requests
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

from bot.config import BotConfig
from bot.models import Orderbook, OrderbookLevel, Portfolio, Position, RestingOrder

logger = logging.getLogger("kalshi_bot")

MARKET_CACHE_SEC = 60
MAX_ATTEMPTS = 5
PAGE_PAUSE_SEC = 0.15  # public endpoints return 429 if paged any faster


class KalshiError(Exception):
    """An HTTP error from Kalshi. `status` is the HTTP status code."""

    def __init__(self, status: int, message: str):
        super().__init__(f"Kalshi {status}: {message}")
        self.status = status


def to_cents(dollars) -> int:
    """'0.5600' -> 56."""
    return round(float(dollars or 0) * 100)


def to_count(fixed_point) -> int:
    """'10.00' -> 10.

    shortcut: fractional contracts round down, because the database stores
    whole contracts. Upgrade if the bot starts trading fractional sizes.
    """
    return int(float(fixed_point or 0))


class RateLimiter:
    """Spaces requests evenly, with separate budgets for reads and writes."""

    def __init__(self, reads_per_sec: int = 20, writes_per_sec: int = 10):
        self._interval = {False: 1 / reads_per_sec, True: 1 / writes_per_sec}
        self._next_slot = {False: 0.0, True: 0.0}

    def acquire(self, is_write: bool = False) -> float:
        """Reserve the next slot. Returns how long to wait for it, in seconds."""
        now = time.monotonic()
        slot = max(now, self._next_slot[is_write])
        self._next_slot[is_write] = slot + self._interval[is_write]
        return slot - now


class KalshiClientWrapper:
    """Async Kalshi client. Every method returns data in the bot's own units."""

    def __init__(self, config: BotConfig):
        self.config = config
        self._base_url = config.api.base_url
        self._session = requests.Session()
        self._private_key = None
        self._rate_limiter = RateLimiter(
            reads_per_sec=config.api.rate_limits.reads_per_sec,
            writes_per_sec=config.api.rate_limits.writes_per_sec,
        )
        self._markets: list[dict] = []
        self._by_ticker: dict[str, dict] = {}
        self._markets_fetched_at = 0.0
        self._market_fetch_lock = asyncio.Lock()

    # --- HTTP ---

    def _auth_headers(self, method: str, path: str) -> dict:
        """Sign timestamp + method + full path (no query string) with RSA-PSS."""
        if self._private_key is None:
            key_path = Path(self.config.api.private_key_path)
            if not key_path.is_absolute():
                key_path = Path(__file__).parent.parent / key_path
            self._private_key = serialization.load_pem_private_key(key_path.read_bytes(), password=None)

        timestamp = str(int(time.time() * 1000))
        message = timestamp + method + urlparse(self._base_url).path + path
        signature = self._private_key.sign(
            message.encode(),
            padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH),
            hashes.SHA256(),
        )
        return {
            "KALSHI-ACCESS-KEY": self.config.api.api_key_id,
            "KALSHI-ACCESS-TIMESTAMP": timestamp,
            "KALSHI-ACCESS-SIGNATURE": base64.b64encode(signature).decode(),
        }

    def _send(self, method, path, params, body, headers):
        """The blocking part of a request. Runs in a thread, parsing included,
        because the market list is big and the dashboard shares the event loop."""
        resp = self._session.request(
            method, self._base_url + path, params=params, json=body, headers=headers, timeout=30,
        )
        return resp, (resp.json() if resp.ok and resp.content else {})

    async def _request(self, method: str, path: str, params: Optional[dict] = None, body: Optional[dict] = None) -> dict:
        """Send one request. Retries rate limits and server errors with backoff."""
        is_write = method != "GET"
        needs_auth = path.startswith("/portfolio")

        for attempt in range(MAX_ATTEMPTS):
            wait = self._rate_limiter.acquire(is_write)
            if wait > 0:
                await asyncio.sleep(wait)

            headers = self._auth_headers(method, path) if needs_auth else {}
            resp, data = await asyncio.to_thread(self._send, method, path, params, body, headers)
            # A 5xx on a write may still have gone through, so only reads retry those.
            if resp.status_code == 429 or (resp.status_code >= 500 and not is_write):
                backoff = 2 ** attempt
                logger.warning("Kalshi %d on %s %s, retrying in %ds", resp.status_code, method, path, backoff)
                await asyncio.sleep(backoff)
                continue
            if not resp.ok:
                raise KalshiError(resp.status_code, f"{method} {path}: {resp.text[:300]}")
            return data

        raise KalshiError(resp.status_code, f"{method} {path}: gave up after {MAX_ATTEMPTS} attempts")

    async def _get_all_pages(self, path: str, key: str, params: dict) -> list[dict]:
        """Follow the cursor until the list under `key` is exhausted."""
        items = []
        params = dict(params)
        while True:
            data = await self._request("GET", path, params=params)
            items.extend(data.get(key) or [])
            if not data.get("cursor"):
                return items
            params["cursor"] = data["cursor"]
            await asyncio.sleep(PAGE_PAUSE_SEC)

    # --- Market data ---

    async def get_all_markets_via_events(
        self,
        categories: Optional[set[str]] = None,
        status: str = "open",
    ) -> list[dict]:
        """Every open market, fetched through /events with nested markets.

        Far fewer pages than listing /markets, and each event carries the
        category and mutually-exclusive flag we filter on. Cached for a minute.
        """
        async with self._market_fetch_lock:
            if not self._markets or time.monotonic() - self._markets_fetched_at > MARKET_CACHE_SEC:
                events = await self._get_all_pages(
                    "/events", "events",
                    {"status": status, "limit": 200, "with_nested_markets": "true"},
                )
                self._markets = [
                    _normalize_market(market, event)
                    for event in events
                    for market in event.get("markets") or []
                ]
                self._by_ticker = {m["ticker"]: m for m in self._markets}
                self._markets_fetched_at = time.monotonic()
                logger.info("Fetched %d markets from %d events", len(self._markets), len(events))

        if categories:
            return [m for m in self._markets if m["_category"] in categories]
        return self._markets

    def market(self, ticker: str) -> Optional[dict]:
        """A market from the last scan, if it was in it."""
        return self._by_ticker.get(ticker)

    async def get_market_orderbook(self, ticker: str, depth: int = 10) -> Orderbook:
        """Resting bids on each side. A YES ask is a NO bid at 100 minus the price."""
        data = await self._request("GET", f"/markets/{ticker}/orderbook", params={"depth": depth})
        book = data.get("orderbook_fp") or {}

        def levels(raw) -> list[OrderbookLevel]:
            return [OrderbookLevel(price=to_cents(price), quantity=to_count(size)) for price, size in raw or []]

        return Orderbook(
            ticker=ticker,
            yes_bids=levels(book.get("yes_dollars")),
            no_bids=levels(book.get("no_dollars")),
        )

    # --- Portfolio ---

    async def get_portfolio(self) -> Portfolio:
        """Balance, open positions and resting orders, straight from Kalshi."""
        balance, positions, orders = await asyncio.gather(
            self._request("GET", "/portfolio/balance"),
            self._get_all_pages("/portfolio/positions", "market_positions", {"limit": 200}),
            self._get_all_pages("/portfolio/orders", "orders", {"status": "resting", "limit": 200}),
        )
        return Portfolio(
            balance_cents=balance["balance"],
            positions=[
                Position(
                    ticker=p["ticker"],
                    # Kalshi signs the count: positive is YES, negative is NO.
                    side="yes" if float(p["position_fp"]) > 0 else "no",
                    count=abs(to_count(p["position_fp"])),
                    cost_cents=to_cents(p["market_exposure_dollars"]),
                    realized_pnl_cents=to_cents(p["realized_pnl_dollars"]),
                )
                for p in positions
                if to_count(p["position_fp"]) != 0
            ],
            orders=[
                RestingOrder(
                    order_id=o["order_id"],
                    ticker=o["ticker"],
                    side=o["outcome_side"],
                    price_cents=to_cents(o[f"{o['outcome_side']}_price_dollars"]),
                    remaining=to_count(o["remaining_count_fp"]),
                    created_at=o["created_time"],
                )
                for o in orders
            ],
        )

    # --- Orders ---

    async def create_order(
        self,
        ticker: str,
        action: str,
        side: str,
        count: int,
        price_cents: int,
        post_only: bool = True,
        client_order_id: Optional[str] = None,
    ) -> dict:
        """Place a limit order. Returns order_id, filled and remaining counts.

        Post-only orders rest on the book. Anything else is a taker order and is
        sent immediate-or-cancel, so an unfilled arbitrage leg never lingers.
        """
        # One book, quoted in YES prices: buying NO at 30c is asking YES at 70c.
        wants_yes = (side == "yes") == (action == "buy")
        yes_price = price_cents if side == "yes" else 100 - price_cents

        data = await self._request("POST", "/portfolio/events/orders", body={
            "ticker": ticker,
            # Rate-limit retries reuse this id, so they cannot place a second order.
            "client_order_id": client_order_id or str(uuid.uuid4()),
            "side": "bid" if wants_yes else "ask",
            "count": f"{count}.00",
            "price": f"{yes_price / 100:.4f}",
            "time_in_force": "good_till_canceled" if post_only else "immediate_or_cancel",
            "post_only": post_only,
            "self_trade_prevention_type": "taker_at_cross",
        })
        return {
            "order_id": data["order_id"],
            "filled": to_count(data.get("fill_count")),
            "remaining": to_count(data.get("remaining_count")),
        }

    async def cancel_order(self, order_id: str, ticker: str) -> None:
        """Cancel a resting order. Kalshi needs the ticker to find the order's shard."""
        await self._request("DELETE", f"/portfolio/events/orders/{order_id}", params={"market_ticker": ticker})


def _normalize_market(market: dict, event: dict) -> dict:
    """Add cent prices, whole-contract volumes and event metadata to a raw market."""
    market["title"] = market.get("title", "").replace("**", "")  # Kalshi bolds words with markdown
    market["yes_bid"] = to_cents(market.get("yes_bid_dollars"))
    market["yes_ask"] = to_cents(market.get("yes_ask_dollars"))
    market["volume"] = to_count(market.get("volume_fp"))
    market["open_interest"] = to_count(market.get("open_interest_fp"))
    # shortcut: the bot prices in whole cents, so strategies skip sub-cent markets.
    # Upgrade if those markets become worth trading.
    market["_whole_cents"] = market.get("price_level_structure", "linear_cent") == "linear_cent"
    market.setdefault("event_ticker", event.get("event_ticker", ""))
    market["_series_ticker"] = event.get("series_ticker", "")
    market["_event_title"] = event.get("title", "")
    # Kalshi ignores the middle part of the path, which is normally a readable slug.
    market["_url"] = f"https://kalshi.com/markets/{event.get('series_ticker', '')}/x/{market['event_ticker']}".lower()
    market["_category"] = event.get("category", "")
    market["_mutually_exclusive"] = event.get("mutually_exclusive", False)
    return market
