from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Dict, List

import httpx

from app.config import INTENT_KEYWORDS, PROFESSIONS, settings
from app.database import Database, utc_now_iso
from app.models import RawPostIn
from app.modules.provider_discovery import _ddg_html_search
from data.sp_seed_data import SAO_PAULO_DEMO_POSTS, SAO_PAULO_SEED_PROVIDERS


def _make_raw_id(source: str, text: str, author_url: str) -> str:
    digest = hashlib.sha256(f"{source}|{author_url}|{text.strip().lower()}".encode("utf-8")).hexdigest()[:12]
    return f"raw_{digest}"


def seed_sao_paulo_providers(db: Database) -> int:
    count = 0
    for prov in SAO_PAULO_SEED_PROVIDERS:
        db.upsert_provider(prov)
        count += 1
    return count


def ingest_raw_post(db: Database, post: RawPostIn) -> Dict[str, Any]:
    raw_id = _make_raw_id(post.source, post.text, post.author_url)
    existing = db.fetch_one("SELECT * FROM raw_posts WHERE id = ?", (raw_id,))
    if existing:
        return {"id": raw_id, "inserted": False}

    db.execute(
        """
        INSERT INTO raw_posts (id, source, text, author_name, author_url, author_phone, found_at, language, processed)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0)
        """,
        (
            raw_id,
            post.source,
            post.text.strip(),
            post.author_name.strip() or "Cliente",
            post.author_url.strip(),
            post.author_phone.strip(),
            utc_now_iso(),
            post.language.strip().lower() or "pt",
        ),
    )
    return {"id": raw_id, "inserted": True}


def crawl_demo_sao_paulo_batch(db: Database) -> List[str]:
    """Ładuje realistyczną paczkę testową dla 5 zawodów w São Paulo."""
    inserted_ids: List[str] = []
    for item in SAO_PAULO_DEMO_POSTS:
        res = ingest_raw_post(db, RawPostIn(**item))
        if res["inserted"]:
            inserted_ids.append(res["id"])
    return inserted_ids


def crawl_public_reddit_saopaulo(db: Database, limit: int = 25) -> List[str]:
    """
    Opcjonalny live crawler na publiczny feed r/saopaulo (bez logowania).
    Filtruje wpisy zawierające słowa kluczowe intencji zakupowej (Procuro / Preciso / Alguém indica).
    """
    inserted_ids: List[str] = []
    all_keywords = [kw.lower() for kws in INTENT_KEYWORDS.values() for kw in kws]
    url = f"https://www.reddit.com/r/saopaulo/new.json?limit={limit}"
    try:
        resp = httpx.get(
            url,
            headers={"User-Agent": "ServiceAppLeadAgent/0.1 (SaoPauloPilot)"},
            timeout=6.0,
        )
        resp.raise_for_status()
        children = resp.json().get("data", {}).get("children", [])
    except Exception:
        return inserted_ids

    for child in children:
        data = child.get("data", {})
        title = data.get("title", "")
        body = data.get("selftext", "")
        full_text = f"{title}. {body}".strip()
        lower_text = full_text.lower()
        if not any(kw in lower_text for kw in all_keywords):
            continue
        author = data.get("author", "redditor")
        permalink = data.get("permalink", "")
        post = RawPostIn(
            source="Reddit r/saopaulo",
            text=full_text[:1000],
            author_name=author,
            author_url=f"https://reddit.com{permalink}" if permalink else f"https://reddit.com/u/{author}",
            language="pt",
        )
        res = ingest_raw_post(db, post)
        if res["inserted"]:
            inserted_ids.append(res["id"])
    return inserted_ids


def crawl_free_web_saopaulo(db: Database, max_per_profession: int = 5) -> List[str]:
    """
    100% darmowy własny crawler na serwer AWS lub GitHub Actions (zero abonamentów).
    Przeszukuje publiczne ogłoszenia i fora dla 5 zawodów w São Paulo.
    """
    inserted_ids: List[str] = []
    for slug, cfg in PROFESSIONS.items():
        query = f'("procuro" OR "preciso" OR "alguém indica") "{cfg.label_pt.lower()}" "São Paulo"'
        hits = _ddg_html_search(query, max_results=max_per_profession)
        for hit in hits:
            full_text = f"{hit['title']}. {hit['snippet']}".strip()
            if len(full_text) < 20:
                continue
            post = RawPostIn(
                source=f"FreeWeb SP ({slug})",
                text=full_text[:1000],
                author_name="Cliente Web SP",
                author_url=hit["url"],
                language="pt",
            )
            res = ingest_raw_post(db, post)
            if res["inserted"]:
                inserted_ids.append(res["id"])
    return inserted_ids


def crawl_gemini_google_search_saopaulo(db: Database, max_per_profession: int = 5) -> List[str]:
    """
    Oficjalny crawler oparty o wbudowane narzędzie Google Search w Gemini API
    (5 000 darmowych zapytań/miesiąc na Gemini 3+, brak blokad 403).
    Wykonuje osobne, celowane wyszukiwanie dla KAŻDEGO z 5 zawodów w São Paulo.
    """
    inserted_ids: List[str] = []
    if not settings.gemini_api_key:
        return inserted_ids

    try:
        from google import genai
        client = genai.Client(api_key=settings.gemini_api_key)
    except Exception as exc:
        print(f"[crawl_gemini_google_search_saopaulo] Client init error: {exc}")
        return inserted_ids

    for slug, cfg in PROFESSIONS.items():
        kw_sample = ", ".join(cfg.keywords_pt[:5])
        prompt = (
            f"Use Google Search to find public posts, Reddit threads (e.g. r/saopaulo), forum questions, "
            f"Facebook public posts, or classifieds from people in São Paulo, Brazil who are LOOKING FOR "
            f"a {cfg.label_pt} ({slug}). "
            f"Search Portuguese queries like: 'procuro {cfg.label_pt.lower()} São Paulo', "
            f"'alguém indica {cfg.label_pt.lower()} São Paulo', 'indicação {cfg.label_pt.lower()} São Paulo', "
            f"or related terms ({kw_sample}). "
            f"EXCLUDE ads from companies offering services — return ONLY posts where a customer wants to hire or asks for recommendations. "
            f"Return ONLY a JSON array (up to {max_per_profession} items) with keys: "
            f'[{{"source": "site/forum", "text": "customer request in Portuguese mentioning São Paulo and neighborhood if available", '
            f'"author_name": "author or Cliente SP", "author_url": "exact public URL", "language": "pt"}}]. '
            f"If none found, return []."
        )

        try:
            if hasattr(client, "interactions"):
                interaction = client.interactions.create(
                    model=settings.gemini_model,
                    input=prompt,
                    tools=[{"type": "google_search"}],
                    store=False,
                )
                raw_text = (interaction.output_text or "").strip()
            else:
                from google.genai import types

                resp = client.models.generate_content(
                    model=settings.gemini_model,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        tools=[types.Tool(google_search=types.GoogleSearch())],
                    ),
                )
                raw_text = (resp.text or "").strip()
        except Exception as exc:
            print(f"[crawl_gemini_google_search_saopaulo:{slug}] Gemini error: {type(exc).__name__}: {exc}")
            continue

        match = re.search(r"\[.*\]", raw_text, re.DOTALL)
        if not match:
            print(f"[crawl_gemini_google_search_saopaulo:{slug}] No JSON array. Raw: {raw_text[:200]}")
            continue

        try:
            items = json.loads(match.group(0))
        except Exception:
            continue

        if not isinstance(items, list):
            continue

        for item in items[:max_per_profession]:
            if not isinstance(item, dict):
                continue
            text = str(item.get("text") or "").strip()
            if len(text) < 15:
                continue
            post = RawPostIn(
                source=f"Gemini GoogleSearch ({slug}): {str(item.get('source') or 'Web SP')[:50]}",
                text=text[:1000],
                author_name=str(item.get("author_name") or "Cliente SP")[:80],
                author_url=str(item.get("author_url") or "")[:300],
                language=str(item.get("language") or "pt")[:5],
            )
            res = ingest_raw_post(db, post)
            if res["inserted"]:
                inserted_ids.append(res["id"])

    return inserted_ids


