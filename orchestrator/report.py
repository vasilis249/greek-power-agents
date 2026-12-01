"""Turns the orchestrator's data into a dated Markdown report with two charts."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from statistics import correlation, mean
from typing import Any

import markdown
import matplotlib

# Page style for the HTML version: readable width, clean tables, dark mode.
CSS = """
:root { --bg: #ffffff; --fg: #1f2328; --muted: #59636e; --line: #d1d9e0; --head: #f6f8fa; }
@media (prefers-color-scheme: dark) {
  :root { --bg: #0d1117; --fg: #e6edf3; --muted: #9198a1; --line: #3d444d; --head: #151b23; }
}
body { background: var(--bg); color: var(--fg); margin: 0 auto; max-width: 900px; padding: 24px 16px;
       font: 16px/1.55 -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; }
h1 { font-size: 1.8em; } h2 { margin-top: 1.8em; border-bottom: 1px solid var(--line); padding-bottom: .3em; }
table { border-collapse: collapse; width: 100%; display: block; overflow-x: auto; }
th, td { border: 1px solid var(--line); padding: 6px 12px; text-align: left; }
th { background: var(--head); }
img { max-width: 100%; border-radius: 6px; background: #fff; }
em { color: var(--muted); }
"""

matplotlib.use("Agg")  # draw straight to files; no window needed
import matplotlib.pyplot as plt  # noqa: E402

# A typical modern gas plant (CCGT) turns about half the gas energy into
# power, so 1 MWh of power needs about 2 MWh of gas...
GAS_PLANT_EFFICIENCY = 0.5
# ...and emits about 0.37 tonnes of CO2, each needing one EU carbon allowance.
CO2_TONNES_PER_MWH = 0.37


def price_chart(prices: list[dict], path: Path) -> None:
    """Line chart of the last 7 days of hourly prices."""
    # Drop the time zone so matplotlib labels hours in Greek time, not UTC.
    points = [(datetime.fromisoformat(p["time"]).replace(tzinfo=None), p["price_eur_mwh"]) for p in prices]
    cutoff = points[-1][0] - timedelta(days=7)
    points = [(t, p) for t, p in points if t > cutoff]

    fig, ax = plt.subplots(figsize=(10, 4))
    ax.step([t for t, _ in points], [p for _, p in points], where="post", color="#1f6feb")
    ax.axhline(0, color="grey", linewidth=0.8)
    ax.set_title("Greek day-ahead price, last 7 days (hourly)")
    ax.set_ylabel("EUR/MWh")
    ax.grid(alpha=0.3)
    fig.autofmt_xdate()
    fig.tight_layout()
    fig.savefig(path, dpi=120)
    plt.close(fig)


def profit_chart(daily: list[dict], path: Path) -> None:
    """Bar chart of the battery's profit per day."""
    days = [datetime.fromisoformat(d["date"]) for d in daily]
    fig, ax = plt.subplots(figsize=(10, 4))
    ax.bar(days, [d["profit_eur"] for d in daily], color="#2da44e")
    ax.set_title("Battery profit per day (1 MWh / 1 MW / 90%)")
    ax.set_ylabel("EUR")
    ax.grid(axis="y", alpha=0.3)
    fig.autofmt_xdate()
    fig.tight_layout()
    fig.savefig(path, dpi=120)
    plt.close(fig)


def residual_pairs(prices: list[dict], generation: list[dict]) -> list[tuple[float, float]]:
    """(residual load MW, price) for every hour present in both datasets."""
    residual_by_time = {g["time"]: g["residual_load_mw"] for g in generation if g["residual_load_mw"] is not None}
    return [(residual_by_time[p["time"]], p["price_eur_mwh"]) for p in prices if p["time"] in residual_by_time]


def residual_chart(pairs: list[tuple[float, float]], path: Path) -> None:
    """Scatter plot: each dot is one hour. Low residual load -> low price."""
    fig, ax = plt.subplots(figsize=(8, 5))
    normal = [(r, p) for r, p in pairs if p > 0]
    low = [(r, p) for r, p in pairs if p <= 0]
    ax.scatter([r for r, _ in normal], [p for _, p in normal], s=8, alpha=0.5, color="#1f6feb", label="price > 0")
    ax.scatter([r for r, _ in low], [p for _, p in low], s=14, color="#cf222e", label="price ≤ 0")
    ax.axhline(0, color="grey", linewidth=0.8)
    ax.axvline(0, color="grey", linewidth=0.8, linestyle=":")
    ax.set_title("Hourly price vs residual load (load − solar − wind)")
    ax.set_xlabel("Residual load, MW")
    ax.set_ylabel("Price, EUR/MWh")
    ax.grid(alpha=0.3)
    ax.legend()
    fig.tight_layout()
    fig.savefig(path, dpi=120)
    plt.close(fig)


def residual_summary(pairs: list[tuple[float, float]]) -> str:
    """Plain-English evidence that sun and wind drive the price."""
    if len(pairs) < 8:
        return "Not enough hours with both price and generation data."
    r = correlation([x for x, _ in pairs], [p for _, p in pairs])
    ranked = sorted(pairs)  # lowest residual load first
    quarter = len(ranked) // 4
    low_avg = mean(p for _, p in ranked[:quarter])
    high_avg = mean(p for _, p in ranked[-quarter:])
    below_zero = [p for x, p in pairs if x < 0]
    text = (
        f"Residual load is the demand left after solar and wind: what gas, hydro and imports must cover. "
        f"Over {len(pairs)} hours with both price and generation data, price and residual load had a "
        f"correlation of **{r:.2f}** ({describe_correlation(r).replace('power and gas prices', 'they')}). "
        f"In the quarter of hours with the lowest residual load, power averaged **{low_avg:.0f} €/MWh**; "
        f"in the quarter with the highest, **{high_avg:.0f} €/MWh**."
    )
    if below_zero:
        text += (f" In {len(below_zero)} hours solar and wind produced more than Greece consumed "
                 f"(residual load below zero); the price then averaged **{mean(below_zero):.0f} €/MWh**.")
    return text


def describe_correlation(r: float) -> str:
    """Put a correlation number into words."""
    if abs(r) < 0.2:
        return "power and gas prices showed no clear link"
    strength = "weakly" if abs(r) < 0.5 else "moderately" if abs(r) < 0.8 else "closely"
    direction = "together" if r > 0 else "in opposite directions"
    return f"power and gas prices moved {strength} {direction}"


LIMITATIONS = [
    "The battery profit is **gross**: it leaves out battery degradation (every cycle wears the cells), "
    "grid and market fees, and the capital cost of buying and installing the battery.",
    "The model assumes perfect knowledge of the day's prices. That is realistic here: day-ahead prices "
    "for every hour are published the day before, so the battery's schedule can be planned in advance.",
]


def gas_summary(prices: list[dict], ttf: list[dict], snapshot: list[dict], days: int) -> str:
    """A few plain-English sentences linking gas prices to power prices."""
    avg_power = mean(p["price_eur_mwh"] for p in prices)
    avg_ttf = mean(t["close"] for t in ttf)
    by_asset = {s["asset"]: s for s in snapshot}
    carbon = by_asset["carbon"].get("latest_close")

    def hours_avg(first: int, last: int) -> float:
        """Average price in hours first..last (inclusive) across all days."""
        return mean(p["price_eur_mwh"] for p in prices if first <= int(p["time"][11:13]) <= last)

    evening = hours_avg(18, 21)  # when gas plants usually set the price
    midday = hours_avg(10, 15)  # when solar usually pushes gas off the system

    lines = [f"Over these {days} complete days Greek power averaged **{avg_power:.0f} €/MWh**, "
             f"while Dutch TTF gas averaged **{avg_ttf:.0f} €/MWh**."]

    # Gas plants are usually the last, most expensive plants switched on, so
    # their running cost (gas + carbon) tends to set the price.
    if carbon is not None:
        gas_cost = avg_ttf / GAS_PLANT_EFFICIENCY + CO2_TONNES_PER_MWH * carbon
        lines.append(
            f"A gas plant burns about 2 MWh of gas and needs {CO2_TONNES_PER_MWH} t of carbon allowances "
            f"(at {carbon:.0f} €/t) per MWh of power, so power from gas cost roughly **{gas_cost:.0f} €/MWh**. "
            f"The evening peak (18:00–22:00), when gas plants usually set the price, averaged "
            f"**{evening:.0f} €/MWh**: about {evening - gas_cost:.0f} €/MWh above that fuel-and-carbon cost.")
    lines.append(
        f"Midday (10:00–16:00) averaged only **{midday:.0f} €/MWh**: solar output peaks, fewer gas plants "
        "are needed and on sunny days prices drop to zero. That evening-vs-midday gap is what the battery earns from.")

    # Do power and gas move together day to day? Gas trades only on weekdays,
    # so compare only dates that have both a daily power average and a gas close.
    daily_power: dict[str, list[float]] = {}
    for p in prices:
        daily_power.setdefault(p["time"][:10], []).append(p["price_eur_mwh"])
    pairs = [(mean(daily_power[t["date"]]), t["close"]) for t in ttf if t["date"] in daily_power]
    print(f"   Correlation uses {len(pairs)} days with both a power price and a TTF close")
    if len(pairs) >= 3:
        r = correlation([a for a, _ in pairs], [b for _, b in pairs])
        lines.append(
            f"Day to day, {describe_correlation(r)} (correlation {r:.2f} over {len(pairs)} trading days; "
            "1 = always move together, 0 = no link, −1 = always opposite).")
        if abs(r) < 0.2:
            lines.append(
                "So in this period the daily ups and downs of Greek prices came from solar, wind and "
                "demand, not from gas. Gas still sets the *level* of the evening price, as above.")

    ttf_change = by_asset["ttf"].get("change_1w_pct")
    if ttf_change is not None:
        direction = "rose" if ttf_change > 0 else "fell"
        lines.append(f"This week TTF {direction} {abs(ttf_change):.1f}%, which changes the running cost of "
                     "the gas plants that set the evening price.")
    return " ".join(lines)


def write_html(md_text: str, title: str, path: Path) -> None:
    """Save the same report as a standalone HTML page (charts load from the same folder)."""
    body = markdown.markdown(md_text, extensions=["tables"])  # "tables" = Markdown tables -> <table>
    path.write_text(
        f'<!doctype html>\n<html lang="en"><head><meta charset="utf-8">'
        f'<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>{title}</title><style>{CSS}</style></head>\n<body>\n{body}\n</body></html>\n"
    )


def write_report(data: dict[str, Any], out_dir: Path) -> Path:
    """Write reports/report_YYYY-MM-DD.md and .html plus two PNG charts. Returns the .html path."""
    out_dir.mkdir(exist_ok=True)
    day = data["today"].isoformat()
    stamp = f"{day}_{data['days']}d"  # e.g. 2026-12-01_30d: a 7-day run won't overwrite a 30-day one
    prices, backtest, year = data["prices"], data["backtest"], data["year"]

    price_png = out_dir / f"prices_7d_{stamp}.png"
    profit_png = out_dir / f"battery_profit_{stamp}.png"
    residual_png = out_dir / f"price_vs_residual_{stamp}.png"
    price_chart(prices, price_png)
    profit_chart(backtest["daily"], profit_png)
    pairs = residual_pairs(prices, data["generation"])
    print(f"   Price vs residual load uses {len(pairs)} hours present in both datasets")
    residual_chart(pairs, residual_png)

    values = [p["price_eur_mwh"] for p in prices]
    low_hours = sum(v <= 0 for v in values)
    n_days = backtest["days"]  # complete days: every number below uses exactly these
    skipped = [s["date"] for s in backtest["skipped_incomplete_days"]]
    skipped_note = f" ({len(skipped)} skipped for incomplete ENTSO-E data: {', '.join(skipped)})" if skipped else ""

    md = [
        f"# Greek power market report: {day}",
        "",
        f"Period: {data['start']} to {data['end']}, **{n_days} complete days**{skipped_note}. "
        "Prices are Greek day-ahead (ENTSO-E), Greek local time.",
        "",
        "## Key numbers",
        "",
        "| | |",
        "|---|---|",
        f"| Average power price | {mean(values):.2f} €/MWh |",
        f"| Lowest / highest hour | {min(values):.2f} / {max(values):.2f} €/MWh |",
        f"| Hours at zero or negative price | {low_hours} of {len(values)} |",
        f"| Battery profit (gross) | {backtest['total_profit_eur']:,.2f} € "
        f"({backtest['total_profit_eur'] / n_days:.2f} €/day) |",
        f"| Average captured spread | {backtest['avg_daily_spread_eur_mwh']:.2f} €/MWh |",
        f"| **Battery profit (gross), last 365 days** | **{year['total_profit_eur']:,.2f} €** "
        f"({year['days']} complete days of 365) |",
        "",
        "Battery: 1 MWh, 1 MW, 90% round-trip efficiency, one cycle per day.",
        "",
        "## Gas and power",
        "",
        gas_summary(prices, data["ttf"], data["snapshot"], n_days),
        "",
        "## Sun, wind and demand",
        "",
        residual_summary(pairs),
        "",
        f"![Price vs residual load]({residual_png.name})",
        "",
        "## Market snapshot",
        "",
        "| Asset | Latest close | Date | 1-week change |",
        "|---|---|---|---|",
    ]
    for s in data["snapshot"]:
        if "error" in s:
            md.append(f"| {s['name']} | unavailable: {s['error']} | | |")
        else:
            md.append(f"| {s['name']} | {s['latest_close']:.2f} {s['unit']} | {s['latest_date']} "
                      f"| {s['change_1w_pct']:+.2f}% |")

    md += ["", "## Hourly prices, last 7 days", "", f"![Hourly prices]({price_png.name})", "",
           "## Battery profit per day", "", f"![Battery profit]({profit_png.name})", ""]

    md += ["## Zero and negative price hours", ""]
    if data["explanations"]:
        md += ["| Date | Hours ≤ 0 € | Day average | TTF gas |", "|---|---|---|---|"]
        for e in data["explanations"]:
            hours = ", ".join(h["time"] for h in e["zero_or_negative_hours"])
            gas = f"{e['ttf_eur_mwh']:.2f} € ({e['ttf_date']})" if "ttf_eur_mwh" in e else "n/a"
            md.append(f"| {e['date']} | {e['count']}: {hours} | {e['avg_price_eur_mwh']:.2f} € | {gas} |")
    else:
        md.append("None in this period.")

    md += ["", "## Limitations", ""] + [f"- {item}" for item in LIMITATIONS]

    md_text = "\n".join(md) + "\n"
    (out_dir / f"report_{stamp}.md").write_text(md_text)
    html_path = out_dir / f"report_{stamp}.html"
    write_html(md_text, f"Greek power report {day}", html_path)
    return html_path
