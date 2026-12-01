"""Agent mode: Claude answers a question by choosing which MCP tools to call.

The fixed pipeline (orchestrator/main.py) always runs the same steps. Here the
LLM decides: it sees the tools of all three servers, calls the ones it needs,
in the order it chooses, and stops when it can answer.

Usage (from the project root):
    .venv/bin/python -m orchestrator.agent "Was last week a good week for battery arbitrage in Greece, and why?"
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from contextlib import AsyncExitStack
from datetime import date, datetime
from typing import Any

import anthropic
from dotenv import load_dotenv
from mcp import Client

from orchestrator.main import ROOT, server

DEFAULT_MODEL = "claude-opus-5-5"

# Price per million tokens in USD: (input, output). Used for the cost cap.
PRICES: dict[str, tuple[float, float]] = {
    "claude-opus-5-5": (4.00, 20.00),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-haiku-5-5": (0.10, 0.50),
}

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


def request_cost(usage: Any, model: str) -> float:
    """USD cost of one API call, from the token counts Anthropic reports."""
    price_in, price_out = PRICES[model]
    # Cache writes cost 1.25x the input price, cache reads 0.1x.
    tokens_in = (
        usage.input_tokens
        + 1.25 * (usage.cache_creation_input_tokens or 0)
        + 0.1 * (usage.cache_read_input_tokens or 0)
    )
    return (tokens_in * price_in + usage.output_tokens * price_out) / 1_000_000


def result_text(result: Any) -> str:
    """Turn an MCP tool result into text for Claude."""
    if result.structured_content is not None:
        data = result.structured_content
        return json.dumps(data.get("result", data))  # list results come wrapped in {"result": ...}
    return "\n".join(c.text for c in result.content if c.type == "text") or "(empty result)"


def shorten(text: str, limit: int) -> str:
    text = " ".join(text.split())  # one line, single spaces
    return text if len(text) <= limit else text[:limit] + "…"


async def run_agent(question: str, model: str, max_tool_calls: int, max_cost: float) -> str:
    """Let Claude answer `question` with the MCP tools. Returns the path of the saved trace."""
    claude = anthropic.AsyncAnthropic()  # reads ANTHROPIC_API_KEY from the environment
    trace: list[str] = []

    def log(line: str) -> None:
        """Print a trace line and keep it for the trace file."""
        print(line)
        trace.append(line)

    log(f"Question: {question}")
    log(f"Model: {model} | caps: {max_tool_calls} tool calls, ${max_cost:.2f}")

    async with AsyncExitStack() as stack:
        # 1. Start the three servers and collect their tools. `owner` remembers
        #    which server each tool belongs to, so we know where to send a call.
        tools: list[dict[str, Any]] = []
        owner: dict[str, Client] = {}
        for filename in SERVER_FILES:
            client = await stack.enter_async_context(Client(server(filename)))
            for tool in (await client.list_tools()).tools:
                # MCP and the Anthropic API describe tools the same way: name,
                # description, and a JSON schema for the inputs.
                tools.append({"name": tool.name, "description": tool.description or "",
                              "input_schema": tool.input_schema})
                owner[tool.name] = client
        log(f"Tools: {', '.join(owner)}\n")

        # 2. The loop: ask Claude, run the tools it asks for, send back the
        #    results, repeat until it answers without asking for a tool.
        messages: list[dict[str, Any]] = [{"role": "user", "content": question}]
        spent = 0.0
        calls = 0
        cap_hit = False
        answer = ""

        while True:
            # Cost cap, checked before each call (one call can still go a bit over).
            if spent >= max_cost:
                answer = f"Stopped: the ${max_cost:.2f} cost cap was reached before an answer."
                break

            response = await claude.beta.messages.create(
                model=model,
                max_tokens=16000,
                system=SYSTEM_PROMPT.format(today=date.today().isoformat()),
                tools=tools,
                messages=messages,
                thinking={"type": "adaptive", "display": "summarized"},  # readable reasoning summaries for the trace
                output_config={"effort": "medium"},
                cache_control={"type": "ephemeral"},  # re-sent history is cached, so later turns are cheaper
                # If a safety check declines the request, let Anthropic retry it
                # on another model (Haiku has no fallback).
                betas=["server-side-fallback-2026-07-01"],
                **({} if model == "claude-haiku-5-5" else {"fallbacks": "default"}),
            )
            spent += request_cost(response.usage, model)
            # Keep Claude's whole turn (thinking blocks included) in the history.
            messages.append({"role": "assistant", "content": response.content})

            for block in response.content:
                if block.type == "thinking" and block.thinking:
                    log(f"  thinking: {shorten(block.thinking, 300)}")
                elif block.type == "text" and response.stop_reason == "tool_use":
                    log(f"  says: {shorten(block.text, 300)}")

            if response.stop_reason == "refusal":
                answer = "The model declined to answer this question."
                break
            if response.stop_reason != "tool_use":  # Claude is done: this is the answer
                answer = "".join(b.text for b in response.content if b.type == "text")
                if response.stop_reason == "max_tokens":
                    answer += "\n[answer cut off: max_tokens reached]"
                break
            if cap_hit:  # we already told it to stop calling tools, and it didn't
                answer = "Stopped: tool-call cap reached and the model still asked for more data."
                break

            # Run every tool Claude asked for in this turn; all results go back in one message.
            results = []
            for block in response.content:
                if block.type != "tool_use":
                    continue
                if calls >= max_tool_calls:
                    cap_hit = True
                    log(f"  [cap] {block.name} not run: tool-call cap reached")
                    results.append({"type": "tool_result", "tool_use_id": block.id, "is_error": True,
                                    "content": f"Tool-call limit ({max_tool_calls}) reached. "
                                               "Answer now with the data you already have."})
                    continue
                calls += 1
                if block.name not in owner:
                    text, is_error = f"Unknown tool {block.name}", True
                else:
                    result = await owner[block.name].call_tool(block.name, block.input)
                    text, is_error = result_text(result), result.is_error
                status = "ERROR " if is_error else ""
                log(f"[{calls}] {block.name}({json.dumps(block.input)}) -> {status}{shorten(text, 160)}")
                results.append({"type": "tool_result", "tool_use_id": block.id,
                                "content": text, "is_error": is_error})
            messages.append({"role": "user", "content": results})
            log(f"  (running cost ${spent:.3f})")

    log(f"\nAnswer:\n{answer}")
    log(f"\n{calls} tool calls, cost ${spent:.3f}")

    # Save the trace so it can be shown later.
    stamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
    path = ROOT / "reports" / f"agent_trace_{stamp}.md"
    path.parent.mkdir(exist_ok=True)
    path.write_text("# Agent trace\n\n```text\n" + "\n".join(trace) + "\n```\n")
    return str(path.relative_to(ROOT))


def main() -> None:
    parser = argparse.ArgumentParser(description="Ask the Greek power market agent a question.")
    parser.add_argument("question", help='e.g. "Was last week a good week for battery arbitrage in Greece, and why?"')
    parser.add_argument("--max-tool-calls", type=int, default=15, help="cap on tool calls (default 15)")
    parser.add_argument("--max-cost", type=float, default=0.50, help="cap on API cost in USD (default 0.50)")
    args = parser.parse_args()

    load_dotenv(ROOT / ".env")
    if not os.getenv("ANTHROPIC_API_KEY"):
        sys.exit("ANTHROPIC_API_KEY is missing: add it to .env")
    model = os.getenv("ANTHROPIC_MODEL") or DEFAULT_MODEL
    if model not in PRICES:
        sys.exit(f"No price known for model {model!r}: add it to PRICES in orchestrator/agent.py")

    try:
        path = asyncio.run(run_agent(args.question, model, args.max_tool_calls, args.max_cost))
    except Exception as e:
        # The MCP client runs tasks in groups, which wrap the real error; unwrap it.
        while isinstance(e, ExceptionGroup):
            e = e.exceptions[0]
        if isinstance(e, anthropic.AuthenticationError):
            sys.exit("Anthropic rejected the API key: check ANTHROPIC_API_KEY in .env")
        if isinstance(e, anthropic.RateLimitError):
            sys.exit("Anthropic rate limit hit (after automatic retries): try again in a minute")
        if isinstance(e, anthropic.APIStatusError):
            sys.exit(f"Anthropic API error {e.status_code}: {e.message}")
        if isinstance(e, anthropic.APIConnectionError):
            sys.exit("Could not reach the Anthropic API: check your internet connection")
        sys.exit(f"Failed: {type(e).__name__}: {e}")
    print(f"Trace saved: {path}")


if __name__ == "__main__":
    main()
