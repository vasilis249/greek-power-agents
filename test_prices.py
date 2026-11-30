"""Quick check: an offline parser test, then last week's real prices from ENTSO-E.

Run from the project root:  .venv/bin/python test_prices.py
"""

from datetime import date, timedelta

from mcp.server.mcpserver.exceptions import ToolError

from servers.power_prices import load_prices, parse_xml, summarize

# A tiny fake ENTSO-E document: one hour in 15-minute steps, position 3 left
# out on purpose (ENTSO-E omits a step whose price equals the previous one).
SAMPLE = """<Publication_MarketDocument xmlns="urn:x">
<TimeSeries><Period>
  <timeInterval><start>2025-11-01T22:00Z</start><end>2025-11-01T23:00Z</end></timeInterval>
  <resolution>PT15M</resolution>
  <Point><position>1</position><price.amount>10</price.amount></Point>
  <Point><position>2</position><price.amount>-6</price.amount></Point>
  <Point><position>4</position><price.amount>2</price.amount></Point>
</Period></TimeSeries></Publication_MarketDocument>"""

hourly = parse_xml(SAMPLE)
assert list(hourly.values()) == [0.0], hourly  # (10 - 6 - 6 + 2) / 4 = 0
assert next(iter(hourly)).isoformat() == "2025-11-02T00:00:00+02:00"  # Athens time
assert summarize(hourly)["zero_or_negative_hours"] == 1

# Clocks go back on 25 Oct 2026: 00:00Z and 01:00Z are both 03:00 in Athens.
# They must stay two separate hours.
DST = SAMPLE.replace("2025-11-01T22:00Z", "2026-10-25T00:00Z").replace("2025-11-01T23:00Z", "2026-10-25T02:00Z")
DST = DST.replace("PT15M", "PT60M")
assert [t.isoformat() for t in parse_xml(DST)] == ["2026-10-25T03:00:00+03:00", "2026-10-25T03:00:00+02:00"]
print("Offline parser checks passed.\n")

# Last 7 full days, ending yesterday.
end = date.today() - timedelta(days=1)
start = end - timedelta(days=6)
try:
    prices = load_prices(start, end)
except ToolError as e:
    raise SystemExit(f"Fetch failed: {e}")

print(f"{'date':<12}{'hours':>6}{'min':>9}{'max':>9}{'avg':>9}{'<=0 h':>7}")
for i in range(7):
    day = start + timedelta(days=i)
    todays = {t: p for t, p in prices.items() if t.date() == day}
    if not todays:
        print(f"{day}  no data")
        continue
    s = summarize(todays)
    print(f"{day!s:<12}{s['hours']:>6}{s['min_eur_mwh']:>9.2f}{s['max_eur_mwh']:>9.2f}"
          f"{s['avg_eur_mwh']:>9.2f}{s['zero_or_negative_hours']:>7}")
