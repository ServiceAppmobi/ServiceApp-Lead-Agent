from __future__ import annotations

import hashlib
from typing import Any, Dict, List

import httpx

from app.config import INTENT_KEYWORDS, PROFESSIONS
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

