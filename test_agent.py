"""Offline check of the agent loop: a scripted fake Claude, real MCP servers, no API cost.

Run from the project root:  .venv/bin/python test_agent.py
"""

import asyncio
from types import SimpleNamespace as NS

import orchestrator.agent as agent

USAGE = NS(input_tokens=1000, output_tokens=200, cache_creation_input_tokens=0, cache_read_input_tokens=0)


def tool_use(id_: str, name: str, **inputs) -> NS:
    return NS(type="tool_use", id=id_, name=name, input=inputs)


class FakeClaude:
    """Plays back a fixed list of responses instead of calling the API."""

    script: list[NS] = []

    def __init__(self) -> None:
        self.beta = NS(messages=NS(create=self.create))
        self.turns = iter(FakeClaude.script)

    async def create(self, **request) -> NS:
        if len(request["messages"]) > 1:  # every turn after the first must send tool results back
            assert request["messages"][-1]["content"][0]["type"] == "tool_result"
        return next(self.turns)


agent.anthropic.AsyncAnthropic = FakeClaude  # swap the real client for the fake one


def run(max_tool_calls: int, max_cost: float = 1.0) -> str:
    path = agent.ROOT / asyncio.run(agent.run_agent("test question", "claude-opus-5-5", max_tool_calls, max_cost))
    trace = path.read_text()
    path.unlink()  # don't leave test traces in reports/
    return trace


# Turn 1: Claude asks for two tools (both answered from the local cache). Turn 2: it answers.
FakeClaude.script = [
    NS(stop_reason="tool_use", usage=USAGE, content=[
        NS(type="thinking", thinking="I need a summary and a backtest."),
        tool_use("t1", "get_daily_summary", date="2026-11-29"),
        tool_use("t2", "run_battery_backtest", start_date="2026-11-23", end_date="2026-11-29"),
    ]),
    NS(stop_reason="end_turn", usage=USAGE, content=[NS(type="text", text="It was a decent week.")]),
]

trace = run(max_tool_calls=5)
assert "[1] get_daily_summary" in trace and "[2] run_battery_backtest" in trace, trace
assert '"avg_eur_mwh": 190.7' in trace  # real data came back through MCP
assert "It was a decent week." in trace and "2 tool calls" in trace

# Same script with a cap of 1: the second tool must be refused, the answer still arrives.
trace = run(max_tool_calls=1)
assert "[1] get_daily_summary" in trace
assert "run_battery_backtest not run: tool-call cap reached" in trace
assert "It was a decent week." in trace and "1 tool calls" in trace

# Cost cap of $0.005: the first turn costs $0.008, so the second API call must not happen.
trace = run(max_tool_calls=5, max_cost=0.005)
assert "cost cap was reached" in trace and "It was a decent week." not in trace

# Cost: 1000 input + 200 output tokens on Opus 5.5 = 0.004 + 0.004 = $0.008.
assert abs(agent.request_cost(USAGE, "claude-opus-5-5") - 0.008) < 1e-9
print("Agent loop checks passed.")
