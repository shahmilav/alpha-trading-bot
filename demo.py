#!/usr/bin/env python3
"""Demo bot — hold today's winner.

    python demo.py

Quotes AAPL, MSFT, and NVDA. Puts the account into whichever is up the most
today. If that name is already the only holding, it does nothing.

Trades through https://stocksimulator.xyz/api/bot. Prices and cash are integer
cents. Set STOCKSIM_DEMO_API_KEY in .env or the environment.
"""

import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import requests

BASE = os.environ.get("STOCKSIM_BASE", "https://stocksimulator.xyz/api/bot")
NY = ZoneInfo("America/New_York")
NAMES = ("AAPL", "MSFT", "NVDA")
POLL_OPEN_SECONDS = 60
POLL_CLOSED_SECONDS = 180


def load_dotenv(path: Path) -> None:
    if not path.is_file():
        return
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip("'\""))


def cents(amount: int) -> str:
    sign = "-" if amount < 0 else ""
    amount = abs(int(amount))
    return f"{sign}${amount // 100:,}.{amount % 100:02d}"


def pct(bps: int) -> str:
    """day_change_percent from the API is already in basis points."""
    return f"{bps / 100:+.2f}%"


def now_ny() -> datetime:
    return datetime.now(NY)


class BotError(RuntimeError):
    pass


class StockSim:
    def __init__(self, api_key: str) -> None:
        self.session = requests.Session()
        self.session.headers.update(
            {
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            }
        )

    def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        url = f"{BASE}{path}"
        for _attempt in range(5):
            try:
                response = self.session.request(method, url, timeout=20, **kwargs)
            except requests.RequestException as exc:
                raise BotError(f"{method} {path} failed: {exc}") from exc

            if response.status_code == 429:
                retry = response.headers.get("Retry-After")
                delay = float(retry) if retry and retry.replace(".", "", 1).isdigit() else 20
                print(f"  rate-limited; sleeping {delay:.0f}s")
                time.sleep(delay)
                continue

            if response.status_code == 204 or not response.content:
                if response.ok:
                    return None
                raise BotError(f"{method} {path} -> {response.status_code}")

            try:
                body = response.json()
            except json.JSONDecodeError:
                body = response.text

            if not response.ok:
                raise BotError(f"{method} {path} -> {response.status_code}: {body}")
            return body

        raise BotError(f"{method} {path} -> 429 after retries")

    def account(self) -> dict:
        return self._request("GET", "/account")

    def portfolio(self) -> list[dict]:
        return self._request("GET", "/portfolio").get("holdings") or []

    def pending(self) -> list[dict]:
        return self._request("GET", "/pending") or []

    def market_open(self) -> bool:
        return bool(self._request("GET", "/market_status"))

    def quote(self, symbol: str) -> dict:
        return self._request("GET", "/quote", params={"symbol": symbol})

    def trade(self, action: str, symbol: str, quantity: int) -> tuple[int, Any]:
        url = f"{BASE}/{action}"
        for _attempt in range(5):
            try:
                response = self.session.post(
                    url,
                    json={
                        "stock_symbol": symbol,
                        "quantity": int(quantity),
                        "limit_price": None,
                    },
                    timeout=20,
                )
            except requests.RequestException as exc:
                raise BotError(f"POST /{action} failed: {exc}") from exc

            if response.status_code == 429:
                retry = response.headers.get("Retry-After")
                delay = float(retry) if retry and retry.replace(".", "", 1).isdigit() else 20
                print(f"  rate-limited; sleeping {delay:.0f}s")
                time.sleep(delay)
                continue

            try:
                body = response.json()
            except json.JSONDecodeError:
                body = response.text
            return response.status_code, body

        raise BotError(f"POST /{action} -> 429 after retries")


def log_trade(action: str, status: int, body: Any) -> None:
    if status in (201, 202):
        kind = "filled" if status == 201 else "queued"
        if isinstance(body, dict):
            qty = body.get("quantity")
            symbol = body.get("stock_symbol") or body.get("stockSymbol")
            price = body.get("price")
            extra = f" @ {cents(price)}" if isinstance(price, int) else ""
            print(f"  {action} {qty} {symbol}{extra} ({kind})")
        else:
            print(f"  {action} {kind}: {body}")
        return
    print(f"  {action} failed ({status}): {body}")


def quotes(api: StockSim) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for symbol in NAMES:
        try:
            raw = api.quote(symbol)
        except BotError as exc:
            print(f"  {symbol}: quote failed ({exc})")
            continue
        price = int(raw.get("regular_market_price") or 0)
        if price <= 0:
            print(f"  {symbol}: no price")
            continue
        out[symbol] = {
            "price": price,
            "day_bps": int(raw.get("day_change_percent") or 0),
        }
    return out


def winner_of(book: dict[str, dict]) -> str:
    """Highest day return. Earlier name wins a tie so the pick stays stable."""
    return max(NAMES, key=lambda symbol: (book[symbol]["day_bps"], -NAMES.index(symbol)))


def tick(api: StockSim) -> int:
    if not api.market_open():
        print(f"{now_ny():%H:%M:%S} ET  market closed — waiting.")
        return POLL_CLOSED_SECONDS

    book = quotes(api)
    if len(book) < len(NAMES):
        print("  missing a quote — backing off")
        return POLL_OPEN_SECONDS

    winner = winner_of(book)
    ranked = "  ".join(f"{symbol} {pct(book[symbol]['day_bps'])}" for symbol in NAMES)
    print(f"{now_ny():%H:%M:%S} ET  {ranked}  -> hold {winner}")

    holdings = {
        str(h.get("stock_symbol") or "").upper(): h
        for h in api.portfolio()
        if int(h.get("quantity") or 0) > 0
    }
    owned = set(holdings)
    if owned == {winner}:
        print(f"  already holding only {winner}")
        return POLL_OPEN_SECONDS

    pending_sells: set[str] = set()
    pending_buys: set[str] = set()
    for trade in api.pending():
        symbol = str(trade.get("stock_symbol") or "").upper()
        action = str(trade.get("action") or "").upper()
        if action == "SELL":
            pending_sells.add(symbol)
        elif action == "BUY":
            pending_buys.add(symbol)

    for symbol, holding in holdings.items():
        if symbol == winner:
            continue
        qty = int(holding["quantity"])
        if symbol in pending_sells:
            print(f"  sell {qty} {symbol} already pending")
            continue
        status, body = api.trade("sell", symbol, qty)
        log_trade("SELL", status, body)
        if status == 202:
            pending_sells.add(symbol)

    if pending_sells - {winner}:
        print("  waiting for sells to fill before buying")
        return POLL_OPEN_SECONDS

    if winner in pending_buys:
        print(f"  buy {winner} already pending")
        return POLL_OPEN_SECONDS

    cash = int(api.account()["cash"])
    price = book[winner]["price"]
    qty = cash // price
    if qty <= 0:
        print(f"  cash {cents(cash)} cannot buy 1 {winner} @ {cents(price)}")
        return POLL_OPEN_SECONDS

    status, body = api.trade("buy", winner, qty)
    log_trade("BUY", status, body)
    return POLL_OPEN_SECONDS


def main() -> int:
    load_dotenv(Path(__file__).with_name(".env"))
    api_key = os.environ.get("STOCKSIM_DEMO_API_KEY", "").strip()
    if not api_key:
        print("Set STOCKSIM_DEMO_API_KEY in .env or the environment.", file=sys.stderr)
        return 1

    api = StockSim(api_key)
    print(f"Demo running — hold today's winner among {', '.join(NAMES)} via {BASE}")

    while True:
        try:
            sleep_for = tick(api)
        except BotError as exc:
            print(f"API error: {exc}")
            sleep_for = POLL_OPEN_SECONDS
        print(f"Next check in {sleep_for}s\n")
        time.sleep(sleep_for)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\nStopped.")
        sys.exit(0)
