from __future__ import annotations

import argparse
import json
import re

import httpx

from app.config import settings
from app.database import Database
from app.modules.aws_sync import sync_providers_from_aws_webservice
from app.modules.reporting import (
    render_markdown_report,
    render_cycle_diagnostics,
    send_daily_email_report,
    write_github_step_summary,
)
from app.modules.sender import _dispatch_email, render_email_step
from app.pipeline import run_followup_sequence, run_full_cycle


def _resolve_crawler_flags(args) -> tuple[bool, bool]:
    """(public_web, free_web) defaults for scheduled runs.

    The cron workflow already passes the other crawler flags and the
    Brave/Serper secrets, so free web (no key needed, DuckDuckGo fallback)
    and public web (only when a Brave/Serper key is configured) turn on by
    themselves in scheduled runs. Explicit --free-web/--no-free-web and
    --public-web-search/--no-public-web-search always win.
    """
    scheduled = any((
        args.gemini_search, args.google_news_rss, args.bluesky,
        args.threads, args.reddit,
    ))
    has_search_key = bool(settings.brave_search_api_key or settings.serper_api_key)
    public_web = (
        args.public_web_search if args.public_web_search is not None
        else bool(scheduled and has_search_key)
    )
    free_web = args.free_web if args.free_web is not None else bool(scheduled)
    return public_web, free_web


def main() -> None:
    parser = argparse.ArgumentParser(
        description="ServiceApp Lead Agent — standalone runner (AWS cron / GitHub Actions)."
    )
    parser.add_argument("--demo", action="store_true", help="Załaduj paczkę testową São Paulo")
    parser.add_argument("--gemini-search", action="store_true", help="Szukaj realnych leadów SP przez Gemini Google Search")
    parser.add_argument("--google-news-rss", action="store_true", help="Darmowy monitor Google News RSS dla São Paulo")
    parser.add_argument("--bluesky", action="store_true", help="Darmowy monitor Bluesky Search API dla São Paulo")
    parser.add_argument("--threads", action="store_true", help="Przeszukaj publiczne posty Threads (threads.com/threads.net) dla São Paulo")
    parser.add_argument("--free-web", action=argparse.BooleanOptionalAction, default=None,
                        help="Darmowy crawler webowy SP (domyślnie włączony w przebiegach harmonogramowych; --no-free-web wyłącza)")
    parser.add_argument("--reddit", action="store_true", help="Przeszukaj r/saopaulo")
    parser.add_argument(
        "--public-web-search",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Publiczny web przez Serper/Brave (domyślnie włączony w harmonogramie, "
             "gdy sekret BRAVE_SEARCH_API_KEY lub SERPER_API_KEY jest ustawiony; "
             "--no-public-web-search wyłącza)",
    )
    parser.add_argument("--sync-aws", action="store_true", help="Zsynchronizuj usługodawców z AWS WebService")
    parser.add_argument("--followups", action="store_true", help="Wyślij zaległe Mail 2 (+24h) i Mail 3 (+72h)")
    parser.add_argument("--test-email", default="", help="Wyślij 1 próbnego maila na podany adres i zakończ")
    parser.add_argument("--report-email", default="", help="Wyślij raport dzienny z wynikami na podany adres e-mail")
    args = parser.parse_args()

    if args.test_email.strip():
        match = re.search(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}", args.test_email)
        if not match:
            raise ValueError(f"Nieprawidłowy adres e-mail w --test-email: {args.test_email!r}")
        clean_email = match.group(0).lower()
        sample_lead = {
            "lead_id": "lead_sp_test1",
            "service_category": "encanador",
            "service_detail": "Vazamento forte no cano embaixo da pia da cozinha em Pinheiros",
            "city": "São Paulo",
            "neighborhood": "Pinheiros",
            "urgency": "urgente",
            "language": "pt",
            "estimated_value_brl": 350,
        }
        sample_provider = {
            "provider_id": "prov_test_owner",
            "name": "Paweł (Teste ServiceApp)",
            "email": clean_email,
        }
        version, subject, html_body = render_email_step(
            email_id="eml_test_gh",
            step=1,
            lead=sample_lead,
            provider=sample_provider,
            distance_km=1.8,
            weekly_count=5,
            track_links=False,
        )
        delivery = _dispatch_email(clean_email, f"[TESTE] {subject}", html_body)
        print(
            json.dumps(
                {
                    "to": clean_email,
                    "subject_version": version,
                    "subject": f"[TESTE] {subject}",
                    "delivery_mode": delivery,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return

    db = Database()
    report = {}

    if args.sync_aws:
        report["aws_sync"] = sync_providers_from_aws_webservice(db)

    report["cycle"] = run_full_cycle(
        db,
        load_demo=args.demo,
        crawl_gemini_search=args.gemini_search,
        crawl_google_news_rss=args.google_news_rss,
        crawl_bluesky=args.bluesky,
        crawl_threads=args.threads,
        crawl_reddit=args.reddit,
        crawl_public_web=_resolve_crawler_flags(args)[0],
        crawl_free_web=_resolve_crawler_flags(args)[1],
    )

    if args.followups:
        report["followups"] = run_followup_sequence(db, force_test=False)

    # Synchronizuj zatwierdzone/wysłane leady do produkcyjnego API na AWS (jedna wspólna baza pod Stripe /lead/{id}/success)
    if settings.public_base_url.startswith("https://") and "127.0.0.1" not in settings.public_base_url:
        leads_to_sync = db.fetch_all(
            "SELECT * FROM leads WHERE status IN ('ready_to_send', 'sent') ORDER BY created_at DESC LIMIT 30"
        )
        headers = {"X-Sync-Token": settings.cron_sync_token} if settings.cron_sync_token else {}
        synced_count = 0
        for l_row in leads_to_sync:
            try:
                r = httpx.post(
                    f"{settings.public_base_url.rstrip('/')}/api/sync/lead",
                    json=l_row,
                    headers=headers,
                    timeout=6.0,
                )
                if r.status_code < 400:
                    synced_count += 1
            except Exception:
                continue
        report["aws_leads_synced"] = synced_count

    md_report = render_markdown_report(db)
    crawl_sources = report.get("cycle", {}).get("crawl_sources", {})
    if crawl_sources:
        md_report += "\n### New raw posts by source\n\n| Source | New posts |\n|---|---:|\n"
        for source, count in crawl_sources.items():
            md_report += f"| {source} | {count} |\n"
    md_report += "\n" + render_cycle_diagnostics(report["cycle"])
    write_github_step_summary(md_report)

    if args.report_email.strip():
        m_email = re.search(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}", args.report_email)
        if m_email:
            report["daily_report_email"] = send_daily_email_report(
                db,
                m_email.group(0).lower(),
                crawl_sources=report.get("cycle", {}).get("crawl_sources", {}),
                cycle=report["cycle"],
            )

    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
