from __future__ import annotations

import json
import os
import re
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from app.config import PROFESSIONS, settings
from app.modules.crawler import _build_gemini_sp_search_prompts


def summarize_interaction(interaction: Any) -> dict[str, Any]:
    data = interaction.model_dump(mode="json")
    step_types: Counter[str] = Counter()
    search_queries: list[str] = []

    def inspect_steps(value: Any) -> None:
        if isinstance(value, dict):
            kind = value.get("type")
            if isinstance(kind, str):
                step_types[kind] += 1
            for key, item in value.items():
                if key in ("queries", "search_queries") and isinstance(item, list):
                    search_queries.extend(query for query in item if isinstance(query, str))
                inspect_steps(item)
        elif isinstance(value, list):
            for item in value:
                inspect_steps(item)

    inspect_steps(data.get("steps", []))
    text = (interaction.output_text or "").strip()
    match = re.search(r"\[.*\]", text, re.DOTALL)
    items = None
    parse_error = None
    if match:
        try:
            parsed = json.loads(match.group(0))
            if isinstance(parsed, list):
                items = len(parsed)
        except json.JSONDecodeError as exc:
            parse_error = str(exc)
    return {
        "status": data.get("status"),
        "errors": data.get("errors"),
        "step_types": dict(step_types),
        "search_queries": search_queries,
        "output_chars": len(text),
        "output_preview": text[:2000],
        "json_items": items,
        "parse_error": parse_error,
        "usage": data.get("usage"),
    }


def probe_http(url: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    try:
        response = httpx.get(
            url, params=params, timeout=15.0, follow_redirects=True,
            headers={"User-Agent": "ServiceAppLeadAgent/1.0"},
        )
        result: dict[str, Any] = {"url": url, "status_code": response.status_code}
        if response.status_code != 200:
            result["error_preview"] = response.text[:200]
            return result
        if "json" in response.headers.get("content-type", ""):
            data = response.json()
            if isinstance(data, dict):
                posts = data.get("posts", data.get("data", []))
                if isinstance(posts, dict):
                    posts = posts.get("children", [])
                result["returned_items"] = len(posts) if isinstance(posts, list) else None
                result["api_error"] = data.get("error")
        else:
            result["rss_items"] = response.text.count("<item>")
        return result
    except (httpx.HTTPError, ValueError) as exc:
        return {"url": url, "error": f"{type(exc).__name__}: {exc}"}


def main() -> None:
    report: dict[str, Any] = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "model": settings.gemini_model,
        "configured": {
            "gemini": bool(settings.gemini_api_key),
            "reddit_oauth": bool(settings.reddit_client_id and settings.reddit_client_secret),
            "brave": bool(settings.brave_search_api_key),
            "serper": bool(settings.serper_api_key),
            "aws_providers": bool(settings.aws_providers_api_url),
        },
        "http": [],
        "gemini": {},
    }
    for host in ("api.bsky.app", "public.api.bsky.app"):
        report["http"].append(probe_http(
            f"https://{host}/xrpc/app.bsky.feed.searchPosts",
            {"q": "encanador", "limit": 5, "sort": "latest"},
        ))
    report["http"].append(probe_http(
        "https://www.reddit.com/r/saopaulo/new.json", {"limit": 5},
    ))
    report["http"].append(probe_http(
        "https://api.pullpush.io/reddit/search/submission/",
        {"subreddit": "saopaulo", "size": 5},
    ))
    report["http"].append(probe_http(
        "https://news.google.com/rss/search",
        {"q": "São Paulo", "hl": "pt-BR", "gl": "BR", "ceid": "BR:pt-419"},
    ))
    if settings.gemini_api_key:
        from google import genai
        from google.genai import types

        client = genai.Client(api_key=settings.gemini_api_key)
        now = datetime.now(timezone.utc)
        today = now.strftime("%Y-%m-%d")
        cutoff = (now - timedelta(days=30)).strftime("%Y-%m-%d")
        control = (
            "Use Google Search to find the official website of the municipality of "
            "Guarulhos, Brazil. Return its URL and cite the source. You must use search."
        )
        strict = _build_gemini_sp_search_prompts(
            "encanador", PROFESSIONS["encanador"], today, cutoff, 30, 8,
        )[0]
        relaxed = (
            f"Today is {today}. Use Google Search to locate real public posts by customers "
            "asking for an encanador or eletricista in São Paulo or Guarulhos, Brazil. "
            "This is a diagnostic, not a lead approval. Do not restrict publication dates "
            "or require the city name in the post text; use page or forum context. "
            "Exclude provider advertisements. Return up to 5 items with URL, original text, "
            "date (null if unknown), location_evidence, and explain in a separate field why "
            "they would not qualify as a fresh verified lead. Never invent posts or dates. "
            "If none exist, explain which searches you performed and what blocked discovery."
        )
        for label, prompt in (
            ("control_interactions", control),
            ("strict_area", strict),
            ("relaxed_discovery", relaxed),
        ):
            try:
                interaction = client.interactions.create(
                    model=settings.gemini_model, input=prompt,
                    tools=[{"type": "google_search"}], store=False, timeout=90,
                )
                report["gemini"][label] = summarize_interaction(interaction)
            except Exception as exc:
                report["gemini"][label] = {"error": f"{type(exc).__name__}: {exc}"}
        try:
            response = client.models.generate_content(
                model=settings.gemini_model, contents=control,
                config=types.GenerateContentConfig(
                    tools=[types.Tool(google_search=types.GoogleSearch())],
                    http_options=types.HttpOptions(timeout=90000),
                ),
            )
            grounding = [
                candidate.grounding_metadata.model_dump(mode="json")
                for candidate in response.candidates or []
                if candidate.grounding_metadata
            ]
            report["gemini"]["control_generate_content"] = {
                "output_preview": (response.text or "")[:2000],
                "grounding": grounding,
            }
        except Exception as exc:
            report["gemini"]["control_generate_content"] = {
                "error": f"{type(exc).__name__}: {exc}",
            }
    rendered = json.dumps(report, ensure_ascii=False, indent=2)
    print(rendered, flush=True)
    summary_path = os.getenv("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as summary:
            summary.write(f"## Read-only search diagnostics\n\n```json\n{rendered}\n```\n")


if __name__ == "__main__":
    main()
