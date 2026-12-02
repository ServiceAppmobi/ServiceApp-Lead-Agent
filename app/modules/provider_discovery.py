from __future__ import annotations

import hashlib
import html as html_lib
import re
from typing import Any, Dict, List, Optional
from urllib.parse import unquote, urljoin

import httpx

from app.config import PROFESSIONS, SAO_PAULO_NEIGHBORHOODS
from app.database import Database

EMAIL_REGEX = re.compile(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}")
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


def _ddg_html_search(query: str, max_results: int = 8) -> List[Dict[str, str]]:
    """
    100% darmowe wyszukiwanie publicznych wyników bez płatnych API (DuckDuckGo HTML endpoint).
    """
    try:
        resp = httpx.post(
            "https://html.duckduckgo.com/html/",
            data={"q": query, "kl": "br-pt"},
            headers={"User-Agent": "Mozilla/5.0 (compatible; ServiceAppBot/0.1)"},
            timeout=10.0,
            follow_redirects=True,
        )
        resp.raise_for_status()
    except Exception:
        return []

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
            results.append({"url": url, "title": title, "snippet": snippet})
        if len(results) >= max_results:
            break
    return results


def discover_providers_free_web(
    db: Database,
    profession_slug: str,
    neighborhood: str = "Pinheiros",
    max_results: int = 8,
) -> Dict[str, Any]:
    """
    100% darmowe wyszukiwanie nowych usługodawców w São Paulo (bez Google Places API, bez Apify):
    1. Szuka publicznych stron firm w danej dzielnicy SP.
    2. Odwiedza stronę firmy i pobiera publiczny e-mail (mailto: / tekst).
    3. Zapisuje do `providers` z has_serviceapp=0 (gotowe do akwizycji).
    """
    if profession_slug not in PROFESSIONS:
        raise ValueError(f"Unsupported profession: {profession_slug}")

    prof = PROFESSIONS[profession_slug]
    query = f'"{prof.label_pt}" "{neighborhood}" "São Paulo" contato'
    hits = _ddg_html_search(query, max_results=max_results)

    lat, lng = SAO_PAULO_NEIGHBORHOODS.get(neighborhood, SAO_PAULO_NEIGHBORHOODS["Centro"])
    saved: List[Dict[str, Any]] = []
    skipped_no_email = 0

    for hit in hits:
        email = extract_public_email_from_html(hit["snippet"]) or fetch_public_email_from_website(hit["url"])
        if not email:
            skipped_no_email += 1
            continue

        pid_hash = hashlib.sha256(f"freeweb|{email}".encode("utf-8")).hexdigest()[:10]
        record = {
            "provider_id": f"prov_web_{pid_hash}",
            "name": hit["title"][:80] or f"{prof.label_pt} {neighborhood}",
            "email": email,
            "phone": "",
            "service_category": profession_slug,
            "city": "São Paulo",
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
