from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import subprocess
import sys

import httpx

from app.config import ACTIVE_REGION, REGIONS, settings
from app.database import Database
from app.modules.aws_sync import sync_providers_from_aws_webservice
from app.modules.email_verification import merge_suppression_state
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


def _restore_region_database(main_db_path: str, region_db_path: str, region_key: str) -> None:
    """Restore a regional SQLite DB stored as a blob in the cached main DB.

    The existing GitHub Actions workflow caches only serviceapp_leads.db, so
    the Rio database is persisted inside that cached file between scheduled
    runs. If the workflow cache is later extended to the Rio file itself,
    the on-disk file simply takes precedence.
    """
    if os.path.exists(region_db_path) or not os.path.exists(main_db_path):
        return
    try:
        with sqlite3.connect(main_db_path) as conn:
            row = conn.execute(
                "SELECT data FROM region_state_blobs WHERE region = ?", (region_key,)
            ).fetchone()
    except sqlite3.Error:
        return
    if row and row[0]:
        with open(region_db_path, "wb") as fh:
            fh.write(row[0])


def _store_region_database(main_db_path: str, region_db_path: str, region_key: str) -> None:
    if not os.path.exists(region_db_path):
        return
    with open(region_db_path, "rb") as fh:
        data = fh.read()
    with sqlite3.connect(main_db_path) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS region_state_blobs ("
            "region TEXT PRIMARY KEY, data BLOB NOT NULL, updated_at TEXT NOT NULL)"
        )
        conn.execute(
            "INSERT INTO region_state_blobs (region, data, updated_at) VALUES (?, ?, datetime('now')) "
            "ON CONFLICT(region) DO UPDATE SET data = excluded.data, updated_at = excluded.updated_at",
            (region_key, data),
        )
        conn.commit()


def _run_other_regions(args) -> dict:
    """Run the Rio agent after São Paulo in the same scheduled invocation.

    The workflow calls run_agent.py hourly in the 8:00-20:00 BRT send
    window (report at 18:00 BRT). Without a workflow change, the Rio run is spawned
    here as a subprocess with its own region, database and report, reusing
    exactly the same flags (sources, followups, report e-mail).
    """
    scheduled = any((
        args.gemini_search, args.google_news_rss, args.bluesky, args.threads,
        args.reddit, args.followups, args.sync_aws, bool(args.report_email.strip()),
    ))
    if (
        not scheduled or args.region or os.getenv("LEAD_AGENT_REGION")
        or os.getenv("LEAD_AGENT_REGIONS", "").strip().lower() in ("sao_paulo", "sp", "single")
        or args.test_email.strip()
    ):
        return {}
    results = {}
    for region_key, region in REGIONS.items():
        if region_key == ACTIVE_REGION.key:
            continue
        region_db_path = os.path.join(
            os.path.dirname(os.path.abspath(settings.database_path)),
            region.database_filename,
        )
        _restore_region_database(settings.database_path, region_db_path, region_key)
        # Wspólna suppression list dla SP i Rio mimo osobnych baz SQLite:
        # scal przed przebiegiem Rio i po nim (permanentny wpis wygrywa).
        try:
            merge_suppression_state(
                Database(db_path=settings.database_path),
                Database(db_path=region_db_path),
            )
        except Exception as exc:
            print(f"[run_agent] suppression merge before {region_key} failed: {exc}",
                  file=sys.stderr)
        env = {
            **os.environ,
            "LEAD_AGENT_REGION": region_key,
            "DATABASE_PATH": region_db_path,
        }
        cmd = [sys.executable, os.path.abspath(__file__), "--region", region_key]
        for flag, enabled in (
            ("--demo", args.demo),
            ("--gemini-search", args.gemini_search),
            ("--google-news-rss", args.google_news_rss),
            ("--bluesky", args.bluesky),
            ("--threads", args.threads),
            ("--sync-aws", args.sync_aws),
            ("--followups", args.followups),
        ):
            if enabled:
                cmd.append(flag)
        if args.free_web is not None:
            cmd.append("--free-web" if args.free_web else "--no-free-web")
        if args.public_web_search is not None:
            cmd.append(
                "--public-web-search" if args.public_web_search
                else "--no-public-web-search"
            )
        if args.report_email.strip():
            cmd.extend(["--report-email", args.report_email.strip()])
        proc = subprocess.run(cmd, env=env, capture_output=True, text=True)
        try:
            merge_suppression_state(
                Database(db_path=settings.database_path),
                Database(db_path=region_db_path),
            )
        except Exception as exc:
            print(f"[run_agent] suppression merge after {region_key} failed: {exc}",
                  file=sys.stderr)
        _store_region_database(settings.database_path, region_db_path, region_key)
        results[region_key] = {
            "returncode": proc.returncode,
            "stdout_tail": proc.stdout[-2000:],
            "stderr_tail": proc.stderr[-2000:],
        }
        if proc.returncode != 0:
            print(
                f"[run_agent] region {region_key} failed rc={proc.returncode}: "
                f"{proc.stderr[-500:]}",
                file=sys.stderr,
            )
    return results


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
    parser.add_argument(
        "--region", default="", choices=("", *REGIONS),
        help="Region agenta (domyślnie sao_paulo; bez --region przebieg harmonogramowy "
             "uruchamia też Rio de Janeiro jako drugi region)",
    )
    args = parser.parse_args()

    if args.region and args.region != ACTIVE_REGION.key:
        # Region is selected at import time (config constants), so re-exec
        # with the env var set; DATABASE_PATH defaults to the region file.
        env = {**os.environ, "LEAD_AGENT_REGION": args.region}
        env.pop("DATABASE_PATH", None)
        proc = subprocess.run([sys.executable, os.path.abspath(__file__), *sys.argv[1:]], env=env)
        raise SystemExit(proc.returncode)

    if args.test_email.strip():
        match = re.search(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}", args.test_email)
        if not match:
            raise ValueError(f"Nieprawidłowy adres e-mail w --test-email: {args.test_email!r}")
        clean_email = match.group(0).lower()
        sample_lead = {
            "lead_id": "lead_sp_test1",
            "service_category": "encanador",
            "service_detail": "Vazamento forte no cano embaixo da pia da cozinha",
            "city": ACTIVE_REGION.main_city,
            "neighborhood": next(iter(ACTIVE_REGION.neighborhoods)),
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
        sync_report = {
            "eligible": len(leads_to_sync),
            "attempted": 0,
            "synced": 0,
            "failed": 0,
            "http_statuses": {},
        }
        if not settings.cron_sync_token:
            sync_report["configuration_error"] = "CRON_SYNC_TOKEN is missing; AWS sync was not attempted."
            print("[AWS SYNC] CRON_SYNC_TOKEN missing; refusing unauthenticated sync.")
        else:
            headers = {"X-Sync-Token": settings.cron_sync_token}
            for l_row in leads_to_sync:
                sync_report["attempted"] += 1
                try:
                    r = httpx.post(
                        f"{settings.public_base_url.rstrip('/')}/api/sync/lead",
                        json=l_row,
                        headers=headers,
                        timeout=6.0,
                    )
                    status_key = str(r.status_code)
                    sync_report["http_statuses"][status_key] = (
                        sync_report["http_statuses"].get(status_key, 0) + 1
                    )
                    if r.status_code < 400:
                        sync_report["synced"] += 1
                    else:
                        sync_report["failed"] += 1
                        print(f"[AWS SYNC] API rejected one eligible lead: HTTP {r.status_code}.")
                except Exception as exc:
                    sync_report["failed"] += 1
                    print(f"[AWS SYNC] Request failed for one eligible lead: {type(exc).__name__}.")
        if not leads_to_sync:
            print("[AWS SYNC] No leads in ready_to_send/sent state; nothing was eligible.")
        report["aws_sync"] = sync_report
        report["aws_leads_synced"] = sync_report["synced"]
    else:
        report["aws_sync"] = {
            "eligible": 0, "attempted": 0, "synced": 0, "failed": 0,
            "configuration_error": "PUBLIC_BASE_URL is not a configured HTTPS endpoint.",
        }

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

    other_regions = _run_other_regions(args)
    if other_regions:
        report["other_regions"] = other_regions

    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
