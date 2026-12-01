"""Orchestrator: launches the three MCP servers, calls their tools, writes a report.

This is an MCP *client*. It starts each server as a subprocess and talks to it
over stdin/stdout, exactly like Claude Desktop or Claude Code would.

Usage (from the project root):
    .venv/bin/python -m orchestrator.main --days 30
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import date, timedelta
from collections.abc import Callable
from pathlib import Path
from typing import Any

from mcp import Client, StdioServerParameters

from orchestrator.report import write_report

ROOT = Path(__file__).resolve().parent.parent


def server(filename: str) -> StdioServerParameters:
    """How to launch one of our servers: the same Python running this script."""
    return StdioServerParameters(command=sys.executable, args=[str(ROOT / "servers" / filename)], cwd=ROOT)


async def call(client: Client, tool: str, **arguments: Any) -> Any:
    """Call a tool and return its result as plain Python data (dict or list)."""
    result = await client.call_tool(tool, arguments)
    if result.is_error:
        raise RuntimeError(f"{tool} failed: {result.content[0].text}")
    # Tools returning a list arrive as structured data wrapped in {"result": ...};
    # tools returning a dict arrive as JSON text.
    if result.structured_content is not None:
        return result.structured_content.get("result", result.structured_content)
    return json.loads(result.content[0].text)


async def gather(days: int, progress: Callable[[str], None] = print) -> dict[str, Any]:
    """Run the whole flow and return everything the report needs.

    Each step is announced through `progress` (the terminal by default, the web page in the app).
    """
    today = date.today()
    start = (today - timedelta(days=days - 1)).isoformat()
    end = today.isoformat()  # day-ahead prices for today are already known
    year_start = (today - timedelta(days=364)).isoformat()

    # Start all three servers; they shut down when this block ends.
    async with (
        Client(server("power_prices.py")) as power,
        Client(server("market_data.py")) as market,
        Client(server("analysis_server.py")) as analysis,
    ):
        progress(f"1/7 Power prices {start} to {end}")
        prices = await call(power, "get_prices", start_date=start, end_date=end)

        progress("2/7 Market snapshot")
        snapshot = await call(market, "get_market_snapshot")
        ttf = await call(market, "get_market_prices", asset="ttf", start_date=start, end_date=end)

        progress(f"3/7 Battery backtest, last {days} days")
        backtest = await call(analysis, "run_battery_backtest", start_date=start, end_date=end)

        # The backtest only uses days with all hours present. Keep exactly those
        # days for every other number too, so the whole report covers the same days.
        complete_days = {d["date"] for d in backtest["daily"]}
        prices = [p for p in prices if p["time"][:10] in complete_days]

        # Every day that had at least one hour at or below zero.
        low_days = sorted({p["time"][:10] for p in prices if p["price_eur_mwh"] <= 0})
        progress(f"4/7 Explaining {len(low_days)} day(s) with zero/negative prices")
        explanations = [await call(analysis, "explain_low_prices", date=d) for d in low_days]

        progress("5/7 Battery backtest, last 365 days (first run downloads a year of data)")
        year = await call(analysis, "run_battery_backtest", start_date=year_start, end_date=end)

        progress("6/7 Solar, wind and load (first run downloads them)")
        generation = await call(power, "get_generation", start_date=start, end_date=end)
        generation = [g for g in generation if g["time"][:10] in complete_days]  # same days as the rest

    return {
        "generation": generation,
        "today": today,
        "days": days,
        "start": start,
        "end": end,
        "prices": prices,
        "snapshot": snapshot,
        "ttf": ttf["prices"],
        "backtest": backtest,
        "explanations": explanations,
        "year": year,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Build the Greek power market report.")
    parser.add_argument("--days", type=int, default=30, help="days to analyse (default 30)")
    args = parser.parse_args()
    if not 7 <= args.days <= 366:
        parser.error("--days must be between 7 and 366")

    try:
        data = asyncio.run(gather(args.days))
    except Exception as e:  # show one clear line instead of a long traceback
        # The MCP client runs tasks in groups, which wrap the real error; unwrap it.
        while isinstance(e, ExceptionGroup):
            e = e.exceptions[0]
        sys.exit(f"Failed: {type(e).__name__}: {e}")

    print("7/7 Writing report")
    path = write_report(data, ROOT / "reports")
    print(f"Done: {path.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
