"""Quick check: offline generation parsing, then live solar/wind/load and price drivers.

Run from the project root:  .venv/bin/python test_generation.py
"""

from datetime import date, timedelta

from mcp.server.mcpserver.exceptions import ToolError

from servers.analysis_server import price_vs_residual_load
from servers.power_prices import explain_price_drivers, parse_xml, residual_load

# Offline: a solar day in ENTSO-E's compressed form. Positions 3-4 are left out
# because they repeat position 2 (0 MW), so they must be filled in as 0.
SOLAR = """<GL_MarketDocument xmlns="urn:x"><TimeSeries><Period>
  <timeInterval><start>2026-11-23T06:00Z</start><end>2026-11-23T07:00Z</end></timeInterval>
  <resolution>PT15M</resolution>
  <Point><position>1</position><quantity>40</quantity></Point>
  <Point><position>2</position><quantity>0</quantity></Point>
</Period></TimeSeries></GL_MarketDocument>"""
assert list(parse_xml(SOLAR, "quantity").values()) == [10.0]  # (40 + 0 + 0 + 0) / 4

assert residual_load({"load_mw": 6000, "solar_mw": 4000, "wind_mw": 2500}) == -500
assert residual_load({"load_mw": 6000, "solar_mw": 4000}) is None  # wind missing -> no residual
print("Offline checks passed.\n")

try:
    # A known low-price day: 23 Nov 2026 had 5 hours at or below zero.
    drivers = explain_price_drivers("2026-11-23")
    print(f"Price drivers on {drivers['date']}")
    print(f"{'hour':<6}{'price':>8}{'solar':>8}{'wind':>8}{'load':>8}{'residual':>10}  (MW, EUR/MWh)")
    for h in drivers["hours"]:
        residual = "n/a" if h["residual_load_mw"] is None else f"{h['residual_load_mw']:.0f}"
        print(f"{h['time']:<6}{h['price_eur_mwh']:>8.2f}{h['solar_mw'] or 0:>8.0f}{h['wind_mw'] or 0:>8.0f}"
              f"{h['load_mw'] or 0:>8.0f}{residual:>10}")
    print(f"Average residual load: {drivers['avg_residual_load_mw_when_price_zero_or_negative']} MW when price <= 0, "
          f"{drivers['avg_residual_load_mw_other_hours']} MW otherwise\n")

    end = date.today() - timedelta(days=1)
    start = end - timedelta(days=29)
    stats = price_vs_residual_load(start.isoformat(), end.isoformat())
    print(f"Price vs residual load, {start} to {end}")
    print(f"  hours used: {stats['hours_used']} of {stats['hours_with_price']} hours with a price")
    print(f"  correlation: {stats['correlation']}")
    print(f"  avg price, lowest 25% residual load:  {stats['avg_price_lowest_25pct_residual_load']} EUR/MWh")
    print(f"  avg price, highest 25% residual load: {stats['avg_price_highest_25pct_residual_load']} EUR/MWh")
except ToolError as e:
    raise SystemExit(f"Failed: {e}")
