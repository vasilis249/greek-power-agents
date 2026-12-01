"""Agent mode: an LLM answers a question by choosing which MCP tools to call.

The fixed pipeline (orchestrator/main.py) always runs the same steps. Here the
LLM decides: it sees the tools of all three servers, calls the ones it needs,
in the order it chooses, and stops when it can answer.

The provider (Claude, OpenAI, Gemini, ...) comes from .env; see orchestrator/llm.py.

Usage (from the project root):
    .venv/bin/python -m orchestrator.agent "Was last week a good week for battery arbitrage in Greece, and why?"
Or use the web page:  .venv/bin/python -m orchestrator.web
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Callable
from contextlib import AsyncExitStack
from datetime import date, datetime
from typing import Any

from mcp import Client

from orchestrator import llm
from orchestrator.main import ROOT, server

SERVER_FILES = ["power_prices.py", "market_data.py", "analysis_server.py"]

SYSTEM_PROMPT = """You are an analyst for the Greek electricity market. Today is {today}.

Your tools give you Greek day-ahead power prices (ENTSO-E, hourly, Greek local time), \
daily prices for TTF gas, EU carbon and Brent oil (Yahoo Finance), and a battery arbitrage \
backtest (default 1 MWh / 1 MW / 90% round-trip efficiency, one cycle per day).

- Dates are YYYY-MM-DD. "Last week" means the 7 days ending yesterday.
- Fetch only what you need. Prefer daily summaries and backtests over long hourly price lists.
- To judge whether a period was good or bad, compare it with a longer period before it.
- When you explain low, zero or negative prices, back it with generation data: \
explain_price_drivers shows each hour's solar, wind, load and residual load (load - solar - wind), \
and price_vs_residual_load measures how closely price follows residual load over a period. \
Low residual load means sun and wind cover most demand. A negative residual load does not \
always mean a zero price, because surplus power can be exported or stored.
- Answer in plain English in about 150 words or fewer. Quote the numbers you used, with units and dates.
- Backtest profits are gross: before battery degradation, grid and market fees, and capital cost. \
Say so when you quote them."""

Emit = Callable[[dict[str, Any]], None]  # receives each trace event


def print_event(event: dict[str, Any]) -> None:
    """Default event handler: print to the terminal."""
    print(event["text"])


def result_text(result: Any) -> str:
    """Turn an MCP tool result into text for the LLM."""
    if result.structured_content is not None:
        data = result.structured_content
        return json.dumps(data.get("result", data))  # list results come wrapped in {"result": ...}
    return "\n".join(c.text for c in result.content if c.type == "text") or "(empty result)"


def shorten(text: str, limit: int) -> str:
    text = " ".join(text.split())  # one line, single spaces
    return text if len(text) <= limit else text[:limit] + "…"


async def run_agent(question: str, s: llm.Settings, emit: Emit = print_event) -> dict[str, Any]:
    """Let the LLM answer `question` with the MCP tools.

    Every step goes to `emit` as {"type": ..., "text": ...}. Returns the answer,
    cost, number of tool calls and where the trace was saved.
    """
    trace: list[str] = []

    def log(kind: str, text: str) -> None:
        trace.append(text)
        emit({"type": kind, "text": text})

    log("info", f"Question: {question}")
    log("info", f"Model: {llm.PROVIDERS[s.provider]['label']} / {s.model} | "
                f"caps: {s.max_tool_calls} tool calls, ${s.max_cost:.2f}")

    async with AsyncExitStack() as stack:
        # 1. Start the three servers and collect their tools. `owner` remembers
        #    which server each tool belongs to, so we know where to send a call.
        tools: list[dict[str, Any]] = []
        owner: dict[str, Client] = {}
        for filename in SERVER_FILES:
            client = await stack.enter_async_context(Client(server(filename)))
            for tool in (await client.list_tools()).tools:
                tools.append({"name": tool.name, "description": tool.description or "",
                              "input_schema": tool.input_schema})
                owner[tool.name] = client
        log("info", f"Tools: {', '.join(owner)}")

        # 2. The loop: ask the LLM, run the tools it asks for, send back the
        #    results, repeat until it answers without asking for a tool.
        chat = llm.make_chat(s, SYSTEM_PROMPT.format(today=date.today().isoformat()), tools, question)
        spent = 0.0
        calls = 0
        cap_hit = False

        while True:
            # Cost cap, checked before each call (one call can still go a bit over).
            # With prices set to 0 the cap can't apply; the tool-call cap still does.
            if s.max_cost > 0 and spent >= s.max_cost:
                answer = f"Stopped: the ${s.max_cost:.2f} cost cap was reached before an answer."
                break

            turn = await chat.send()
            spent += turn.cost
            for note in turn.notes:
                log("thinking", f"  thinking: {shorten(note, 300)}")
            if turn.stop == "tool_use" and turn.text.strip():
                log("thinking", f"  says: {shorten(turn.text, 300)}")

            if turn.stop == "refused":
                answer = "The model declined to answer this question."
                break
            if turn.stop != "tool_use":  # the model is done: this is the answer
                answer = turn.text + ("\n[answer cut off: output limit reached]" if turn.stop == "truncated" else "")
                break
            if cap_hit:  # we already told it to stop calling tools, and it didn't
                answer = "Stopped: tool-call cap reached and the model still asked for more data."
                break

            # Run every tool the model asked for; all results go back together.
            results: list[tuple[str, str, bool]] = []
            for call in turn.tool_calls:
                if calls >= s.max_tool_calls:
                    cap_hit = True
                    log("tool", f"  [cap] {call.name} not run: tool-call cap reached")
                    results.append((call.id, f"Tool-call limit ({s.max_tool_calls}) reached. "
                                             "Answer now with the data you already have.", True))
                    continue
                calls += 1
                if call.name not in owner:
                    text, is_error = f"Unknown tool {call.name}", True
                else:
                    result = await owner[call.name].call_tool(call.name, call.args)
                    text, is_error = result_text(result), bool(result.is_error)
                status = "ERROR " if is_error else ""
                log("tool", f"[{calls}] {call.name}({json.dumps(call.args)}) -> {status}{shorten(text, 160)}")
                results.append((call.id, text, is_error))
            chat.add_results(results)
            log("info", f"  (running cost ${spent:.3f})")

    log("answer", f"\nAnswer:\n{answer}")
    log("info", f"\n{calls} tool calls, cost ${spent:.3f}")

    # Save the trace so it can be shown later.
    stamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
    path = ROOT / "reports" / f"agent_trace_{stamp}.md"
    path.parent.mkdir(exist_ok=True)
    path.write_text("# Agent trace\n\n```text\n" + "\n".join(trace) + "\n```\n")
    return {"answer": answer, "cost": spent, "calls": calls, "trace": path.name}


def main() -> None:
    parser = argparse.ArgumentParser(description="Ask the Greek power market agent a question.")
    parser.add_argument("question", help='e.g. "Was last week a good week for battery arbitrage in Greece, and why?"')
    parser.add_argument("--max-tool-calls", type=int, help="cap on tool calls (default: from setup, else 15)")
    parser.add_argument("--max-cost", type=float, help="cap on API cost in USD (default: from setup, else 0.50)")
    args = parser.parse_args()

    try:
        s = llm.load_settings()
    except ValueError as e:
        sys.exit(str(e))
    if args.max_tool_calls is not None:
        s.max_tool_calls = args.max_tool_calls
    if args.max_cost is not None:
        s.max_cost = args.max_cost

    try:
        result = asyncio.run(run_agent(args.question, s))
    except Exception as e:
        sys.exit(f"Failed: {llm.explain_error(e)}")
    print(f"Trace saved: reports/{result['trace']}")


if __name__ == "__main__":
    main()
