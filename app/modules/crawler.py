from __future__ import annotations

import email.utils
import hashlib
import html as html_lib
import json
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional
from urllib.parse import quote, urlparse

import httpx

from app.config import (
    INTENT_KEYWORDS,
    PROFESSIONS,
    SAO_PAULO_AREA_CITIES,
    SAO_PAULO_NEIGHBORHOODS,
    find_service_area_city,
    settings,
)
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


_REDDIT_SUBREDDITS = ("saopaulo", "brasil", "AskBrazil", "expats")

_REDDIT_GLOBAL_QUERIES = (
    ("eletricista São Paulo", "pt"),
    ("encanador São Paulo", "pt"),
    ("diarista São Paulo", "pt"),
    ("ar condicionado São Paulo", "pt"),
    ("pintor pedreiro São Paulo", "pt"),
    ("indica São Paulo", "pt"),
    ("looking for São Paulo", "en"),
)

_REDDIT_PULLPUSH_QUERIES = (
    ("saopaulo", "indica"),
    ("saopaulo", "eletricista"),
    ("saopaulo", "encanador"),
    ("saopaulo", "diarista"),
    ("brasil", "Sao Paulo"),
    ("expats", "Sao Paulo"),
)


def _matches_sp_service_request(text: str, require_geo: bool = True) -> bool:
    """Sprawdza, czy tekst zawiera intencję zakupową, słowo kluczowe usługi oraz (opcjonalnie) lokalizację SP."""
    if len((text or "").strip()) < 15:
        return False

    lower_text = text.lower()
    if any(promo in lower_text for promo in _BLUESKY_SELF_PROMO_MARKERS):
        return False

    all_intent_phrases = [kw.lower() for kws in INTENT_KEYWORDS.values() for kw in kws]
    all_intent_phrases.extend(_BLUESKY_INTENT_EXTRA)
    all_intent_phrases.extend(
        (
            "anyone recommend",
            "recommend a ",
            "recommend an ",
            "anyone know",
            "need a ",
            "need an ",
            "looking for",
            "procurando por",
            "estou procurando",
            "alguém conhece",
            "alguem conhece",
            "alguém sabe",
            "alguem sabe",
            "indicam",
            "preciso contratar",
            "precisa contratar",
        )
    )
    if not any(phrase in lower_text for phrase in all_intent_phrases):
        return False

    all_service_keywords = [
        kw.lower() for cfg in PROFESSIONS.values() for kw in cfg.keywords_pt
    ]
    all_service_keywords.extend(_BLUESKY_ENGLISH_SERVICE_TERMS)
    if not any(kw in lower_text for kw in all_service_keywords):
        return False

    if not require_geo:
        return True

    neighborhood_terms = [
        n.lower() for n in SAO_PAULO_NEIGHBORHOODS.keys() if n.lower() != "centro"
    ]
    neighborhood_terms.extend(("centro de são paulo", "centro de sao paulo", "centro sp"))
    return (
        any(term in lower_text for term in _BLUESKY_SP_GEO_TERMS)
        or bool(re.search(r"\bsp\b", lower_text))
        or any(nb in lower_text for nb in neighborhood_terms)
        or bool(find_service_area_city(text))
    )


def _search_brave_web(query: str, max_results: int = 10, freshness: str = "pm") -> List[Dict[str, str]]:
    if not settings.brave_search_api_key:
        return []
    try:
        resp = httpx.get(
            "https://api.search.brave.com/res/v1/web/search",
            params={
                "q": query,
                "count": max_results,
                "freshness": freshness,
                "country": "BR",
            },
            headers={
                "Accept": "application/json",
                "X-Subscription-Token": settings.brave_search_api_key,
            },
            timeout=10.0,
        )
        if resp.status_code != 200:
            return []
        results = resp.json().get("web", {}).get("results", [])
        hits: List[Dict[str, str]] = []
        for item in results:
            if not isinstance(item, dict):
                continue
            hits.append(
                {
                    "title": str(item.get("title") or "").strip(),
                    "snippet": str(item.get("description") or "").strip(),
                    "url": str(item.get("url") or "").strip(),
                }
            )
        return hits
    except Exception:
        return []


def _search_serper_web(query: str, max_results: int = 10, tbs: str = "qdr:m") -> List[Dict[str, str]]:
    if not settings.serper_api_key:
        return []
    try:
        resp = httpx.post(
            "https://google.serper.dev/search",
            headers={
                "X-API-KEY": settings.serper_api_key,
                "Content-Type": "application/json",
            },
            json={
                "q": query,
                "gl": "br",
                "hl": "pt-br",
                "tbs": tbs,
                "num": max_results,
            },
            timeout=10.0,
        )
        if resp.status_code != 200:
            return []
        results = resp.json().get("organic", [])
        hits: List[Dict[str, str]] = []
        for item in results:
            if not isinstance(item, dict):
                continue
            hits.append(
                {
                    "title": str(item.get("title") or "").strip(),
                    "snippet": str(item.get("snippet") or "").strip(),
                    "url": str(item.get("link") or "").strip(),
                }
            )
        return hits
    except Exception:
        return []


def _get_reddit_oauth_token() -> str:
    if not (settings.reddit_client_id and settings.reddit_client_secret):
        return ""
    try:
        resp = httpx.post(
            "https://www.reddit.com/api/v1/access_token",
            auth=(settings.reddit_client_id, settings.reddit_client_secret),
            data={"grant_type": "client_credentials"},
            headers={"User-Agent": "python:serviceapp-lead-agent:v1.0 (by /u/serviceapp_sp)"},
            timeout=8.0,
        )
        if resp.status_code != 200:
            return ""
        return str(resp.json().get("access_token") or "").strip()
    except Exception:
        return ""


def _ingest_reddit_items(
    db: Database,
    items: List[Dict[str, Any]],
    seen_keys: set[str],
    cutoff_ts: float,
    default_sub: str = "",
) -> List[str]:
    inserted_ids: List[str] = []
    for d in items:
        if not isinstance(d, dict):
            continue
        permalink = str(d.get("permalink") or "").strip()
        post_id = str(d.get("id") or "").strip()
        dedup_key = permalink or post_id
        if dedup_key and dedup_key in seen_keys:
            continue
        if dedup_key:
            seen_keys.add(dedup_key)

        created_utc = d.get("created_utc")
        if created_utc is not None:
            try:
                if float(created_utc) < cutoff_ts:
                    continue
            except (TypeError, ValueError):
                pass

        title = str(d.get("title") or "").strip()
        body = str(d.get("selftext") or "").strip()
        if body in ("[deleted]", "[removed]"):
            body = ""
        full_text = f"{title}. {body}".strip(". ").strip()

        sub = str(d.get("subreddit") or default_sub or "").strip()
        require_geo = sub.lower() != "saopaulo"
        if not _matches_sp_service_request(full_text, require_geo=require_geo):
            continue

        lower_text = full_text.lower()
        is_en = sub.lower() in ("expats", "askbrazil") or any(
            t in lower_text for t in ("looking for", "anyone recommend", "electrician", "plumber")
        )
        lang = "en" if is_en else "pt"

        author = str(d.get("author") or "redditor").strip() or "redditor"
        if permalink and not permalink.startswith("http"):
            author_url = f"https://reddit.com{permalink}"
        elif permalink:
            author_url = permalink
        else:
            author_url = f"https://reddit.com/u/{author}"

        post = RawPostIn(
            source=f"Reddit r/{sub or 'search'}",
            text=full_text[:1000],
            author_name=author[:80],
            author_url=author_url[:300],
            language=lang,
        )
        res = ingest_raw_post(db, post)
        if res["inserted"]:
            inserted_ids.append(res["id"])
    return inserted_ids


def crawl_public_reddit_saopaulo(
    db: Database,
    limit: int = 25,
    max_age_days: int = 14,
) -> List[str]:
    """
    Rozszerzony crawler Reddit:
    - Subreddity: r/saopaulo, r/brasil, r/AskBrazil, r/expats
    - Globalne wyszukiwanie fraz dla São Paulo
    - OAuth2 (`oauth.reddit.com`), jeśli podano `REDDIT_CLIENT_ID`/`SECRET`,
      lub publiczny JSON z automatycznym fallbackiem na PullPush API przy blokadzie 403/429.
    """
    inserted_ids: List[str] = []
    seen_keys: set[str] = set()
    cutoff_ts = (datetime.now(timezone.utc) - timedelta(days=max_age_days)).timestamp()

    token = _get_reddit_oauth_token()
    ua = "python:serviceapp-lead-agent:v1.0 (by /u/serviceapp_sp)"
    headers = {"User-Agent": ua}
    if token:
        headers["Authorization"] = f"Bearer {token}"
        base_url = "https://oauth.reddit.com"
        suffix = ""
    else:
        base_url = "https://www.reddit.com"
        suffix = ".json"

    direct_fetched = 0
    blocked_count = 0

    for sub in _REDDIT_SUBREDDITS:
        try:
            resp = httpx.get(
                f"{base_url}/r/{sub}/new{suffix}",
                params={"limit": limit},
                headers=headers,
                timeout=8.0,
            )
            if resp.status_code in (403, 429):
                blocked_count += 1
                continue
            if resp.status_code != 200:
                continue
            children = resp.json().get("data", {}).get("children", [])
            direct_fetched += len(children)
            items = [c.get("data", {}) for c in children if isinstance(c, dict)]
            inserted_ids.extend(_ingest_reddit_items(db, items, seen_keys, cutoff_ts, default_sub=sub))
        except Exception:
            continue

    for query_str, _lang in _REDDIT_GLOBAL_QUERIES:
        try:
            resp = httpx.get(
                f"{base_url}/search{suffix}",
                params={"q": query_str, "sort": "new", "t": "month", "limit": min(limit, 25)},
                headers=headers,
                timeout=8.0,
            )
            if resp.status_code in (403, 429):
                blocked_count += 1
                continue
            if resp.status_code != 200:
                continue
            children = resp.json().get("data", {}).get("children", [])
            direct_fetched += len(children)
            items = [c.get("data", {}) for c in children if isinstance(c, dict)]
            inserted_ids.extend(_ingest_reddit_items(db, items, seen_keys, cutoff_ts))
        except Exception:
            continue

    if not token and blocked_count > 0 and direct_fetched == 0:
        for sub, term in _REDDIT_PULLPUSH_QUERIES:
            try:
                resp = httpx.get(
                    "https://api.pullpush.io/reddit/search/submission/",
                    params={
                        "subreddit": sub,
                        "q": term,
                        "after": int(cutoff_ts),
                        "sort": "desc",
                        "sort_type": "created_utc",
                        "size": 15,
                    },
                    headers={"User-Agent": ua},
                    timeout=8.0,
                )
                if resp.status_code != 200:
                    continue
                items = resp.json().get("data", [])
                if isinstance(items, list):
                    inserted_ids.extend(_ingest_reddit_items(db, items, seen_keys, cutoff_ts, default_sub=sub))
            except Exception:
                continue

    return inserted_ids


def crawl_free_web_saopaulo(db: Database, max_per_profession: int = 5) -> List[str]:
    """
    Crawler webowy dla zawodów w São Paulo: korzysta z Brave Search API lub Serper.dev,
    jeśli są skonfigurowane, a w przeciwnym razie spada do darmowego DuckDuckGo HTML.
    """
    inserted_ids: List[str] = []
    for slug, cfg in PROFESSIONS.items():
        query = f'("procuro" OR "preciso" OR "alguém indica") "{cfg.label_pt.lower()}" "São Paulo"'
        if settings.brave_search_api_key:
            hits = _search_brave_web(query, max_results=max_per_profession)
        elif settings.serper_api_key:
            hits = _search_serper_web(query, max_results=max_per_profession)
        else:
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


def _is_valid_http_url(url: str) -> bool:
    parsed = urlparse((url or "").strip())
    return parsed.scheme in ("http", "https") and bool(parsed.hostname)


def _build_gemini_sp_search_prompts(
    slug: str,
    cfg: Any,
    today_str: str,
    cutoff_str: str,
    max_age_days: int,
    max_results: int,
) -> List[str]:
    shared_rules = (
        f"Today is {today_str}. Use Google Search to find ONLY public customer posts "
        f"published between {cutoff_str} and {today_str} (at most {max_age_days} days old) "
        f"from people seeking {cfg.label_pt} ({slug}) in São Paulo, Brazil. "
        "Include only genuine customer requests, never provider ads or self-promotion. "
        "Each result must have a verifiable public post URL and an exact publication date "
        "in YYYY-MM-DD format; the original post text must mention its municipality; "
        "omit results when any of these cannot be verified. "
    )
    response_format = (
        f"Return ONLY a JSON array with up to {max_results} items and keys "
        '"post_date", "city", "source", "text", "author_name", "author_url", and "language". '
        'Use the original request text, not an invented paraphrase. If none qualify, return [].'
    )
    keyword_sample = ", ".join(cfg.keywords_pt[:8])
    area_cities = ", ".join(SAO_PAULO_AREA_CITIES)
    return [
        (
            shared_rules
            + f"Search in São Paulo and these municipalities within 50 km of its center: {area_cities}. "
            f"Search Reddit, Threads, Bluesky, public Facebook pages, local forums, OLX Brasil, "
            f"and X/Twitter for intent phrases such as 'procuro', 'preciso de', 'alguém indica', "
            f"'quem recomenda', 'estou procurando' and 'preciso contratar', paired with "
            f"{cfg.label_pt} and its service terms ({keyword_sample}). "
            + response_format
        ),
        (
            shared_rules
            + f"Run a second, independent search across these nearby municipalities: "
            f"{area_cities}. Search alternate service terms ({keyword_sample}) and customer "
            "requests that mention the municipality in the original post text. "
            "Look for requests using 'indicam', 'alguém conhece', 'alguém sabe', "
            "'orçamento' requested by a customer, and equivalent Portuguese wording. "
            + response_format
        ),
    ]


def crawl_gemini_google_search_saopaulo(
    db: Database,
    max_per_profession: int = 8,
    max_age_days: int = 30,
) -> List[str]:
    """
    Oficjalny crawler oparty o wbudowane narzędzie Google Search w Gemini API
    (5 000 darmowych zapytań/miesiąc na Gemini 3+, brak blokad 403).
    Wykonuje dwa uzupełniające się wyszukiwania dla każdego klastra w zasięgu 50 km,
    a następnie wymaga zweryfikowanej daty, publicznego URL-a i intencji klienta.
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
        counts = {"returned": 0, "stale_or_undated": 0, "invalid_url": 0, "not_request": 0}
        prompts = _build_gemini_sp_search_prompts(
            slug, cfg, today_str, cutoff_str, max_age_days, max_per_profession
        )
        for prompt in prompts:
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
                print(f"[crawl_gemini_google_search_saopaulo:{slug}] No JSON array returned")
                continue
            try:
                items = json.loads(match.group(0))
            except json.JSONDecodeError as exc:
                print(f"[crawl_gemini_google_search_saopaulo:{slug}] Invalid JSON array: {exc}")
                continue
            if not isinstance(items, list):
                continue

            counts["returned"] += len(items)
            for item in items[:max_per_profession]:
                if not isinstance(item, dict):
                    continue
                post_date = item.get("post_date")
                if not is_recent_post_date(post_date, max_age_days=max_age_days):
                    counts["stale_or_undated"] += 1
                    continue
                author_url = str(item.get("author_url") or "").strip()
                if not _is_valid_http_url(author_url):
                    counts["invalid_url"] += 1
                    continue
                text = str(item.get("text") or "").strip()
                city = find_service_area_city(text)
                reported_city = find_service_area_city(str(item.get("city") or ""))
                if (
                    len(text) < 15
                    or not city
                    or reported_city != city
                    or not _matches_sp_service_request(text, require_geo=True)
                ):
                    counts["not_request"] += 1
                    continue
                post = RawPostIn(
                    source=f"Gemini GoogleSearch ({city}, {slug}, {post_date}): {str(item.get('source') or 'Web SP')[:45]}",
                    text=text[:1000],
                    author_name=str(item.get("author_name") or "Cliente SP")[:80],
                    author_url=author_url[:300],
                    language=str(item.get("language") or "pt")[:5],
                )
                res = ingest_raw_post(db, post)
                if res["inserted"]:
                    inserted_ids.append(res["id"])

        print(f"[crawl_gemini_google_search_saopaulo:{slug}] {json.dumps(counts, ensure_ascii=False)}")

    return inserted_ids


def crawl_google_news_rss_saopaulo(db: Database, max_age_days: int = 14) -> List[str]:
    """
    Darmowy monitor publicznych wzmianek w Google News RSS (ten sam mechanizm co Social-Groups-Bot),
    skupiony na zapytaniach o fachowców w São Paulo (0 zł, bez blokad 403).
    """
    inserted_ids: List[str] = []
    city_query = " OR ".join(f'"{city}"' for city in SAO_PAULO_AREA_CITIES)
    queries = [
        f'("preciso de encanador" OR "indicação de encanador" OR "preciso de eletricista") ({city_query})',
        f'("indicação de diarista" OR "preciso de pedreiro" OR "indicação de pintor") ({city_query})',
        f'("preciso de chaveiro" OR "técnico de ar condicionado" OR "marido de aluguel") ({city_query})',
        f'("indicação de mecânico" OR "indicação de veterinário" OR "frete mudança") ({city_query})',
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


def _expanded_bluesky_queries(now_utc: Optional[datetime] = None) -> List[tuple[str, str]]:
    queries = list(_BLUESKY_QUERIES)
    queries.extend(
        (f"alguém indica {cfg.keywords_pt[0]} São Paulo", "pt")
        for cfg in PROFESSIONS.values()
        if cfg.keywords_pt
    )
    nearby_cities = [city for city in SAO_PAULO_AREA_CITIES if city != "São Paulo"]
    batch_size = 14
    batch_count = (len(nearby_cities) + batch_size - 1) // batch_size
    current_hour = (now_utc or datetime.now(timezone.utc)).hour
    batch_index = (current_hour // 3) % batch_count
    start = batch_index * batch_size
    for city in nearby_cities[start : start + batch_size]:
        queries.append((f"alguém indica {city}", "pt"))
    return list(dict.fromkeys(queries))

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
    "alguém indica",
    "alguem indica",
    "para indicar",
    "pra indicar",
    "indicar um",
    "indicar uma",
    "indicação",
    "indicacao",
    "alguém recomenda",
    "alguem recomenda",
    "recomenda um",
    "recomenda uma",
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
    "solicite orcamento",
    "aluga o equipamento",
    "alugamos",
    "24 horas aluga",
    "oferecemos",
    "entre em contato",
    "atendemos em",
    "conta de luz",
    "quando o veterinário indica",
    "quando o veterinario indica",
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

    return _matches_sp_service_request(text, require_geo=True)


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

    for query_str, lang_code in _expanded_bluesky_queries():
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


_THREADS_QUERIES = (
    '(site:threads.com OR site:threads.net) ("alguém indica" OR "preciso de" OR "indicação") (eletricista OR encanador OR chaveiro) ("São Paulo" OR "SP")',
    '(site:threads.com OR site:threads.net) ("alguém indica" OR "preciso de" OR "indicação") (diarista OR faxineira OR "ar condicionado" OR "marido de aluguel") ("São Paulo" OR "SP")',
    '(site:threads.com OR site:threads.net) ("alguém indica" OR "preciso de" OR "indicação") (pintor OR pedreiro OR reforma OR frete OR mudança OR mecânico) ("São Paulo" OR "SP")',
    '(site:threads.com OR site:threads.net) ("looking for" OR "anyone recommend") (electrician OR plumber OR cleaner OR handyman) "Sao Paulo"',
)


def _threads_queries_for_area() -> tuple[str, ...]:
    city_terms = " OR ".join(f'"{city}"' for city in SAO_PAULO_AREA_CITIES)
    queries = []
    for query in _THREADS_QUERIES:
        query = query.replace('("São Paulo" OR "SP")', f'({city_terms} OR "SP")')
        query = query.replace('"Sao Paulo"', f"({city_terms})")
        queries.append(query)
    return tuple(queries)


def _is_threads_url(url: str) -> bool:
    u = (url or "").lower()
    return "threads.com" in u or "threads.net" in u


def _extract_threads_author(url: str) -> str:
    m = re.search(r"threads\.(?:com|net)/(@[A-Za-z0-9._]+)", url or "", re.IGNORECASE)
    return m.group(1) if m else "Cliente Threads SP"


def _run_gemini_search_prompt(prompt: str) -> str:
    from google import genai

    client = genai.Client(api_key=settings.gemini_api_key)
    if hasattr(client, "interactions"):
        interaction = client.interactions.create(
            model=settings.gemini_model,
            input=prompt,
            tools=[{"type": "google_search"}],
            store=False,
        )
        return (interaction.output_text or "").strip()

    from google.genai import types

    resp = client.models.generate_content(
        model=settings.gemini_model,
        contents=prompt,
        config=types.GenerateContentConfig(
            tools=[types.Tool(google_search=types.GoogleSearch())],
        ),
    )
    return (resp.text or "").strip()


def crawl_threads_saopaulo(
    db: Database,
    max_age_days: int = 14,
    max_results_per_query: int = 10,
) -> List[str]:
    """
    Crawler dla publicznych postów Threads (`threads.com` / `threads.net`) w São Paulo:
    1. Brave Search API (`BRAVE_SEARCH_API_KEY`)
    2. Serper.dev API (`SERPER_API_KEY`)
    3. Fallback Gemini Google Search (`GEMINI_API_KEY`) dla zapytań Threads SP.
    """
    inserted_ids: List[str] = []

    if settings.brave_search_api_key or settings.serper_api_key:
        backend_label = "Brave" if settings.brave_search_api_key else "Serper"
        freshness = "pw" if max_age_days <= 7 else "pm"
        tbs = "qdr:w" if max_age_days <= 7 else "qdr:m"
        for q in _threads_queries_for_area():
            hits = (
                _search_brave_web(q, max_results=max_results_per_query, freshness=freshness)
                if settings.brave_search_api_key
                else _search_serper_web(q, max_results=max_results_per_query, tbs=tbs)
            )
            for hit in hits:
                url = hit.get("url") or ""
                if not _is_threads_url(url):
                    continue
                full_text = f"{hit.get('title') or ''}. {hit.get('snippet') or ''}".strip(". ").strip()
                if not _matches_sp_service_request(full_text, require_geo=True):
                    continue
                is_en = any(t in full_text.lower() for t in ("looking for", "anyone recommend", "electrician", "plumber"))
                post = RawPostIn(
                    source=f"Threads SP ({backend_label})",
                    text=full_text[:1000],
                    author_name=_extract_threads_author(url)[:80],
                    author_url=url[:300],
                    language="en" if is_en else "pt",
                )
                res = ingest_raw_post(db, post)
                if res["inserted"]:
                    inserted_ids.append(res["id"])
        return inserted_ids

    if not settings.gemini_api_key:
        return inserted_ids

    now_utc = datetime.now(timezone.utc)
    today_str = now_utc.strftime("%Y-%m-%d")
    cutoff_str = (now_utc - timedelta(days=max_age_days)).strftime("%Y-%m-%d")
    area_cities = ", ".join(SAO_PAULO_AREA_CITIES)

    prompts = [
        (
            "home_services",
            f"Today is {today_str}. Use Google Search with `after:{cutoff_str}` specifically across `site:threads.com OR site:threads.net` "
            f"to find FRESH public customer posts (published between {cutoff_str} and {today_str}) in these municipalities within 50 km of São Paulo: "
            f"{area_cities}. The original post text must mention its municipality. Find people looking for "
            f"home service professionals (eletricista, encanador, chaveiro, ar condicionado, marido de aluguel, diarista, pintor, pedreiro). "
            f"Exclude service ads/self-promotion. Return ONLY a JSON array (up to {max_results_per_query} items) with keys: "
            f'[{{"post_date": "YYYY-MM-DD", "text": "post text", "author_name": "@handle", "author_url": "https://www.threads.com/@...", "language": "pt"}}]. '
            f"If none found, return []."
        ),
        (
            "moving_auto_expats",
            f"Today is {today_str}. Use Google Search with `after:{cutoff_str}` specifically across `site:threads.com OR site:threads.net` "
            f"to find FRESH public customer posts (published between {cutoff_str} and {today_str}) in these municipalities within 50 km of São Paulo: "
            f"{area_cities}. The original post text must mention its municipality. Find people looking for "
            f"frete/mudança, mecânico, veterinário, jardineiro, conserto de celular, OR English-speaking expats in São Paulo asking for service recommendations. "
            f"Exclude service ads/self-promotion. Return ONLY a JSON array (up to {max_results_per_query} items) with keys: "
            f'[{{"post_date": "YYYY-MM-DD", "text": "post text", "author_name": "@handle", "author_url": "https://www.threads.com/@...", "language": "pt"}}]. '
            f"If none found, return []."
        ),
    ]

    for tag, prompt in prompts:
        try:
            raw_text = _run_gemini_search_prompt(prompt)
        except Exception as exc:
            print(f"[crawl_threads_saopaulo:{tag}] Gemini error: {type(exc).__name__}: {exc}")
            continue

        match = re.search(r"\[.*\]", raw_text, re.DOTALL)
        if not match:
            continue
        try:
            items = json.loads(match.group(0))
        except Exception:
            continue
        if not isinstance(items, list):
            continue

        for item in items[:max_results_per_query]:
            if not isinstance(item, dict):
                continue
            post_date = item.get("post_date")
            if not is_recent_post_date(post_date, max_age_days=max_age_days):
                continue
            author_url = str(item.get("author_url") or "").strip()
            text = str(item.get("text") or "").strip()
            if (
                not _is_threads_url(author_url)
                or len(text) < 15
                or not find_service_area_city(text)
            ):
                continue
            author_name = str(item.get("author_name") or "").strip() or _extract_threads_author(author_url)
            post = RawPostIn(
                source=f"Threads SP (Gemini, {post_date})",
                text=text[:1000],
                author_name=author_name[:80],
                author_url=author_url[:300],
                language=str(item.get("language") or "pt")[:5].lower(),
            )
            res = ingest_raw_post(db, post)
            if res["inserted"]:
                inserted_ids.append(res["id"])

    return inserted_ids




