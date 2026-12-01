"""MCP server "analysis": battery backtests and low-price explanations.

It reuses the other servers' data functions (and their CSV caches) directly,
so it needs no data code of its own. Run it directly (stdio transport):
    .venv/bin/python servers/analysis_server.py
"""

from __future__ import annotations

import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from statistics import correlation, mean

# Make the project root importable, so `analysis` and `servers` work no matter
# which folder the server is started from.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mcp.server.mcpserver import MCPServer  # noqa: E402
from mcp.server.mcpserver.exceptions import ToolError  # noqa: E402

from analysis.battery import Battery, best_trade  # noqa: E402
from servers import market_data, power_prices  # noqa: E402

mcp = MCPServer("analysis")


def split_by_day(prices: dict[datetime, float]) -> dict[date, dict[datetime, float]]:
    """Group hourly prices into one dict per Greek day."""
    days: dict[date, dict[datetime, float]] = {}
    for t, p in prices.items():
        days.setdefault(t.date(), {})[t] = p
    return days


@mcp.tool()
def run_battery_backtest(
    start_date: str,
    end_date: str,
    capacity_mwh: float = 1.0,
    power_mw: float = 1.0,
    efficiency: float = 0.9,
) -> dict:
    """Simulate a battery doing one charge/discharge cycle per day on Greek
    day-ahead prices. Dates are YYYY-MM-DD, inclusive.

    Returns profit per day, total profit (EUR), and the average daily spread:
    average selling price minus average buying price on days the battery traded.
    Days with missing hours in the source data are skipped and listed separately.
    efficiency is round-trip, as a fraction (0.9 = 90%).
    """
    try:
        battery = Battery(capacity_mwh, power_mw, efficiency)
    except ValueError as e:
        raise ToolError(str(e)) from None

    prices = power_prices.load_prices(power_prices.parse_date(start_date), power_prices.parse_date(end_date))
    if not prices:
        raise ToolError(f"No power prices between {start_date} and {end_date}")

    daily = []
    skipped = []
    for day, day_prices in split_by_day(prices).items():
        # A day with missing hours (ENTSO-E gaps happen) would give a fake result.
        if len(day_prices) != power_prices.hours_in_day(day):
            skipped.append({"date": day.isoformat(), "hours_available": len(day_prices)})
            continue
        times = list(day_prices)  # hour start times, in order
        trade = best_trade(list(day_prices.values()), battery)
        daily.append({
            "date": day.isoformat(),
            "profit_eur": trade.profit_eur,
            "charge_hours": [times[h].strftime("%H:%M") for h, _ in trade.buy],
            "discharge_hours": [times[h].strftime("%H:%M") for h, _ in trade.sell],
            "avg_buy_price": trade.avg_buy_price,
            "avg_sell_price": trade.avg_sell_price,
        })

    traded = [d for d in daily if d["charge_hours"]]
    spreads = [d["avg_sell_price"] - d["avg_buy_price"] for d in traded]
    return {
        "battery": {"capacity_mwh": capacity_mwh, "power_mw": power_mw, "efficiency": efficiency},
        "days": len(daily),
        "days_traded": len(traded),
        "total_profit_eur": round(sum(d["profit_eur"] for d in daily), 2),
        "avg_daily_spread_eur_mwh": round(sum(spreads) / len(spreads), 2) if spreads else 0.0,
        "daily": daily,
        "skipped_incomplete_days": skipped,
    }


@mcp.tool()
def explain_low_prices(date: str) -> dict:
    """For one Greek day (YYYY-MM-DD): the hours with zero or negative power
    prices, the day's average price, and the TTF gas price that day.

    Cheap gas lowers the price set by gas plants; zero or negative hours
    usually mean more solar/wind than demand. On weekends and holidays the
    TTF price is the last trading day's close.
    """
    day = power_prices.parse_date(date)
    prices = power_prices.load_prices(day, day)
    if not prices:
        raise ToolError(f"No power prices for {date}")

    low = [{"time": t.strftime("%H:%M"), "price_eur_mwh": p} for t, p in prices.items() if p <= 0]
    result = {
        "date": date,
        "avg_price_eur_mwh": round(sum(prices.values()) / len(prices), 2),
        "zero_or_negative_hours": low,
        "count": len(low),
    }

    # Gas is closed on weekends, so look back up to a week for the last close.
    try:
        ttf = market_data.load_prices("ttf", day - timedelta(days=7), day)
        if not ttf:
            raise ToolError("no TTF prices in the week before this date")
        last_day = max(ttf)
        result["ttf_eur_mwh"] = ttf[last_day]
        result["ttf_date"] = last_day.isoformat()
    except ToolError as e:
        # Still return the power data if the gas price is unavailable.
        result["ttf_error"] = str(e)
    return result


@mcp.tool()
def price_vs_residual_load(start_date: str, end_date: str) -> dict:
    """How strongly the hourly Greek power price follows residual load
    (load - solar - wind) between two dates (YYYY-MM-DD, inclusive).

    Uses only hours that have both a price and complete generation data, and
    says how many. Also compares the average price in the 25% of hours with
    the lowest residual load against the 25% with the highest.
    """
    start, end = power_prices.parse_date(start_date), power_prices.parse_date(end_date)
    prices = power_prices.load_prices(start, end)
    generation = power_prices.load_generation(start, end)

    # Pair each hour's residual load with its price, only where both exist.
    pairs = []
    for t, price in prices.items():
        residual = power_prices.residual_load(generation.get(t, {}))
        if residual is not None:
            pairs.append((residual, price))
    if len(pairs) < 3:
        raise ToolError(f"Only {len(pairs)} hours have both price and generation data")

    pairs.sort()  # lowest residual load first
    quarter = len(pairs) // 4
    return {
        "hours_used": len(pairs),
        "hours_with_price": len(prices),
        "correlation": round(correlation([r for r, _ in pairs], [p for _, p in pairs]), 3),
        "avg_price_lowest_25pct_residual_load": round(mean(p for _, p in pairs[:quarter]), 2),
        "avg_price_highest_25pct_residual_load": round(mean(p for _, p in pairs[-quarter:]), 2),
    }


if __name__ == "__main__":
    mcp.run()  # stdio transport
