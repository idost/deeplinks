#!/usr/bin/env python3
"""DeepLinks vision confirmation (app v14). Optional, local only.

A local Ollama vision model looks at a screenshot of the exact tab the
executor already opened and answers one strict JSON object:

    {"confirmed": true|false, "visible_text": "...", "reason": "..."}

Vision is CONFIRMATION ONLY. It never overrides DOM evidence, the
registry, approval gates, or the done-without-evidence rule:
  - DOM done + vision "not confirmed"  -> still done, disagreement shown.
  - No DOM evidence + vision "confirmed" -> still request_mapping.
  - Approval-gated change + vision "confirmed" -> still approval_required,
    change still NOT made.
If the vision endpoint/model is unavailable (not pulled, Ollama down,
timeout, bad reply), the result reports vision unavailable/invalid and
every other behavior is exactly as before.

Config (env):
  DEEPLINKS_VISION=1            UI toggle defaults on
  DEEPLINKS_VISION_URL          default http://127.0.0.1:11434 (Ollama)
  DEEPLINKS_VISION_MODEL        default qwen2.5vl:7b
  DEEPLINKS_VISION_TIMEOUT      seconds, default 60

Pull the model once when network allows:  ollama pull qwen2.5vl:7b
Smaller alternative:                      ollama pull qwen2.5vl:3b
then DEEPLINKS_VISION_MODEL=qwen2.5vl:3b.

Stdlib only. The screenshot is sent only to the local endpoint above
and is never stored in the result/history.
"""
import base64
import json
import os
import re
import urllib.error
import urllib.request

DEFAULT_VISION_URL = "http://127.0.0.1:11434"
DEFAULT_VISION_MODEL = "qwen2.5vl:7b"

# Strict reply schema, also handed to Ollama as `format` so the model
# is constrained to exactly these fields/types.
VISION_SCHEMA = {
    "type": "object",
    "properties": {
        "confirmed": {"type": "boolean"},
        "visible_text": {"type": "string"},
        "reason": {"type": "string"},
    },
    "required": ["confirmed", "visible_text", "reason"],
}

_PROMPT = """You are a visual confirmation checker for DeepLinks.
Look ONLY at the screenshot. Do not use outside knowledge.

Target to confirm: {target}
{context}
Answer with ONLY one JSON object, no other text:
{{"confirmed": true or false, "visible_text": "...", "reason": "..."}}

Rules:
- confirmed=true ONLY if the screenshot clearly shows the target above.
- If the page is a login wall, CAPTCHA, blank/loading screen, a
  different page, or you are unsure, confirmed=false.
- visible_text: short exact text you can read in the screenshot that
  supports your answer. Quote it, never invent it. Empty if none.
- reason: one short sentence."""


def vision_config():
    return {
        "url": os.environ.get("DEEPLINKS_VISION_URL",
                              DEFAULT_VISION_URL).rstrip("/"),
        "model": os.environ.get("DEEPLINKS_VISION_MODEL",
                                DEFAULT_VISION_MODEL),
        "timeout_s": float(os.environ.get("DEEPLINKS_VISION_TIMEOUT",
                                          "60") or 60),
        "default_on": os.environ.get("DEEPLINKS_VISION", "").strip()
        .lower() in ("1", "true", "yes", "on"),
    }


def build_prompt(target, context=""):
    context = (context or "").strip()
    return _PROMPT.format(
        target=(target or "the requested page/state").strip(),
        context=(f"Context from the page text (judge the screenshot, "
                 f"not this): {context}\n" if context else ""))


def parse_vision_reply(text):
    """Strict {confirmed, visible_text, reason} or None.

    Accepts a bare JSON object or one wrapped in a code fence. Types
    must match exactly: confirmed a real bool, the rest strings.
    Anything else (prose, "yes", missing fields) is invalid, never
    guessed into a confirmation.
    """
    if not isinstance(text, str):
        return None
    body = text.strip()
    fence = re.match(r"^```(?:json)?\s*(.*?)\s*```$", body, re.S)
    if fence:
        body = fence.group(1).strip()
    try:
        obj = json.loads(body)
    except (ValueError, json.JSONDecodeError):
        return None
    if not isinstance(obj, dict):
        return None
    confirmed = obj.get("confirmed")
    visible = obj.get("visible_text")
    reason = obj.get("reason")
    if not isinstance(confirmed, bool):
        return None
    if not isinstance(visible, str) or not isinstance(reason, str):
        return None
    return {"confirmed": confirmed,
            "visible_text": " ".join(visible.split())[:300],
            "reason": " ".join(reason.split())[:300]}


class VisionUnavailable(RuntimeError):
    """Endpoint/model unreachable; caller reports unavailable, no guess."""


def _ollama_transport(url, payload, timeout_s):
    """POST JSON to Ollama /api/chat; return parsed response dict."""
    req = urllib.request.Request(
        url.rstrip("/") + "/api/chat",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read().decode("utf-8", "replace")[:200]
        except Exception:
            pass
        raise VisionUnavailable(
            f"vision endpoint HTTP {e.code}: {detail or e.reason}")
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise VisionUnavailable(f"vision endpoint unreachable: {e}")


class VisionClient:
    """Ollama vision confirmation client. transport injectable for tests.

    transport(url, payload, timeout_s) -> Ollama /api/chat response dict.
    """

    def __init__(self, url=None, model=None, timeout_s=None,
                 transport=None):
        cfg = vision_config()
        self.url = (url or cfg["url"]).rstrip("/")
        self.model = model or cfg["model"]
        self.timeout_s = timeout_s if timeout_s is not None \
            else cfg["timeout_s"]
        self.transport = transport or _ollama_transport
        self.mock = False

    def confirm(self, screenshot_png, target, context=""):
        """One confirmation check. Never raises; never guesses.

        Returns {status, confirmed, visible_text, reason, model,
        endpoint} where status is confirmed | not_confirmed |
        unavailable | invalid_response and confirmed is True/False
        only for a strictly parsed model reply, else None.
        """
        base = {"model": self.model, "endpoint": self.url,
                "confirmed": None, "visible_text": ""}
        if not screenshot_png:
            return {**base, "status": "unavailable",
                    "reason": "no screenshot captured"}
        payload = {
            "model": self.model,
            "stream": False,
            "format": VISION_SCHEMA,
            "options": {"temperature": 0},
            "messages": [{
                "role": "user",
                "content": build_prompt(target, context),
                "images": [base64.b64encode(screenshot_png).decode()],
            }],
        }
        try:
            resp = self.transport(self.url, payload, self.timeout_s)
        except VisionUnavailable as e:
            return {**base, "status": "unavailable", "reason": str(e)[:300]}
        except Exception as e:  # transport bug must not break the task
            return {**base, "status": "unavailable",
                    "reason": f"vision check failed: {e}"[:300]}
        content = ""
        if isinstance(resp, dict):
            content = ((resp.get("message") or {}).get("content")
                       or resp.get("response") or "")
        parsed = parse_vision_reply(content)
        if parsed is None:
            return {**base, "status": "invalid_response",
                    "reason": ("vision model did not return strict "
                               "{confirmed, visible_text, reason} JSON; "
                               "treated as no confirmation")}
        return {**base,
                "status": "confirmed" if parsed["confirmed"]
                else "not_confirmed",
                "confirmed": parsed["confirmed"],
                "visible_text": parsed["visible_text"],
                "reason": parsed["reason"]}


def mock_vision_client(confirmed=True, visible_text="(mock fixture "
                       "screenshot)", reason="mock vision transport; "
                       "no real vision model was called"):
    """Deterministic offline client for --mock mode and tests.

    Clearly labeled mock in every result it touches.
    """
    def transport(url, payload, timeout_s):
        return {"message": {"content": json.dumps({
            "confirmed": bool(confirmed),
            "visible_text": visible_text,
            "reason": reason})}}
    client = VisionClient(url="mock://vision", model="mock-vision",
                          transport=transport)
    client.mock = True
    return client
