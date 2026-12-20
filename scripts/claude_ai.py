"""Claude (Anthropic API) helper for the bot's AI debate: Claude argues with Gemini on each value alert.

    ask(prompt)                -> text or None
    ask(prompt, json_out=True) -> dict or None (reply parsed as JSON)

Never raises: no key, the budget hit or a bad reply all just return None, and callers carry on without it.

Env: ANTHROPIC_API_KEY (no key = everything here is off), CLAUDE_MODEL (default claude-sonnet-5-5),
CLAUDE_MAX_PER_RUN (default 30) so one run can't run up the bill.
use_budget(state, per_day) adds a daily cap kept in the caller's saved state (value_alerts.py's alerted.json).
"""
import json, os, urllib.error, urllib.request
from datetime import datetime, timezone

MODEL = os.environ.get("CLAUDE_MODEL", "claude-sonnet-5-5")
URL = "https://api.anthropic.com/v1/messages"
MAX_PER_RUN = int(os.environ.get("CLAUDE_MAX_PER_RUN", "30"))

_calls = 0
_day = None       # {"d": "YYYY-MM-DD", "n": calls today} inside the caller's state, see use_budget
_per_day = None
last_error = None   # why the last ask() returned None, in a few words (shown in the devil's advocate thread)


def enabled():
    return bool(os.environ.get("ANTHROPIC_API_KEY", "").strip())


def use_budget(state, per_day=150):
    """Count calls against a daily cap stored in state["claude"]."""
    global _day, _per_day
    d = datetime.now(timezone.utc).date().isoformat()
    c = state.get("claude")
    if not isinstance(c, dict) or c.get("d") != d:
        c = state["claude"] = {"d": d, "n": 0}
    c["at"] = datetime.now(timezone.utc).isoformat()   # value_alerts.py drops state entries without a recent "at"
    _day, _per_day = c, per_day


def left():
    n = MAX_PER_RUN - _calls
    if _day is not None:
        n = min(n, _per_day - _day["n"])
    return max(0, n)


def _json(text):
    text = text.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[-1].rsplit("```", 1)[0]
    i, j = text.find("{"), text.rfind("}")
    return json.loads(text[i:j + 1]) if i >= 0 and j > i else None


def ask(prompt, json_out=False, max_tokens=700, timeout=60, label="claude"):
    global _calls, last_error
    key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    if not key:
        last_error = "no API key"
        return None
    if left() <= 0:
        last_error = "hit the per-run limit" if MAX_PER_RUN - _calls <= 0 else "hit the daily limit"
        return None
    last_error = None
    body = {"model": MODEL, "max_tokens": max_tokens, "messages": [{"role": "user", "content": prompt}]}
    if json_out:
        body["system"] = "Reply with a single JSON object only. No prose before or after it, no code fences."
    _calls += 1
    if _day is not None:
        _day["n"] += 1
    try:
        req = urllib.request.Request(URL, data=json.dumps(body).encode(), headers={
            "Content-Type": "application/json", "x-api-key": key, "anthropic-version": "2023-06-01"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            res = json.load(r)
        text = "".join(b.get("text", "") for b in res.get("content") or [] if b.get("type") == "text")
        if not text.strip():
            print(f"::warning::{label} (Claude): empty reply (stop: {res.get('stop_reason')})")
            last_error = "empty reply"
            return None
        out = _json(text) if json_out else text.strip()
        if out is None:
            last_error = "unreadable reply"
        return out
    except urllib.error.HTTPError as e:
        msg = e.read().decode(errors="replace")[:200]
        print(f"::warning::{label} (Claude): HTTP {e.code} {msg}")
        last_error = {429: "Anthropic rate limit", 401: "key rejected", 402: "out of credit",
                      529: "Anthropic overloaded"}.get(e.code, f"Anthropic error {e.code}")
        if e.code == 400 and "credit" in msg.lower():
            last_error = "out of credit"
    except Exception as e:
        print(f"::warning::{label} (Claude): {type(e).__name__} {e}")
        last_error = "timed out" if "timeout" in f"{type(e).__name__} {e}".lower() else "call failed"
    return None
