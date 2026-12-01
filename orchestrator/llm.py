"""LLM providers for the agent, and the settings they read from .env.

Two code paths cover every provider:
- Claude goes through the Anthropic SDK (thinking summaries, refusal fallbacks, caching).
- Everything else goes through the OpenAI SDK: OpenAI itself, and the many
  providers that offer an "OpenAI-compatible" endpoint (Gemini, OpenRouter,
  Groq, DeepSeek, Mistral, local Ollama, ...). Only the base URL differs.

Both chat classes have the same two methods, so the agent loop doesn't care
which provider it talks to:
    turn = await chat.send()           # one model reply
    chat.add_results([...])            # tool results for the next reply
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import anthropic
import openai
from dotenv import dotenv_values

ENV_FILE = Path(__file__).resolve().parent.parent / ".env"

# Every provider the setup page offers. key_env = which .env variable holds its key.
PROVIDERS: dict[str, dict[str, Any]] = {
    "anthropic": {"label": "Anthropic (Claude)", "key_env": "ANTHROPIC_API_KEY", "base_url": None,
                  "default_model": "claude-opus-5-5", "key_url": "https://platform.claude.com"},
    "openai": {"label": "OpenAI", "key_env": "OPENAI_API_KEY", "base_url": None,
               "key_url": "https://platform.openai.com/api-keys"},
    "gemini": {"label": "Google Gemini", "key_env": "GEMINI_API_KEY",
               "base_url": "https://generativelanguage.googleapis.com/v1beta/openai/",
               "key_url": "https://aistudio.google.com/apikey"},
    "openrouter": {"label": "OpenRouter (many models, one key)", "key_env": "OPENROUTER_API_KEY",
                   "base_url": "https://openrouter.ai/api/v1", "key_url": "https://openrouter.ai/keys"},
    "groq": {"label": "Groq", "key_env": "GROQ_API_KEY", "base_url": "https://api.groq.com/openai/v1",
             "key_url": "https://console.groq.com/keys"},
    "deepseek": {"label": "DeepSeek", "key_env": "DEEPSEEK_API_KEY", "base_url": "https://api.deepseek.com",
                 "key_url": "https://platform.deepseek.com/api_keys"},
    "mistral": {"label": "Mistral", "key_env": "MISTRAL_API_KEY", "base_url": "https://api.mistral.ai/v1",
                "key_url": "https://console.mistral.ai/api-keys"},
    "ollama": {"label": "Ollama (runs on your computer, free)", "key_env": None,
               "base_url": "http://localhost:11434/v1", "key_url": "https://ollama.com/download"},
    "custom": {"label": "Other OpenAI-compatible service", "key_env": "CUSTOM_LLM_API_KEY", "base_url": None,
               "key_url": None},
}

# Known Claude prices, USD per million tokens (input, output). Other providers:
# the user types their prices on the setup page (0 = cost cap can't be enforced).
ANTHROPIC_PRICES: dict[str, tuple[float, float]] = {
    "claude-opus-5-5": (4.00, 20.00),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-haiku-5-5": (0.10, 0.50),
}


# --- Settings -----------------------------------------------------------------
def read_env() -> dict[str, str]:
    """Values from .env, falling back to the shell environment. Read fresh each
    time, so changes saved on the setup page apply to the next run."""
    values = {k: v for k, v in dotenv_values(ENV_FILE).items() if v}
    names = {"ENTSOE_API_KEY", "LLM_PROVIDER", "LLM_MODEL", "LLM_BASE_URL", "LLM_PRICE_IN", "LLM_PRICE_OUT",
             "MAX_TOOL_CALLS", "MAX_COST_USD", "ANTHROPIC_MODEL",
             *(p["key_env"] for p in PROVIDERS.values() if p["key_env"])}
    return {n: values.get(n) or os.environ.get(n, "") for n in names}


@dataclass
class Settings:
    provider: str
    model: str
    api_key: str
    base_url: str | None
    price_in: float  # USD per million input tokens
    price_out: float  # USD per million output tokens
    max_tool_calls: int
    max_cost: float  # USD per run


def load_settings() -> Settings:
    """Build the agent settings from .env, with a clear error if something is missing."""
    env = read_env()
    provider = env["LLM_PROVIDER"] or "anthropic"
    if provider not in PROVIDERS:
        raise ValueError(f"Unknown LLM provider {provider!r}")
    info = PROVIDERS[provider]

    model = env["LLM_MODEL"] or (env["ANTHROPIC_MODEL"] if provider == "anthropic" else "") \
        or info.get("default_model", "")
    if not model:
        raise ValueError(f"Choose a model for {info['label']} on the setup page")

    api_key = env[info["key_env"]] if info["key_env"] else "ollama"  # Ollama needs no real key
    if not api_key:
        raise ValueError(f"{info['key_env']} is missing: add your {info['label']} key on the setup page")

    base_url = env["LLM_BASE_URL"] if provider == "custom" else info["base_url"]
    if provider == "custom" and not base_url:
        raise ValueError("Enter the base URL of your OpenAI-compatible service on the setup page")

    if provider == "anthropic" and model in ANTHROPIC_PRICES:
        price_in, price_out = ANTHROPIC_PRICES[model]
    else:
        price_in, price_out = float(env["LLM_PRICE_IN"] or 0), float(env["LLM_PRICE_OUT"] or 0)

    return Settings(provider, model, api_key, base_url, price_in, price_out,
                    int(env["MAX_TOOL_CALLS"] or 15), float(env["MAX_COST_USD"] or 0.50))


# --- One model reply, the same shape for every provider -----------------------
@dataclass
class ToolCall:
    id: str
    name: str
    args: dict[str, Any]


@dataclass
class Turn:
    text: str  # what the model wrote
    stop: str  # "tool_use", "done", "refused" or "truncated"
    cost: float  # USD for this reply
    tool_calls: list[ToolCall] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)  # reasoning summaries, if the provider gives them


class AnthropicChat:
    """Claude via the Anthropic SDK."""

    def __init__(self, s: Settings, system: str, tools: list[dict], question: str) -> None:
        self.s = s
        self.client = anthropic.AsyncAnthropic(api_key=s.api_key)
        self.system = system
        # MCP and the Anthropic API describe tools the same way.
        self.tools = [{"name": t["name"], "description": t["description"], "input_schema": t["input_schema"]}
                      for t in tools]
        self.messages: list[dict[str, Any]] = [{"role": "user", "content": question}]

    async def send(self) -> Turn:
        r = await self.client.beta.messages.create(
            model=self.s.model,
            max_tokens=16000,
            system=self.system,
            tools=self.tools,
            messages=self.messages,
            thinking={"type": "adaptive", "display": "summarized"},  # readable reasoning for the trace
            output_config={"effort": "medium"},
            cache_control={"type": "ephemeral"},  # re-sent history is cached, so later turns are cheaper
            # If a safety check declines a request, Anthropic retries it on another model.
            betas=["server-side-fallback-2026-07-01"],
            **({} if "haiku" in self.s.model else {"fallbacks": "default"}),
        )
        # Keep the whole reply (thinking blocks included) in the history, unchanged.
        self.messages.append({"role": "assistant", "content": r.content})

        u = r.usage  # cache writes cost 1.25x the input price, cache reads 0.1x
        tokens_in = u.input_tokens + 1.25 * (u.cache_creation_input_tokens or 0) + 0.1 * (u.cache_read_input_tokens or 0)
        stop = {"tool_use": "tool_use", "refusal": "refused", "max_tokens": "truncated"}.get(r.stop_reason, "done")
        return Turn(
            text="".join(b.text for b in r.content if b.type == "text"),
            stop=stop,
            cost=(tokens_in * self.s.price_in + u.output_tokens * self.s.price_out) / 1_000_000,
            tool_calls=[ToolCall(b.id, b.name, b.input) for b in r.content if b.type == "tool_use"],
            notes=[b.thinking for b in r.content if b.type == "thinking" and b.thinking],
        )

    def add_results(self, results: list[tuple[str, str, bool]]) -> None:
        """results = [(tool call id, text, is_error)], all in one user message."""
        self.messages.append({"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": i, "content": text, "is_error": err} for i, text, err in results
        ]})


class OpenAIChat:
    """OpenAI and every OpenAI-compatible provider, via the Chat Completions API."""

    def __init__(self, s: Settings, system: str, tools: list[dict], question: str) -> None:
        self.s = s
        self.client = openai.AsyncOpenAI(api_key=s.api_key, base_url=s.base_url)
        # Same tool, OpenAI's wrapping: {"type": "function", "function": {..., "parameters": schema}}.
        self.tools = [{"type": "function", "function": {"name": t["name"], "description": t["description"],
                                                        "parameters": t["input_schema"]}} for t in tools]
        self.messages: list[dict[str, Any]] = [{"role": "system", "content": system},
                                               {"role": "user", "content": question}]

    async def send(self) -> Turn:
        r = await self.client.chat.completions.create(model=self.s.model, messages=self.messages, tools=self.tools)
        choice = r.choices[0]
        msg = choice.message

        # Store the reply in the plain shape every compatible provider accepts back.
        entry: dict[str, Any] = {"role": "assistant", "content": msg.content or ""}
        calls = []
        if msg.tool_calls:
            entry["tool_calls"] = [{"id": c.id, "type": "function",
                                    "function": {"name": c.function.name, "arguments": c.function.arguments}}
                                   for c in msg.tool_calls]
            for c in msg.tool_calls:
                try:
                    args = json.loads(c.function.arguments or "{}")
                except json.JSONDecodeError:
                    args = {"_unreadable_arguments": c.function.arguments}  # the tool will reject it clearly
                calls.append(ToolCall(c.id, c.function.name, args))
        self.messages.append(entry)

        usage = r.usage
        cost = ((usage.prompt_tokens * self.s.price_in + usage.completion_tokens * self.s.price_out) / 1_000_000
                if usage else 0.0)
        if calls:
            stop = "tool_use"
        else:
            stop = {"length": "truncated", "content_filter": "refused"}.get(choice.finish_reason, "done")
        return Turn(text=msg.content or "", stop=stop, cost=cost, tool_calls=calls)

    def add_results(self, results: list[tuple[str, str, bool]]) -> None:
        """One "tool" message per result, matched to its call by id."""
        for call_id, text, err in results:
            self.messages.append({"role": "tool", "tool_call_id": call_id,
                                  "content": ("ERROR: " if err else "") + text})


def make_chat(s: Settings, system: str, tools: list[dict], question: str) -> AnthropicChat | OpenAIChat:
    return (AnthropicChat if s.provider == "anthropic" else OpenAIChat)(s, system, tools, question)


async def list_models(provider: str, api_key: str, base_url: str | None) -> list[str]:
    """Model names the provider offers, so users pick from a list instead of guessing."""
    if provider == "anthropic":
        client: Any = anthropic.AsyncAnthropic(api_key=api_key)
    else:
        client = openai.AsyncOpenAI(api_key=api_key or "ollama", base_url=base_url)
    return sorted([m.id async for m in client.models.list()])


def explain_error(e: BaseException) -> str:
    """One readable line for any failure during a run."""
    while isinstance(e, BaseExceptionGroup) and e.exceptions:  # MCP wraps errors in task groups
        e = e.exceptions[0]
    if isinstance(e, (anthropic.AuthenticationError, openai.AuthenticationError)):
        return "The LLM provider rejected the API key: check it on the setup page."
    if isinstance(e, (anthropic.RateLimitError, openai.RateLimitError)):
        return "The LLM provider's rate limit was hit (after automatic retries): try again in a minute."
    if isinstance(e, (anthropic.NotFoundError, openai.NotFoundError)):
        return "The model was not found: pick one from the list on the setup page."
    if isinstance(e, (anthropic.APIStatusError, openai.APIStatusError)):
        return f"LLM provider error {e.status_code}: {e.message}"
    if isinstance(e, (anthropic.APIConnectionError, openai.APIConnectionError)):
        return "Could not reach the LLM provider: check the internet connection (or that Ollama is running)."
    return f"{type(e).__name__}: {e}"
