# -*- coding: utf-8 -*-
"""The one place the bot calls the AI model from.

Nothing else in the bot talks to the model. The key is read from the environment
only. If it is missing the bot keeps working exactly as before, and the assistant
switches on by itself the moment the key exists.

Free-tier reality: the model sometimes answers slowly or returns a transient 503
or 429. So every call here is retried with a short backoff, and the error carries
a kind the bot can turn into the right Arabic line.
"""
import json
import os
import time
import urllib.error
import urllib.request

KEY_VARS = ("AI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY")
DEFAULT_MODEL = "gemini-3.6-flash"
DEFAULT_BASE = "https://generativelanguage.googleapis.com/v1beta"
TIMEOUT = 45
ATTEMPTS = 3


class AIError(Exception):
    def __init__(self, msg, kind="other"):
        super().__init__(msg)
        self.kind = kind


def api_key():
    for name in KEY_VARS:
        v = (os.environ.get(name) or "").strip()
        if v:
            return v
    return ""


def available():
    return bool(api_key())


def model():
    return (os.environ.get("AI_MODEL") or "").strip() or DEFAULT_MODEL


def base_url():
    return ((os.environ.get("AI_BASE_URL") or "").strip() or DEFAULT_BASE).rstrip("/")


def _once(system, turns, key, timeout):
    contents = [{"role": t.get("role") or "user", "parts": [{"text": t["text"]}]}
                for t in turns if (t.get("text") or "").strip()]
    if not contents:
        raise AIError("empty conversation", "other")
    body = {
        "system_instruction": {"parts": [{"text": system}]},
        "contents": contents,
        "generationConfig": {"temperature": 0.55, "maxOutputTokens": 1024, "topP": 0.95},
    }
    req = urllib.request.Request(
        "%s/models/%s:generateContent" % (base_url(), model()),
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", "x-goog-api-key": key},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        code = e.code
        try:
            detail = e.read().decode("utf-8", "replace")[:180]
        except Exception:
            detail = ""
        if code == 429:
            raise AIError("http 429 %s" % detail, "rate")
        if code >= 500:
            raise AIError("http %s %s" % (code, detail), "busy")
        raise AIError("http %s %s" % (code, detail), "other")
    except Exception as e:
        raise AIError(repr(e), "timeout")
    try:
        data = json.loads(raw)
    except Exception:
        raise AIError("bad json", "busy")
    cands = data.get("candidates") or [{}]
    parts = ((cands[0] or {}).get("content") or {}).get("parts") or []
    text = "".join(p.get("text") or "" for p in parts).strip()
    if not text:
        raise AIError("empty reply (%s)" % ((cands[0] or {}).get("finishReason") or "?"), "empty")
    return text


def ask(system, turns, timeout=TIMEOUT, attempts=ATTEMPTS):
    """Ask the model, retrying the failures the free tier actually produces."""
    key = api_key()
    if not key:
        raise AIError("no key", "nokey")
    delay = 1.2
    last = None
    for i in range(max(1, attempts)):
        try:
            return _once(system, turns, key, timeout)
        except AIError as e:
            last = e
            if e.kind not in ("timeout", "busy", "empty", "rate"):
                raise
            if i + 1 < attempts:
                time.sleep(delay)
                delay *= 2
    raise last
