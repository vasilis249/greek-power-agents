"""Local web app: set up keys and the LLM provider, ask the agent, build reports.

Start it with (from the project root):
    .venv/bin/python -m orchestrator.web
It opens http://127.0.0.1:8765 in your browser. Or double-click start.command (macOS)
or start.bat (Windows).

Safety: the server only listens on this computer (127.0.0.1), only answers to
the host names localhost/127.0.0.1, and every /api call must carry a secret token
that is put into the page when it loads. Other websites can't read that page,
so they can't change your settings or start paid runs.
"""

from __future__ import annotations

import argparse
import asyncio
import html
import json
import secrets
import threading
import webbrowser
from typing import Any

import markdown
import uvicorn
from dotenv import set_key
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from orchestrator import agent, llm
from orchestrator.main import ROOT, gather
from orchestrator.report import write_report

TOKEN = secrets.token_urlsafe(32)  # new for every start of the server
PAGE = ROOT / "orchestrator" / "static" / "index.html"
REPORTS = ROOT / "reports"
busy = False  # one run at a time (agent or report)


def fail(message: str, status: int = 400) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status)


def token_ok(request: Request) -> bool:
    return secrets.compare_digest(request.headers.get("x-token", ""), TOKEN)


def mask(value: str) -> str:
    """Show that a key is saved without revealing it."""
    return f"saved ••••{value[-4:]}" if value else ""


# --- Pages ----------------------------------------------------------------------
async def index(request: Request) -> Response:
    return HTMLResponse(PAGE.read_text().replace("__TOKEN__", TOKEN))


# --- Settings -------------------------------------------------------------------
async def get_settings(request: Request) -> Response:
    if not token_ok(request):
        return fail("Forbidden", 403)
    env = llm.read_env()
    provider = env["LLM_PROVIDER"] or "anthropic"
    try:
        llm.load_settings()
        llm_ready, llm_problem = True, ""
    except ValueError as e:
        llm_ready, llm_problem = False, str(e)
    return JSONResponse({
        "providers": {name: {"label": p["label"], "needs_key": bool(p["key_env"]), "base_url": p["base_url"],
                             "default_model": p.get("default_model", ""), "key_url": p["key_url"],
                             "saved_key": mask(env[p["key_env"]]) if p["key_env"] else ""}
                      for name, p in llm.PROVIDERS.items()},
        "anthropic_prices": llm.ANTHROPIC_PRICES,
        "provider": provider,
        "model": env["LLM_MODEL"] or (env["ANTHROPIC_MODEL"] if provider == "anthropic" else ""),
        "base_url": env["LLM_BASE_URL"],
        "price_in": env["LLM_PRICE_IN"] or "0",
        "price_out": env["LLM_PRICE_OUT"] or "0",
        "max_tool_calls": env["MAX_TOOL_CALLS"] or "15",
        "max_cost": env["MAX_COST_USD"] or "0.50",
        "entsoe_key": mask(env["ENTSOE_API_KEY"]),
        "entsoe_ready": bool(env["ENTSOE_API_KEY"]),
        "llm_ready": llm_ready,
        "llm_problem": llm_problem,
    })


async def save_settings(request: Request) -> Response:
    if not token_ok(request):
        return fail("Forbidden", 403)
    data = await request.json()

    provider = data.get("provider", "")
    if provider not in llm.PROVIDERS:
        return fail("Unknown provider")
    try:
        numbers = {
            "LLM_PRICE_IN": float(data.get("price_in") or 0),
            "LLM_PRICE_OUT": float(data.get("price_out") or 0),
            "MAX_TOOL_CALLS": int(data.get("max_tool_calls") or 15),
            "MAX_COST_USD": float(data.get("max_cost") or 0.5),
        }
    except ValueError:
        return fail("Prices and caps must be numbers")
    if any(v < 0 for v in numbers.values()) or not 1 <= numbers["MAX_TOOL_CALLS"] <= 100:
        return fail("Prices and caps can't be negative; tool calls must be 1-100")

    updates: dict[str, str] = {
        "LLM_PROVIDER": provider,
        "LLM_MODEL": str(data.get("model", "")).strip(),
        **{k: str(v) for k, v in numbers.items()},
    }
    if provider == "custom":
        updates["LLM_BASE_URL"] = str(data.get("base_url", "")).strip()
    # Keys: an empty box means "keep the saved one".
    key_env = llm.PROVIDERS[provider]["key_env"]
    if key_env and str(data.get("api_key", "")).strip():
        updates[key_env] = str(data["api_key"]).strip()
    if str(data.get("entsoe_key", "")).strip():
        updates["ENTSOE_API_KEY"] = str(data["entsoe_key"]).strip()

    # A line break inside a value would let it write extra settings into .env.
    if any("\n" in v or "\r" in v for v in updates.values()):
        return fail("Values can't contain line breaks")

    llm.ENV_FILE.touch(exist_ok=True)
    llm.ENV_FILE.chmod(0o600)  # only your user account can read the keys
    for name, value in updates.items():
        set_key(llm.ENV_FILE, name, value)
    return await get_settings(request)


async def models(request: Request) -> Response:
    """List the models a provider offers, using the key typed in (or the saved one)."""
    if not token_ok(request):
        return fail("Forbidden", 403)
    data = await request.json()
    provider = data.get("provider", "")
    if provider not in llm.PROVIDERS:
        return fail("Unknown provider")
    info = llm.PROVIDERS[provider]
    key = str(data.get("api_key", "")).strip() or (llm.read_env()[info["key_env"]] if info["key_env"] else "")
    if info["key_env"] and not key:
        return fail(f"Enter your {info['label']} API key first")
    base_url = str(data.get("base_url", "")).strip() if provider == "custom" else info["base_url"]
    if provider == "custom" and not base_url:
        return fail("Enter the base URL first")
    try:
        return JSONResponse({"models": await llm.list_models(provider, key, base_url)})
    except Exception as e:
        return fail(llm.explain_error(e))


# --- Runs, streamed to the page as one JSON object per line ---------------------
def start_run(work) -> Response:
    """Run `work(emit)` in the background and stream everything it emits."""
    global busy
    if busy:
        return fail("Another run is still going: wait for it to finish", 409)
    busy = True
    queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()

    async def worker() -> None:
        global busy
        try:
            await work(queue.put_nowait)
        except Exception as e:
            queue.put_nowait({"type": "error", "text": llm.explain_error(e)})
        finally:
            busy = False
            queue.put_nowait(None)  # end of stream

    asyncio.get_running_loop().create_task(worker())

    async def stream():
        while (item := await queue.get()) is not None:
            yield json.dumps(item) + "\n"

    return StreamingResponse(stream(), media_type="application/x-ndjson")


async def ask(request: Request) -> Response:
    if not token_ok(request):
        return fail("Forbidden", 403)
    question = str((await request.json()).get("question", "")).strip()
    if not question or len(question) > 2000:
        return fail("Type a question (up to 2000 characters)")
    if not llm.read_env()["ENTSOE_API_KEY"]:
        return fail("Add your ENTSO-E key on the setup page first")
    try:
        s = llm.load_settings()
    except ValueError as e:
        return fail(str(e))

    async def work(emit) -> None:
        result = await agent.run_agent(question, s, emit)
        # Escape any HTML first, then format the Markdown: the answer can't inject code into the page.
        answer_html = markdown.markdown(html.escape(result["answer"]), extensions=["tables"])
        emit({"type": "result", "html": answer_html, "cost": result["cost"], "calls": result["calls"],
              "trace": f"/reports/{result['trace']}"})

    return start_run(work)


async def report(request: Request) -> Response:
    if not token_ok(request):
        return fail("Forbidden", 403)
    try:
        days = int((await request.json()).get("days", 30))
    except (TypeError, ValueError):
        return fail("Days must be a number")
    if not 7 <= days <= 366:
        return fail("Days must be between 7 and 366")
    if not llm.read_env()["ENTSOE_API_KEY"]:
        return fail("Add your ENTSO-E key on the setup page first")

    async def work(emit) -> None:
        data = await gather(days, progress=lambda text: emit({"type": "info", "text": text}))
        emit({"type": "info", "text": "7/7 Writing report"})
        path = await asyncio.to_thread(write_report, data, REPORTS)  # charts take a moment; don't block
        emit({"type": "result", "url": f"/reports/{path.name}"})

    return start_run(work)


REPORTS.mkdir(exist_ok=True)
app = Starlette(
    routes=[
        Route("/", index),
        Route("/api/settings", get_settings, methods=["GET"]),
        Route("/api/settings", save_settings, methods=["POST"]),
        Route("/api/models", models, methods=["POST"]),
        Route("/api/ask", ask, methods=["POST"]),
        Route("/api/report", report, methods=["POST"]),
        Mount("/reports", StaticFiles(directory=REPORTS), name="reports"),
    ],
    # Blocks "DNS rebinding": a website pointing its own domain name at 127.0.0.1.
    middleware=[Middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])],
)


def main() -> None:
    parser = argparse.ArgumentParser(description="Start the Greek power agents web app.")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-browser", action="store_true", help="don't open the browser")
    args = parser.parse_args()

    url = f"http://127.0.0.1:{args.port}"
    print(f"Greek power agents running at {url}  (press Ctrl+C to stop)")
    if not args.no_browser:
        threading.Timer(1.0, webbrowser.open, [url]).start()  # after the server is up
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
