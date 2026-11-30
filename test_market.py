"""Quick check: offline logic tests, then the live snapshot and last 30 days of prices.

Run from the project root:  .venv/bin/python test_market.py
"""

from datetime import date, timedelta

from mcp.server.mcpserver.exceptions import ToolError

from servers.market_data import ASSETS, get_market_snapshot, load_prices, next_month, week_change

# Offline checks of the tricky bits (no internet needed).
assert next_month(date(2026, 1, 1)) == date(2026, 2, 1)
assert next_month(date(2026, 12, 1)) == date(2027, 1, 1)
fake = {date(2026, 11, 2): 100.0, date(2026, 11, 6): 105.0, date(2026, 11, 9): 110.0}
assert week_change(fake)["change_1w_pct"] == 10.0  # 9 Nov vs 2 Nov, not 6 Nov
print("Offline checks passed.\n")

print("Snapshot")
for row in get_market_snapshot():
    if "error" in row:
        print(f"  {row['asset']:<7} ERROR: {row['error']}")
    else:
        print(f"  {row['asset']:<7} {row['latest_close']:>9.2f} {row['unit']:<8} "
              f"({row['latest_date']})  1w: {row['change_1w_pct']:+.2f}%")

end = date.today()
start = end - timedelta(days=30)
for key, info in ASSETS.items():
    print(f"\n{info['name']} ({info['ticker']}, {info['unit']}), {start} to {end}")
    try:
        for day, close in load_prices(key, start, end).items():
            print(f"  {day}  {close:>9.2f}")
    except ToolError as e:
        print(f"  ERROR: {e}")
