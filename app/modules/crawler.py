from __future__ import annotations

import email.utils
import hashlib
import html as html_lib
import json
import re
from dataclasses import dataclass, field
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional
from urllib.parse import quote, urlparse

import httpx

from app.config import (
    ACTIVE_REGION,
    INTENT_KEYWORDS,
    PROFESSIONS,
    REGION_CITIES,
    REGION_NEIGHBORHOODS,
    find_service_area_city,
    matches_service_keyword,
    _normalize_place_name,
    settings,
)
from app.database import Database, utc_now_iso
from app.models import RawPostIn
from app.modules.provider_discovery import (
    SEARCH_BACKEND_FATAL_STATUSES,
    _ddg_html_search,
    disable_search_backend,
    search_backend_disabled,
)
from data.sp_seed_data import SAO_PAULO_DEMO_POSTS, SAO_PAULO_SEED_PROVIDERS


@dataclass
class CrawlStats:
    requests: int = 0
    fetched: int = 0
    not_evaluated: int = 0
    candidates: int = 0
    inserted: int = 0
    duplicates: int = 0
    approved_leads: int = 0
    lead_rejections: Dict[str, int] = field(default_factory=dict)
    http_statuses: Dict[str, int] = field(default_factory=dict)
    rejections: Dict[str, int] = field(default_factory=dict)
    errors: List[str] = field(default_factory=list)
    planned_cities: List[str] = field(default_factory=list)
    searched_cities: List[str] = field(default_factory=list)
    queries: List[str] = field(default_factory=list)
    by_city: Dict[str, Dict[str, int]] = field(default_factory=dict)
    coverage_by_category: Dict[str, Dict[str, List[str]]] = field(default_factory=dict)

    def reject(self, reason: str) -> None:
        self.rejections[reason] = self.rejections.get(reason, 0) + 1

    def error(self, message: str) -> None:
        if message not in self.errors:
            self.errors.append(message)
        print(f"[crawler] {message}")

    def http(self, response: httpx.Response, label: str) -> bool:
        status = str(response.status_code)
        self.http_statuses[status] = self.http_statuses.get(status, 0) + 1
        if response.status_code != 200:
            self.error(f"{label}: HTTP {status}")
            return False
        return True


def _rotating_city_groups(
    offset: int = 0, now_utc: Optional[datetime] = None,
) -> List[List[str]]:
    now = now_utc or datetime.now(timezone.utc)
    cities = list(REGION_CITIES)
    groups = [cities[start:start + 4] for start in range(0, len(cities), 4)]
    daily_slot = min(3, max(0, (now.hour - 12) // 3))
    slot = now.toordinal() * 4 + daily_slot
    return [groups[(slot * 2 + offset + variant) % len(groups)] for variant in range(2)]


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
    existing = db.fetch_one(
        """SELECT id FROM raw_posts WHERE id = ?
        OR (author_url != '' AND author_url = ? AND lower(trim(text)) = ?) LIMIT 1""",
        (raw_id, post.author_url.strip(), post.text.strip().lower()),
    )
    if existing:
        return {"id": existing["id"], "inserted": False}

    db.execute(
        """
        INSERT INTO raw_posts (id, source, text, author_name, author_url, author_phone,
            found_at, language, location_city, location_evidence, post_date, processed)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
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
            post.location_city,
            post.location_evidence,
            post.post_date,
        ),
    )
    return {"id": raw_id, "inserted": True}


def _ingest_candidate(
    db: Database, post: RawPostIn, stats: CrawlStats, city: str = "",
) -> Optional[str]:
    stats.candidates += 1
    city = city or find_service_area_city(post.text) or post.location_city
    city_counts = stats.by_city.setdefault(city or "unresolved", {"candidates": 0, "inserted": 0})
    city_counts["candidates"] += 1
    result = ingest_raw_post(db, post)
    if result["inserted"]:
        stats.inserted += 1
        city_counts["inserted"] += 1
        return result["id"]
    stats.duplicates += 1
    return None


def crawl_demo_sao_paulo_batch(db: Database) -> List[str]:
    """Ładuje realistyczną paczkę testową dla 5 zawodów w São Paulo."""
    inserted_ids: List[str] = []
    for item in SAO_PAULO_DEMO_POSTS:
        res = ingest_raw_post(db, RawPostIn(**item))
        if res["inserted"]:
            inserted_ids.append(res["id"])
    return inserted_ids


_REDDIT_SUBREDDITS = ACTIVE_REGION.reddit_subreddits

_REDDIT_GLOBAL_QUERIES = tuple(
    (f"{service} {ACTIVE_REGION.main_city}", lang)
    for service, lang in (
        ("eletricista", "pt"),
        ("encanador", "pt"),
        ("diarista", "pt"),
        ("ar condicionado", "pt"),
        ("pintor pedreiro", "pt"),
        ("indica", "pt"),
        ("looking for", "en"),
    )
)

_REDDIT_PULLPUSH_QUERIES = (
    (ACTIVE_REGION.main_subreddit, "indica"),
    (ACTIVE_REGION.main_subreddit, "quem indica"),
    (ACTIVE_REGION.main_subreddit, "preciso"),
    (ACTIVE_REGION.main_subreddit, "eletricista"),
    (ACTIVE_REGION.main_subreddit, "encanador"),
    (ACTIVE_REGION.main_subreddit, "diarista"),
    (ACTIVE_REGION.main_subreddit, "chaveiro"),
    (ACTIVE_REGION.main_subreddit, "ar condicionado"),
    (ACTIVE_REGION.main_subreddit, "pintor"),
    (ACTIVE_REGION.main_subreddit, "pedreiro"),
    ("brasil", ACTIVE_REGION.main_city),
    ("AskBrazil", ACTIVE_REGION.main_city),
    ("expats", ACTIVE_REGION.main_city),
)


def _service_request_rejection(text: str, require_geo: bool = True) -> str:
    """Sprawdza, czy tekst zawiera intencję zakupową, słowo kluczowe usługi oraz (opcjonalnie) lokalizację regionu."""
    if len((text or "").strip()) < 10:
        return "short_text"

    lower_text = text.lower()
    if any(promo in lower_text for promo in _BLUESKY_SELF_PROMO_MARKERS):
        return "provider_ad_or_chatter"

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
            "quem indica",
            "quem conhece",
            "tem indicação",
            "tem indicacao",
            "me indiquem",
            "me indica",
            "indicações de",
            "indicacoes de",
            "recomendam",
            "socorro",
            "preciso resolver",
            "preciso consertar",
            "preciso arrumar",
            "orçamento para",
            "orcamento para",
            # Urgency alone is intent when paired with a service term and a
            # service-area location (checked below), e.g.
            # "Encanador urgente em Osasco" / "Chaveiro hoje em Guarulhos".
            "urgente",
            "urgência",
            "urgencia",
            "hoje",
            "agora",
            "quem indica",
            "preciso",
            "procuro",
        )
    )
    if not any(phrase in lower_text for phrase in all_intent_phrases):
        return "no_request_intent"

    all_service_keywords = [
        kw.lower() for cfg in PROFESSIONS.values() for kw in cfg.keywords_pt
    ]
    all_service_keywords.extend(_BLUESKY_ENGLISH_SERVICE_TERMS)
    if not any(matches_service_keyword(lower_text, kw) for kw in all_service_keywords):
        return "no_service_term"

    if not require_geo:
        return ""

    neighborhood_terms = [
        n.lower() for n in REGION_NEIGHBORHOODS.keys() if n.lower() != "centro"
    ]
    neighborhood_terms.extend((
        f"centro de {ACTIVE_REGION.main_city.lower()}",
        f"centro {ACTIVE_REGION.abbreviation.lower()}",
    ))
    has_location = (
        any(term in lower_text for term in ACTIVE_REGION.geo_terms)
        or bool(re.search(rf"\b{ACTIVE_REGION.abbreviation.lower()}\b", lower_text))
        or any(nb in lower_text for nb in neighborhood_terms)
        or bool(find_service_area_city(text))
    )
    return "" if has_location else "missing_location"


def _matches_sp_service_request(text: str, require_geo: bool = True) -> bool:
    return not _service_request_rejection(text, require_geo)


def _search_brave_web(
    query: str, max_results: int = 10, freshness: str = "pm",
    stats: Optional[CrawlStats] = None,
) -> List[Dict[str, str]]:
    stats = stats or CrawlStats()
    if not settings.brave_search_api_key:
        stats.error("Brave: missing API key")
        return []
    if search_backend_disabled("Brave"):
        return []
    stats.requests += 1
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
        if not stats.http(resp, "Brave"):
            if resp.status_code in SEARCH_BACKEND_FATAL_STATUSES:
                disable_search_backend("Brave")
                stats.error(
                    "Brave disabled for this run (check BRAVE_SEARCH_API_KEY "
                    "credits/quota); falling back to free DuckDuckGo/Gemini"
                )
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
                    "post_date": str(item.get("page_age") or item.get("age") or "").strip(),
                }
            )
        return hits
    except (httpx.HTTPError, ValueError) as exc:
        stats.error(f"Brave: {type(exc).__name__}: {exc}")
        return []


def _search_serper_web(
    query: str, max_results: int = 10, tbs: str = "qdr:m",
    stats: Optional[CrawlStats] = None,
) -> List[Dict[str, str]]:
    stats = stats or CrawlStats()
    if not settings.serper_api_key:
        stats.error("Serper: missing API key")
        return []
    if search_backend_disabled("Serper"):
        return []
    stats.requests += 1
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
        if not stats.http(resp, "Serper"):
            if resp.status_code in SEARCH_BACKEND_FATAL_STATUSES:
                disable_search_backend("Serper")
                stats.error(
                    "Serper disabled for this run (HTTP "
                    f"{resp.status_code}: check SERPER_API_KEY credits); "
                    "falling back to free DuckDuckGo/Gemini"
                )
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
                    "post_date": str(item.get("date") or "").strip(),
                }
            )
        return hits
    except (httpx.HTTPError, ValueError) as exc:
        stats.error(f"Serper: {type(exc).__name__}: {exc}")
        return []


def _search_web_with_ddg_fallback(
    query: str, max_results: int = 10, stats: Optional[CrawlStats] = None,
    freshness: str = "pm", tbs: str = "qdr:m",
) -> tuple[List[Dict[str, str]], str, bool]:
    """Paid web search with a free DuckDuckGo fallback.

    Returns (hits, backend_label, paid_backend_failed). The fallback fires
    when no paid key is configured OR the configured backend failed/was
    circuit-broken (e.g. Serper HTTP 400, no credits) — previously a dead
    Serper key silently zeroed public-web, free-web and Threads search,
    because DuckDuckGo/Gemini were only used when NO key was present.
    A paid backend that answered successfully with zero hits does not
    trigger the fallback (avoids hammering DuckDuckGo every query).
    """
    stats = stats or CrawlStats()
    paid_failed = False
    if settings.brave_search_api_key and not search_backend_disabled("Brave"):
        hits = _search_brave_web(query, max_results=max_results, freshness=freshness, stats=stats)
        if hits or not search_backend_disabled("Brave"):
            return hits, "Brave", False
        paid_failed = True
    elif settings.serper_api_key and not search_backend_disabled("Serper"):
        hits = _search_serper_web(query, max_results=max_results, tbs=tbs, stats=stats)
        if hits or not search_backend_disabled("Serper"):
            return hits, "Serper", False
        paid_failed = True
    elif settings.brave_search_api_key or settings.serper_api_key:
        paid_failed = True  # configured but circuit-broken earlier this run
    stats.requests += 1
    # DuckDuckGo does not understand Google's after: operator.
    ddg_query = re.sub(r"\s*after:\d{4}-\d{2}-\d{2}\b", "", query)
    hits = _ddg_html_search(ddg_query, max_results=max_results)
    if not hits:
        stats.error("DuckDuckGo free web: no results (or blocked)")
    return hits, "DuckDuckGo", paid_failed


def _exact_search_date(value: str) -> str:
    value = (value or "").strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})", value):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).date().isoformat()
        except ValueError:
            return ""
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        try:
            return datetime.strptime(value, "%Y-%m-%d").date().isoformat()
        except ValueError:
            return ""
    for date_format in ("%b %d, %Y", "%B %d, %Y", "%d %b %Y"):
        try:
            return datetime.strptime(value, date_format).date().isoformat()
        except ValueError:
            continue
    # Relative ages reported by search backends ("2 days ago", "há 3 dias",
    # "ontem", "5 hours ago") are a usable publication date.
    lowered = value.casefold()
    today = datetime.now(timezone.utc).date()
    if lowered in ("today", "hoje", "agora", "now"):
        return today.isoformat()
    if lowered in ("yesterday", "ontem"):
        return (today - timedelta(days=1)).isoformat()
    relative = re.fullmatch(
        r"(?:há\s+)?(\d+)\s*(minutes?|mins?|minutos?|hours?|horas?|days?|dias?|weeks?|semanas?)"
        r"(?:\s+ago|\s+atrás)?",
        lowered,
    )
    if relative:
        amount = int(relative.group(1))
        unit = relative.group(2)
        if unit.startswith(("week", "semana")):
            delta = timedelta(weeks=amount)
        elif unit.startswith(("day", "dia")):
            delta = timedelta(days=amount)
        elif unit.startswith(("hour", "hora")):
            delta = timedelta(hours=amount)
        else:
            delta = timedelta(minutes=amount)
        return (today - delta).isoformat()
    return ""


def _facebook_search_queries(city_query: str) -> List[str]:
    """site:facebook.com queries for public group/page posts, run through the
    existing search backends (Brave/Serper) and Google News RSS. One query
    per service cluster so every category in PROFESSIONS is covered."""
    intent = '("preciso de" OR "procuro" OR "quem indica" OR "alguém indica")'
    clusters = [
        '(eletricista OR encanador OR chaveiro OR "ar condicionado" OR dedetização)',
        '(diarista OR faxineira OR pintor OR pedreiro OR "marido de aluguel" OR marceneiro)',
        '(mecânico OR frete OR mudança OR carreto OR veterinário OR "banho e tosa")',
        '(jardineiro OR "conserto de celular" OR montador OR vidraceiro OR serralheiro)',
        '(telhadista OR impermeabilização OR piscineiro OR "assistência técnica" OR gesseiro)',
        '("cuidador de idosos" OR babá OR manicure OR cabeleireiro OR massagista)',
        '(fotógrafo OR buffet OR "decoração de festa" OR churrasqueiro OR "aula particular")',
        '("instalação de câmeras" OR "técnico de informática" OR costureira OR fisioterapeuta)',
    ]
    return [f"site:facebook.com {intent} {cluster} ({city_query})" for cluster in clusters]


def _facebook_groups_search_queries(city_query: str) -> List[str]:
    """site:facebook.com/groups variants with indication intent.

    Verified 23 Dec 2026: these return ~100 fresh items per query in
    Google News RSS, while the plain news queries returned 0 and
    site:facebook.com mixes in provider pages/ads. Group posts are
    where residents actually ask for recommendations.
    """
    intent = '("preciso de indicação" OR "indicação de" OR "alguém conhece" OR "me indiquem" OR "quem indica")'
    clusters = [
        '(eletricista OR encanador OR chaveiro OR "ar condicionado")',
        '(diarista OR faxineira OR pintor OR pedreiro OR "marido de aluguel")',
        '(mecânico OR frete OR mudança OR marceneiro OR vidraceiro)',
        '("cuidador de idosos" OR babá OR manicure OR cabeleireiro OR dedetização)',
    ]
    return [f"site:facebook.com/groups {intent} {cluster} ({city_query})" for cluster in clusters]


def crawl_public_web_requests(
    db: Database,
    max_age_days: int = 14,
    max_results_per_query: int = 20,
    stats: Optional[CrawlStats] = None,
) -> List[str]:
    """Search public web indexes for fresh customer requests in rotating city
    groups, including site:facebook.com queries. The backend freshness window
    (Brave `freshness` / Serper `tbs` + `after:`) counts as indicated
    freshness, so undated hits are kept at lower confidence instead of being
    dropped."""
    stats = stats or CrawlStats()
    inserted_ids: List[str] = []
    # No paid key (or a dead one, e.g. Serper without credits) no longer
    # disables this source: _search_web_with_ddg_fallback uses DuckDuckGo.

    groups = _rotating_city_groups()
    stats.planned_cities.extend(city for group in groups for city in group)
    city_names = [city for group in groups for city in group]
    city_query = " OR ".join(f'"{city}"' for city in city_names)
    cutoff = (datetime.now(timezone.utc) - timedelta(days=max_age_days)).strftime("%Y-%m-%d")
    freshness = "pm" if max_age_days > 7 else "pw"
    tbs = "qdr:m" if max_age_days > 7 else "qdr:w"

    planned_queries = []
    for slug, cfg in PROFESSIONS.items():
        service_terms = " OR ".join(f'"{term}"' for term in cfg.keywords_pt[:4])
        planned_queries.append((slug, (
            f'({city_query}) ("procuro" OR "preciso de" OR "alguém indica" OR '
            f'"quem conhece" OR "me indiquem" OR "socorro" OR "preciso consertar") '
            f'({service_terms}) after:{cutoff}'
        )))
    for index, facebook_query in enumerate(_facebook_search_queries(city_query)):
        planned_queries.append((f"facebook{index + 1}", f"{facebook_query} after:{cutoff}"))

    for slug, query in planned_queries:
        stats.queries.append(query)
        hits, backend, _paid_failed = _search_web_with_ddg_fallback(
            query, max_results=max_results_per_query, stats=stats,
            freshness=freshness, tbs=tbs,
        )

        items = []
        for hit in hits:
            text = f"{hit.get('title') or ''}. {hit.get('snippet') or ''}".strip(". ")
            city = find_service_area_city(text)
            items.append({
                "post_date": _exact_search_date(hit.get("post_date") or ""),
                "city": city,
                "source": f"{backend} public search ({slug})",
                "text": text,
                "author_name": "Public web post",
                "author_url": hit.get("url") or "",
                "language": "pt",
            })
        inserted_ids.extend(_ingest_search_items(
            db, items, f"Public web {backend} {slug}", stats,
            max_results_per_query, max_age_days, allow_undated=True,
        ))
    return inserted_ids


def _get_reddit_oauth_token(stats: Optional[CrawlStats] = None) -> str:
    stats = stats or CrawlStats()
    if not (settings.reddit_client_id and settings.reddit_client_secret):
        stats.error("Reddit: OAuth not configured; trying public access")
        return ""
    stats.requests += 1
    try:
        resp = httpx.post(
            "https://www.reddit.com/api/v1/access_token",
            auth=(settings.reddit_client_id, settings.reddit_client_secret),
            data={"grant_type": "client_credentials"},
            headers={"User-Agent": "python:serviceapp-lead-agent:v1.0 (by /u/serviceapp_sp)"},
            timeout=8.0,
        )
        if not stats.http(resp, "Reddit OAuth"):
            stats.error(
                "Reddit OAuth failed: check that REDDIT_CLIENT_ID/SECRET are a "
                "confidential (web app) client with approved API access, or "
                "remove both secrets; PullPush fallback will be used"
            )
            return ""
        return str(resp.json().get("access_token") or "").strip()
    except (httpx.HTTPError, ValueError) as exc:
        stats.error(f"Reddit OAuth: {type(exc).__name__}: {exc}")
        return ""


def _ingest_reddit_items(
    db: Database,
    items: List[Dict[str, Any]],
    seen_keys: set[str],
    cutoff_ts: float,
    default_sub: str = "",
    stats: Optional[CrawlStats] = None,
) -> List[str]:
    inserted_ids: List[str] = []
    stats = stats or CrawlStats()
    stats.fetched += len(items)
    for d in items:
        if not isinstance(d, dict):
            stats.reject("invalid_item")
            continue
        permalink = str(d.get("permalink") or "").strip()
        post_id = str(d.get("id") or "").strip()
        dedup_key = permalink or post_id
        if dedup_key and dedup_key in seen_keys:
            stats.duplicates += 1
            continue
        if dedup_key:
            seen_keys.add(dedup_key)

        created_utc = d.get("created_utc")
        try:
            timestamp = float(created_utc)
            post_date = datetime.fromtimestamp(timestamp, tz=timezone.utc).strftime("%Y-%m-%d")
        except (TypeError, ValueError, OverflowError, OSError):
            stats.reject("stale_or_undated")
            continue
        if timestamp < cutoff_ts or timestamp > datetime.now(timezone.utc).timestamp():
            stats.reject("stale_or_undated")
            continue

        title = str(d.get("title") or "").strip()
        body = str(d.get("selftext") or "").strip()
        if body in ("[deleted]", "[removed]"):
            body = ""
        full_text = f"{title}. {body}".strip(". ").strip()

        sub = str(d.get("subreddit") or default_sub or "").strip()
        require_geo = sub.lower() != ACTIVE_REGION.main_subreddit
        reason = _service_request_rejection(full_text, require_geo=require_geo)
        if reason:
            stats.reject(reason)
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
            location_city=ACTIVE_REGION.main_city if sub.lower() == ACTIVE_REGION.main_subreddit else "",
            location_evidence=f"Reddit r/{ACTIVE_REGION.main_subreddit} community" if sub.lower() == ACTIVE_REGION.main_subreddit else "",
            post_date=post_date,
        )
        raw_id = _ingest_candidate(db, post, stats)
        if raw_id:
            inserted_ids.append(raw_id)
    return inserted_ids


def crawl_public_reddit_saopaulo(
    db: Database,
    limit: int = 50,
    max_age_days: int = 14,
    stats: Optional[CrawlStats] = None,
) -> List[str]:
    """
    Rozszerzony crawler Reddit:
    - Subreddity: główny subreddit regionu, r/brasil, r/AskBrazil, r/expats
    - Globalne wyszukiwanie fraz dla aktywnego regionu
    - OAuth2 (`oauth.reddit.com`), jeśli podano `REDDIT_CLIENT_ID`/`SECRET`,
      lub publiczny JSON z automatycznym fallbackiem na PullPush API przy blokadzie 403/429.
    """
    inserted_ids: List[str] = []
    stats = stats or CrawlStats()
    seen_keys: set[str] = set()
    cutoff_ts = (datetime.now(timezone.utc) - timedelta(days=max_age_days)).timestamp()

    token = _get_reddit_oauth_token(stats)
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
        stats.requests += 1
        try:
            resp = httpx.get(
                f"{base_url}/r/{sub}/new{suffix}",
                params={"limit": limit},
                headers=headers,
                timeout=8.0,
            )
            if resp.status_code in (403, 429):
                blocked_count += 1
            if not stats.http(resp, "Reddit"):
                continue
            children = resp.json().get("data", {}).get("children", [])
            direct_fetched += len(children)
            items = [c.get("data", {}) for c in children if isinstance(c, dict)]
            inserted_ids.extend(_ingest_reddit_items(
                db, items, seen_keys, cutoff_ts, default_sub=sub, stats=stats,
            ))
        except (httpx.HTTPError, ValueError) as exc:
            stats.error(f"Reddit: {type(exc).__name__}: {exc}")
            continue

    city_groups = _rotating_city_groups()
    area_queries = [
        (f"{service} {city}", "pt")
        for city in [city for group in city_groups for city in group]
        for service in ("indica", "preciso")
    ]
    search_queries = (*_REDDIT_GLOBAL_QUERIES, *area_queries)
    if not token and not direct_fetched and blocked_count == len(_REDDIT_SUBREDDITS):
        search_queries = ()
    for query_str, _lang in search_queries:
        stats.requests += 1
        _record_search_queries([query_str], stats)
        try:
            resp = httpx.get(
                f"{base_url}/search{suffix}",
                params={"q": query_str, "sort": "new", "t": "month", "limit": min(limit, 50)},
                headers=headers,
                timeout=8.0,
            )
            if resp.status_code in (403, 429):
                blocked_count += 1
            if not stats.http(resp, "Reddit"):
                continue
            children = resp.json().get("data", {}).get("children", [])
            direct_fetched += len(children)
            items = [c.get("data", {}) for c in children if isinstance(c, dict)]
            inserted_ids.extend(_ingest_reddit_items(db, items, seen_keys, cutoff_ts, stats=stats))
        except (httpx.HTTPError, ValueError) as exc:
            stats.error(f"Reddit: {type(exc).__name__}: {exc}")
            continue

    # PullPush fallback whenever direct Reddit yielded nothing — including
    # OAuth 403 (token == "") and public-JSON blocks from Actions IPs.
    if not token and direct_fetched == 0:
        _pp = _REDDIT_PULLPUSH_QUERIES
        _pp_start = (datetime.now(timezone.utc).hour * 6) % len(_pp)
        for sub, term in (_pp + _pp)[_pp_start:_pp_start + 6]:
            stats.requests += 1
            try:
                resp = httpx.get(
                    "https://api.pullpush.io/reddit/search/submission/",
                    params={
                        "subreddit": sub,
                        "q": term,
                        "after": int(cutoff_ts),
                        "sort": "desc",
                        "sort_type": "created_utc",
                        "size": 50,
                    },
                    headers={"User-Agent": ua},
                    timeout=8.0,
                )
                if not stats.http(resp, "Reddit PullPush"):
                    if resp.status_code in (403, 429):
                        stats.error("PullPush circuit-open for this cycle (rate limited)")
                        break
                    continue
                items = resp.json().get("data", [])
                if isinstance(items, list):
                    inserted_ids.extend(_ingest_reddit_items(
                        db, items, seen_keys, cutoff_ts, default_sub=sub, stats=stats,
                    ))
            except (httpx.HTTPError, ValueError) as exc:
                stats.error(f"Reddit PullPush: {type(exc).__name__}: {exc}")
                continue

    return inserted_ids


def crawl_free_web_saopaulo(
    db: Database, max_per_profession: int = 12, stats: Optional[CrawlStats] = None,
) -> List[str]:
    """
    Crawler webowy dla zawodów w aktywnym regionie: korzysta z Brave Search API lub Serper.dev,
    jeśli są skonfigurowane, a w przeciwnym razie spada do darmowego DuckDuckGo HTML
    (bez klucza API). Wyniki przechodzą ten sam filtr intencji/usługi/lokalizacji
    co inne źródła; brak dokładnej daty obniża pewność leada (cleaner), zamiast
    odrzucać wynik.
    """
    inserted_ids: List[str] = []
    stats = stats or CrawlStats()
    planned = [
        (slug, f'("procuro" OR "preciso" OR "alguém indica" OR "quem indica" OR "urgente") '
               f'"{cfg.label_pt.lower()}" "{ACTIVE_REGION.main_city}"')
        for slug, cfg in PROFESSIONS.items()
    ]
    planned.extend(
        (f"facebook{index + 1}", query)
        for index, query in enumerate(_facebook_search_queries(" OR ".join(f'"{city}"' for city in list(REGION_CITIES)[:3])))
    )
    for slug, query in planned:
        stats.queries.append(query)
        hits, _backend, _paid_failed = _search_web_with_ddg_fallback(
            query, max_results=max_per_profession, stats=stats,
        )
        stats.fetched += len(hits)
        for hit in hits:
            full_text = f"{hit['title']}. {hit['snippet']}".strip()
            reason = _service_request_rejection(full_text)
            if reason:
                stats.reject(reason)
                continue
            post = RawPostIn(
                source=f"FreeWeb {ACTIVE_REGION.abbreviation} ({slug})",
                text=full_text[:1000],
                author_name=f"Cliente Web {ACTIVE_REGION.abbreviation}",
                author_url=hit["url"],
                language="pt",
                location_city=find_service_area_city(full_text),
                post_date=_exact_search_date(str(hit.get("post_date") or "")),
            )
            raw_id = _ingest_candidate(db, post, stats)
            if raw_id:
                inserted_ids.append(raw_id)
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
    try:
        parsed = urlparse((url or "").strip())
        return (
            parsed.scheme in ("http", "https") and bool(parsed.hostname)
            and parsed.port in (None, 80, 443)
            and not parsed.username and not parsed.password
        )
    except ValueError:
        return False


def _candidate_location(
    item: Dict[str, Any], text: str, url: str, stats: CrawlStats,
) -> tuple[str, str]:
    text_city = find_service_area_city(text)
    reported = str(item.get("city") or "").strip()
    city = find_service_area_city(reported)
    if reported and not city:
        return "", ""
    if text_city:
        if reported and city != text_city:
            return "", ""
        return text_city, ""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if host in ("reddit.com", "www.reddit.com", "old.reddit.com") and re.match(
        rf"^/r/{ACTIVE_REGION.main_subreddit}/comments/[^/]+", parsed.path, re.IGNORECASE,
    ):
        if city and city != ACTIVE_REGION.main_city:
            return "", ""
        return ACTIVE_REGION.main_city, f"Reddit r/{ACTIVE_REGION.main_subreddit} community"

    evidence = str(item.get("location_evidence") or "").strip()
    evidence_url = str(item.get("location_evidence_url") or "").strip()
    public_hosts = {
        "threads.com", "www.threads.com", "threads.net", "www.threads.net",
        "bsky.app", "facebook.com", "www.facebook.com",
    }
    if (
        not city or find_service_area_city(evidence) != city or len(evidence) < 15
        or evidence_url != url or host not in public_hosts
        or parsed.username or parsed.password or parsed.port not in (None, 80, 443)
    ):
        return "", ""
    stats.requests += 1
    try:
        response = httpx.get(
            url, timeout=10.0, follow_redirects=False,
            headers={"User-Agent": "ServiceAppLeadAgent/1.0"},
        )
        if not stats.http(response, "location evidence"):
            return "", ""
        page_text = html_lib.unescape(re.sub(r"<[^>]+>", " ", response.text))
        def normalize(value: str) -> str:
            return " ".join(value.casefold().split())
        if (
            normalize(evidence) not in normalize(page_text)
            or normalize(text[:160]) not in normalize(page_text)
            or str(item.get("post_date") or "") not in response.text
        ):
            return "", ""
    except httpx.HTTPError as exc:
        stats.error(f"location evidence: {type(exc).__name__}: {exc}")
        return "", ""
    return city, evidence


def _ingest_search_items(
    db: Database, items: List[Any], source: str, stats: CrawlStats,
    max_results: int, max_age_days: int, threads_only: bool = False,
    allow_undated: bool = False,
) -> List[str]:
    """Ingest search hits. An exact stale date is always rejected; a missing
    exact date is kept (post_date="") only when the source indicated freshness
    (allow_undated: search freshness window / date-constrained prompt), and
    the cleaner caps such leads' confidence."""
    stats.fetched += len(items)
    stats.not_evaluated += max(0, len(items) - max_results)
    inserted = []
    for item in items[:max_results]:
        if not isinstance(item, dict):
            stats.reject("invalid_item")
            continue
        date = _exact_search_date(str(item.get("post_date") or ""))
        if date and not is_recent_post_date(date, max_age_days):
            stats.reject("stale_or_undated")
            continue
        if not date and not allow_undated:
            stats.reject("stale_or_undated")
            continue
        url = str(item.get("author_url") or "").strip()
        if not _is_valid_http_url(url) or (threads_only and not _is_threads_url(url)):
            stats.reject("invalid_url")
            continue
        text = str(item.get("text") or "").strip()
        reason = _service_request_rejection(text, require_geo=False)
        if reason:
            stats.reject(reason)
            continue
        city, evidence = _candidate_location(item, text, url, stats)
        if not city:
            stats.reject("unverified_location")
            continue
        post = RawPostIn(
            source=f"{source} ({city}, {date or 'undated, source-freshness'}): {str(item.get('source') or 'Web')[:45]}",
            text=text[:1000], author_url=url[:300],
            author_name=str(item.get("author_name") or "Cliente")[:80],
            language=str(item.get("language") or "pt")[:5],
            location_city=city, location_evidence=evidence, post_date=date,
        )
        raw_id = _ingest_candidate(db, post, stats, city)
        if raw_id:
            inserted.append(raw_id)
    return inserted


def _build_gemini_sp_search_prompts(
    slug: str,
    cfg: Any,
    today_str: str,
    cutoff_str: str,
    max_age_days: int,
    max_results: int,
    city_groups: Optional[List[List[str]]] = None,
) -> List[str]:
    groups = city_groups or _rotating_city_groups(
        offset=list(PROFESSIONS).index(slug) * 2,
    )
    shared_rules = (
        f"Today is {today_str}. Use Google Search to discover public customer posts. "
        f"Prefer posts between {cutoff_str} and {today_str} (at most {max_age_days} days old) "
        f"from people seeking {cfg.label_pt} ({slug}) in the specified municipalities, Brazil. "
        "Include only genuine customer requests, never provider ads or self-promotion. "
        "This is discovery, not final approval: return potential requests even if their "
        "date or location cannot be confirmed, using null for unknown fields. "
        "Never invent a date or location. Include the exact original public post URL; "
        "use YYYY-MM-DD only for a verifiable publication date. "
        "The location may be stated in the original post or "
        "verified from its local community or post-specific page context. Never infer "
        "location from the search query, service ads, footers or other posts. "
        "Do not return directory pages, aggregated requests or testimonials. "
        "The application will separately reject stale or unlocated candidates; undated ones are kept at lower confidence. "
    )
    response_format = (
        f"Return ONLY a JSON array with up to {max_results} items and keys "
        '"post_date", "city", "source", "text", "author_name", "author_url", "language", '
        '"location_evidence" and "location_evidence_url". If location is only in page '
        "context, include the exact community/location excerpt and the original post URL "
        "as location_evidence_url. "
        'Use the original request text, not an invented paraphrase. If none qualify, return [].'
    )
    keyword_sample = ", ".join(cfg.keywords_pt[:8])
    return [
        (
            shared_rules
            + f"Search each of these municipalities separately: {', '.join(groups[0])}. "
            "Run at least one Google query containing each municipality name. "
            f"Search Reddit, Threads, Bluesky, public Facebook pages, local forums, OLX Brasil, "
            f"and X/Twitter for intent phrases such as 'procuro', 'preciso de', 'alguém indica', "
            f"'quem recomenda', 'estou procurando' and 'preciso contratar', paired with "
            f"{cfg.label_pt} and its service terms ({keyword_sample}). "
            + response_format
        ),
        (
            shared_rules
            + f"Search each of these municipalities separately: {', '.join(groups[1])}. "
            "Run at least one Google query containing each municipality name. "
            f"Search alternate service terms and problem descriptions ({keyword_sample}), "
            "including requests where a verified local community provides the location. "
            "Look for requests using 'indicam', 'alguém conhece', 'alguém sabe', "
            "'orçamento' requested by a customer, and equivalent Portuguese wording. "
            + response_format
        ),
    ]


def crawl_gemini_google_search_saopaulo(
    db: Database,
    max_per_profession: int = 20,
    max_age_days: int = 30,
    stats: Optional[CrawlStats] = None,
) -> List[str]:
    """
    Oficjalny crawler oparty o wbudowane narzędzie Google Search w Gemini API
    Wykonuje dwa uzupełniające się wyszukiwania dla każdego klastra w zasięgu 50 km,
    a następnie wymaga zweryfikowanej daty, publicznego URL-a i intencji klienta.
    """
    inserted_ids: List[str] = []
    stats = stats or CrawlStats()
    if not settings.enable_gemini_discovery:
        stats.error("Gemini Google Search disabled (ENABLE_GEMINI_DISCOVERY=false); free sources carry discovery")
        return inserted_ids
    if not settings.gemini_api_key:
        stats.error("Gemini Google Search: missing GEMINI_API_KEY")
        return inserted_ids

    try:
        from google import genai
        client = genai.Client(api_key=settings.gemini_api_key)
    except Exception as exc:
        stats.error(f"Gemini client init: {type(exc).__name__}: {exc}")
        return inserted_ids

    now_utc = datetime.now(timezone.utc)
    today_str = now_utc.strftime("%Y-%m-%d")
    cutoff_str = (now_utc - timedelta(days=max_age_days)).strftime("%Y-%m-%d")

    for slug, cfg in PROFESSIONS.items():
        query_start = len(stats.queries)
        groups = _rotating_city_groups(list(PROFESSIONS).index(slug) * 2, now_utc)
        for city in [city for group in groups for city in group]:
            if city not in stats.planned_cities:
                stats.planned_cities.append(city)
        prompts = _build_gemini_sp_search_prompts(
            slug, cfg, today_str, cutoff_str, max_age_days, max_per_profession, groups,
        )
        for prompt in prompts:
            try:
                raw_text = _run_gemini_search_prompt(prompt, stats, client)
            except Exception as exc:
                stats.error(f"Gemini {slug}: {type(exc).__name__}: {exc}")
                continue

            match = re.search(r"\[.*\]", raw_text, re.DOTALL)
            if not match:
                stats.error(f"Gemini {slug}: no JSON array returned")
                continue
            try:
                items = json.loads(match.group(0))
            except json.JSONDecodeError as exc:
                stats.error(f"Gemini {slug}: invalid JSON array: {exc}")
                continue
            if not isinstance(items, list):
                continue

            inserted_ids.extend(_ingest_search_items(
                db, items, f"Gemini GoogleSearch {slug}", stats, max_per_profession, max_age_days,
                allow_undated=True,
            ))
        planned = [city for group in groups for city in group]
        stats.coverage_by_category[slug] = {
            "planned": planned,
            "searched": [
                city for city in stats.searched_cities
                if any(_query_mentions_city(query, city) for query in stats.queries[query_start:])
            ],
        }

    return inserted_ids


def crawl_google_news_rss_saopaulo(
    db: Database, max_age_days: int = 14, stats: Optional[CrawlStats] = None,
) -> List[str]:
    """
    Darmowy monitor publicznych wzmianek w Google News RSS (ten sam mechanizm co Social-Groups-Bot),
    skupiony na zapytaniach o fachowców w aktywnym regionie (0 zł, bez blokad 403).
    """
    inserted_ids: List[str] = []
    stats = stats or CrawlStats()
    city_queries = [
        " OR ".join(f'"{city}"' for city in group)
        for group in _rotating_city_groups()
    ]
    stats.planned_cities.extend(city for group in _rotating_city_groups() for city in group)
    # Verified 23 Dec 2026: the plain news queries returned 0 items and
    # only site:facebook.com queries return real resident requests, so
    # spend the request budget there (12 queries instead of 20, which
    # also reduces Google News 429s across expansion rings/regions).
    queries = [
        *_facebook_search_queries(city_queries[0]),
        *_facebook_groups_search_queries(city_queries[1]),
    ]
    # `when:` bounds the RSS window, which is the source-indicated freshness
    # that lets undated items through at lower confidence.
    queries = [f"{query} when:{max_age_days}d" for query in queries]
    cutoff_ts = (datetime.now(timezone.utc) - timedelta(days=max_age_days)).timestamp()

    for q in queries:
        stats.requests += 1
        _record_search_queries([q], stats)
        url = f"https://news.google.com/rss/search?q={quote(q)}&hl=pt-BR&gl=BR&ceid=BR:pt-419"
        try:
            resp = httpx.get(url, headers={"User-Agent": "ServiceAppLeadAgent/0.2"}, timeout=6.0, follow_redirects=True)
            if not stats.http(resp, "Google News RSS"):
                if resp.status_code in (403, 429):
                    stats.error("Google News RSS circuit-open for this cycle (rate limited)")
                    break
                continue
            root = ET.fromstring(resp.text)
        except (httpx.HTTPError, ET.ParseError) as exc:
            stats.error(f"Google News RSS: {type(exc).__name__}: {exc}")
            continue

        items = root.findall(".//item")
        stats.fetched += len(items)
        # RSS returns up to 100 items in relevance order, stale posts
        # first (a 2017 post headed the list on 23 Dec 2026). Evaluating
        # only the first 20 discarded fresh requests deeper in the feed,
        # so sort fresh-first and evaluate the whole feed: the text
        # filter is cheap and this is the main free discovery source.
        def _pub_ts(element) -> float:
            try:
                parsed = email.utils.parsedate_to_datetime(
                    element.findtext("pubDate", default="")
                )
                return parsed.timestamp() if parsed is not None else 0.0
            except (TypeError, ValueError, OverflowError):
                return 0.0

        items = sorted(items, key=_pub_ts, reverse=True)
        stats.not_evaluated += max(0, len(items) - 100)
        for item in items[:100]:
            title = html_lib.unescape(re.sub(r"<[^>]+>", " ", item.findtext("title", default=""))).strip()
            link = (item.findtext("link", default="") or "").strip()
            desc = html_lib.unescape(re.sub(r"<[^>]+>", " ", item.findtext("description", default=""))).strip()
            pub_date = item.findtext("pubDate", default="")
            published = None
            try:
                parsed = email.utils.parsedate_to_datetime(pub_date)
                if parsed is not None:
                    if not cutoff_ts <= parsed.timestamp() <= datetime.now(timezone.utc).timestamp():
                        stats.reject("stale_or_undated")
                        continue
                    published = parsed
            except (TypeError, ValueError, OverflowError):
                published = None  # undated: kept, cleaner caps confidence
            if not title or not link:
                stats.reject("missing_title_or_url")
                continue
            if "news.google.com" in desc:
                desc = ""
            text = f"{title}. {desc}".strip()
            reason = _service_request_rejection(text)
            if reason:
                stats.reject(reason)
                continue
            post = RawPostIn(
                source=f"GoogleNews RSS ({ACTIVE_REGION.abbreviation})",
                text=text[:1000],
                author_name=f"Cliente {ACTIVE_REGION.abbreviation}",
                author_url=link[:300],
                language="pt",
                post_date=published.strftime("%Y-%m-%d") if published else "",
            )
            raw_id = _ingest_candidate(db, post, stats)
            if raw_id:
                inserted_ids.append(raw_id)

    return inserted_ids


def crawl_bing_news_rss_saopaulo(
    db: Database, max_age_days: int = 14, stats: Optional[CrawlStats] = None,
) -> List[str]:
    """Free Bing News RSS fallback when Google News RSS is rate-limited.
    No API key; same intent/location filters as Google News."""
    inserted_ids: List[str] = []
    stats = stats or CrawlStats()
    groups = _rotating_city_groups()
    city_query = " OR ".join(f'"{city}"' for city in groups[0])
    queries = [
        f'("preciso de encanador" OR "preciso de eletricista" OR "quem indica") ({city_query})',
        f'("preciso de diarista" OR "indicação de pintor" OR "preciso de chaveiro") ({city_query})',
        f'("técnico de ar condicionado" OR "marido de aluguel" OR "preciso de pedreiro") ({city_query})',
        f'("quem indica" OR "alguém indica") (marceneiro OR vidraceiro OR serralheiro) ({city_query})',
    ]
    cutoff_ts = (datetime.now(timezone.utc) - timedelta(days=max_age_days)).timestamp()
    for q in queries:
        stats.requests += 1
        _record_search_queries([q], stats)
        url = f"https://www.bing.com/news/search?q={quote(q)}&format=rss&setlang=pt-BR"
        try:
            resp = httpx.get(url, headers={"User-Agent": "ServiceAppLeadAgent/0.2"}, timeout=6.0, follow_redirects=True)
            if not stats.http(resp, "Bing News RSS"):
                if resp.status_code in (403, 429):
                    break
                continue
            root = ET.fromstring(resp.text)
        except (httpx.HTTPError, ET.ParseError) as exc:
            stats.error(f"Bing News RSS: {type(exc).__name__}: {exc}")
            continue
        items = root.findall(".//item")
        stats.fetched += len(items)
        for item in items[:20]:
            title = html_lib.unescape(re.sub(r"<[^>]+>", " ", item.findtext("title", default=""))).strip()
            link = (item.findtext("link", default="") or "").strip()
            desc = html_lib.unescape(re.sub(r"<[^>]+>", " ", item.findtext("description", default=""))).strip()
            published = None
            try:
                parsed = email.utils.parsedate_to_datetime(item.findtext("pubDate", default=""))
                if parsed is not None and cutoff_ts <= parsed.timestamp() <= datetime.now(timezone.utc).timestamp():
                    published = parsed
                elif parsed is not None:
                    stats.reject("stale_or_undated"); continue
            except (TypeError, ValueError, OverflowError):
                published = None
            if not title or not link:
                stats.reject("missing_title_or_url"); continue
            text = f"{title}. {desc}".strip()
            reason = _service_request_rejection(text)
            if reason:
                stats.reject(reason); continue
            raw_id = _ingest_candidate(db, RawPostIn(
                source=f"BingNews RSS ({ACTIVE_REGION.abbreviation})", text=text[:1000],
                author_name=f"Cliente {ACTIVE_REGION.abbreviation}", author_url=link[:300],
                language="pt", post_date=published.strftime("%Y-%m-%d") if published else "",
            ), stats)
            if raw_id:
                inserted_ids.append(raw_id)
    return inserted_ids


BLUESKY_SEARCH_URL = "https://api.bsky.app/xrpc/app.bsky.feed.searchPosts"

_BLUESKY_SERVICES = (
    "eletricista", "encanador", "diarista", "ar condicionado", "chaveiro",
    "marido de aluguel", "pintor", "pedreiro", "mecânico", "frete mudança",
    "carreto", "veterinário", "jardineiro", "conserto celular",
)
_BLUESKY_QUERIES = [
    (f"indicasky {ACTIVE_REGION.abbreviation.lower()}", "pt"),
    (f"indicasky {ACTIVE_REGION.main_city}", "pt"),
    *[(f"{service} {ACTIVE_REGION.abbreviation.lower()}", "pt") for service in _BLUESKY_SERVICES],
    *[(f"{service} {ACTIVE_REGION.main_city}", "pt") for service in _BLUESKY_SERVICES],
    (f"looking for {ACTIVE_REGION.main_city}", "en"),
]


def _expanded_bluesky_queries(now_utc: Optional[datetime] = None) -> List[tuple[str, str]]:
    # Intent-first queries first: bare service keywords mostly return
    # provider ads/chatter that the geo/intent filter then rejects.
    queries = [
        (f"{intent} {service}", "pt")
        for intent in ("alguém indica", "quem indica", "preciso de")
        for service in ("eletricista", "encanador", "diarista", "chaveiro")
    ]
    queries.extend(_BLUESKY_QUERIES)
    queries.extend(
        (cfg.keywords_pt[0], "pt")
        for cfg in PROFESSIONS.values()
        if cfg.keywords_pt
    )
    queries.extend((query, "pt") for query in (
        "indicasky", "quem indica", "me indiquem", "vazamento na pia",
        "cano estourou", "disjuntor", "socorro chaveiro", "preciso consertar",
    ))
    nearby_cities = [city for city in REGION_CITIES if city != ACTIVE_REGION.main_city]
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
    # Provider ads that dominate site:facebook.com RSS results
    # (verified 23 Dec 2026): they pass intent phrases like "preciso"
    # only via "precisou de ...?" sales copy.
    "precisou de",
    "realizamos",
    "trabalhamos com",
    "está trabalhando",
    "esta trabalhando",
    "estou trabalhando",
    "ofereço",
    "ofereco",
    "atendo em",
    "chama no whatsapp",
    "chame no whatsapp",
    "peça seu orçamento",
    "peca seu orcamento",
    "orçamento gratuito",
    "orcamento gratuito",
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

def _bsky_post_rejection(
    handle: str,
    text: str,
    embed_uri: str,
    created_at: str,
    max_age_days: int,
) -> str:
    """Waliduje, czy wpis z Bluesky to świeża, autentyczna prośba klienta z aktywnego regionu."""
    if len(text) < 20 or not created_at:
        return "short_or_undated"

    lower_handle = handle.lower()
    if any(marker in lower_handle for marker in _BLUESKY_BOT_HANDLE_MARKERS):
        return "bot_author"

    lower_text = text.lower()
    lower_embed = embed_uri.lower()
    if any(dom in lower_text or dom in lower_embed for dom in _BLUESKY_NEWS_DOMAINS):
        return "news"

    if not is_recent_post_date(created_at[:10], max_age_days=max_age_days):
        return "stale_or_undated"

    return _service_request_rejection(text, require_geo=True)


def _is_sao_paulo_bsky_post(
    handle: str, text: str, embed_uri: str, created_at: str, max_age_days: int,
) -> bool:
    return not _bsky_post_rejection(handle, text, embed_uri, created_at, max_age_days)


def _build_bsky_post_url(uri: str, handle: str) -> str:
    m = re.match(r"^at://[^/]+/app\.bsky\.feed\.post/([^/]+)$", uri.strip())
    if m and handle:
        return f"https://bsky.app/profile/{handle}/post/{m.group(1)}"
    return f"https://bsky.app/profile/{handle}" if handle else ""


def crawl_bluesky_saopaulo(
    db: Database,
    max_age_days: int = 14,
    limit_per_query: int = 50,
    stats: Optional[CrawlStats] = None,
) -> List[str]:
    """
    Darmowy crawler na publiczne API Bluesky (`api.bsky.app/xrpc/app.bsky.feed.searchPosts`).
    Bez logowania i bez parametru `cursor` (który powoduje 403).
    """
    inserted_ids: List[str] = []
    stats = stats or CrawlStats()
    since_iso = (datetime.now(timezone.utc) - timedelta(days=max_age_days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    seen_uris: set[str] = set()

    _bsky_queries = _expanded_bluesky_queries()
    # Cap per cycle, rotating by hour so coverage continues across runs
    # instead of ~70 sequential requests repeated every expansion ring.
    _cap = 18
    if len(_bsky_queries) > _cap:
        # Always run the intent-first head; rotate only the tail so
        # coverage continues without dropping the best queries.
        _head, _tail = _bsky_queries[:6], _bsky_queries[6:]
        _start = (datetime.now(timezone.utc).hour * (_cap - 6)) % len(_tail)
        _bsky_queries = _head + (_tail + _tail)[_start:_start + _cap - 6]
    for query_str, lang_code in _bsky_queries:
        stats.requests += 1
        stats.queries.append(query_str)
        query_city = find_service_area_city(query_str)
        if query_city and query_city not in stats.searched_cities:
            stats.searched_cities.append(query_city)
        try:
            resp = httpx.get(
                BLUESKY_SEARCH_URL,
                params={
                    "q": query_str,
                    "sort": "latest",
                    "limit": limit_per_query,
                    "since": since_iso,
                },
                headers={"User-Agent": "ServiceAppLeadAgent/1.0 (+https://serviceapp.mobi)"},
                timeout=6.0,
            )
            if not stats.http(resp, "Bluesky"):
                if resp.status_code in (403, 429):
                    stats.error("Bluesky circuit-open for this cycle (rate limited)")
                    break
                continue
            posts = resp.json().get("posts", [])
        except (httpx.HTTPError, ValueError) as exc:
            stats.error(f"Bluesky: {type(exc).__name__}: {exc}")
            continue
        stats.fetched += len(posts)

        for post_obj in posts:
            if not isinstance(post_obj, dict):
                stats.reject("invalid_item")
                continue
            uri = str(post_obj.get("uri") or "").strip()
            if not uri or uri in seen_uris:
                stats.duplicates += bool(uri)
                if not uri:
                    stats.reject("missing_uri")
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

            reason = _bsky_post_rejection(handle, text, embed_uri, created_at, max_age_days)
            if reason:
                stats.reject(reason)
                continue

            post_url = _build_bsky_post_url(uri, handle)
            raw_post = RawPostIn(
                source=f"Bluesky {ACTIVE_REGION.abbreviation} ({created_at[:10]})",
                text=text[:1000],
                author_name=(display_name or handle or "Cliente Bluesky")[:80],
                author_url=post_url[:300],
                language=detected_lang,
                post_date=created_at[:10],
            )
            raw_id = _ingest_candidate(db, raw_post, stats)
            if raw_id:
                inserted_ids.append(raw_id)

    return inserted_ids


def _threads_base_queries() -> tuple[str, ...]:
    place = f'("{ACTIVE_REGION.main_city}" OR "{ACTIVE_REGION.abbreviation}")'
    return (
        f'(site:threads.com OR site:threads.net) ("alguém indica" OR "preciso de" OR "indicação") (eletricista OR encanador OR chaveiro) {place}',
        f'(site:threads.com OR site:threads.net) ("alguém indica" OR "preciso de" OR "indicação") (diarista OR faxineira OR "ar condicionado" OR "marido de aluguel") {place}',
        f'(site:threads.com OR site:threads.net) ("alguém indica" OR "preciso de" OR "indicação") (pintor OR pedreiro OR reforma OR frete OR mudança OR mecânico) {place}',
        f'(site:threads.com OR site:threads.net) ("looking for" OR "anyone recommend") (electrician OR plumber OR cleaner OR handyman) "{ACTIVE_REGION.main_city}"',
    )


def _threads_queries_for_area() -> tuple[str, ...]:
    groups = _rotating_city_groups()
    queries = []
    for index, query in enumerate(_threads_base_queries()):
        city_terms = " OR ".join(f'"{city}"' for city in groups[index % 2])
        query = query.replace(
            f'("{ACTIVE_REGION.main_city}" OR "{ACTIVE_REGION.abbreviation}")',
            f'({city_terms} OR "{ACTIVE_REGION.abbreviation}")',
        )
        query = query.replace(f'"{ACTIVE_REGION.main_city}"', f"({city_terms})")
        queries.append(query)
    return tuple(queries)


def _is_threads_url(url: str) -> bool:
    if not _is_valid_http_url(url):
        return False
    return (urlparse(url).hostname or "").lower() in (
        "threads.com", "www.threads.com", "threads.net", "www.threads.net",
    )


def _extract_threads_author(url: str) -> str:
    m = re.search(r"threads\.(?:com|net)/(@[A-Za-z0-9._]+)", url or "", re.IGNORECASE)
    return m.group(1) if m else f"Cliente Threads {ACTIVE_REGION.abbreviation}"


def _record_search_queries(queries: List[str], stats: CrawlStats) -> None:
    for query in queries:
        stats.queries.append(query)
        for city in REGION_CITIES:
            if _query_mentions_city(query, city) and city not in stats.searched_cities:
                stats.searched_cities.append(city)


def _query_mentions_city(query: str, city: str) -> bool:
    return bool(re.search(
        rf"(?<![\w-]){re.escape(_normalize_place_name(city))}(?![\w-])",
        _normalize_place_name(query),
    ))


def _run_gemini_search_prompt(
    prompt: str, stats: Optional[CrawlStats] = None, client: Any = None,
) -> str:
    from google import genai

    stats = stats or CrawlStats()
    stats.requests += 1
    client = client or genai.Client(api_key=settings.gemini_api_key)
    if hasattr(client, "interactions"):
        interaction = client.interactions.create(
            model=settings.gemini_model,
            input=prompt,
            tools=[{"type": "google_search"}],
            store=False,
            timeout=90,
        )
        if hasattr(interaction, "model_dump"):
            data = interaction.model_dump(mode="json")
            queries = []

            def collect(value: Any) -> None:
                if isinstance(value, dict):
                    for key, item in value.items():
                        if key in ("queries", "search_queries") and isinstance(item, list):
                            queries.extend(query for query in item if isinstance(query, str))
                        collect(item)
                elif isinstance(value, list):
                    for item in value:
                        collect(item)

            collect(data.get("steps", []))
            _record_search_queries(queries, stats)
            if data.get("status") != "completed" or data.get("errors"):
                raise RuntimeError(f"Gemini incomplete or failed interaction: {data.get('status')}")
            if not queries:
                raise RuntimeError("Gemini returned no Google Search query metadata")
        return (interaction.output_text or "").strip()

    from google.genai import types

    resp = client.models.generate_content(
        model=settings.gemini_model,
        contents=prompt,
        config=types.GenerateContentConfig(
            tools=[types.Tool(google_search=types.GoogleSearch())],
            http_options=types.HttpOptions(timeout=90000),
        ),
    )
    queries = [
        query for candidate in resp.candidates or []
        if candidate.grounding_metadata
        for query in candidate.grounding_metadata.web_search_queries or []
    ]
    _record_search_queries(queries, stats)
    if not queries:
        raise RuntimeError("Gemini returned no Google Search query metadata")
    return (resp.text or "").strip()


def crawl_threads_saopaulo(
    db: Database,
    max_age_days: int = 14,
    max_results_per_query: int = 20,
    stats: Optional[CrawlStats] = None,
) -> List[str]:
    """
    Crawler dla publicznych postów Threads (`threads.com` / `threads.net`) w aktywnym regionie:
    1. Brave Search API (`BRAVE_SEARCH_API_KEY`)
    2. Serper.dev API (`SERPER_API_KEY`)
    3. Fallback Gemini Google Search (`GEMINI_API_KEY`) dla zapytań Threads regionu.
    """
    inserted_ids: List[str] = []
    stats = stats or CrawlStats()
    groups = _rotating_city_groups()
    stats.planned_cities.extend(city for group in groups for city in group)

    # Brave/Serper when healthy, free DuckDuckGo when the paid backend is
    # missing/dead (Serper 400 = no credits), Gemini below as last resort.
    # Previously a configured-but-dead Serper key returned here with zero
    # hits and Gemini was never tried.
    freshness = "pw" if max_age_days <= 7 else "pm"
    tbs = "qdr:w" if max_age_days <= 7 else "qdr:m"
    search_hits_total = 0
    paid_failed = False
    for q in _threads_queries_for_area():
        _record_search_queries([q], stats)
        hits, backend_label, failed = _search_web_with_ddg_fallback(
            q, max_results=max_results_per_query, stats=stats,
            freshness=freshness, tbs=tbs,
        )
        paid_failed = paid_failed or failed
        search_hits_total += len(hits)
        items = [
            {
                **hit, "author_url": hit.get("url") or "",
                "author_name": _extract_threads_author(hit.get("url") or ""),
                "text": f"{hit.get('title') or ''}. {hit.get('snippet') or ''}".strip(". ").strip(),
            }
            for hit in hits
        ]
        inserted_ids.extend(_ingest_search_items(
            db, items, f"Threads {ACTIVE_REGION.abbreviation} ({backend_label})", stats,
            max_results_per_query, max_age_days, threads_only=True,
            allow_undated=True,
        ))
    if inserted_ids or search_hits_total or not paid_failed or not settings.enable_gemini_discovery:
        return inserted_ids
    # Paid backend dead AND DuckDuckGo found nothing: try Gemini below.

    if not settings.gemini_api_key:
        stats.error("Threads: no Gemini API key and web search returned nothing")
        return inserted_ids

    now_utc = datetime.now(timezone.utc)
    today_str = now_utc.strftime("%Y-%m-%d")
    cutoff_str = (now_utc - timedelta(days=max_age_days)).strftime("%Y-%m-%d")

    prompts = [
        (
            "home_services",
            f"Today is {today_str}. Use Google Search with `after:{cutoff_str}` specifically across `site:threads.com OR site:threads.net` "
            f"to discover public customer requests, preferably published between {cutoff_str} and {today_str}, in these municipalities: "
            f"{', '.join(groups[0])}. Run a separate search containing each municipality name. "
            "Location may be in the original text or verified post-specific page context. "
            "For contextual locations include city, location_evidence (exact page excerpt), "
            "and location_evidence_url (the original post URL). Never infer location from the query. Find people looking for "
            f"home service professionals (eletricista, encanador, chaveiro, ar condicionado, marido de aluguel, diarista, pintor, pedreiro). "
            f"Exclude service ads/self-promotion. Return ONLY a JSON array (up to {max_results_per_query} items) with keys: "
            f'[{{"post_date": "YYYY-MM-DD", "text": "post text", "author_name": "@handle", "author_url": "https://www.threads.com/@...", "language": "pt"}}]. '
            "Return potential requests with null for unverifiable dates or locations; never invent them. "
            "Do not return aggregated listings or testimonials. The app verifies freshness separately. If none found, return []."
        ),
        (
            "moving_auto_expats",
            f"Today is {today_str}. Use Google Search with `after:{cutoff_str}` specifically across `site:threads.com OR site:threads.net` "
            f"to discover public customer requests, preferably published between {cutoff_str} and {today_str}, in these municipalities: "
            f"{', '.join(groups[1])}. Run a separate search containing each municipality name. "
            "Location may be in the original text or verified post-specific page context. "
            "For contextual locations include city, location_evidence (exact page excerpt), "
            "and location_evidence_url (the original post URL). Never infer location from the query. Find people looking for "
            f"frete/mudança, mecânico, veterinário, jardineiro, conserto de celular, OR English-speaking expats in {ACTIVE_REGION.main_city} asking for service recommendations. "
            f"Exclude service ads/self-promotion. Return ONLY a JSON array (up to {max_results_per_query} items) with keys: "
            f'[{{"post_date": "YYYY-MM-DD", "text": "post text", "author_name": "@handle", "author_url": "https://www.threads.com/@...", "language": "pt"}}]. '
            "Return potential requests with null for unverifiable dates or locations; never invent them. "
            "Do not return aggregated listings or testimonials. The app verifies freshness separately. If none found, return []."
        ),
    ]

    for tag, prompt in prompts:
        try:
            raw_text = _run_gemini_search_prompt(prompt, stats)
        except Exception as exc:
            stats.error(f"Threads {tag}: {type(exc).__name__}: {exc}")
            continue

        match = re.search(r"\[.*\]", raw_text, re.DOTALL)
        if not match:
            stats.error(f"Threads {tag}: no JSON array")
            continue
        try:
            items = json.loads(match.group(0))
        except json.JSONDecodeError as exc:
            stats.error(f"Threads {tag}: invalid JSON: {exc}")
            continue
        if not isinstance(items, list):
            continue

        inserted_ids.extend(_ingest_search_items(
            db, items, f"Threads {ACTIVE_REGION.abbreviation} (Gemini)", stats,
            max_results_per_query, max_age_days, threads_only=True,
            allow_undated=True,
        ))

    return inserted_ids




