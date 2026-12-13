from __future__ import annotations

import json
import math
from typing import Any, Dict, List

from app.config import ACTIVE_REGION, REGION_CITIES, settings
from app.database import Database


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    r = 6371.0
    dlat = math.radians(lat2 - lat1)
    dlng = math.radians(lng2 - lng1)
    a = (
        math.sin(dlat / 2) ** 2
        + math.cos(math.radians(lat1))
        * math.cos(math.radians(lat2))
        * math.sin(dlng / 2) ** 2
    )
    return round(2 * r * math.asin(math.sqrt(a)), 1)


def match_providers_for_lead(
    db: Database,
    lead: Dict[str, Any],
    max_providers: int = None,
    max_distance_km: float = None,
) -> List[Dict[str, Any]]:
    """
    Moduł 3: MATCHER
    1. service_category MUSI się zgadzać (1:1).
    2. Usługodawca z tego samego miasta albo sąsiedniego miasta z listy
       regionu +50 km, w promieniu max_distance_km (domyślnie 25 km).
    3. Priorytet języka: najpierw usługodawcy znający język klienta (np. en/pl), potem lokalny (pt).
    4. Strategia akwizycji: najpierw nowi usługodawcy (has_serviceapp=0), potem bliżsi geograficznie.
    5. Max 3 usługodawców na 1 lead.
    """
    limit = max_providers or settings.max_providers_per_lead
    radius = max_distance_km or settings.max_distance_km

    # Neighbouring municipalities from the SP+50 km list are eligible too;
    # the haversine radius below is the real geographic gate, so a provider
    # in Osasco can serve a lead in São Paulo (and vice versa).
    area_cities = {city.casefold() for city in REGION_CITIES}
    area_cities.add(str(lead["city"]).casefold())
    # Wypisani i adresy na suppression list (hard bounce, mailbox full,
    # complained, pauza po soft bounce) nie zajmują miejsc w limicie
    # 3 usługodawców na lead — slot dostaje kolejny usługodawca.
    candidates = [
        prov for prov in db.fetch_all(
            """
            SELECT * FROM providers
            WHERE LOWER(service_category) = LOWER(?)
              AND LOWER(email) NOT IN (SELECT LOWER(email) FROM unsubscribed)
              AND LOWER(email) NOT IN (
                  SELECT email FROM email_suppressions
                  WHERE permanent = 1
                     OR (paused_until IS NOT NULL AND substr(replace(paused_until, 'T', ' '), 1, 19) > datetime('now'))
              )
            """,
            (lead["service_category"],),
        )
        if str(prov.get("city") or "").casefold() in area_cities
    ]

    lead_lat = float(lead.get("lat") or ACTIVE_REGION.center[0])
    lead_lng = float(lead.get("lng") or ACTIVE_REGION.center[1])
    lead_lang = (lead.get("language") or "pt").lower()

    scored: List[Dict[str, Any]] = []
    for prov in candidates:
        dist = haversine_km(lead_lat, lead_lng, float(prov["lat"]), float(prov["lng"]))
        if dist > radius:
            continue

        try:
            langs = [str(l).lower() for l in json.loads(prov.get("languages") or '["pt"]')]
        except Exception:
            langs = ["pt"]

        exact_lang = lead_lang in langs
        local_lang = "pt" in langs
        if not exact_lang and not local_lang:
            continue

        # Sort key:
        # 1. exact language match first (0 before 1)
        # 2. new providers without ServiceApp first (0 before 1) — główny cel akwizycji
        # 3. closest distance in km
        sort_key = (
            0 if exact_lang else 1,
            0 if not prov["has_serviceapp"] else 1,
            0 if str(prov.get("city") or "").casefold() == str(lead["city"]).casefold() else 1,
            dist,
        )
        enriched = dict(prov)
        enriched["distance_km"] = dist
        enriched["languages_list"] = langs
        enriched["_sort_key"] = sort_key
        scored.append(enriched)

    scored.sort(key=lambda x: x["_sort_key"])
    result = []
    for item in scored[:limit]:
        item.pop("_sort_key", None)
        result.append(item)
    return result
