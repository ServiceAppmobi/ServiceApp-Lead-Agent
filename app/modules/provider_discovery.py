from __future__ import annotations

import hashlib
import math
import html as html_lib
import json
import re
from typing import Any, Dict, List, Optional
from urllib.parse import unquote, urljoin

import httpx

from app.config import (
    ACTIVE_REGION,
    PROFESSIONS,
    REGION_CITIES,
    REGION_NEIGHBORHOODS,
    find_service_area_city,
    settings,
)
from app.database import Database
from app.modules.crm_provider_fallback import fetch_crm_candidates
from app.modules.email_verification import check_suppression, record_suppression

EMAIL_REGEX = re.compile(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}")
# Personal mailboxes (gmail.com, hotmail.com, outlook.com, yahoo.com, ...)
# are deliberately NOT ignored: most small providers use them.
IGNORED_EMAIL_DOMAINS = (
    "example.com",
    "sentry.io",
    "wixpress.com",
    "googleapis.com",
    "w3.org",
    "schema.org",
    "facebook.com",
    "instagram.com",
    "duckduckgo.com",
)


def extract_public_email_from_html(html: str) -> Optional[str]:
    """Wyciąga pierwszy publiczny adres e-mail ze strony firmowej usługodawcy."""
    mailto_matches = re.findall(
        r"mailto:([a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,})", html, re.IGNORECASE
    )
    candidates = mailto_matches + EMAIL_REGEX.findall(html)
    for email in candidates:
        clean = email.strip().lower().rstrip(".")
        domain = clean.split("@")[-1]
        if any(bad in domain for bad in IGNORED_EMAIL_DOMAINS):
            continue
        if clean.endswith((".png", ".jpg", ".jpeg", ".svg", ".webp", ".css", ".js")):
            continue
        return clean
    return None


def fetch_public_email_from_website(website_url: str, timeout: float = 5.0) -> Optional[str]:
    """Odwiedza publiczną stronę główną firmy (i /contato) w poszukiwaniu publicznego maila."""
    if not website_url:
        return None
    urls_to_try = [website_url, urljoin(website_url.rstrip("/") + "/", "contato")]
    headers = {"User-Agent": "ServiceAppLeadAgent/0.1 (+https://mobile.serviceapp.mobi)"}
    for url in urls_to_try:
        try:
            resp = httpx.get(url, headers=headers, timeout=timeout, follow_redirects=True)
            if resp.status_code == 200 and "text/html" in resp.headers.get("content-type", ""):
                email = extract_public_email_from_html(resp.text)
                if email:
                    return email
        except Exception:
            continue
    return None


# Circuit breaker dla backendów wyszukiwania (Brave API / Brave HTML).
# Po błędzie auth/limitu backend jest wyłączany do końca procesu (jeden
# przebieg crona), a wywołujący przechodzą na darmowe DuckDuckGo/RSS.
SEARCH_BACKEND_FATAL_STATUSES = frozenset({400, 401, 402, 403, 429})
_DISABLED_SEARCH_BACKENDS: set = set()


def search_backend_disabled(name: str) -> bool:
    return name in _DISABLED_SEARCH_BACKENDS


def disable_search_backend(name: str) -> None:
    _DISABLED_SEARCH_BACKENDS.add(name)


def reset_search_backends() -> None:
    """Clear circuit-breaker state (tests; one cron process = one run)."""
    global _BRAVE_HTML_CONSECUTIVE_FAILURES
    _DISABLED_SEARCH_BACKENDS.clear()
    _BRAVE_HTML_CONSECUTIVE_FAILURES = 0


_DDG_CONSECUTIVE_FAILURES = 0
_BING_CONSECUTIVE_FAILURES = 0

_QUERY_STOPWORDS = frozenset({
    "preciso", "procuro", "quem", "indica", "indicacao", "indicação",
    "alguem", "alguém", "contato", "email", "orcamento", "orçamento",
    "whatsapp", "perto", "atendimento", "urgente", "hoje", "agora",
    "site", "facebook", "threads", "instagram", "google", "news",
})


def _query_terms(query: str) -> List[str]:
    cleaned = re.sub(r"site:\S+", " ", query.lower())
    cleaned = re.sub(r"after:\S+", " ", cleaned)
    words = re.findall(r"[a-zà-ÿ]{4,}", cleaned)
    return [w for w in dict.fromkeys(words) if w not in _QUERY_STOPWORDS]


def _filter_relevant_hits(query: str, hits: List[Dict[str, str]]) -> List[Dict[str, str]]:
    """Drop search hits that share no significant term with the query.

    Bing HTML from GitHub Actions IPs ignores pt-BR/site: constraints and
    returns unrelated results (e.g. pizza delivery for an electrician
    query, verified 23 Dec 2026). Those garbage hits reset the DDG/Bing
    circuit breakers and wasted provider website fetches, so a hit must
    mention at least one query term (service or city) to count.
    """
    terms = _query_terms(query)
    if not terms or not hits:
        return hits
    relevant = []
    for hit in hits:
        haystack = " ".join(
            str(hit.get(key) or "") for key in ("title", "snippet", "url")
        ).lower()
        if any(term in haystack for term in terms):
            relevant.append(hit)
    return relevant


def _bing_html_search(query: str, max_results: int = 8) -> List[Dict[str, str]]:
    """Free Bing HTML fallback (no key) when DDG/Brave are dead."""
    global _BING_CONSECUTIVE_FAILURES
    if _BING_CONSECUTIVE_FAILURES >= 3:
        return []
    try:
        resp = httpx.get(
            "https://www.bing.com/search",
            params={"q": query, "setlang": "pt-BR", "cc": "BR"},
            headers={"User-Agent": "Mozilla/5.0 (compatible; ServiceAppBot/0.1)"},
            timeout=6.0, follow_redirects=True,
        )
        resp.raise_for_status()
    except Exception:
        _BING_CONSECUTIVE_FAILURES += 1
        return []
    results: List[Dict[str, str]] = []
    for block in re.findall(r'<li class="b_algo".*?</li>', resp.text, re.DOTALL):
        m = re.search(r'<h2[^>]*>\s*<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', block, re.DOTALL)
        if not m:
            continue
        url = html_lib.unescape(m.group(1))
        title = html_lib.unescape(re.sub(r"<[^>]+>", "", m.group(2))).strip()
        snip_m = re.search(r"<p[^>]*>(.*?)</p>", block, re.DOTALL)
        snippet = html_lib.unescape(re.sub(r"<[^>]+>", "", snip_m.group(1))).strip() if snip_m else ""
        if url.startswith("http"):
            results.append({"url": url, "title": title, "snippet": snippet, "post_date": ""})
        if len(results) >= max_results:
            break
    results = _filter_relevant_hits(query, results)
    if results:
        _BING_CONSECUTIVE_FAILURES = 0
    else:
        _BING_CONSECUTIVE_FAILURES += 1
    return results


def _ddg_html_search(query: str, max_results: int = 8) -> List[Dict[str, str]]:
    """
    100% darmowe wyszukiwanie publicznych wyników bez płatnych API (DuckDuckGo HTML endpoint).
    Circuit-broken after 3 consecutive empty/blocked answers per run and
    falls back to free Bing HTML, so a blocked DDG cannot stall a run
    query after query (runs 90/91).
    """
    global _DDG_CONSECUTIVE_FAILURES
    if _DDG_CONSECUTIVE_FAILURES >= 3:
        return _bing_html_search(query, max_results=max_results)
    try:
        resp = httpx.post(
            "https://html.duckduckgo.com/html/",
            data={"q": query, "kl": "br-pt"},
            headers={"User-Agent": "Mozilla/5.0 (compatible; ServiceAppBot/0.1)"},
            timeout=6.0,
            follow_redirects=True,
        )
        resp.raise_for_status()
    except Exception:
        _DDG_CONSECUTIVE_FAILURES += 1
        return _bing_html_search(query, max_results=max_results)

    results: List[Dict[str, str]] = []
    # Parsowanie linków wyników i tytułów
    pattern = re.compile(
        r'<a[^>]+class="result__a"[^>]+href="([^"]+)"[^>]*>(.*?)</a>.*?'
        r'<a[^>]+class="result__snippet"[^>]*>(.*?)</a>',
        re.DOTALL,
    )
    for href, raw_title, raw_snippet in pattern.findall(resp.text):
        url = href
        if "uddg=" in href:
            m = re.search(r"uddg=([^&]+)", href)
            if m:
                url = unquote(m.group(1))
        title = html_lib.unescape(re.sub(r"<[^>]+>", "", raw_title)).strip()
        snippet = html_lib.unescape(re.sub(r"<[^>]+>", "", raw_snippet)).strip()
        if url.startswith("http"):
            results.append({"url": url, "title": title, "snippet": snippet, "post_date": ""})
        if len(results) >= max_results:
            break
    results = _filter_relevant_hits(query, results)
    if results:
        _DDG_CONSECUTIVE_FAILURES = 0
        return results
    _DDG_CONSECUTIVE_FAILURES += 1
    return _bing_html_search(query, max_results=max_results)


def discover_providers_free_web(
    db: Database,
    profession_slug: str,
    neighborhood: str = "",
    max_results: int = 8,
) -> Dict[str, Any]:
    """
    100% darmowe wyszukiwanie nowych usługodawców w aktywnym regionie (bez Google Places API, bez Apify):
    1. Szuka publicznych stron firm w danej dzielnicy SP.
    2. Odwiedza stronę firmy i pobiera publiczny e-mail (mailto: / tekst).
    3. Zapisuje do `providers` z has_serviceapp=0 (gotowe do akwizycji).
    """
    if profession_slug not in PROFESSIONS:
        raise ValueError(f"Unsupported profession: {profession_slug}")

    prof = PROFESSIONS[profession_slug]
    neighborhood = neighborhood or next(iter(REGION_NEIGHBORHOODS))
    query = f'"{prof.label_pt}" "{neighborhood}" "{ACTIVE_REGION.main_city}" contato'
    hits = _ddg_html_search(query, max_results=max_results)

    lat, lng = REGION_NEIGHBORHOODS.get(neighborhood, REGION_NEIGHBORHOODS["Centro"])
    saved: List[Dict[str, Any]] = []
    skipped_no_email = 0

    for hit in hits:
        email = extract_public_email_from_html(hit["snippet"]) or fetch_public_email_from_website(hit["url"])
        if not email:
            skipped_no_email += 1
            continue

        if check_suppression(db, email):
            skipped_no_email += 1
            continue
        pid_hash = hashlib.sha256(f"freeweb|{email}".encode("utf-8")).hexdigest()[:10]
        record = {
            "provider_id": f"prov_web_{pid_hash}",
            "name": hit["title"][:80] or f"{prof.label_pt} {neighborhood}",
            "email": email,
            "phone": "",
            "service_category": profession_slug,
            "city": ACTIVE_REGION.main_city,
            "neighborhood": neighborhood,
            "lat": lat,
            "lng": lng,
            "languages": ["pt"],
            "has_serviceapp": False,
            "source": "free_web_crawler",
        }
        db.upsert_provider(record)
        saved.append(record)

    return {
        "status": "ok",
        "query": query,
        "pages_checked": len(hits),
        "saved_with_email": len(saved),
        "skipped_no_email": skipped_no_email,
        "providers": [{"name": p["name"], "email": p["email"]} for p in saved],
    }


def discover_providers_gemini_saopaulo(
    db: Database,
    profession_slug: str,
    neighborhood: str = "",
    max_results: int = 5,
    city: str = "",
) -> List[Dict[str, Any]]:
    """
    KROK 2 ze specyfikacji: automatycznie wyszukuje NOWYCH, prawdziwych usługodawców
    w danej dzielnicy aktywnego regionu przez Gemini Google Search + wyciąga ich publiczny e-mail
    (ze strony www / Google Business / katalogów) i zapisuje do `providers` z has_serviceapp=0.
    """
    if profession_slug not in PROFESSIONS or not settings.gemini_api_key or not settings.enable_gemini_discovery:
        return []

    prof = PROFESSIONS[profession_slug]
    area_city = find_service_area_city(city) or city.strip() or ACTIVE_REGION.main_city
    if area_city not in REGION_CITIES:
        raise ValueError(f"Unsupported service-area city: {city}")
    bairro = neighborhood.strip() if neighborhood and neighborhood.lower() != ACTIVE_REGION.main_city.lower() else ""
    search_location = f"{bairro}, {area_city}" if bairro else area_city
    prompt = (
        f"Use Google Search to find up to {max_results} REAL local businesses or independent service providers "
        f"for '{prof.label_pt}' ({profession_slug}) in {search_location}, Brazil. "
        f"Look for businesses and independent providers that have a public website or a publicly listed email address. "
        "Personal mailboxes (e.g. gmail.com, hotmail.com, outlook.com) are welcome and must NOT be rejected — "
        "small providers usually use them. "
        f"Do NOT invent fake emails — only include an email if it is publicly listed, or leave email empty and include their real website URL. "
        f"Return ONLY a JSON array: "
        f'[{{"name": "business name", "email": "public email or empty string", "website": "https://...", "phone": "+55 {ACTIVE_REGION.phone_area_code} ...", "neighborhood": "bairro in {ACTIVE_REGION.abbreviation}"}}].'
    )

    try:
        from google import genai

        client = genai.Client(api_key=settings.gemini_api_key)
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
        print(f"[discover_providers_gemini_saopaulo:{profession_slug}] Gemini error: {exc}")
        return []

    match = re.search(r"\[.*\]", raw_text, re.DOTALL)
    if not match:
        return []
    try:
        items = json.loads(match.group(0))
    except Exception:
        return []
    if not isinstance(items, list):
        return []

    saved: List[Dict[str, Any]] = []
    for item in items[:max_results]:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        website = str(item.get("website") or "").strip()
        raw_email = str(item.get("email") or "").strip().lower()
        email = extract_public_email_from_html(raw_email) if raw_email else None
        if not email and website.startswith("http"):
            email = fetch_public_email_from_website(website, timeout=4.0)
        if not email:
            continue
        if check_suppression(db, email):
            continue

        item_bairro = str(item.get("neighborhood") or bairro or "Centro").strip()
        if area_city == ACTIVE_REGION.main_city:
            lat, lng = REGION_NEIGHBORHOODS.get(
                item_bairro,
                REGION_NEIGHBORHOODS["Centro"],
            )
        else:
            lat, lng = REGION_CITIES[area_city]
        pid_hash = hashlib.sha256(f"gemini_{ACTIVE_REGION.key}|{email}".encode("utf-8")).hexdigest()[:10]
        record = {
            "provider_id": f"prov_{ACTIVE_REGION.abbreviation.lower()}_{pid_hash}",
            "name": name[:80] or f"{prof.label_pt} {item_bairro}",
            "email": email,
            "phone": str(item.get("phone") or "")[:30],
            "service_category": profession_slug,
            "city": area_city,
            "neighborhood": item_bairro,
            "lat": lat,
            "lng": lng,
            "languages": ["pt"],
            "has_serviceapp": False,
            "source": "gemini_google_discovery",
        }
        db.upsert_provider(record)
        saved.append(record)

    return saved


# ---------------------------------------------------------------------------
# On-demand provider search for a lead with no database match.
#
# Flow: build a small, bounded set of web queries around the lead (company
# sites, service catalogues, Facebook pages, neighbouring municipalities),
# run them through Brave (API key or free HTML) and DuckDuckGo HTML
# otherwise, extract a publicly listed e-mail (personal mailboxes of small
# providers are welcome), verify the domain can receive mail (MX, with the
# RFC 5321 implicit-MX A-record fallback), save the provider to the database
# so the next lead reuses it, and let the pipeline re-match and send through
# the normal verifier/sender (daily limits and DRY_RUN still apply).
# ---------------------------------------------------------------------------

_MX_CACHE: Dict[str, bool] = {}
_PROVIDER_CATALOG_SITES = (
    "getninjas.com.br",
    "habitissimo.com.br",
    "cronoshare.com.br",
    "profissionais.com.br",
)
MAX_PROVIDER_WEBSITE_FETCHES_PER_LEAD = 10


def _dns_records(domain: str, record_type: str) -> Optional[List[Dict[str, Any]]]:
    """DNS-over-HTTPS lookup; None means the lookup itself failed."""
    try:
        resp = httpx.get(
            "https://cloudflare-dns.com/dns-query",
            params={"name": domain, "type": record_type},
            headers={"Accept": "application/dns-json"},
            timeout=5.0,
        )
        if resp.status_code != 200:
            return None
        payload = resp.json()
        if payload.get("Status") == 3:  # NXDOMAIN: definitively no mail
            return []
        return payload.get("Answer") or []
    except Exception:
        return None


def verify_email_mx(email: str) -> bool:
    """True when the address is well-formed and its domain accepts mail.

    A definitive "no MX and no A record" rejects the address. A failed DNS
    lookup (network error) fails open so a DNS outage cannot stop lead
    delivery; the address was still publicly listed by the provider.
    """
    clean = (email or "").strip().lower()
    if not EMAIL_REGEX.fullmatch(clean):
        return False
    domain = clean.split("@")[-1]
    if any(bad in domain for bad in IGNORED_EMAIL_DOMAINS):
        return False
    if domain in _MX_CACHE:
        return _MX_CACHE[domain]
    mx = _dns_records(domain, "MX")
    if mx:
        result = True
    elif mx is None:
        result = True  # lookup failed: fail open
    else:
        a_records = _dns_records(domain, "A")
        result = True if a_records is None else bool(a_records)
    _MX_CACHE[domain] = result
    return result


_BRAVE_HTML_CONSECUTIVE_FAILURES = 0


def _parse_brave_html_results(page: str, max_results: int = 8) -> List[Dict[str, str]]:
    """Parse Brave Search HTML result blocks (data-type="web").

    Verified live 24 Dec 2026 without any API key: site:facebook.com/groups
    intent queries return real group posts and provider queries return local
    businesses. The visible <cite> carries the result URL.
    """
    hits: List[Dict[str, str]] = []
    seen = set()
    for block in page.split('data-type="web"')[1:]:
        block = block[:6000]
        title_m = re.search(r'class="title[^"]*" title="([^"]+)"', block)
        cite_m = re.search(r"<cite[^>]*>(.*?)</cite>", block, re.DOTALL)
        if not title_m or not cite_m:
            continue
        title = html_lib.unescape(title_m.group(1)).strip()
        cite = html_lib.unescape(re.sub(r"<[^>]+>", "", cite_m.group(1)))
        cite = cite.replace(" ", "").replace("›", "/").strip("/")
        if not title or not cite or "." not in cite:
            continue
        url = cite if cite.startswith("http") else "https://" + cite
        if "brave.com" in url or url in seen:
            continue
        seen.add(url)
        snip_m = re.search(
            r'class="[^"]*(?:snippet-description|generic-snippet|description)[^"]*"[^>]*>(.*?)</div>',
            block, re.DOTALL,
        )
        snippet = ""
        if snip_m:
            snippet = html_lib.unescape(
                re.sub(r"<[^>]+>", " ", snip_m.group(1))
            ).strip()
        date_m = re.search(
            r"\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]* \d{1,2}, \d{4}\b"
            r"|\b\d+ (?:days?|hours?|weeks?) ago\b|\bhá \d+ (?:dias?|horas?|semanas?)\b",
            snippet, re.IGNORECASE,
        )
        hits.append({
            "url": url, "title": title, "snippet": snippet,
            "post_date": date_m.group(0) if date_m else "",
        })
        if len(hits) >= max_results:
            break
    return hits


def _brave_html_search(query: str, max_results: int = 8) -> List[Dict[str, str]]:
    """Free Brave Search HTML (no API key, no paid credits).

Circuit-broken only on real failures: fatal HTTP statuses, transport
    errors, or a block/captcha page. An HTTP 200 that simply returns no
    (relevant) hits is a healthy answer, NOT a failure — counting it as
    one disabled BraveHTML for the whole run after 3 narrow queries
    (24 Dec 2026 production runs, São Paulo 0 offers). Every answer logs
    its HTTP status so a blocked Actions IP is visible in the run log.
    Relevance-filtered like Bing/DDG.
    """
    global _BRAVE_HTML_CONSECUTIVE_FAILURES
    if _BRAVE_HTML_CONSECUTIVE_FAILURES >= 3 or search_backend_disabled("BraveHTML"):
        return []
    clean_query = re.sub(r"\s*after:\d{4}-\d{2}-\d{2}\b", "", query)
    try:
        resp = httpx.get(
            "https://search.brave.com/search",
            params={"q": clean_query, "source": "web", "country": "BR", "search_lang": "pt"},
            headers={
                "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/126 Safari/537.36",
                "Accept-Language": "pt-BR,pt;q=0.9",
            },
            timeout=10.0, follow_redirects=True,
        )
        if resp.status_code in SEARCH_BACKEND_FATAL_STATUSES:
            print(f"[brave-html] status={resp.status_code} fatal, disabling BraveHTML for this run")
            disable_search_backend("BraveHTML")
            _BRAVE_HTML_CONSECUTIVE_FAILURES += 1
            return []
        resp.raise_for_status()
    except Exception as exc:
        status = getattr(getattr(exc, "response", None), "status_code", None)
        print(f"[brave-html] status={status} error={type(exc).__name__}: {exc}")
        _BRAVE_HTML_CONSECUTIVE_FAILURES += 1
        return []
    page = resp.text or ""
    lowered = page.lower()
    # Specific block phrases only: a normal Brave page's scripts contain
    # generic words like "captcha"/"blocked" (verified live 24 Dec 2026).
    if any(marker in lowered for marker in (
        "unusual traffic", "verify you are human", "are you a robot",
        "complete the captcha", "solve the captcha",
    )) and 'data-type="web"' not in page:
        print(f"[brave-html] status={resp.status_code} block/captcha page, counting as failure")
        _BRAVE_HTML_CONSECUTIVE_FAILURES += 1
        if _BRAVE_HTML_CONSECUTIVE_FAILURES >= 3:
            disable_search_backend("BraveHTML")
        return []
    raw_hits = _parse_brave_html_results(page, max_results)
    hits = _filter_relevant_hits(query, raw_hits)
    print(
        f"[brave-html] status={resp.status_code} raw={len(raw_hits)} "
        f"kept={len(hits)} query={clean_query[:80]!r}"
    )
    # HTTP 200 = backend healthy, even with zero relevant hits.
    _BRAVE_HTML_CONSECUTIVE_FAILURES = 0
    return hits


def _google_news_rss_search(query: str, max_results: int = 20) -> List[Dict[str, str]]:
    """Free Google News RSS search (no key). Unlike Bing/DDG HTML from
    Actions IPs, site:facebook.com queries here return real Brazilian
    posts, whose titles often carry a public provider e-mail."""
    import xml.etree.ElementTree as ET
    from urllib.parse import quote as _quote

    rss_query = re.sub(r"\s*after:\d{4}-\d{2}-\d{2}\b", "", query)
    url = (
        "https://news.google.com/rss/search?q=" + _quote(rss_query)
        + "&hl=pt-BR&gl=BR&ceid=BR:pt-419"
    )
    try:
        resp = httpx.get(
            url, headers={"User-Agent": "ServiceAppLeadAgent/0.2"},
            timeout=6.0, follow_redirects=True,
        )
        resp.raise_for_status()
        root = ET.fromstring(resp.text)
    except Exception:
        return []
    hits: List[Dict[str, str]] = []
    for item in root.findall(".//item"):
        title = html_lib.unescape(
            re.sub(r"<[^>]+>", " ", item.findtext("title", default=""))
        ).strip()
        link = (item.findtext("link", default="") or "").strip()
        if title and link:
            hits.append({"url": link, "title": title, "snippet": "", "post_date": ""})
        if len(hits) >= max_results:
            break
    return _filter_relevant_hits(query, hits)


def _search_provider_web(query: str, max_results: int = 8) -> List[Dict[str, str]]:
    """One bounded web search: Brave API, else free Brave HTML, else DDG.

    A dead backend is circuit-broken for the rest of the run and the
    search falls back to free DuckDuckGo / Google News RSS;
    personal provider mailboxes are kept (see IGNORED_EMAIL_DOMAINS).
    """
    if settings.brave_search_api_key and not search_backend_disabled("Brave"):
        try:
            resp = httpx.get(
                "https://api.search.brave.com/res/v1/web/search",
                params={"q": query, "count": max_results, "country": "BR"},
                headers={
                    "Accept": "application/json",
                    "X-Subscription-Token": settings.brave_search_api_key,
                },
                timeout=10.0,
            )
            if resp.status_code in SEARCH_BACKEND_FATAL_STATUSES:
                disable_search_backend("Brave")
            if resp.status_code == 200:
                return [
                    {
                        "url": str(item.get("url") or ""),
                        "title": str(item.get("title") or ""),
                        "snippet": str(item.get("description") or ""),
                    }
                    for item in resp.json().get("web", {}).get("results", [])
                    if isinstance(item, dict)
                ]
        except Exception:
            pass
    hits = _brave_html_search(query, max_results=max_results)
    if hits:
        return hits
    hits = _ddg_html_search(query, max_results=max_results)
    if hits:
        return hits
    return _google_news_rss_search(query, max_results=max_results * 3)


def _neighbouring_cities(lead: Dict[str, Any], limit: int = 2) -> List[str]:
    lat = float(lead.get("lat") or ACTIVE_REGION.center[0])
    lng = float(lead.get("lng") or ACTIVE_REGION.center[1])

    def distance(coords: Any) -> float:
        return math.hypot(lat - coords[0], lng - coords[1])

    return [
        city for city, _ in sorted(
            REGION_CITIES.items(), key=lambda item: distance(item[1]),
        )
        if city != lead.get("city")
    ][:limit]


def _provider_search_queries(lead: Dict[str, Any]) -> List[str]:
    prof = PROFESSIONS[lead["service_category"]]
    label = prof.label_pt.split("/")[0].strip().lower()
    keyword = prof.keywords_pt[0] if prof.keywords_pt else label
    city = str(lead.get("city") or ACTIVE_REGION.main_city)
    neighborhood = str(lead.get("neighborhood") or "").strip()
    place = f"{neighborhood} {city}".strip()
    catalogs = " OR ".join(f"site:{site}" for site in _PROVIDER_CATALOG_SITES)
    queries = [
        f'"{label}" {place} contato email',
        f'"{keyword}" {city} orçamento contato whatsapp',
        f'({catalogs}) "{label}" {city}',
        f'site:facebook.com "{label}" {city} contato',
        f'"{label}" perto de {place} atendimento contato',
    ]
    queries.extend(
        f'"{label}" {neighbour} contato email'
        for neighbour in _neighbouring_cities(lead)
    )
    return queries


def discover_providers_for_lead(
    db: Database,
    lead: Dict[str, Any],
    max_queries: Optional[int] = None,
    target: Optional[int] = None,
) -> Dict[str, Any]:
    """Search the internet for providers near a lead and save them to the DB.

    Bounded by `max_queries` searches for this lead (default from settings)
    and stops as soon as `target` new providers with an MX-verified e-mail
    are saved. Returns diagnostics plus the saved provider records; sending
    is left to the pipeline's verifier/sender so daily limits and DRY_RUN
    are preserved.
    """
    result: Dict[str, Any] = {
        "lead_id": lead.get("lead_id", ""),
        "queries_used": 0,
        "candidates_checked": 0,
        "website_fetches": 0,
        "saved": [],
        "skipped_no_email": 0,
        "skipped_mx": 0,
        "skipped_existing": 0,
        "skipped_unsubscribed": 0,
        "skipped_suppressed": 0,
        "crm_candidates": 0,
        "crm_saved": 0,
        "crm_suppression_synced": 0,
    }
    if lead.get("service_category") not in PROFESSIONS:
        return result
    budget = max(0, int(
        settings.provider_search_max_queries_per_lead if max_queries is None else max_queries
    ))
    wanted = max(1, int(settings.max_providers_per_lead if target is None else target))
    city = find_service_area_city(str(lead.get("city") or "")) or ACTIVE_REGION.main_city
    neighborhood = str(lead.get("neighborhood") or "").strip()
    if lead.get("lat") and lead.get("lng"):
        lat, lng = float(lead["lat"]), float(lead["lng"])
    elif city == ACTIVE_REGION.main_city and neighborhood in REGION_NEIGHBORHOODS:
        lat, lng = REGION_NEIGHBORHOODS[neighborhood]
    else:
        lat, lng = REGION_CITIES[city]

    seen_emails: set[str] = set()

    def save_candidate(
        name: str,
        email: Optional[str],
        phone: str = "",
        source: str = "on_demand_web_search",
        record_city: str = "",
        record_lat: Optional[float] = None,
        record_lng: Optional[float] = None,
    ) -> bool:
        if not email:
            result["skipped_no_email"] += 1
            return False
        email = email.strip().lower()
        if email in seen_emails:
            return False
        seen_emails.add(email)
        if db.fetch_one("SELECT provider_id FROM providers WHERE LOWER(email) = ?", (email,)):
            result["skipped_existing"] += 1
            return False
        if db.fetch_one("SELECT email FROM unsubscribed WHERE email = ?", (email,)):
            result["skipped_unsubscribed"] += 1
            return False
        if check_suppression(db, email):
            # Hard bounce / mailbox full / complained / pauza po soft
            # bounce: nie zapisujemy i nie wysyłamy, także on-demand.
            result["skipped_suppressed"] += 1
            return False
        if not verify_email_mx(email):
            result["skipped_mx"] += 1
            return False
        pid_hash = hashlib.sha256(f"ondemand|{email}".encode("utf-8")).hexdigest()[:10]
        record = {
            "provider_id": f"prov_web_{pid_hash}",
            "name": (name or PROFESSIONS[lead["service_category"]].label_pt)[:80],
            "email": email,
            "phone": phone[:30],
            "service_category": lead["service_category"],
            "city": record_city or city,
            "neighborhood": neighborhood if not record_city else "",
            "lat": lat if record_lat is None else record_lat,
            "lng": lng if record_lng is None else record_lng,
            "languages": ["pt"],
            "has_serviceapp": False,
            "source": source,
        }
        db.upsert_provider(record)
        result["saved"].append(record)
        return True

    for query in _provider_search_queries(lead):
        if result["queries_used"] >= budget or len(result["saved"]) >= wanted:
            break
        result["queries_used"] += 1
        for hit in _search_provider_web(query):
            if len(result["saved"]) >= wanted:
                break
            result["candidates_checked"] += 1
            email = extract_public_email_from_html(
                f"{hit.get('title') or ''} {hit.get('snippet') or ''}"
            )
            if not email and hit.get("url", "").startswith("http"):
                if result["website_fetches"] >= MAX_PROVIDER_WEBSITE_FETCHES_PER_LEAD:
                    result["skipped_no_email"] += 1
                    continue
                result["website_fetches"] += 1
                email = fetch_public_email_from_website(hit["url"], timeout=4.0)
            save_candidate(str(hit.get("title") or "").strip(), email)

    # CRM company-pool fallback (São Paulo only, 7 categories): the
    # company agent's Dataverse companies, read-only, when web search
    # found nobody (Brave blocks Actions IPs). Same save_candidate
    # gates as web hits: existing/unsubscribed/suppressed/MX checks,
    # max-3 target, then normal verifier/sender caps downstream.
    if (
        len(result["saved"]) < wanted
        and ACTIVE_REGION.key == "sao_paulo"
        and settings.enable_crm_provider_fallback
    ):
        crm_candidates, crm_suppressed = fetch_crm_candidates(
            lead["service_category"]
        )
        for suppressed_email in crm_suppressed:
            if record_suppression(
                db, suppressed_email, "crm_company_agent_suppressed",
                source="crm_company_agent",
            ):
                result["crm_suppression_synced"] += 1
        result["crm_candidates"] = len(crm_candidates)
        for candidate in crm_candidates:
            if len(result["saved"]) >= wanted:
                break
            result["candidates_checked"] += 1
            crm_city = find_service_area_city(candidate.get("city") or "")
            if crm_city and crm_city in REGION_CITIES:
                c_lat, c_lng = REGION_CITIES[crm_city]
            else:
                crm_city, c_lat, c_lng = city, lat, lng
            if save_candidate(
                candidate.get("name") or "",
                candidate.get("email"),
                phone=candidate.get("phone") or "",
                source="crm_company_agent",
                record_city=crm_city,
                record_lat=c_lat,
                record_lng=c_lng,
            ):
                result["crm_saved"] += 1

    # Gemini Google Search as one more bounded source when still short.
    if (
        len(result["saved"]) < wanted
        and result["queries_used"] < budget
        and settings.gemini_api_key
        and settings.enable_gemini_discovery
    ):
        result["queries_used"] += 1
        before = {
            row["email"] for row in db.fetch_all("SELECT email FROM providers")
        }
        gemini_saved = discover_providers_gemini_saopaulo(
            db, lead["service_category"], neighborhood, max_results=wanted, city=city,
        )
        for record in gemini_saved:
            if record["email"] in before or record["email"] in seen_emails:
                continue
            seen_emails.add(record["email"])
            if check_suppression(db, record["email"]):
                db.execute("DELETE FROM providers WHERE email = ?", (record["email"],))
                result["skipped_suppressed"] += 1
            elif verify_email_mx(record["email"]):
                result["saved"].append(record)
            else:
                # Gemini path already saved it; remove MX-invalid provider so
                # it is never mailed.
                db.execute("DELETE FROM providers WHERE email = ?", (record["email"],))
                result["skipped_mx"] += 1
    return result
