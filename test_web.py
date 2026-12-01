"""Checks of the web app's safety rules, against a real running server. No API cost.

Run from the project root:  .venv/bin/python test_web.py
"""

import json
import threading
import time
import urllib.error
import urllib.request

import uvicorn

from orchestrator import web

PORT = 8799
server = uvicorn.Server(uvicorn.Config(web.app, host="127.0.0.1", port=PORT, log_level="error"))
threading.Thread(target=server.run, daemon=True).start()
while not server.started:
    time.sleep(0.05)


def request(path: str, body: dict | None = None, token: str | None = None, host: str = "127.0.0.1") -> tuple[int, str]:
    req = urllib.request.Request(f"http://127.0.0.1:{PORT}{path}", method="POST" if body is not None else "GET",
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json", "Host": host,
                                          **({"X-Token": token} if token else {})})
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


# The page loads and carries the token; the API refuses calls without it.
status, page = request("/")
assert status == 200 and web.TOKEN in page
assert request("/api/settings")[0] == 403
assert request("/api/settings", {"provider": "openai"})[0] == 403
assert request("/api/ask", {"question": "hi"}, token="wrong")[0] == 403

# A foreign host name (DNS rebinding) is refused even with the token.
assert request("/api/settings", token=web.TOKEN, host="evil.example")[0] == 400

# With the token, settings load and never contain a full key.
status, body = request("/api/settings", token=web.TOKEN)
settings = json.loads(body)
assert status == 200 and "anthropic" in settings["providers"]
saved = [p["saved_key"] for p in settings["providers"].values() if p["saved_key"]] + [settings["entsoe_key"]]
assert all(k == "" or k.startswith("saved ••••") and len(k) == len("saved ••••") + 4 for k in saved)

# A value with a line break is refused (it could write extra lines into .env).
status, body = request("/api/settings", {"provider": "custom", "base_url": "https://x\nEVIL=1"}, token=web.TOKEN)
assert status == 400 and "line breaks" in body

# A valid save writes .env (here a temporary copy, not your real one), readable only by you.
import os  # noqa: E402
import stat  # noqa: E402
import tempfile  # noqa: E402
from pathlib import Path  # noqa: E402

real_env = web.llm.ENV_FILE
web.llm.ENV_FILE = Path(tempfile.mkdtemp()) / ".env"
try:
    status, body = request("/api/settings", {"provider": "openai", "model": "some-model", "api_key": "sk-test-1234",
                                             "price_in": "1.5", "price_out": "6", "max_tool_calls": "10",
                                             "max_cost": "0.2"}, token=web.TOKEN)
    saved = json.loads(body)
    written = web.llm.ENV_FILE.read_text()
    assert status == 200 and saved["providers"]["openai"]["saved_key"] == "saved ••••1234"
    assert "sk-test-1234" not in body  # the full key never goes back to the page
    assert "OPENAI_API_KEY='sk-test-1234'" in written and "LLM_PROVIDER='openai'" in written
    assert stat.S_IMODE(os.stat(web.llm.ENV_FILE).st_mode) == 0o600
finally:
    web.llm.ENV_FILE = real_env

server.should_exit = True
print("Web app checks passed.")
