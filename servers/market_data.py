"""MCP server "market_data": daily prices for gas, carbon and oil from Yahoo Finance.

Run it directly (stdio transport):
    .venv/bin/python servers/market_data.py
"""

from __future__ import annotations

import csv
from datetime import date, timedelta
from pathlib import Path

import yfinance as yf
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

# --- Settings -----------------------------------------------------------------
CACHE_DIR = Path(__file__).resolve().parent.parent / "data" / "market"
MAX_DAYS = 3660  # about 10 years per request
SETTLE_DAYS = 3  # Yahoo can correct the last closes for a day or two

# The assets this server knows. The key ("ttf", ...) is what tools accept.
ASSETS: dict[str, dict[str, str]] = {
    "ttf": {"ticker": "TTF=F", "name": "Dutch TTF natural gas, front-month future", "unit": "EUR/MWh"},
    # CO2.L = SparkChange Physical Carbon EUA ETC (London), backed by real EU
    # allowances, so it follows the EUA price (about 1 EUA = 1 tonne CO2).
    "carbon": {"ticker": "CO2.L", "name": "EU carbon allowances (SparkChange EUA ETC)", "unit": "EUR"},
    "brent": {"ticker": "BZ=F", "name": "Brent crude oil, front-month future", "unit": "USD/bbl"},
}

yf.config.debug.hide_exceptions = False  # make yfinance raise errors, not just print them
mcp = MCPServer("market_data")

Prices = dict[date, float]  # trading day -> close price


# --- Small helpers ------------------------------------------------------------
def parse_date(text: str) -> date:
    """Turn 'YYYY-MM-DD' into a date, with a readable error otherwise."""
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise ToolError(f"Invalid date {text!r}: use YYYY-MM-DD") from None


def get_asset(asset: str) -> dict[str, str]:
    """Look up an asset by key, e.g. 'ttf'."""
    info = ASSETS.get(asset.strip().lower())
    if info is None:
        raise ToolError(f"Unknown asset {asset!r}: choose one of {', '.join(ASSETS)}")
    return info


def next_month(month: date) -> date:
    """First day of the month after `month` (which is a first-of-month date)."""
    return (month + timedelta(days=32)).replace(day=1)


def is_final(month: date) -> bool:
    """True when a month is over (plus a few days), so its closes won't change."""
    return next_month(month) + timedelta(days=SETTLE_DAYS) <= date.today()


# --- Talking to Yahoo Finance -------------------------------------------------
def download(ticker: str, start: date, end: date) -> Prices:
    """Daily closes for start..end (inclusive)."""
    try:
        df = yf.Ticker(ticker).history(
            start=start.isoformat(),
            end=(end + timedelta(days=1)).isoformat(),  # yfinance's end is exclusive
            auto_adjust=False,  # real closes, not dividend-adjusted
        )
    except Exception as e:  # yfinance has many error types; report them all clearly
        raise ToolError(f"Yahoo Finance request for {ticker} failed: {e}") from None
    # The index is in the exchange's own time zone, so .date() is the trading day.
    return {ts.date(): round(float(close), 4) for ts, close in df["Close"].dropna().items()}


# --- CSV cache: one file per asset per month, only for finished months --------
def cache_file(asset: str, month: date) -> Path:
    return CACHE_DIR / f"{asset}_{month:%Y-%m}.csv"


def read_cache(asset: str, month: date) -> Prices | None:
    path = cache_file(asset, month)
    if not path.exists():
        return None
    with path.open(newline="") as f:
        return {date.fromisoformat(r["date"]): float(r["close"]) for r in csv.DictReader(f)}


def write_cache(asset: str, month: date, prices: Prices) -> None:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    with cache_file(asset, month).open("w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["date", "close"])
        writer.writerows((d.isoformat(), p) for d, p in sorted(prices.items()))


def load_prices(asset: str, start: date, end: date) -> Prices:
    """Daily closes for start..end: finished months from the cache, the rest downloaded."""
    info = get_asset(asset)
    asset = asset.strip().lower()
    if end < start:
        raise ToolError("end_date must be on or after start_date")
    if (end - start).days > MAX_DAYS:
        raise ToolError(f"Range too long: at most {MAX_DAYS} days per request")

    # Every month the range touches, as first-of-month dates.
    months: list[date] = []
    month = start.replace(day=1)
    while month <= end:
        months.append(month)
        month = next_month(month)

    result: Prices = {}
    to_fetch: list[date] = []
    for month in months:
        cached = read_cache(asset, month) if is_final(month) else None
        if cached is None:
            to_fetch.append(month)
        else:
            result.update(cached)

    if to_fetch:
        # One request for all missing months (may re-fetch cached months in between).
        last_day = min(next_month(to_fetch[-1]) - timedelta(days=1), date.today())
        fresh = download(info["ticker"], to_fetch[0], last_day)
        for month in to_fetch:
            rows = {d: p for d, p in fresh.items() if d.replace(day=1) == month}
            result.update(rows)
            # Cache finished months only, and never an empty one (could be a hiccup).
            if is_final(month) and rows:
                write_cache(asset, month, rows)

    return {d: p for d, p in sorted(result.items()) if start <= d <= end}


def week_change(prices: Prices) -> dict:
    """Latest close and % change vs the last close at least 7 days earlier."""
    latest_day = max(prices)
    week_ago = [d for d in prices if d <= latest_day - timedelta(days=7)]
    if not week_ago:
        raise ToolError("Not enough history for a 1-week change")
    ref_day = max(week_ago)
    change = (prices[latest_day] / prices[ref_day] - 1) * 100
    return {
        "latest_date": latest_day.isoformat(),
        "latest_close": prices[latest_day],
        "week_ago_date": ref_day.isoformat(),
        "week_ago_close": prices[ref_day],
        "change_1w_pct": round(change, 2),
    }


# --- MCP tools (what the AI agent sees) ---------------------------------------
@mcp.tool()
def get_market_prices(asset: str, start_date: str, end_date: str) -> dict:
    """Daily close prices for one asset between two dates (YYYY-MM-DD, inclusive).

    asset: "ttf" (Dutch TTF gas, EUR/MWh), "carbon" (EU carbon allowances, EUR)
    or "brent" (Brent crude, USD/bbl). Weekends and holidays have no prices.
    """
    info = get_asset(asset)
    prices = load_prices(asset, parse_date(start_date), parse_date(end_date))
    if not prices:
        raise ToolError(f"No {asset} prices between {start_date} and {end_date}")
    return {
        **info,
        "prices": [{"date": d.isoformat(), "close": p} for d, p in prices.items()],
    }


@mcp.tool()
def get_market_snapshot() -> list[dict]:
    """Latest close and 1-week % change for TTF gas, EU carbon and Brent crude.

    Note: TTF and Brent are front-month futures, so a contract roll can add a
    jump to the weekly change.
    """
    today = date.today()
    snapshot = []
    for key, info in ASSETS.items():
        try:
            # 3 weeks back is enough to find a close a week ago, even around holidays.
            prices = load_prices(key, today - timedelta(days=21), today)
            if not prices:
                raise ToolError("no recent prices")
            snapshot.append({"asset": key, **info, **week_change(prices)})
        except ToolError as e:
            # One failing asset shouldn't hide the others.
            snapshot.append({"asset": key, **info, "error": str(e)})
    return snapshot


if __name__ == "__main__":
    mcp.run()  # stdio transport
