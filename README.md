# greek-power-agents

A multi-agent system for the Greek electricity market, built on the
[Model Context Protocol (MCP)](https://modelcontextprotocol.io). Each agent is
an MCP server in `servers/`.

## Quick start (no coding needed)

1. Install [Python 3.11 or newer](https://www.python.org/downloads/).
2. Download this project and double-click **`start.command`** (macOS) or
   **`start.bat`** (Windows). The first start installs everything (a few minutes).
   From a terminal: `.venv/bin/python -m orchestrator.web`.
3. Your browser opens the app at http://127.0.0.1:8765:
   - **How it works**: a diagram of the agents, their data sources and how data
     flows. Click a box to see what it does; boxes light up live during runs.
   - **Setup**:
     - Paste your free ENTSO-E key.
     - Pick an AI provider: Claude, OpenAI, Gemini, OpenRouter, Groq,
       DeepSeek, Mistral, Ollama (local and free) or any OpenAI-compatible service.
     - Paste its key, click *Load models* and choose a model that supports tool use.
   - **Ask the agent**: type a question and watch every step the agent takes.
   - **Report**: build the full market report with charts, no AI needed.

Keys are saved only on your computer, in `.env`, readable by your user account
alone. The app only listens on this computer, and every request needs a secret
token that the page gets when it loads.

```
servers/    one MCP server per agent
  power_prices.py   day-ahead prices, solar, wind and load for Greece (ENTSO-E)
  market_data.py    TTF gas, EU carbon, Brent (Yahoo Finance)
  analysis_server.py  battery backtest, low-price explanations
analysis/   pure finance logic (battery.py)
orchestrator/
  main.py           MCP client: launches all servers, runs the flow
  report.py         writes the Markdown report and charts
  agent.py          LLM agent: the model picks the MCP tools itself
  llm.py            providers: Claude (Anthropic SDK) + OpenAI-compatible (OpenAI SDK)
  web.py            local web app (setup, ask, report)
  static/index.html the app's page
start.command / start.bat   double-click launchers
data/       cached downloads (prices_GR_YYYY-MM-DD.csv, generation_GR_YYYY-MM-DD.csv,
            market/<asset>_YYYY-MM.csv)
reports/    generated reports (report_YYYY-MM-DD_<days>d.md/.html + PNG charts, agent traces)
test_prices.py      quick end-to-end check of power_prices
test_market.py      quick end-to-end check of market_data
test_battery.py     battery checks + 30-day backtest
test_agent.py       offline check of the agent loop and the OpenAI-style adapter (no cost)
test_web.py         web app safety checks: token, host, key masking, .env writing
test_generation.py  generation parsing + live price drivers and correlation
```

## Setup from the terminal

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env        # then put your ENTSO-E API key in .env
.venv/bin/python test_prices.py
```

To get an ENTSO-E key, register at https://transparency.entsoe.eu, email
transparency@entsoe.eu with the subject "Restful API access", and generate the
token under *My Account Settings*.

## power_prices server

| Tool | Returns |
|------|---------|
| `get_prices(start_date, end_date)` | hourly prices in EUR/MWh, Greek local time, both dates included |
| `get_daily_summary(date)` | min, max, average, and hours with price ≤ 0 |
| `get_generation(start_date, end_date)` | hourly solar, onshore wind, total load and residual load, MW |
| `explain_price_drivers(date)` | each hour's price next to solar, wind, load and residual load |

Residual load = load − solar − wind: the demand left for gas, hydro, coal and
imports. Generation days are cached like prices, only when complete.

Dates are `YYYY-MM-DD`. Since October 2025 ENTSO-E publishes 15-minute prices;
the server averages them into hours. Complete days are cached in `data/` and
never downloaded twice.

Add it to Claude Code:

```bash
claude mcp add power_prices -- "$PWD/.venv/bin/python" "$PWD/servers/power_prices.py"
```

## market_data server

| Asset key | Ticker | What | Unit |
|-----------|--------|------|------|
| `ttf` | TTF=F | Dutch TTF gas, front-month future | EUR/MWh |
| `carbon` | CO2.L | SparkChange Physical Carbon EUA ETC (tracks EU allowances) | EUR |
| `brent` | BZ=F | Brent crude, front-month future | USD/bbl |

| Tool | Returns |
|------|---------|
| `get_market_prices(asset, start_date, end_date)` | daily closes (trading days only) |
| `get_market_snapshot()` | latest close and 1-week % change per asset |

No API key needed. Finished months are cached in `data/market/`; the current
month is always fetched fresh because its prices are still changing.

```bash
claude mcp add market_data -- "$PWD/.venv/bin/python" "$PWD/servers/market_data.py"
```

## analysis server

The finance logic lives in `analysis/battery.py` (pure Python, no I/O); the
server `servers/analysis_server.py` feeds it data from the other two servers.

| Tool | Returns |
|------|---------|
| `run_battery_backtest(start_date, end_date, capacity_mwh=1, power_mw=1, efficiency=0.9)` | profit per day, total profit, average captured spread |
| `explain_low_prices(date)` | hours with price ≤ 0, day average, TTF gas price |
| `price_vs_residual_load(start_date, end_date)` | correlation of hourly price with residual load, hours used, price in low vs high residual-load hours |

Battery model: one charge-then-discharge cycle per day, the best of every
possible "switch from buying to selling" moment; idle on days that would lose
money. Days with gaps in the ENTSO-E data are skipped and listed.

```bash
claude mcp add analysis -- "$PWD/.venv/bin/python" "$PWD/servers/analysis_server.py"
```

## Orchestrator: the daily report

```bash
.venv/bin/python -m orchestrator.main --days 30
```

Launches the three servers as MCP subprocesses and calls them in order: power
prices → market snapshot → battery backtest (`--days`) → explain zero/negative
hours → 365-day backtest. Writes `reports/report_YYYY-MM-DD.md` with key
numbers, a gas-vs-power summary, and two charts. The first run takes about a
minute (it downloads a year of prices); later runs use the cache.

## Agent mode: ask a question

```bash
.venv/bin/python -m orchestrator.agent "Was last week a good week for battery arbitrage in Greece, and why?"
```

`orchestrator/agent.py` gives the chosen model the tools of all three MCP
servers. The model decides which tools to call and in what order, then answers
with the numbers it used. Every tool call is printed (or streamed to the web
page) and saved to `reports/agent_trace_*.md`.

The provider, model and key come from `.env` (`LLM_PROVIDER`, `LLM_MODEL`, and
for example `ANTHROPIC_API_KEY` or `OPENAI_API_KEY`). The setup page writes
them for you. Without `LLM_PROVIDER` the agent uses Claude (`claude-opus-5-5`).

Safety caps: max tool calls (default 15) and max cost in USD (default 0.50,
checked before each API call). Set them on the setup page, or per run with
`--max-tool-calls` and `--max-cost`. Claude prices are built in. For other
providers, enter the prices on the setup page: with prices left at 0 the cost
cap is off and only the tool-call cap applies.

## Limitations

- The battery profit is **gross**: it leaves out battery degradation (every
  cycle wears the cells), grid and market fees, and the capital cost of buying
  and installing the battery.
- The model assumes perfect knowledge of the day's prices. That is realistic
  here: day-ahead prices for every hour are published the day before, so the
  battery's schedule can be planned in advance.

Try any server in the MCP Inspector: `npx @modelcontextprotocol/inspector .venv/bin/python servers/power_prices.py`
