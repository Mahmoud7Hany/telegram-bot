# -*- coding: utf-8 -*-
"""The one place the bot calls the AI model from.

Nothing else in the bot talks to the model. The key is read from the environment
only. If it is missing the bot keeps working exactly as before, and the assistant
switches on by itself the moment the key exists.
"""
import json
import os
import urllib.error
import urllib.request

KEY_VARS = ("AI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY")
DEFAULT_MODEL = "gemini-3.6-flash"
DEFAULT_BASE = "https://generativelanguage.googleapis.com/v1beta"


class AIError(Exception):
    pass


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


def ask(system, turns, timeout=25):
    """turns: [{"role": "user"|"model", "text": ...}] oldest first. Returns the reply text."""
    key = api_key()
    if not key:
        raise AIError("no key")
    contents = [{"role": t.get("role") or "user", "parts": [{"text": t["text"]}]}
                for t in turns if (t.get("text") or "").strip()]
    if not contents:
        raise AIError("empty conversation")
    body = {
        "system_instruction": {"parts": [{"text": system}]},
        "contents": contents,
        "generationConfig": {"temperature": 0.55, "maxOutputTokens": 500, "topP": 0.95},
    }
    url = "%s/models/%s:generateContent" % (base_url(), model())
    req = urllib.request.Request(
        url,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", "x-goog-api-key": key},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        raise AIError("http %s" % e.code)
    except Exception as e:
        raise AIError(repr(e))
    cands = data.get("candidates") or [{}]
    parts = ((cands[0] or {}).get("content") or {}).get("parts") or []
    text = "".join(p.get("text") or "" for p in parts).strip()
    if not text:
        raise AIError("empty reply")
    return text
