"""Quick check: offline battery tests, then a 30-day backtest on real prices.

Run from the project root:  .venv/bin/python test_battery.py
"""

from datetime import date, timedelta

from mcp.server.mcpserver.exceptions import ToolError

from analysis.battery import Battery, best_trade
from servers.analysis_server import run_battery_backtest

# Offline checks with made-up prices (default battery: 1 MWh, 1 MW, 90%).
b = Battery()
# Buy 1 MWh at 10, sell 0.9 MWh at 100: 90 - 10 = 80.
assert best_trade([50, 10, 100, 20], b).profit_eur == 80
# Expensive hour comes first: can't sell before buying, so stay idle.
assert best_trade([100, 10], b).profit_eur == 0
# Negative price: paid 20 to charge, then sell 0.9 x 50 = 45. Profit 65.
assert best_trade([-20, 50], b).profit_eur == 65
# 2 MWh at 1 MW needs two hours to charge: buy 10 + 20 = 30.
# It sells 2 x 0.9 = 1.8 MWh: 1.0 at 100 + 0.8 at 90 = 172. Profit 142.
assert best_trade([10, 20, 100, 90], Battery(capacity_mwh=2)).profit_eur == 142
print("Offline checks passed.\n")

end = date.today() - timedelta(days=1)
start = end - timedelta(days=29)
try:
    result = run_battery_backtest(start.isoformat(), end.isoformat())
except ToolError as e:
    raise SystemExit(f"Backtest failed: {e}")

print(f"Battery 1 MWh / 1 MW / 90%, {start} to {end}\n")
print(f"{'date':<12}{'profit €':>10}{'buy €/MWh':>11}{'sell €/MWh':>12}  charge -> discharge")
for d in result["daily"]:
    hours = f"{','.join(d['charge_hours'])} -> {','.join(d['discharge_hours'])}" if d["charge_hours"] else "idle"
    print(f"{d['date']:<12}{d['profit_eur']:>10.2f}{d['avg_buy_price']:>11.2f}{d['avg_sell_price']:>12.2f}  {hours}")

for s in result["skipped_incomplete_days"]:
    print(f"{s['date']:<12}  skipped: only {s['hours_available']} hours of data")

print(f"\nDays: {result['days']} ({result['days_traded']} traded)")
print(f"Total profit:       {result['total_profit_eur']:>9.2f} EUR")
print(f"Average spread:     {result['avg_daily_spread_eur_mwh']:>9.2f} EUR/MWh")
