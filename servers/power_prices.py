"""MCP server "power_prices": Greek day-ahead prices and actual generation from ENTSO-E.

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
from collections.abc import Callable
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

# What to ask ENTSO-E for each generation/load column.
GENERATION_QUERIES: dict[str, dict[str, str]] = {
    # A75 = actual generation per production type, A16 = realised (measured).
    "solar_mw": {"documentType": "A75", "processType": "A16", "in_Domain": GREECE, "psrType": "B16"},
    "wind_mw": {"documentType": "A75", "processType": "A16", "in_Domain": GREECE, "psrType": "B19"},
    # A65 = system total load (what consumers used).
    "load_mw": {"documentType": "A65", "processType": "A16", "outBiddingZone_Domain": GREECE},
}

load_dotenv(ROOT / ".env")  # puts ENTSOE_API_KEY from .env into os.environ
mcp = MCPServer("power_prices")

Prices = dict[datetime, float]  # hour start (Athens time) -> price in EUR/MWh
Rows = dict[datetime, dict[str, float]]  # hour start -> {column: value}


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


# --- Talking to ENTSO-E -------------------------------------------------------
def parse_xml(xml_text: str, value_tag: str = "price.amount") -> Prices:
    """Turn an ENTSO-E document into hourly values.

    `value_tag` is "price.amount" for prices and "quantity" for MW figures.
    Data may come in 15-minute steps; each hour gets the average of its steps.
    (For MW, the hourly average equals the MWh produced in that hour.)
    If the same hour shows up at two resolutions, the finer one wins.
    """
    root = ET.fromstring(xml_text)  # "{*}" below means "any XML namespace"
    by_step: dict[int, dict[datetime, float]] = {}  # step minutes -> {time: value}
    for period in root.iterfind(".//{*}Period"):
        start = datetime.fromisoformat(period.findtext("{*}timeInterval/{*}start"))
        end = datetime.fromisoformat(period.findtext("{*}timeInterval/{*}end"))
        step = {"PT15M": 15, "PT30M": 30, "PT60M": 60}[period.findtext("{*}resolution")]
        points = {
            int(p.findtext("{*}position")): float(p.findtext("{*}" + value_tag))
            for p in period.iterfind("{*}Point")
        }
        value = None
        for pos in range(1, (end - start) // timedelta(minutes=step) + 1):
            # ENTSO-E skips a position when its value equals the previous one
            # (e.g. solar sends one 0 at sunset, not one per night step).
            value = points.get(pos, value)
            if value is not None:
                t = start + (pos - 1) * timedelta(minutes=step)
                by_step.setdefault(step, {})[t] = value

    hourly: Prices = {}
    for step in sorted(by_step):  # finest resolution first
        buckets: dict[datetime, list[float]] = {}
        for t, value in by_step[step].items():
            buckets.setdefault(t.replace(minute=0), []).append(value)
        for hour, values in buckets.items():
            local = hour.astimezone(ATHENS)
            # Store a fixed offset (+02:00/+03:00), not the ZoneInfo: Python
            # compares same-ZoneInfo times by wall clock, so the two 03:00 hours
            # of the autumn clock change would count as one.
            local = local.replace(tzinfo=timezone(local.utcoffset()))
            hourly.setdefault(local, round(mean(values), 2))
    return hourly


def fetch(params: dict[str, str], start: date, end: date) -> str | None:
    """Ask ENTSO-E for whole Greek days start..end. Returns the XML, or None if no data."""
    key = os.getenv("ENTSOE_API_KEY")
    if not key:
        raise ToolError("ENTSOE_API_KEY is missing: copy .env.example to .env and add your key")

    fmt = "%Y%m%d%H%M"  # ENTSO-E wants UTC times like 202501012300
    query = {
        "securityToken": key,
        **params,
        "periodStart": day_start(start).strftime(fmt),
        "periodEnd": day_start(end + timedelta(days=1)).strftime(fmt),
    }
    url = f"{API_URL}?{urllib.parse.urlencode(query)}"
    try:
        with urllib.request.urlopen(url, timeout=120) as resp:
            body = resp.read().decode()
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")  # ENTSO-E explains errors in XML
        if e.code == 401:
            raise ToolError("ENTSO-E rejected the API key (401): check ENTSOE_API_KEY") from None
        if "No matching data" not in body:
            raise ToolError(f"ENTSO-E error {e.code}: {reason(body)}") from None
        return None
    except urllib.error.URLError as e:
        raise ToolError(f"Could not reach ENTSO-E: {e.reason}") from None

    if "Acknowledgement_MarketDocument" in body:  # an error/notice, not data
        if "No matching data" in body:
            return None
        raise ToolError(f"ENTSO-E: {reason(body)}")
    return body


def reason(xml_text: str) -> str:
    """Pull the human-readable message out of an ENTSO-E error document."""
    try:
        return ET.fromstring(xml_text).findtext(".//{*}Reason/{*}text") or xml_text[:200]
    except ET.ParseError:
        return xml_text[:200]


def download_prices(start: date, end: date) -> Rows:
    """Hourly day-ahead prices for start..end, as rows with one column."""
    params = {
        "documentType": "A44",  # A44 = price document
        "contract_MarketAgreement.type": "A01",  # A01 = day-ahead (not intraday auctions)
        "in_Domain": GREECE,
        "out_Domain": GREECE,
    }
    body = fetch(params, start, end)
    prices = parse_xml(body) if body else {}
    return {t: {"price_eur_mwh": p} for t, p in prices.items()}


def download_generation(start: date, end: date) -> Rows:
    """Hourly solar, wind and load (MW) for start..end: one request per column."""
    rows: Rows = {}
    for column, params in GENERATION_QUERIES.items():
        body = fetch(params, start, end)
        for t, mw in (parse_xml(body, "quantity") if body else {}).items():
            rows.setdefault(t, {})[column] = mw
    return rows


# --- CSV cache: one file per dataset per Greek day ----------------------------
def read_cache(path: Path) -> Rows | None:
    """Rows from a cached CSV, or None if it doesn't exist yet."""
    if not path.exists():
        return None
    with path.open(newline="") as f:
        return {
            datetime.fromisoformat(r.pop("time")): {k: float(v) for k, v in r.items()}
            for r in csv.DictReader(f)
        }


def write_cache(path: Path, rows: Rows, columns: list[str]) -> None:
    DATA_DIR.mkdir(exist_ok=True)
    with path.open("w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["time", *columns])
        writer.writerows([t.isoformat(), *(row[c] for c in columns)] for t, row in sorted(rows.items()))


def load_cached(name: str, columns: list[str], download: Callable[[date, date], Rows],
                start: date, end: date) -> Rows:
    """Hourly rows for start..end: from data/<name>_GR_<day>.csv, downloading only missing days.

    Shared by prices and generation. A day is cached only when every hour has
    every column, so a half-published day is fetched again next time.
    """
    if end < start:
        raise ToolError("end_date must be on or after start_date")
    days = [start + timedelta(days=i) for i in range((end - start).days + 1)]
    if len(days) > MAX_DAYS:
        raise ToolError(f"Range too long: at most {MAX_DAYS} days per request")

    result: Rows = {}
    missing: list[date] = []
    for day in days:
        cached = read_cache(DATA_DIR / f"{name}_GR_{day.isoformat()}.csv")
        if cached is None:
            missing.append(day)
        else:
            result.update(cached)

    if missing:
        # One download covering all missing days (may re-fetch cached days in between).
        fresh = download(missing[0], missing[-1])
        for day in missing:
            todays = {t: row for t, row in fresh.items() if t.date() == day}
            result.update(todays)
            complete = len(todays) == hours_in_day(day) and all(len(r) == len(columns) for r in todays.values())
            if complete:
                write_cache(DATA_DIR / f"{name}_GR_{day.isoformat()}.csv", todays, columns)

    return dict(sorted(result.items()))


def load_prices(start: date, end: date) -> Prices:
    """Hourly day-ahead prices for start..end (EUR/MWh)."""
    rows = load_cached("prices", ["price_eur_mwh"], download_prices, start, end)
    return {t: row["price_eur_mwh"] for t, row in rows.items()}


def load_generation(start: date, end: date) -> Rows:
    """Hourly solar, wind and load (MW) for start..end. Hours may lack a column."""
    return load_cached("generation", list(GENERATION_QUERIES), download_generation, start, end)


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


def residual_load(row: dict[str, float]) -> float | None:
    """Load minus solar minus wind: the demand left for gas, hydro, coal and imports.

    When sun and wind cover almost all demand, residual load is low, expensive
    plants switch off, and the price falls, sometimes to zero or below.
    Returns None if a column is missing for that hour.
    """
    if not all(k in row for k in GENERATION_QUERIES):
        return None
    return round(row["load_mw"] - row["solar_mw"] - row["wind_mw"], 2)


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


@mcp.tool()
def get_generation(start_date: str, end_date: str) -> list[dict]:
    """Hourly actual solar and onshore wind generation, total load, and residual
    load (load - solar - wind) for Greece, in MW (ENTSO-E). Dates are YYYY-MM-DD
    in Greek local time, inclusive. A value is null if ENTSO-E has not published it."""
    rows = load_generation(parse_date(start_date), parse_date(end_date))
    if not rows:
        raise ToolError(f"No generation data published for {start_date} to {end_date}")
    return [
        {"time": t.isoformat(), **{c: row.get(c) for c in GENERATION_QUERIES}, "residual_load_mw": residual_load(row)}
        for t, row in rows.items()
    ]


@mcp.tool()
def explain_price_drivers(date: str) -> dict:
    """For one Greek day (YYYY-MM-DD), each hour's price next to solar, wind,
    load and residual load (load - solar - wind), all in MW.

    Use it as evidence for low or negative prices: they usually happen when
    residual load is low, i.e. sun and wind cover most of the demand.
    """
    day = parse_date(date)
    prices = load_prices(day, day)
    if not prices:
        raise ToolError(f"No prices published for {date}")
    generation = load_generation(day, day)

    hours = []
    for t, price in prices.items():
        row = generation.get(t, {})
        hours.append({
            "time": t.strftime("%H:%M"),
            "price_eur_mwh": price,
            "solar_mw": row.get("solar_mw"),
            "wind_mw": row.get("wind_mw"),
            "load_mw": row.get("load_mw"),
            "residual_load_mw": residual_load(row),
        })

    # Two averages make the point at a glance: residual load in cheap vs other hours.
    low = [h["residual_load_mw"] for h in hours if h["price_eur_mwh"] <= 0 and h["residual_load_mw"] is not None]
    rest = [h["residual_load_mw"] for h in hours if h["price_eur_mwh"] > 0 and h["residual_load_mw"] is not None]
    return {
        "date": date,
        "avg_residual_load_mw_when_price_zero_or_negative": round(mean(low)) if low else None,
        "avg_residual_load_mw_other_hours": round(mean(rest)) if rest else None,
        "hours": hours,
    }


if __name__ == "__main__":
    mcp.run()  # stdio transport
