from __future__ import annotations

import email.utils
import hashlib
import html as html_lib
import json
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional
from urllib.parse import quote

import httpx

from app.config import INTENT_KEYWORDS, PROFESSIONS, SAO_PAULO_NEIGHBORHOODS, settings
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


def is_recent_post_date(post_date_str: Optional[str], max_age_days: int = 30) -> bool:
    """Sprawdza, czy data wpisu (YYYY-MM-DD lub YYYY-MM) mieści się w ostatnich `max_age_days` dniach."""
    if not post_date_str:
        return False
    s = str(post_date_str).strip()
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(days=max_age_days + 1)

    m_full = re.search(r"(\d{4})-(\d{2})-(\d{2})", s)
    if m_full:
        try:
            dt = datetime(int(m_full.group(1)), int(m_full.group(2)), int(m_full.group(3)), tzinfo=timezone.utc)
        except ValueError:
            return False
        return cutoff <= dt <= (now + timedelta(days=1))

    m_ym = re.search(r"(\d{4})-(\d{2})", s)
    if m_ym:
        try:
            dt = datetime(int(m_ym.group(1)), int(m_ym.group(2)), 28, tzinfo=timezone.utc)
        except ValueError:
            return False
        return cutoff <= dt <= (now + timedelta(days=31))

    return False


def crawl_gemini_google_search_saopaulo(
    db: Database,
    max_per_profession: int = 5,
    max_age_days: int = 30,
) -> List[str]:
    """
    Oficjalny crawler oparty o wbudowane narzędzie Google Search w Gemini API
    (5 000 darmowych zapytań/miesiąc na Gemini 3+, brak blokad 403).
    Wykonuje osobne, celowane wyszukiwanie dla KAŻDEGO z 12 klastrów w São Paulo
    z twardym filtrem świeżości (wyłącznie ostatnie `max_age_days` dni).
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

    now_utc = datetime.now(timezone.utc)
    today_str = now_utc.strftime("%Y-%m-%d")
    cutoff_str = (now_utc - timedelta(days=max_age_days)).strftime("%Y-%m-%d")

    for slug, cfg in PROFESSIONS.items():
        kw_sample = ", ".join(cfg.keywords_pt[:5])
        prompt = (
            f"Today is {today_str}. Use Google Search with the date operator `after:{cutoff_str}` to find ONLY FRESH, RECENT "
            f"public posts (published between {cutoff_str} and {today_str} — NEVER older than {max_age_days} days!) "
            f"from people in São Paulo, Brazil (including Pinheiros, Moema, Vila Mariana, Itaim Bibi, Tatuapé, Santana, Brooklin, Perdizes, Paulista) "
            f"who are LOOKING FOR a {cfg.label_pt} ({slug}). "
            f"Search across Reddit r/saopaulo, public Facebook pages/groups, local Brazilian forums, OLX Brasil, and X/Twitter using queries like: "
            f"`procuro {cfg.label_pt.lower()} São Paulo after:{cutoff_str}`, "
            f"`alguém indica {cfg.label_pt.lower()} São Paulo after:{cutoff_str}`, "
            f"`preciso de {cfg.label_pt.lower()} São Paulo after:{cutoff_str}`, or ({kw_sample}). "
            f"STRICT RULES: "
            f"1) EXCLUDE any post older than {cutoff_str} (no 2019/2020/2021/2022/2023/2024/2025 threads!). "
            f"2) EXCLUDE ads from companies offering services — include ONLY real customer requests. "
            f"3) Every item MUST include exact `post_date` in YYYY-MM-DD format. If date is unknown or older than {cutoff_str}, OMIT it. "
            f"Return ONLY a JSON array (up to {max_per_profession} items) with keys: "
            f'[{{"source": "site/forum", "post_date": "YYYY-MM-DD", "text": "customer request in Portuguese mentioning São Paulo and neighborhood if available", '
            f'"author_name": "author or Cliente SP", "author_url": "exact public URL", "language": "pt"}}]. '
            f"If no fresh posts from the last {max_age_days} days exist, return []."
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
            post_date = item.get("post_date")
            if not is_recent_post_date(post_date, max_age_days=max_age_days):
                print(f"[crawl_gemini_google_search_saopaulo:{slug}] Skipped stale/undated post: date={post_date!r}")
                continue
            text = str(item.get("text") or "").strip()
            if len(text) < 15:
                continue
            post = RawPostIn(
                source=f"Gemini GoogleSearch ({slug}, {post_date}): {str(item.get('source') or 'Web SP')[:45]}",
                text=text[:1000],
                author_name=str(item.get("author_name") or "Cliente SP")[:80],
                author_url=str(item.get("author_url") or "")[:300],
                language=str(item.get("language") or "pt")[:5],
            )
            res = ingest_raw_post(db, post)
            if res["inserted"]:
                inserted_ids.append(res["id"])

    return inserted_ids


def crawl_google_news_rss_saopaulo(db: Database, max_age_days: int = 14) -> List[str]:
    """
    Darmowy monitor publicznych wzmianek w Google News RSS (ten sam mechanizm co Social-Groups-Bot),
    skupiony na zapytaniach o fachowców w São Paulo (0 zł, bez blokad 403).
    """
    inserted_ids: List[str] = []
    queries = [
        '("preciso de encanador" OR "indicação de encanador" OR "preciso de eletricista") "São Paulo"',
        '("indicação de diarista" OR "preciso de pedreiro" OR "indicação de pintor") "São Paulo"',
        '("preciso de chaveiro" OR "técnico de ar condicionado" OR "marido de aluguel") "São Paulo"',
        '("indicação de mecânico" OR "indicação de veterinário" OR "frete mudança") "São Paulo"',
    ]
    cutoff_ts = (datetime.now(timezone.utc) - timedelta(days=max_age_days)).timestamp()

    for q in queries:
        url = f"https://news.google.com/rss/search?q={quote(q)}&hl=pt-BR&gl=BR&ceid=BR:pt-419"
        try:
            resp = httpx.get(url, headers={"User-Agent": "ServiceAppLeadAgent/0.2"}, timeout=10.0, follow_redirects=True)
            if resp.status_code != 200 or "<item>" not in resp.text:
                continue
            root = ET.fromstring(resp.text)
        except Exception:
            continue

        for item in root.findall(".//item")[:10]:
            title = html_lib.unescape(re.sub(r"<[^>]+>", " ", item.findtext("title", default=""))).strip()
            link = (item.findtext("link", default="") or "").strip()
            desc = html_lib.unescape(re.sub(r"<[^>]+>", " ", item.findtext("description", default=""))).strip()
            pub_date = item.findtext("pubDate", default="")
            if pub_date:
                try:
                    pub_ts = email.utils.parsedate_to_datetime(pub_date).timestamp()
                    if pub_ts < cutoff_ts:
                        continue
                except Exception:
                    pass
            if not title or not link:
                continue
            post = RawPostIn(
                source="GoogleNews RSS (SP)",
                text=f"{title}. {desc}".strip()[:1000],
                author_name="Cliente SP",
                author_url=link[:300],
                language="pt",
            )
            res = ingest_raw_post(db, post)
            if res["inserted"]:
                inserted_ids.append(res["id"])

    return inserted_ids


BLUESKY_SEARCH_URL = "https://api.bsky.app/xrpc/app.bsky.feed.searchPosts"

_BLUESKY_QUERIES = [
    ("indicasky sp", "pt"),
    ("indicasky São Paulo", "pt"),
    ("eletricista sp", "pt"),
    ("eletricista São Paulo", "pt"),
    ("encanador sp", "pt"),
    ("encanador São Paulo", "pt"),
    ("diarista sp", "pt"),
    ("ar condicionado sp", "pt"),
    ("chaveiro sp", "pt"),
    ("marido de aluguel sp", "pt"),
    ("pintor sp", "pt"),
    ("pedreiro sp", "pt"),
    ("mecânico sp", "pt"),
    ("frete mudança sp", "pt"),
    ("carreto sp", "pt"),
    ("veterinário sp", "pt"),
    ("jardineiro sp", "pt"),
    ("conserto celular sp", "pt"),
    ("looking for sao paulo", "en"),
]

_BLUESKY_BOT_HANDLE_MARKERS = (
    "bot",
    "news",
    "jornal",
    "rss",
    "noticias",
    "g1-",
    "folha",
    "estadao",
    "metropoles",
    "uol",
)

_BLUESKY_NEWS_DOMAINS = (
    "g1.globo.com",
    "folha.uol",
    "estadao.com",
    "intercept.com.br",
    "tribunaonline",
    "metropoles.com",
    "noticias.uol",
    "vagas de emprego",
)

_BLUESKY_INTENT_EXTRA = (
    "indicasky",
    "indica",
    "indicação",
    "indicacao",
    "recomenda",
    "recomendação",
    "recomendacao",
    "alguém tem",
    "alguem tem",
    "conhece algum",
    "conhece um",
    "precisando de",
    "preciso de",
    "procuro",
    "busco",
    "looking for",
    "anyone recommend",
)

_BLUESKY_SELF_PROMO_MARKERS = (
    "eu recomendo",
    "faço orçamento",
    "faco orcamento",
    "chame no zap",
    "solicite orçamento",
)

_BLUESKY_ENGLISH_SERVICE_TERMS = (
    "electrician",
    "plumber",
    "cleaner",
    "handyman",
    "locksmith",
    "ac repair",
    "mover",
    "painter",
    "mechanic",
    "vet",
)

_BLUESKY_SP_GEO_TERMS = (
    "são paulo",
    "sao paulo",
    "sampa",
    "zona sul",
    "zona oeste",
    "zona leste",
    "zona norte",
    "abc",
)


def _is_sao_paulo_bsky_post(
    handle: str,
    text: str,
    embed_uri: str,
    created_at: str,
    max_age_days: int,
) -> bool:
    """Waliduje, czy wpis z Bluesky to świeża, autentyczna prośba klienta z São Paulo."""
    if len(text) < 20 or not created_at:
        return False

    lower_handle = handle.lower()
    if any(marker in lower_handle for marker in _BLUESKY_BOT_HANDLE_MARKERS):
        return False

    lower_text = text.lower()
    lower_embed = embed_uri.lower()
    if any(dom in lower_text or dom in lower_embed for dom in _BLUESKY_NEWS_DOMAINS):
        return False

    if not is_recent_post_date(created_at[:10], max_age_days=max_age_days):
        return False

    if any(promo in lower_text for promo in _BLUESKY_SELF_PROMO_MARKERS):
        return False

    all_intent_phrases = [kw.lower() for kws in INTENT_KEYWORDS.values() for kw in kws]
    all_intent_phrases.extend(_BLUESKY_INTENT_EXTRA)
    if not any(phrase in lower_text for phrase in all_intent_phrases):
        return False

    all_service_keywords = [
        kw.lower() for cfg in PROFESSIONS.values() for kw in cfg.keywords_pt
    ]
    all_service_keywords.extend(_BLUESKY_ENGLISH_SERVICE_TERMS)
    if not any(kw in lower_text for kw in all_service_keywords):
        return False

    neighborhood_terms = [n.lower() for n in SAO_PAULO_NEIGHBORHOODS.keys()]
    has_sp_geo = (
        any(term in lower_text for term in _BLUESKY_SP_GEO_TERMS)
        or bool(re.search(r"\bsp\b", lower_text))
        or any(nb in lower_text for nb in neighborhood_terms)
    )
    return has_sp_geo


def _build_bsky_post_url(uri: str, handle: str) -> str:
    m = re.match(r"^at://[^/]+/app\.bsky\.feed\.post/([^/]+)$", uri.strip())
    if m and handle:
        return f"https://bsky.app/profile/{handle}/post/{m.group(1)}"
    return f"https://bsky.app/profile/{handle}" if handle else ""


def crawl_bluesky_saopaulo(
    db: Database,
    max_age_days: int = 14,
    limit_per_query: int = 25,
) -> List[str]:
    """
    Darmowy crawler na publiczne API Bluesky (`api.bsky.app/xrpc/app.bsky.feed.searchPosts`).
    Bez logowania i bez parametru `cursor` (który powoduje 403).
    """
    inserted_ids: List[str] = []
    since_iso = (datetime.now(timezone.utc) - timedelta(days=max_age_days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    seen_uris: set[str] = set()

    for query_str, lang_code in _BLUESKY_QUERIES:
        try:
            resp = httpx.get(
                BLUESKY_SEARCH_URL,
                params={
                    "q": query_str,
                    "sort": "latest",
                    "limit": limit_per_query,
                    "since": since_iso,
                    "lang": lang_code,
                },
                headers={"User-Agent": "ServiceAppLeadAgent/1.0 (+https://serviceapp.mobi)"},
                timeout=8.0,
            )
            if resp.status_code != 200:
                continue
            posts = resp.json().get("posts", [])
        except Exception:
            continue

        for post_obj in posts:
            if not isinstance(post_obj, dict):
                continue
            uri = str(post_obj.get("uri") or "").strip()
            if not uri or uri in seen_uris:
                continue
            seen_uris.add(uri)

            author = post_obj.get("author") or {}
            handle = str(author.get("handle") or "").strip()
            display_name = str(author.get("displayName") or "").strip()

            record = post_obj.get("record") or {}
            text = str(record.get("text") or "").strip()
            created_at = str(record.get("createdAt") or "").strip()
            langs = record.get("langs") or []
            detected_lang = str(langs[0] if langs else lang_code or "pt")[:5].lower()

            embed = post_obj.get("embed") or {}
            external = embed.get("external") or {}
            embed_uri = str(external.get("uri") or "").strip()

            if not _is_sao_paulo_bsky_post(handle, text, embed_uri, created_at, max_age_days):
                continue

            post_url = _build_bsky_post_url(uri, handle)
            raw_post = RawPostIn(
                source=f"Bluesky SP ({created_at[:10]})",
                text=text[:1000],
                author_name=(display_name or handle or "Cliente Bluesky")[:80],
                author_url=post_url[:300],
                language=detected_lang,
            )
            res = ingest_raw_post(db, raw_post)
            if res["inserted"]:
                inserted_ids.append(res["id"])

    return inserted_ids



