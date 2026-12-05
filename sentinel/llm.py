"""Minimal Anthropic-Messages-compatible LLM client that always yields validated JSON (or None).

Env: SENTINEL_LLM_BASE_URL, SENTINEL_LLM_MODEL, SENTINEL_LLM_API_KEY (may be empty when a proxy injects auth),
SENTINEL_LLM_DISABLED=1 to force the deterministic fallbacks, SENTINEL_LLM_TIMEOUT (s).
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from typing import Any, TypeVar

import httpx
from pydantic import BaseModel, ValidationError

log = logging.getLogger("sentinel.llm")
T = TypeVar("T", bound=BaseModel)

DEFAULT_BASE = "https://token-plan.ap-southeast-1.maas.aliyuncs.com/apps/anthropic"
DEFAULT_MODEL = "qwen3.8-flash"

STATS: dict[str, Any] = {"calls": 0, "ok": 0, "invalid": 0, "errors": 0, "last_error": None, "last_latency_s": None}


def disabled() -> bool:
    return os.environ.get("SENTINEL_LLM_DISABLED", "").lower() in ("1", "true", "yes")


def config() -> dict:
    return {"base_url": os.environ.get("SENTINEL_LLM_BASE_URL", DEFAULT_BASE).rstrip("/"),
            "model": os.environ.get("SENTINEL_LLM_MODEL", DEFAULT_MODEL),
            "api_key": os.environ.get("SENTINEL_LLM_API_KEY", "") or "placeholder",
            "timeout": float(os.environ.get("SENTINEL_LLM_TIMEOUT", "30"))}


def _post(system: str, messages: list[dict], max_tokens: int = 1200, temperature: float = 0.1) -> str:
    cfg = config()
    url = cfg["base_url"] + "/v1/messages"
    headers = {"x-api-key": cfg["api_key"], "anthropic-version": "2023-06-01", "content-type": "application/json"}
    body = {"model": cfg["model"], "max_tokens": max_tokens, "temperature": temperature, "system": system,
            "messages": messages}
    if os.environ.get("SENTINEL_LLM_THINKING", "0") != "1":
        # hybrid-reasoning models (e.g. Qwen) otherwise spend the whole budget on thinking blocks
        body["thinking"] = {"type": "disabled"}
    STATS["calls"] += 1
    t0 = time.time()
    r = httpx.post(url, headers=headers, json=body, timeout=cfg["timeout"])
    STATS["last_latency_s"] = round(time.time() - t0, 2)
    r.raise_for_status()
    data = r.json()
    parts = [c.get("text", "") for c in data.get("content", []) if c.get("type") == "text"]
    return "".join(parts)


def extract_json(text: str) -> Any:
    """Parse the first JSON object in ``text`` (tolerates code fences / prose / <think> blocks)."""
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.S)
    if fence:
        text = fence.group(1)
    start = text.find("{")
    if start < 0:
        raise ValueError("no JSON object in response")
    depth, in_str, esc = 0, False, False
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return json.loads(text[start:i + 1])
    raise ValueError("unterminated JSON object")


def complete_text(system: str, user: str, max_tokens: int = 800) -> str | None:
    if disabled():
        return None
    try:
        out = _post(system, [{"role": "user", "content": user}], max_tokens=max_tokens, temperature=0.2)
        STATS["ok"] += 1
        return out
    except Exception as e:  # network/HTTP errors -> caller falls back
        STATS["errors"] += 1
        STATS["last_error"] = f"{type(e).__name__}: {e}"[:300]
        log.warning("llm text call failed: %s", STATS["last_error"])
        return None


def complete_json(system: str, user: str, model: type[T], retries: int = 1, max_tokens: int = 1200) -> T | None:
    """Ask for JSON matching ``model``; validate, retry once with the validation error, else return None."""
    if disabled():
        return None
    messages: list[dict] = [{"role": "user", "content": user}]
    for attempt in range(retries + 1):
        try:
            text = _post(system, messages, max_tokens=max_tokens)
        except Exception as e:
            STATS["errors"] += 1
            STATS["last_error"] = f"{type(e).__name__}: {e}"[:300]
            log.warning("llm call failed: %s", STATS["last_error"])
            return None
        try:
            obj = model.model_validate(extract_json(text))
            STATS["ok"] += 1
            return obj
        except (ValueError, ValidationError) as e:
            STATS["invalid"] += 1
            STATS["last_error"] = f"invalid json: {e}"[:300]
            messages = messages + [
                {"role": "assistant", "content": text[:4000] or "(empty)"},
                {"role": "user", "content": "Your reply was not valid JSON for the required schema: "
                                            f"{str(e)[:500]}. Reply again with ONLY the corrected JSON object."}]
    return None
