"""Offline checks of the agent: a scripted fake LLM, real MCP servers, no API cost.

Run from the project root:  .venv/bin/python test_agent.py
"""

import asyncio
from types import SimpleNamespace as NS

import orchestrator.agent as agent
from orchestrator import llm


class FakeChat:
    """Plays back a fixed list of turns instead of calling a provider."""

    script: list[llm.Turn] = []

    def __init__(self, *args) -> None:
        self.turns = iter(FakeChat.script)
        self.results: list = []

    async def send(self) -> llm.Turn:
        return next(self.turns)

    def add_results(self, results) -> None:
        self.results.append(results)


agent.llm.make_chat = FakeChat  # the agent loop now talks to the fake


def settings(max_tool_calls: int, max_cost: float = 1.0) -> llm.Settings:
    return llm.Settings("anthropic", "claude-opus-5-5", "test-key", None, 4.0, 20.0, max_tool_calls, max_cost)


def run(s: llm.Settings) -> dict:
    events: list[dict] = []
    result = asyncio.run(agent.run_agent("test question", s, events.append))
    (agent.ROOT / "reports" / result["trace"]).unlink()  # don't leave test traces in reports/
    result["log"] = "\n".join(e["text"] for e in events)
    return result


# Turn 1: two tool calls (answered from the local cache). Turn 2: the answer. $0.008 each.
FakeChat.script = [
    llm.Turn(text="", stop="tool_use", cost=0.008, notes=["I need a summary and a backtest."], tool_calls=[
        llm.ToolCall("t1", "get_daily_summary", {"date": "2026-11-29"}),
        llm.ToolCall("t2", "run_battery_backtest", {"start_date": "2026-11-23", "end_date": "2026-11-29"}),
    ]),
    llm.Turn(text="It was a decent week.", stop="done", cost=0.008),
]

r = run(settings(max_tool_calls=5))
assert "[1] get_daily_summary" in r["log"] and "[2] run_battery_backtest" in r["log"], r["log"]
assert '"avg_eur_mwh": 190.7' in r["log"]  # real data came back through MCP
assert r["answer"] == "It was a decent week." and r["calls"] == 2 and abs(r["cost"] - 0.016) < 1e-9

# Cap of 1 tool call: the second must be refused, the answer still arrives.
r = run(settings(max_tool_calls=1))
assert "run_battery_backtest not run: tool-call cap reached" in r["log"]
assert r["answer"] == "It was a decent week." and r["calls"] == 1

# Cost cap of $0.005: the first turn costs $0.008, so there is no second turn.
r = run(settings(max_tool_calls=5, max_cost=0.005))
assert "cost cap was reached" in r["answer"]

# The OpenAI-style chat turns a reply with tool calls into the shared Turn shape.
chat = llm.OpenAIChat(llm.Settings("openai", "m", "k", None, 1.0, 2.0, 5, 1.0), "sys", [
    {"name": "get_daily_summary", "description": "d", "input_schema": {"type": "object"}}], "q")
reply = NS(
    choices=[NS(finish_reason="tool_calls", message=NS(content=None, tool_calls=[
        NS(id="c1", function=NS(name="get_daily_summary", arguments='{"date": "2026-11-29"}'))]))],
    usage=NS(prompt_tokens=1_000_000, completion_tokens=500_000),
)


async def fake_create(**request):
    assert request["tools"][0]["function"]["name"] == "get_daily_summary"
    return reply


chat.client = NS(chat=NS(completions=NS(create=fake_create)))
turn = asyncio.run(chat.send())
assert turn.stop == "tool_use" and turn.tool_calls[0].args == {"date": "2026-11-29"}
assert turn.cost == 1.0 + 1.0  # 1M input x $1 + 0.5M output x $2
chat.add_results([("c1", "result text", False)])
assert chat.messages[-1] == {"role": "tool", "tool_call_id": "c1", "content": "result text"}
assert chat.messages[-2]["tool_calls"][0]["id"] == "c1"  # the call stays in history before its result

print("Agent loop checks passed.")
