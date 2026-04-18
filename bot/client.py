"""Kalshi SDK wrapper with rate limiting, retry, and async compatibility."""

import asyncio
import logging
import time
import uuid
from pathlib import Path
from threading import Lock
from typing import Any, Optional

import requests

from bot.config import BotConfig
from bot.models import Market, Orderbook, OrderbookLevel

logger = logging.getLogger("kalshi_bot")


class RateLimiter:
    """Token bucket rate limiter with separate read/write budgets."""

    def __init__(self, reads_per_sec: int = 20, writes_per_sec: int = 10):
        self._read_tokens = float(reads_per_sec)
        self._write_tokens = float(writes_per_sec)
        self._max_read = float(reads_per_sec)
        self._max_write = float(writes_per_sec)
        self._last_refill = time.monotonic()
        self._lock = Lock()

    def _refill(self):
        now = time.monotonic()
        elapsed = now - self._last_refill
        self._read_tokens = min(self._max_read, self._read_tokens + elapsed * self._max_read)
        self._write_tokens = min(self._max_write, self._write_tokens + elapsed * self._max_write)
        self._last_refill = now

    def acquire(self, is_write: bool = False) -> float:
        """Acquire a token. Returns wait time in seconds (0 if immediate)."""
        with self._lock:
            self._refill()
            tokens = self._write_tokens if is_write else self._read_tokens
            if tokens >= 1.0:
                if is_write:
                    self._write_tokens -= 1.0
                else:
                    self._read_tokens -= 1.0
                return 0.0
            # Calculate wait time
            rate = self._max_write if is_write else self._max_read
            wait = (1.0 - tokens) / rate
            return wait


class KalshiClientWrapper:
    """Async wrapper around the kalshi_python SDK with rate limiting and retry."""

    def __init__(self, config: BotConfig):
        self.config = config
        self._client = None
        self._rate_limiter = RateLimiter(
            reads_per_sec=config.api.rate_limits.reads_per_sec,
            writes_per_sec=config.api.rate_limits.writes_per_sec,
        )
        self._market_cache: dict[str, tuple[float, list]] = {}
        self._market_fetch_lock = asyncio.Lock()

    def _init_client(self):
        """Lazily initialize the Kalshi SDK client."""
        if self._client is not None:
            return

        from kalshi_python import Configuration, KalshiClient

        cfg = Configuration(host=self.config.api.base_url)

        # Load private key
        key_path = Path(self.config.api.private_key_path)
        if not key_path.is_absolute():
            key_path = Path(__file__).parent.parent / key_path
        with open(key_path) as f:
            cfg.private_key_pem = f.read()

        cfg.api_key_id = self.config.api.api_key_id

        self._client = KalshiClient(cfg)
        logger.info("Kalshi client initialized (env=%s)", self.config.api.environment)

    async def _call(self, method_name: str, *args, is_write: bool = False, **kwargs) -> Any:
        """Call an SDK method with rate limiting, retry, and async wrapping."""
        self._init_client()

        max_retries = 3
        for attempt in range(max_retries):
            # Rate limit
            wait = self._rate_limiter.acquire(is_write=is_write)
            if wait > 0:
                await asyncio.sleep(wait)

            try:
                method = getattr(self._client, method_name)
                result = await asyncio.to_thread(method, *args, **kwargs)
                return result
            except Exception as e:
                err_str = str(e)
                status = getattr(e, 'status', None)

                if status == 429 or '429' in err_str:
                    backoff = (2 ** attempt) * 0.5
                    logger.warning("Rate limited (429), backing off %.1fs (attempt %d)", backoff, attempt + 1)
                    await asyncio.sleep(backoff)
                    continue

                if status and status >= 500:
                    backoff = (2 ** attempt) * 1.0
                    logger.warning("Server error %s, backing off %.1fs (attempt %d)", status, backoff, attempt + 1)
                    await asyncio.sleep(backoff)
                    continue

                raise

        raise RuntimeError(f"Max retries exceeded for {method_name}")

    # --- Market data methods ---

    async def get_markets(
        self,
        series_ticker: Optional[str] = None,
        event_ticker: Optional[str] = None,
        status: str = "open",
        limit: int = 100,
        cursor: Optional[str] = None,
    ) -> dict:
        kwargs = {"limit": limit, "status": status}
        if series_ticker:
            kwargs["series_ticker"] = series_ticker
        if event_ticker:
            kwargs["event_ticker"] = event_ticker
        if cursor:
            kwargs["cursor"] = cursor
        return await self._call("get_markets", **kwargs)

    async def get_all_markets_via_events(
        self,
        categories: Optional[set[str]] = None,
        status: str = "open",
    ) -> list[dict]:
        """Fetch all markets via the events endpoint with nested markets.

        This is ~50x faster than paginating /markets directly (19 pages vs 1000+).
        Events include category info so we can filter client-side.
        Results cached for 60 seconds with an asyncio lock for dedup.
        """
        cache_key = f"events:{status}"

        # Fast path: check cache without lock
        now = time.monotonic()
        if cache_key in self._market_cache:
            cached_time, cached_data = self._market_cache[cache_key]
            if now - cached_time < 60:
                if categories:
                    return [m for m in cached_data if m.get("_category") in categories]
                return cached_data

        async with self._market_fetch_lock:
            now = time.monotonic()
            if cache_key in self._market_cache:
                cached_time, cached_data = self._market_cache[cache_key]
                if now - cached_time < 60:
                    if categories:
                        return [m for m in cached_data if m.get("_category") in categories]
                    return cached_data

            base_url = self.config.api.base_url

            def _fetch_all():
                import time as _time
                session = requests.Session()
                all_markets = []
                cursor = None
                page = 0
                while True:
                    params = {"status": status, "limit": 200, "with_nested_markets": "true"}
                    if cursor:
                        params["cursor"] = cursor

                    for attempt in range(8):
                        resp = session.get(f"{base_url}/events", params=params)
                        if resp.status_code == 429:
                            wait = 2.0 * (2 ** attempt)
                            logger.warning("429 on events page %d, backing off %.0fs (attempt %d/8)", page, wait, attempt + 1)
                            _time.sleep(wait)
                            continue
                        resp.raise_for_status()
                        break
                    else:
                        raise RuntimeError(f"Too many 429s paginating events (page {page})")

                    data = resp.json()
                    for event in data.get("events", []):
                        cat = event.get("category", "")
                        evt_ticker = event.get("event_ticker", "")
                        ser_ticker = event.get("series_ticker", "")
                        mutually_exclusive = event.get("mutually_exclusive", False)
                        for m in event.get("markets", []):
                            # Inject event-level metadata into each market
                            m["_category"] = cat
                            m["_mutually_exclusive"] = mutually_exclusive
                            # Set standard fields if missing from nested data
                            m.setdefault("event_ticker", evt_ticker)
                            m.setdefault("series_ticker", ser_ticker)
                            m["_series_ticker"] = ser_ticker
                            all_markets.append(m)

                    cursor = data.get("cursor")
                    page += 1
                    if not cursor:
                        break
                    _time.sleep(0.15)
                return all_markets

            result = await asyncio.to_thread(_fetch_all)
            self._market_cache[cache_key] = (time.monotonic(), result)
            logger.info("Fetched %d markets from events in %d pages", len(result), page if 'page' in dir() else len(result) // 200 + 1)

            if categories:
                filtered = [m for m in result if m.get("_category") in categories]
                logger.info("Filtered to %d markets in categories: %s", len(filtered), categories)
                return filtered
            return result

    async def get_market_orderbook(self, ticker: str, depth: int = 10) -> Orderbook:
        """Fetch orderbook via direct HTTP (SDK has a parsing bug with yes/no fields)."""
        wait = self._rate_limiter.acquire(is_write=False)
        if wait > 0:
            await asyncio.sleep(wait)

        base_url = self.config.api.base_url

        def _fetch():
            import time as _time
            for attempt in range(4):
                resp = requests.get(f"{base_url}/markets/{ticker}/orderbook", params={"depth": depth})
                if resp.status_code == 429:
                    _time.sleep(1.0 * (2 ** attempt))
                    continue
                resp.raise_for_status()
                return resp.json()
            raise RuntimeError(f"429 fetching orderbook for {ticker}")

        data = await asyncio.to_thread(_fetch)
        ob = data.get("orderbook", {}) or {}

        def parse_levels(raw_list) -> list[OrderbookLevel]:
            if not raw_list:
                return []
            levels = []
            for entry in raw_list:
                if isinstance(entry, (list, tuple)) and len(entry) >= 2:
                    levels.append(OrderbookLevel(price=int(entry[0]), quantity=int(entry[1])))
            return levels

        return Orderbook(
            ticker=ticker,
            yes_bids=parse_levels(ob.get("yes") or []),
            no_bids=parse_levels(ob.get("no") or []),
        )

    async def get_series(self, category: Optional[str] = None) -> list:
        """Get series, optionally filtered by category. Uses direct HTTP since SDK doesn't support category filter."""

        async def _fetch():
            wait = self._rate_limiter.acquire(is_write=False)
            if wait > 0:
                await asyncio.sleep(wait)
            params = {}
            if category:
                params["category"] = category
            url = f"{self.config.api.base_url}/series"
            resp = await asyncio.to_thread(requests.get, url, params=params)
            resp.raise_for_status()
            return resp.json().get("series", [])

        return await _fetch()

    async def get_event(self, event_ticker: str) -> dict:
        return await self._call("get_event", event_ticker=event_ticker)

    # --- Portfolio methods ---

    async def get_balance(self) -> int:
        """Get account balance in cents."""
        result = await self._call("get_balance")
        if hasattr(result, 'balance'):
            return result.balance
        return result.get("balance", 0)

    async def get_positions(self, settlement_status: str = "unsettled") -> list:
        result = await self._call("get_positions", settlement_status=settlement_status)
        if hasattr(result, 'market_positions'):
            return result.market_positions
        return result.get("market_positions", [])

    async def get_orders(self, status: Optional[str] = None, ticker: Optional[str] = None) -> list:
        kwargs = {}
        if status:
            kwargs["status"] = status
        if ticker:
            kwargs["ticker"] = ticker
        result = await self._call("get_orders", **kwargs)
        if hasattr(result, 'orders'):
            return result.orders
        return result.get("orders", [])

    async def get_fills(self, ticker: Optional[str] = None, limit: int = 100) -> list:
        kwargs = {"limit": limit}
        if ticker:
            kwargs["ticker"] = ticker
        result = await self._call("get_fills", **kwargs)
        if hasattr(result, 'fills'):
            return result.fills
        return result.get("fills", [])

    # --- Order methods ---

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
        if client_order_id is None:
            client_order_id = str(uuid.uuid4())

        kwargs = dict(
            ticker=ticker,
            action=action,
            side=side,
            type="limit",
            count=count,
            client_order_id=client_order_id,
        )
        if side == "yes":
            kwargs["yes_price"] = price_cents
        else:
            kwargs["no_price"] = price_cents

        result = await self._call("create_order", is_write=True, **kwargs)
        return result

    async def cancel_order(self, order_id: str) -> dict:
        return await self._call("cancel_order", order_id=order_id, is_write=True)

    async def batch_cancel_orders(self, order_ids: list[str]) -> dict:
        return await self._call("batch_cancel_orders", order_ids=order_ids, is_write=True)
