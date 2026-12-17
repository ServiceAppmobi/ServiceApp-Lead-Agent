"""Cheap text-AI provider (DeepSeek primary, Qwen fallback).

Policy (Pawel, 2026-12-16): Chinese AI is the default for public,
non-personal text tasks (lead classification of public posts) to cut
costs. Gemini stays for Google-Search-grounded discovery in this repo
and, elsewhere, for AI Receptionist voice / client personal data /
GDPR-LGPD work. Prompts sent to the Chinese provider are stripped of
e-mail addresses and phone numbers first.
"""
from __future__ import annotations

import json
import os
import re
import urllib.request
from typing import Optional, Tuple

QWEN_BASE_URL = "https://dashscope-intl.aliyuncs.com/compatible-mode/v1"  # Singapore
DEEPSEEK_BASE_URL = "https://api.deepseek.com"

_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_PHONE_RE = re.compile(r"(\+?\d[\d\s().-]{7,}\d)")


def sanitize_for_chinese_ai(text: str) -> str:
    text = _EMAIL_RE.sub("[email]", text or "")
    return _PHONE_RE.sub("[phone]", text)


def _providers():
    pref=os.getenv("AI_TEXT_PROVIDER","deepseek").strip().lower()
    if pref=="gemini": return []
    ds=os.getenv("DEEPSEEK_API_KEY","").strip(); qw=os.getenv("QWEN_API_KEY","").strip()
    deepseek=("deepseek",os.getenv("DEEPSEEK_BASE_URL",DEEPSEEK_BASE_URL).rstrip("/"),ds,os.getenv("DEEPSEEK_MODEL","deepseek-chat").strip()) if ds else None
    qwen=("qwen",os.getenv("QWEN_BASE_URL",QWEN_BASE_URL).rstrip("/"),qw,os.getenv("QWEN_MODEL","qwen-flash").strip()) if qw else None
    order=[qwen,deepseek] if pref=="qwen" else [deepseek,qwen]
    return [x for x in order if x]

def chinese_provider() -> Optional[Tuple[str, str, str, str]]:
    """(name, base_url, api_key, model) or None. DeepSeek first, then Qwen."""
    providers=_providers()
    return providers[0] if providers else None


def chinese_chat_json(system_prompt: str, user_text: str, timeout: float = 30.0) -> Tuple[Optional[str], str, Optional[str]]:
    """Return (json_text, engine, error). Sanitizes user_text before sending."""
    providers = _providers()
    if not providers:
        return None, "none", "no DEEPSEEK_API_KEY/QWEN_API_KEY"
    last_error = None
    for name, base_url, api_key, model in providers:
        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": sanitize_for_chinese_ai(user_text)},
            ],
            "response_format": {"type": "json_object"},
            "temperature": 0.1,
        }
        req = urllib.request.Request(
            f"{base_url}/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            text = data["choices"][0]["message"]["content"].strip()
            if text:
                return text, f"{name}_chat", None
            last_error = "empty response"
        except Exception as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            continue
    return None, f"{providers[-1][0]}_chat", last_error
