"""MCP server "power_prices": Greek day-ahead electricity prices from ENTSO-E.

Run it directly (stdio transport, what Claude Desktop / Claude Code expect):
    .venv/bin/python servers/power_prices.py
"""

from __future__ import annotations

import csv
import os
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path
from statistics import mean
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

# --- Settings -----------------------------------------------------------------
ROOT = Path(__file__).resolve().parent.parent  # project root
DATA_DIR = ROOT / "data"  # CSV cache lives here
ATHENS = ZoneInfo("Europe/Athens")  # Greek local time; "a day" means a Greek day
GREECE = "10YGR-HTSO-----Y"  # ENTSO-E bidding-zone code for Greece
API_URL = "https://web-api.tp.entsoe.eu/api"
MAX_DAYS = 366  # ENTSO-E refuses requests longer than one year

load_dotenv(ROOT / ".env")  # puts ENTSOE_API_KEY from .env into os.environ
mcp = MCPServer("power_prices")

Prices = dict[datetime, float]  # hour start (Athens time) -> price in EUR/MWh


# --- Small helpers ------------------------------------------------------------
def parse_date(text: str) -> date:
    """Turn 'YYYY-MM-DD' into a date, with a readable error otherwise."""
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise ToolError(f"Invalid date {text!r}: use YYYY-MM-DD") from None


def day_start(day: date) -> datetime:
    """Midnight of `day` in Athens, as a UTC datetime."""
    return datetime(day.year, day.month, day.day, tzinfo=ATHENS).astimezone(UTC)


def hours_in_day(day: date) -> int:
    """24 normally, 23 or 25 on daylight-saving switch days."""
    return int((day_start(day + timedelta(days=1)) - day_start(day)) / timedelta(hours=1))


def cache_file(day: date) -> Path:
    return DATA_DIR / f"prices_GR_{day.isoformat()}.csv"


# --- Talking to ENTSO-E -------------------------------------------------------
def parse_xml(xml_text: str) -> Prices:
    """Turn an ENTSO-E price document into hourly prices.

    Since October 2025 day-ahead prices come in 15-minute steps; older data is
    hourly. Each hour gets the average of its steps. If the same hour shows up
    at two resolutions, the finer one wins.
    """
    root = ET.fromstring(xml_text)  # "{*}" below means "any XML namespace"
    by_step: dict[int, dict[datetime, float]] = {}  # step minutes -> {time: price}
    for period in root.iterfind(".//{*}Period"):
        start = datetime.fromisoformat(period.findtext("{*}timeInterval/{*}start"))
        end = datetime.fromisoformat(period.findtext("{*}timeInterval/{*}end"))
        step = {"PT15M": 15, "PT30M": 30, "PT60M": 60}[period.findtext("{*}resolution")]
        points = {
            int(p.findtext("{*}position")): float(p.findtext("{*}price.amount"))
            for p in period.iterfind("{*}Point")
        }
        price = None
        for pos in range(1, (end - start) // timedelta(minutes=step) + 1):
            # ENTSO-E skips a position when its price equals the previous one.
            price = points.get(pos, price)
            if price is not None:
                t = start + (pos - 1) * timedelta(minutes=step)
                by_step.setdefault(step, {})[t] = price

    hourly: Prices = {}
    for step in sorted(by_step):  # finest resolution first
        buckets: dict[datetime, list[float]] = {}
        for t, price in by_step[step].items():
            buckets.setdefault(t.replace(minute=0), []).append(price)
        for hour, values in buckets.items():
            local = hour.astimezone(ATHENS)
            # Store a fixed offset (+02:00/+03:00), not the ZoneInfo: Python
            # compares same-ZoneInfo times by wall clock, so the two 03:00 hours
            # of the autumn clock change would count as one.
            local = local.replace(tzinfo=timezone(local.utcoffset()))
            hourly.setdefault(local, round(mean(values), 2))
    return hourly


def download(start: date, end: date) -> Prices:
    """Fetch hourly prices for whole Greek days start..end (inclusive)."""
    key = os.getenv("ENTSOE_API_KEY")
    if not key:
        raise ToolError("ENTSOE_API_KEY is missing: copy .env.example to .env and add your key")

    fmt = "%Y%m%d%H%M"  # ENTSO-E wants UTC times like 202501012300
    params = {
        "securityToken": key,
        "documentType": "A44",  # A44 = price document
        "contract_MarketAgreement.type": "A01",  # A01 = day-ahead (not intraday auctions)
        "in_Domain": GREECE,
        "out_Domain": GREECE,
        "periodStart": day_start(start).strftime(fmt),
        "periodEnd": day_start(end + timedelta(days=1)).strftime(fmt),
    }
    url = f"{API_URL}?{urllib.parse.urlencode(params)}"
    try:
        with urllib.request.urlopen(url, timeout=60) as resp:
            body = resp.read().decode()
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")  # ENTSO-E explains errors in XML
        if e.code == 401:
            raise ToolError("ENTSO-E rejected the API key (401): check ENTSOE_API_KEY") from None
        if "No matching data" not in body:
            raise ToolError(f"ENTSO-E error {e.code}: {reason(body)}") from None
        return {}
    except urllib.error.URLError as e:
        raise ToolError(f"Could not reach ENTSO-E: {e.reason}") from None

    if "Acknowledgement_MarketDocument" in body:  # an error/notice, not prices
        if "No matching data" in body:
            return {}
        raise ToolError(f"ENTSO-E: {reason(body)}")
    return parse_xml(body)


def reason(xml_text: str) -> str:
    """Pull the human-readable message out of an ENTSO-E error document."""
    try:
        return ET.fromstring(xml_text).findtext(".//{*}Reason/{*}text") or xml_text[:200]
    except ET.ParseError:
        return xml_text[:200]


# --- CSV cache ----------------------------------------------------------------
def read_cache(day: date) -> Prices | None:
    """Prices for one day from data/, or None if not cached yet."""
    path = cache_file(day)
    if not path.exists():
        return None
    with path.open(newline="") as f:
        return {datetime.fromisoformat(r["time"]): float(r["price_eur_mwh"]) for r in csv.DictReader(f)}


def write_cache(day: date, prices: Prices) -> None:
    DATA_DIR.mkdir(exist_ok=True)
    with cache_file(day).open("w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["time", "price_eur_mwh"])
        writer.writerows((t.isoformat(), p) for t, p in sorted(prices.items()))


def load_prices(start: date, end: date) -> Prices:
    """Hourly prices for start..end: from the cache, downloading only missing days."""
    if end < start:
        raise ToolError("end_date must be on or after start_date")
    days = [start + timedelta(days=i) for i in range((end - start).days + 1)]
    if len(days) > MAX_DAYS:
        raise ToolError(f"Range too long: at most {MAX_DAYS} days per request")

    result: Prices = {}
    missing: list[date] = []
    for day in days:
        cached = read_cache(day)
        if cached is None:
            missing.append(day)
        else:
            result.update(cached)

    if missing:
        # One request covering all missing days (may re-fetch cached days in between).
        fresh = download(missing[0], missing[-1])
        for day in missing:
            todays = {t: p for t, p in fresh.items() if t.date() == day}
            result.update(todays)
            # Only cache complete days, so a half-published day is fetched again later.
            if len(todays) == hours_in_day(day):
                write_cache(day, todays)

    return dict(sorted(result.items()))


def summarize(prices: Prices) -> dict:
    """Min, max, average and count of zero/negative hours."""
    values = list(prices.values())
    return {
        "hours": len(values),
        "min_eur_mwh": min(values),
        "max_eur_mwh": max(values),
        "avg_eur_mwh": round(mean(values), 2),
        "zero_or_negative_hours": sum(v <= 0 for v in values),
    }


# --- MCP tools (what the AI agent sees) ---------------------------------------
@mcp.tool()
def get_prices(start_date: str, end_date: str) -> list[dict]:
    """Hourly day-ahead electricity prices for Greece in EUR/MWh.

    Dates are YYYY-MM-DD in Greek local time; both days are included.
    """
    prices = load_prices(parse_date(start_date), parse_date(end_date))
    if not prices:
        raise ToolError(f"No prices published for {start_date} to {end_date}")
    return [{"time": t.isoformat(), "price_eur_mwh": p} for t, p in prices.items()]


@mcp.tool()
def get_daily_summary(date: str) -> dict:
    """Min, max and average price (EUR/MWh) for one Greek day, plus how many
    hours had zero or negative prices. Date is YYYY-MM-DD."""
    day = parse_date(date)
    prices = load_prices(day, day)
    if not prices:
        raise ToolError(f"No prices published for {date}")
    return {"date": date, **summarize(prices)}


if __name__ == "__main__":
    mcp.run()  # stdio transport
