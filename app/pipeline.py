from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from dataclasses import asdict
from typing import Any, Dict, List

from app.config import ACTIVE_REGION, MAX_DAILY_EMAILS_HARD_CAP, settings
from app.modules.area_expansion import apply_ring, expansion_rings, restore_base_area
from app.database import Database
from app.modules.cleaner import clean_unprocessed_posts
from app.modules.crawler import (
    CrawlStats,
    crawl_bing_news_rss_saopaulo,
    crawl_bluesky_saopaulo,
    crawl_demo_sao_paulo_batch,
    crawl_free_web_saopaulo,
    crawl_gemini_google_search_saopaulo,
    crawl_google_news_rss_saopaulo,
    crawl_public_reddit_saopaulo,
    crawl_public_web_requests,
    crawl_threads_saopaulo,
    seed_sao_paulo_providers,
)
from app.modules.matcher import match_providers_for_lead
from app.modules.provider_discovery import (
    discover_providers_for_lead,
    discover_providers_gemini_saopaulo,
)
from app.modules.email_verification import sync_resend_delivery_statuses
from app.modules import learning
from app.modules.sender import send_lead_email
from app.modules.twilio_notifier import send_twilio_alert
from app.modules.verifier import verify_lead, verify_provider_can_receive


def _run_cycle_once(
    db: Database,
    load_demo: bool = False,
    crawl_reddit: bool = False,
    crawl_free_web: bool = False,
    crawl_gemini_search: bool = False,
    crawl_google_news_rss: bool = False,
    crawl_bluesky: bool = False,
    crawl_threads: bool = False,
    crawl_public_web: bool = False,
    ensure_seed_providers: bool = True,
    deadline: float | None = None,
) -> Dict[str, Any]:
    """
    Uruchamia kompletny przepływ 5 modułów:
    [1. CRAWLER] -> [2. CLEANER / AI] -> [3. MATCHER] -> [4. VERIFIER] -> [5. SENDER]
    """
    summary: Dict[str, Any] = {
        "providers_seeded": 0,
        "providers_discovered": 0,
        "provider_search": [],
        "crawled_raw_posts": 0,
        "crawl_sources": {},
        "crawl_diagnostics": {},
        "leads_by_city": {},
        "cleaned_leads": 0,
        "approved_leads": 0,
        "rejected_leads": [],
        "emails_sent": [],
        "twilio_alerts": [],
        "skipped_providers": [],
        "emails_skipped_verification": 0,
        "resend_delivery_sync": {},
    }

    # Zanim wyślemy kolejne oferty: pobierz z Resend suppression listę i
    # statusy ostatnich wysyłek (bounce/complained/suppressed), żeby
    # złe adresy trafiły na suppression list przed kolejną wysyłką.
    # W DRY_RUN / bez klucza Resend to no-op.
    summary["resend_delivery_sync"] = sync_resend_delivery_statuses(db)

    if ensure_seed_providers and settings.dry_run and ACTIVE_REGION.key == "sao_paulo":
        existing_provs = db.fetch_one("SELECT COUNT(*) as cnt FROM providers")
        if not existing_provs or existing_provs["cnt"] == 0:
            summary["providers_seeded"] = seed_sao_paulo_providers(db)

    # 1. CRAWLER
    crawled_ids: List[str] = []
    source_stats: Dict[str, CrawlStats] = {}
    raw_sources: Dict[str, str] = {}
    if load_demo and ACTIVE_REGION.key == "sao_paulo":
        found = crawl_demo_sao_paulo_batch(db)
        crawled_ids.extend(found)
        summary["crawl_sources"]["Demo"] = len(found)
        demo_stats = CrawlStats(fetched=len(found), candidates=len(found),
                                inserted=len(found))
        source_stats["Demo"] = demo_stats
        raw_sources.update((raw_id, "Demo") for raw_id in found)
    crawler_plan = [
        (crawl_gemini_search, "Gemini Google Search", crawl_gemini_google_search_saopaulo),
        (crawl_google_news_rss, "Google News RSS", crawl_google_news_rss_saopaulo),
        (crawl_google_news_rss, "Bing News RSS", crawl_bing_news_rss_saopaulo),
        (crawl_bluesky, "Bluesky", crawl_bluesky_saopaulo),
        (crawl_threads, "Threads", crawl_threads_saopaulo),
        (crawl_reddit, "Reddit", crawl_public_reddit_saopaulo),
        (crawl_public_web, "Public web search", crawl_public_web_requests),
        (crawl_free_web, "Free Web", crawl_free_web_saopaulo),
    ]
    # Learning loop: kolejność wg wag yielda 28d (downweight zero-yield,
    # upweight konwertujących). Żadne źródło nie jest usuwane; co 4.
    # przebieg kolejność odwrócona (eksploracja >=25%).
    weights = learning.source_weights(db)
    enabled_sources = [source for enabled, source, _ in crawler_plan if enabled]
    ordered_sources, exploration = learning.order_sources(
        enabled_sources, weights, learning.run_index(db))
    summary["learning_source_order"] = ordered_sources
    summary["learning_exploration_run"] = exploration
    summary["learning_source_weights"] = weights
    print(f"[learning] source order={ordered_sources} weights={weights} "
          f"exploration={exploration}")
    rank = {source: i for i, source in enumerate(ordered_sources)}
    crawler_plan.sort(key=lambda item: rank.get(item[1], len(rank)))
    for enabled, source, crawler in crawler_plan:
        if not enabled:
            continue
        if source == "Free Web" and crawl_public_web:
            # Same backend and overlapping queries as Public web search;
            # running both doubles dead-backend query volume per ring.
            print("[pipeline] skipping Free Web: Public web search already covers it")
            summary["crawl_sources"][source] = 0
            continue
        if deadline is not None and time.monotonic() > deadline - 480:
            print(f"[pipeline] reserving last 8min for clean/send; skipping {source}")
            summary["crawl_sources"][source] = 0
            continue
        print(f"[pipeline] source start: {source}")
        stats = CrawlStats()
        source_stats[source] = stats
        found = crawler(db, stats=stats)
        crawled_ids.extend(found)
        summary["crawl_sources"][source] = len(found)
        raw_sources.update((raw_id, source) for raw_id in found)
    summary["crawled_raw_posts"] = len(crawled_ids)

    # 2. CLEANER / AI
    cleaned_leads = clean_unprocessed_posts(db, deadline=(deadline - 300 if deadline else None))
    summary["cleaned_leads"] = len(cleaned_leads)

    # Przetwarzamy wszystkie leady o statusie 'new'
    # Cap per cycle (newest first): unbounded pending + per-lead provider
    # search is what kept runs 90/91 from ever reaching the sender.
    pending_leads = db.fetch_all(
        "SELECT * FROM leads WHERE status = 'new' ORDER BY created_at DESC LIMIT 40"
    )

    for lead in pending_leads:
        if deadline is not None and time.monotonic() > deadline:
            print("[pipeline] time budget reached in lead loop; remaining leads next run")
            break
        city_counts = summary["leads_by_city"].setdefault(
            lead["city"], {"approved": 0, "rejected": 0},
        )
        stats = source_stats.get(raw_sources.get(lead["raw_post_id"], ""))
        # 4a. VERIFIER (poziom leada)
        ok_lead, reason = verify_lead(db, lead)
        if not ok_lead:
            db.execute(
                "UPDATE leads SET status = 'rejected', reject_reason = ? WHERE lead_id = ?",
                (reason, lead["lead_id"]),
            )
            summary["rejected_leads"].append(
                {
                    "lead_id": lead["lead_id"],
                    "category": lead["service_category"],
                    "city": lead["city"],
                    "reason": reason,
                    "detail": lead["service_detail"][:80],
                }
            )
            city_counts["rejected"] += 1
            if stats is not None:
                reason_key = reason.split(":", 1)[0]
                stats.lead_rejections[reason_key] = stats.lead_rejections.get(reason_key, 0) + 1
            continue

        db.execute("UPDATE leads SET status = 'ready_to_send' WHERE lead_id = ?", (lead["lead_id"],))
        summary["approved_leads"] += 1
        city_counts["approved"] += 1
        if stats is not None:
            stats.approved_leads += 1

        # 3. MATCHER (max 3 wysyłki na lead; pula kandydatów większa, żeby
        # pominięcie adresu przez weryfikację/limit dzienny nie marnowało
        # miejsca — slot dostaje kolejny usługodawca)
        matched = match_providers_for_lead(
            db, lead, max_providers=settings.max_providers_per_lead * 3
        )
        searched_on_demand = False
        if not matched and settings.enable_provider_web_search:
            searched_on_demand = True
            # No provider in the database near this lead: search the internet
            # (company sites, catalogues, search engines) around the lead,
            # MX-verify and save what we find, then match again. Sending
            # still goes through the verifier/sender below (1 mail/day per
            # provider, global daily cap, send hours, DRY_RUN).
            search = discover_providers_for_lead(db, lead)
            summary["provider_search"].append(
                {**search, "saved": [p["provider_id"] for p in search["saved"]]}
            )
            summary["providers_discovered"] += len(search["saved"])
            if search["saved"]:
                matched = match_providers_for_lead(
                    db, lead, max_providers=settings.max_providers_per_lead * 3
                )
        if not searched_on_demand and len(matched) < settings.max_providers_per_lead and settings.gemini_api_key and settings.enable_gemini_discovery:
            newly_found = discover_providers_gemini_saopaulo(
                db,
                lead["service_category"],
                lead.get("neighborhood") or "",
                city=lead["city"],
            )
            summary["providers_discovered"] += len(newly_found)
            if newly_found:
                matched = match_providers_for_lead(
                    db, lead, max_providers=settings.max_providers_per_lead * 3
                )
        sent_for_lead = 0

        for prov in matched:
            if sent_for_lead >= settings.max_providers_per_lead:
                break
            # 4b. VERIFIER (poziom usługodawcy: wypisani, weryfikacja
            # adresu/suppression, limit 1/dzień, okno czasowe)
            ok_prov, prov_reason = verify_provider_can_receive(db, prov, lead_id=lead["lead_id"])
            if not ok_prov:
                summary["skipped_providers"].append(
                    {
                        "lead_id": lead["lead_id"],
                        "provider_id": prov["provider_id"],
                        "reason": prov_reason,
                    }
                )
                if prov_reason.startswith("email_verification:"):
                    summary["emails_skipped_verification"] += 1
                if prov_reason in (
                    "global_daily_limit_reached",
                ) or prov_reason.startswith(
                    ("outside_local_send_window", "learning_reputation_pause")
                ):
                    break
                continue

            # 5. SENDER (Mail 1 - Dzień 0 + opcjonalny SMS/WhatsApp Twilio)
            sent = send_lead_email(
                db=db,
                lead=lead,
                provider=prov,
                distance_km=prov["distance_km"],
                step=1,
            )
            if sent.get("skipped"):
                summary["skipped_providers"].append(
                    {
                        "lead_id": lead["lead_id"],
                        "provider_id": prov["provider_id"],
                        "reason": f"email_verification:{sent.get('skip_reason', '')}",
                    }
                )
                summary["emails_skipped_verification"] += 1
                continue
            summary["emails_sent"].append(sent)
            if prov.get("phone"):
                alert = send_twilio_alert(prov["phone"], lead, prov["distance_km"], channel="sms")
                summary["twilio_alerts"].append(alert)
            sent_for_lead += 1

        if sent_for_lead > 0:
            db.execute("UPDATE leads SET status = 'sent' WHERE lead_id = ?", (lead["lead_id"],))
            if stats is not None:
                stats.offers_sent += sent_for_lead

    summary["crawl_diagnostics"] = {
        source: asdict(stats) for source, stats in source_stats.items()
    }
    # Learning loop: persystuj yield/baseline/adaptacje w bazie stanu
    # (actions/cache), dziennik adaptacji z powodem i liczbami.
    try:
        summary["learning"] = learning.record_run(
            db, summary, region=ACTIVE_REGION.key, dry_run=settings.dry_run)
    except Exception as exc:  # learning nigdy nie blokuje wysyłki ofert
        print(f"[learning] record_run failed: {type(exc).__name__}: {exc}")
        summary["learning"] = {"error": f"{type(exc).__name__}: {exc}"}
    return summary


def _emails_sent_last_24h(db: Database) -> int:
    day_ago = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
    row = db.fetch_one(
        "SELECT COUNT(*) as cnt FROM sent_emails WHERE sent_at >= ?", (day_ago,)
    )
    return int(row["cnt"]) if row else 0



AREA_EXPANSION_OBSERVATION_DAYS = 10
BRAZIL_TIMEZONE = timezone(timedelta(hours=-3))


def _area_expansion_policy(db: Database, daily_target: int, now: datetime | None = None) -> Dict[str, Any]:
    """Activate the 200 km ring only after 10 consecutive completed BRT days below target.

    The observation start is persisted per regional SQLite database, so the
    clock starts with this policy deployment rather than using old history.
    Only real Resend/SMTP sends count; dry-run records do not satisfy the target.
    """
    now = now or datetime.now(timezone.utc)
    local_today = now.astimezone(BRAZIL_TIMEZONE).date()
    db.execute(
        "CREATE TABLE IF NOT EXISTS area_expansion_policy ("
        "region TEXT PRIMARY KEY, monitoring_started_at TEXT NOT NULL, "
        "expanded_to_200km INTEGER NOT NULL DEFAULT 0)"
    )
    db.execute(
        "INSERT OR IGNORE INTO area_expansion_policy (region, monitoring_started_at) VALUES (?, ?)",
        (ACTIVE_REGION.key, now.isoformat()),
    )
    db.execute(
        "CREATE TABLE IF NOT EXISTS area_expansion_daily_targets ("
        "region TEXT NOT NULL, local_day TEXT NOT NULL, daily_target INTEGER NOT NULL, "
        "PRIMARY KEY (region, local_day))"
    )
    db.execute(
        "INSERT OR IGNORE INTO area_expansion_daily_targets (region, local_day, daily_target) "
        "VALUES (?, ?, ?)",
        (ACTIVE_REGION.key, local_today.isoformat(), daily_target),
    )
    row = db.fetch_one(
        "SELECT monitoring_started_at, expanded_to_200km FROM area_expansion_policy WHERE region = ?",
        (ACTIVE_REGION.key,),
    )
    started = datetime.fromisoformat(row["monitoring_started_at"]).astimezone(BRAZIL_TIMEZONE).date()
    completed_days = max(0, (local_today - started).days - 1)
    result: Dict[str, Any] = {
        "region": ACTIVE_REGION.key,
        "monitoring_started_brt": started.isoformat(),
        "observation_days_required": AREA_EXPANSION_OBSERVATION_DAYS,
        "completed_days": completed_days,
        "daily_target": daily_target,
        "under_target_days": 0,
        "expanded_to_200km": bool(row["expanded_to_200km"]),
    }
    if result["expanded_to_200km"]:
        result["under_target_days"] = AREA_EXPANSION_OBSERVATION_DAYS
        return result
    if daily_target <= 0 or completed_days < AREA_EXPANSION_OBSERVATION_DAYS:
        return result

    under_target = 0
    first_day = local_today - timedelta(days=AREA_EXPANSION_OBSERVATION_DAYS)
    for offset in range(AREA_EXPANSION_OBSERVATION_DAYS):
        day = first_day + timedelta(days=offset)
        start_local = datetime.combine(day, datetime.min.time(), tzinfo=BRAZIL_TIMEZONE)
        end_local = start_local + timedelta(days=1)
        count = db.fetch_one(
            "SELECT COUNT(*) AS cnt FROM sent_emails "
            "WHERE sent_at >= ? AND sent_at < ? AND delivery_mode IN (?, ?)",
            (start_local.astimezone(timezone.utc).isoformat(),
             end_local.astimezone(timezone.utc).isoformat(), "resend", "outlook_smtp"),
        )
        target_row = db.fetch_one(
            "SELECT daily_target FROM area_expansion_daily_targets "
            "WHERE region = ? AND local_day = ?",
            (ACTIVE_REGION.key, day.isoformat()),
        )
        day_target = int(target_row["daily_target"]) if target_row else daily_target
        sent_count = int(count["cnt"]) if count else 0
        if day_target > 0 and sent_count < day_target:
            under_target += 1
        else:
            under_target = 0
    result["under_target_days"] = under_target
    result["expanded_to_200km"] = under_target == AREA_EXPANSION_OBSERVATION_DAYS
    if result["expanded_to_200km"]:
        db.execute(
            "UPDATE area_expansion_policy SET expanded_to_200km = 1 WHERE region = ?",
            (ACTIVE_REGION.key,),
        )
    return result

def run_full_cycle(db: Database, **kwargs: Any) -> Dict[str, Any]:
    """Cykl z automatycznym rozszerzaniem obszaru (reguła Pawła 17.12.2026).

    Start: bazowy obszar 100 km dla São Paulo i Rio de Janeiro.
    Dopiero gdy przez 10 kolejnych zakończonych dni BRT agent nie osiąga
    efektywnego dziennego limitu wysyłek, włącza dodatkowy pierścień 200 km.
    Twarde limity i reguły reputacji nadal egzekwuje verifier.
    """
    daily_limit = min(settings.max_daily_emails, MAX_DAILY_EMAILS_HARD_CAP)
    from app.modules import learning
    daily_limit, reputation = learning.effective_daily_limit(db, daily_limit)
    policy = _area_expansion_policy(db, daily_limit)
    searching = any(kwargs.get(flag) for flag in (
        "crawl_reddit", "crawl_free_web", "crawl_gemini_search",
        "crawl_google_news_rss", "crawl_bluesky", "crawl_threads",
        "crawl_public_web",
    ))
    budget = max(60, int(getattr(settings, "run_time_budget_seconds", 1800)))
    deadline = time.monotonic() + budget
    print(
        f"[pipeline] run start dry_run={settings.dry_run} "
        f"daily_limit={daily_limit} budget_s={budget} "
        f"gemini_discovery={settings.enable_gemini_discovery}"
    )
    base_snapshot = dict(ACTIVE_REGION.cities)
    steps: List[Dict[str, Any]] = []
    summary: Dict[str, Any] = {}
    try:
        rings: List[Any] = [None] + (
            expansion_rings() if searching and policy["expanded_to_200km"] else []
        )
        for ring_index, ring in enumerate(rings):
            if ring_index > 0 and time.monotonic() > deadline:
                print("[area-expansion] time budget reached; stopping expansion, next hourly run continues")
                break
            added: List[str] = []
            if ring is not None:
                if _emails_sent_last_24h(db) >= daily_limit:
                    break
                added = apply_ring(ring)
                print(
                    f"[area-expansion] limit dzienny niewykorzystany "
                    f"({_emails_sent_last_24h(db)}/{daily_limit}); "
                    f"rozszerzam obszar: {ring.label} (+{len(added)} miast)"
                )
            cycle_kwargs = dict(kwargs)
            if ring_index > 0:
                # Bluesky/Reddit queries are main-city/global, identical on
                # every ring; re-running them per ring multiplied dead-source
                # latency x5. Expanded rings use city-specific sources only.
                cycle_kwargs["crawl_bluesky"] = False
                cycle_kwargs["crawl_reddit"] = False
            summary = _run_cycle_once(db, deadline=deadline, **cycle_kwargs)
            sent_total = _emails_sent_last_24h(db)
            step = {
                "area": ACTIVE_REGION.label if ring is None else ring.label,
                "radius_km": 100.0 if ring is None else ring.radius_km,
                "cities_added": added,
                "emails_sent_last_24h": sent_total,
                "daily_limit": daily_limit,
                "remaining": max(0, daily_limit - sent_total),
            }
            steps.append(step)
            print(f"[area-expansion] {step}")
            if sent_total >= daily_limit:
                break
    finally:
        restore_base_area(base_snapshot)
    summary["area_expansion"] = steps
    summary["area_expansion_policy"] = policy
    return summary


def run_followup_sequence(db: Database, force_test: bool = False) -> Dict[str, Any]:
    """
    Automatyzacja sekwencji 3 maili:
    - Mail 2 (Dzień 1, +24h): TYLKO jeśli nie kliknął KUP ani POBIERZ i lead nie jest sprzedany.
    - Mail 3 (Dzień 3, +72h): TYLKO jeśli nie kliknął po Mailu 2.
    Ustaw force_test=True, aby zasymulować upływ czasu podczas testów.
    """
    now = datetime.now(timezone.utc)
    sent_followups: List[Dict[str, Any]] = []
    skipped_followups: List[Dict[str, Any]] = []
    # Bounce/complaint po Mailu 1/2 ma zatrzymać kolejne maile sekwencji.
    sync_resend_delivery_statuses(db)

    # Najpierw Krok 2 -> Krok 3 (+48h po kroku 2 = Dzień 3),
    # aby świeżo wysłany Krok 2 nigdy nie wywołał Kroku 3 w tym samym cyklu.
    step2_rows = db.fetch_all(
        """
        SELECT se.*, l.service_category
        FROM sent_emails se
        JOIN leads l ON l.lead_id = se.lead_id
        WHERE se.sequence_step = 2
          AND se.clicked_buy = 0
          AND se.clicked_download = 0
          AND se.unsubscribed = 0
          AND NOT EXISTS (
              SELECT 1 FROM sent_emails se3
              WHERE se3.lead_id = se.lead_id
                AND se3.provider_id = se.provider_id
                AND se3.sequence_step = 3
          )
        """
    )

    for row in step2_rows:
        sent_at = datetime.fromisoformat(row["sent_at"])
        if not force_test and (now - sent_at) < timedelta(hours=48):
            continue

        lead = db.fetch_one("SELECT * FROM leads WHERE lead_id = ?", (row["lead_id"],))
        provider = db.fetch_one("SELECT * FROM providers WHERE provider_id = ?", (row["provider_id"],))
        if not lead or not provider:
            continue

        unsub = db.fetch_one("SELECT email FROM unsubscribed WHERE email = ?", (provider["email"].lower(),))
        if unsub:
            continue

        week_ago = (now - timedelta(days=7)).isoformat()
        cnt_row = db.fetch_one(
            "SELECT COUNT(*) as cnt FROM leads WHERE service_category = ? AND created_at >= ? AND status != 'rejected'",
            (lead["service_category"], week_ago),
        )
        weekly_count = max(3, int(cnt_row["cnt"]) if cnt_row else 3)

        sent = send_lead_email(
            db=db,
            lead=lead,
            provider=provider,
            distance_km=float(row.get("distance_km") or 2.0),
            step=3,
            weekly_count=weekly_count,
        )
        if sent.get("skipped"):
            skipped_followups.append(sent)
        else:
            sent_followups.append(sent)

    # Następnie Krok 1 -> Krok 2 (+24h)
    step1_rows = db.fetch_all(
        """
        SELECT se.*, l.status as lead_status
        FROM sent_emails se
        JOIN leads l ON l.lead_id = se.lead_id
        WHERE se.sequence_step = 1
          AND se.clicked_buy = 0
          AND se.clicked_download = 0
          AND se.unsubscribed = 0
          AND l.status != 'sold'
          AND NOT EXISTS (
              SELECT 1 FROM sent_emails se2
              WHERE se2.lead_id = se.lead_id
                AND se2.provider_id = se.provider_id
                AND se2.sequence_step = 2
          )
        """
    )

    for row in step1_rows:
        sent_at = datetime.fromisoformat(row["sent_at"])
        if not force_test and (now - sent_at) < timedelta(hours=24):
            continue

        lead = db.fetch_one("SELECT * FROM leads WHERE lead_id = ?", (row["lead_id"],))
        provider = db.fetch_one("SELECT * FROM providers WHERE provider_id = ?", (row["provider_id"],))
        if not lead or not provider:
            continue

        unsub = db.fetch_one("SELECT email FROM unsubscribed WHERE email = ?", (provider["email"].lower(),))
        if unsub:
            continue

        sent = send_lead_email(
            db=db,
            lead=lead,
            provider=provider,
            distance_km=float(row.get("distance_km") or 2.0),
            step=2,
        )
        if sent.get("skipped"):
            skipped_followups.append(sent)
        else:
            sent_followups.append(sent)

    return {
        "followups_sent": len(sent_followups),
        "followups_skipped_verification": len(skipped_followups),
        "items": sent_followups,
        "skipped_items": skipped_followups,
    }
