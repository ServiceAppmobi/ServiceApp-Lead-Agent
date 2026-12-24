from __future__ import annotations

import os
import html as html_lib
import json
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

from app.config import ACTIVE_REGION, PROFESSIONS, settings
from app.database import Database
from app.modules.sender import _brand_logo_html, _dispatch_email


def collect_report_metrics(db: Database) -> Dict[str, Any]:
    raw_total = db.fetch_one("SELECT COUNT(*) as c FROM raw_posts")["c"]
    providers_total = db.fetch_one("SELECT COUNT(*) as c FROM providers")["c"]

    leads_stats = db.fetch_one(
        """
        SELECT
            COUNT(*) as total,
            COALESCE(SUM(CASE WHEN status IN ('ready_to_send', 'sent', 'sold') THEN 1 ELSE 0 END), 0) as approved,
            COALESCE(SUM(CASE WHEN status = 'rejected' THEN 1 ELSE 0 END), 0) as rejected,
            COALESCE(SUM(CASE WHEN status = 'sold' THEN 1 ELSE 0 END), 0) as sold
        FROM leads
        """
    )

    emails_stats = db.fetch_one(
        """
        SELECT
            COUNT(*) as total_sent,
            COALESCE(SUM(CASE WHEN sequence_step = 1 THEN 1 ELSE 0 END), 0) as step1,
            COALESCE(SUM(CASE WHEN sequence_step = 2 THEN 1 ELSE 0 END), 0) as step2,
            COALESCE(SUM(CASE WHEN sequence_step = 3 THEN 1 ELSE 0 END), 0) as step3,
            COALESCE(SUM(opened), 0) as opened,
            COALESCE(SUM(clicked_buy), 0) as clicked_buy,
            COALESCE(SUM(clicked_download), 0) as clicked_download,
            COALESCE(SUM(unsubscribed), 0) as unsubscribed
        FROM sent_emails
        """
    )

    by_profession = db.fetch_all(
        """
        SELECT
            l.service_category,
            COUNT(DISTINCT l.lead_id) as leads_count,
            COALESCE(SUM(CASE WHEN l.status = 'sold' THEN 1 ELSE 0 END), 0) as sold_count,
            (SELECT COUNT(*) FROM sent_emails se WHERE se.lead_id IN (
                SELECT l2.lead_id FROM leads l2 WHERE l2.service_category = l.service_category
            )) as emails_sent
        FROM leads l
        WHERE l.status != 'rejected'
        GROUP BY l.service_category
        ORDER BY leads_count DESC
        """
    )

    by_city = db.fetch_all(
        """
        SELECT city, COUNT(*) as leads_count
        FROM leads
        WHERE status IN ('ready_to_send', 'sent', 'sold')
        GROUP BY city
        ORDER BY leads_count DESC, city
        """
    )

    ab_rows = db.fetch_all(
        """
        SELECT
            subject_version,
            COUNT(*) as sent,
            COALESCE(SUM(opened), 0) as opened,
            COALESCE(SUM(clicked_buy), 0) as clicked_buy,
            COALESCE(SUM(clicked_download), 0) as clicked_download
        FROM sent_emails
        WHERE sequence_step = 1
        GROUP BY subject_version
        ORDER BY subject_version
        """
    )

    sold_leads = db.fetch_all(
        """
        SELECT lead_id, service_category, neighborhood, city, author_name, sold_to_provider_id, created_at
        FROM leads
        WHERE status = 'sold'
        ORDER BY created_at DESC
        LIMIT 20
        """
    )

    revenue_brl = round(int(leads_stats["sold"]) * float(settings.lead_price_brl), 2)

    # Last-24h numbers next to the historical totals, so a daily report shows
    # what actually happened today instead of only cumulative counts.
    cutoff_24h = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
    last_24h = {
        "raw_posts": db.fetch_one(
            "SELECT COUNT(*) as c FROM raw_posts WHERE found_at >= ?", (cutoff_24h,)
        )["c"],
        "leads": db.fetch_one(
            """
            SELECT
                COUNT(*) as total,
                COALESCE(SUM(CASE WHEN status IN ('ready_to_send', 'sent', 'sold') THEN 1 ELSE 0 END), 0) as approved,
                COALESCE(SUM(CASE WHEN status = 'rejected' THEN 1 ELSE 0 END), 0) as rejected
            FROM leads WHERE created_at >= ?
            """,
            (cutoff_24h,),
        ),
        "emails": db.fetch_one(
            """
            SELECT
                COUNT(*) as total_sent,
                COALESCE(SUM(CASE WHEN sequence_step = 1 THEN 1 ELSE 0 END), 0) as step1,
                COALESCE(SUM(opened), 0) as opened,
                COALESCE(SUM(clicked_buy), 0) as clicked_buy,
                COALESCE(SUM(clicked_download), 0) as clicked_download
            FROM sent_emails WHERE sent_at >= ?
            """,
            (cutoff_24h,),
        ),
    }

    # Weryfikacja adresów przed wysyłką: pominięcia wg powodu, suppression
    # list i bounce rate (zdarzenia dostaw z Resend: webhook/polling).
    def _bounce_rate(bounced: int, sent: int) -> float:
        return round(100.0 * bounced / sent, 2) if sent else 0.0

    skips_24h = db.fetch_all(
        """
        SELECT reason, COUNT(*) as c FROM email_send_skips
        WHERE created_at >= ? GROUP BY reason ORDER BY c DESC, reason
        """,
        (cutoff_24h,),
    )
    delivery_24h = db.fetch_one(
        """
        SELECT
            COALESCE(SUM(CASE WHEN event_type = 'bounced' THEN 1 ELSE 0 END), 0) as bounced,
            COALESCE(SUM(CASE WHEN event_type = 'complained' THEN 1 ELSE 0 END), 0) as complained,
            COALESCE(SUM(CASE WHEN event_type = 'suppressed' THEN 1 ELSE 0 END), 0) as suppressed,
            COALESCE(SUM(CASE WHEN event_type IN ('delivered', 'opened', 'clicked') THEN 1 ELSE 0 END), 0) as delivered
        FROM email_delivery_events WHERE created_at >= ?
        """,
        (cutoff_24h,),
    )
    delivery_total = db.fetch_one(
        """
        SELECT
            COALESCE(SUM(CASE WHEN event_type = 'bounced' THEN 1 ELSE 0 END), 0) as bounced,
            COALESCE(SUM(CASE WHEN event_type = 'complained' THEN 1 ELSE 0 END), 0) as complained,
            COALESCE(SUM(CASE WHEN event_type = 'suppressed' THEN 1 ELSE 0 END), 0) as suppressed
        FROM email_delivery_events
        """
    )
    real_sent_24h = db.fetch_one(
        """
        SELECT COUNT(*) as c FROM sent_emails
        WHERE sent_at >= ? AND delivery_mode NOT LIKE 'dry_run%'
        """,
        (cutoff_24h,),
    )["c"]
    real_sent_total = db.fetch_one(
        "SELECT COUNT(*) as c FROM sent_emails WHERE delivery_mode NOT LIKE 'dry_run%'"
    )["c"]
    email_verification = {
        "skipped_24h": sum(int(r["c"]) for r in skips_24h),
        "skipped_24h_by_reason": {r["reason"]: int(r["c"]) for r in skips_24h},
        "skipped_total": db.fetch_one(
            "SELECT COUNT(*) as c FROM email_send_skips"
        )["c"],
        "suppressed_permanent": db.fetch_one(
            "SELECT COUNT(*) as c FROM email_suppressions WHERE permanent = 1"
        )["c"],
        "suppressed_paused": db.fetch_one(
            """
            SELECT COUNT(*) as c FROM email_suppressions
            WHERE permanent = 0 AND paused_until IS NOT NULL
              AND substr(replace(paused_until, 'T', ' '), 1, 19) > datetime('now')
            """
        )["c"],
        "suppressions_by_reason": {
            r["reason"]: int(r["c"])
            for r in db.fetch_all(
                """
                SELECT reason, COUNT(*) as c FROM email_suppressions
                GROUP BY reason ORDER BY c DESC, reason
                """
            )
        },
        "delivery_24h": delivery_24h,
        "delivery_total": delivery_total,
        "real_sent_24h": real_sent_24h,
        "real_sent_total": real_sent_total,
        "bounce_rate_24h_pct": _bounce_rate(int(delivery_24h["bounced"]), int(real_sent_24h)),
        "bounce_rate_total_pct": _bounce_rate(int(delivery_total["bounced"]), int(real_sent_total)),
        "verification_cache_by_status": {
            r["status"]: int(r["c"])
            for r in db.fetch_all(
                """
                SELECT status, COUNT(*) as c FROM email_verification_cache
                GROUP BY status ORDER BY c DESC, status
                """
            )
        },
    }

    return {
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "mode": "DRY_RUN" if settings.dry_run else "PRODUCTION",
        "raw_total": raw_total,
        "providers_total": providers_total,
        "leads": leads_stats,
        "emails": emails_stats,
        "revenue_brl": revenue_brl,
        "by_profession": by_profession,
        "by_city": by_city,
        "ab_test": ab_rows,
        "sold_leads": sold_leads,
        "last_24h": last_24h,
        "email_verification": email_verification,
    }


def render_markdown_report(db: Database) -> str:
    m = collect_report_metrics(db)
    e = m["emails"]
    l = m["leads"]

    lines = [
        f"## 📊 ServiceApp Lead Agent Report — {ACTIVE_REGION.label} ({m['mode']})",
        f"_Generated: {m['generated_at_utc']}_",
        "",
        "### Overview",
        "| Metric | Last 24h | All time |",
        "|---|---:|---:|",
        f"| Raw posts scanned (`raw_posts`) | **{m['last_24h']['raw_posts']}** | **{m['raw_total']}** |",
        f"| Approved leads (12 Brazil clusters, 50 km area) | **{m['last_24h']['leads']['approved']}** (rejected: {m['last_24h']['leads']['rejected']}) | **{l['approved']}** (rejected: {l['rejected']}) |",
        f"| Providers in database | — | **{m['providers_total']}** |",
        f"| **Offers sent (total emails)** | **{m['last_24h']['emails']['total_sent']}** (Email 1: {m['last_24h']['emails']['step1']}) | **{e['total_sent']}** (Email 1: {e['step1']}, Email 2: {e['step2']}, Email 3: {e['step3']}) |",
        f"| Email opens | **{m['last_24h']['emails']['opened']}** | **{e['opened']}** |",
        f"| **BUY (Stripe)** clicks | **{m['last_24h']['emails']['clicked_buy']}** | **{e['clicked_buy']}** |",
        f"| **DOWNLOAD SERVICEAPP** clicks | **{m['last_24h']['emails']['clicked_download']}** | **{e['clicked_download']}** |",
        f"| **Paid leads (unlocked client contact)** | — | **{l['sold']}** |",
        f"| Estimated lead revenue | — | **R$ {m['revenue_brl']:.2f}** |",
        f"| Unsubscribes (LGPD) | — | {e['unsubscribed']} |",
        "",
        f"### Results by Service Category ({ACTIVE_REGION.label})",
        "| Category | Leads | Offers Sent | Paid (Unlocked) |",
        "|---|---:|---:|---:|",
    ]

    if m["by_profession"]:
        for row in m["by_profession"]:
            cfg = PROFESSIONS.get(row["service_category"])
            label = cfg.label_pt if cfg else row["service_category"]
            lines.append(
                f"| {label} | {row['leads_count']} | {row['emails_sent']} | **{row['sold_count']}** |"
            )
    else:
        lines.append("| _No approved leads yet_ | 0 | 0 | 0 |")

    if m["by_city"]:
        lines.extend(
            [
                "",
                "### Approved Leads by City",
                "| City | Leads |",
                "|---|---:|",
            ]
        )
        for row in m["by_city"]:
            lines.append(f"| {row['city']} | {row['leads_count']} |")

    if m["ab_test"]:
        lines.extend(
            [
                "",
                "### Subject Line A/B/C Test (Email 1)",
                "| Version | Sent | Opened | Buy Clicks | Download Clicks |",
                "|---|---:|---:|---:|---:|",
            ]
        )
        for ab in m["ab_test"]:
            lines.append(
                f"| {ab['subject_version']} | {ab['sent']} | {ab['opened']} | {ab['clicked_buy']} | {ab['clicked_download']} |"
            )

    ev = m["email_verification"]
    lines.extend([
        "",
        "### Email Verification & Deliverability (pre-send checks)",
        "| Metric | Last 24h | All time |",
        "|---|---:|---:|",
        f"| Rejected before sending (verification/suppression) | **{ev['skipped_24h']}** | **{ev['skipped_total']}** |",
        f"| Bounced (Resend events) | **{ev['delivery_24h']['bounced']}** | **{ev['delivery_total']['bounced']}** |",
        f"| **Bounce rate** (bounced / real sends) | **{ev['bounce_rate_24h_pct']:.2f}%** ({ev['delivery_24h']['bounced']}/{ev['real_sent_24h']}) | **{ev['bounce_rate_total_pct']:.2f}%** ({ev['delivery_total']['bounced']}/{ev['real_sent_total']}) |",
        f"| Complained (spam) | {ev['delivery_24h']['complained']} | {ev['delivery_total']['complained']} |",
        f"| Suppressed by Resend | {ev['delivery_24h']['suppressed']} | {ev['delivery_total']['suppressed']} |",
        f"| Suppression list (permanent / soft-bounce pause) | — | **{ev['suppressed_permanent']}** / {ev['suppressed_paused']} |",
        "",
    ])
    if ev["skipped_24h_by_reason"]:
        lines.extend(["Rejected before sending in last 24h, by reason:", ""])
        for reason, count in ev["skipped_24h_by_reason"].items():
            lines.append(f"- `{reason}`: {count}")
        lines.append("")
    if ev["suppressions_by_reason"]:
        lines.extend(["Suppression list by reason:", ""])
        for reason, count in ev["suppressions_by_reason"].items():
            lines.append(f"- `{reason}`: {count}")
        lines.append("")

    if m["sold_leads"]:
        lines.extend(
            [
                "",
                "### Recently Paid Leads (Contact Unlocked)",
                "| Lead ID | Category | Neighborhood | Client | Buyer (Provider ID) |",
                "|---|---|---|---|---|",
            ]
        )
        for s in m["sold_leads"]:
            lines.append(
                f"| `{s['lead_id']}` | {s['service_category']} | {s['neighborhood'] or s['city']} | {s['author_name']} | `{s['sold_to_provider_id'] or '-'}` |"
            )

    # Learning loop: baseline 7/28d, wagi źródeł, dziennik adaptacji —
    # ta sama sekcja zasila raport tygodniowy.
    try:
        from app.modules import learning

        lines += ["", learning.weekly_learning_report(db)]
    except Exception as exc:
        lines += ["", f"### 🧠 Learning loop\n\n_unavailable: {type(exc).__name__}: {exc}_"]
    return "\n".join(lines) + "\n"


def write_github_step_summary(markdown: str) -> bool:
    summary_path = os.getenv("GITHUB_STEP_SUMMARY", "").strip()
    if not summary_path:
        return False
    with open(summary_path, "a", encoding="utf-8") as fh:
        fh.write(markdown + "\n")
    return True


def _truncate_words(text: str, max_len: int = 110) -> str:
    clean = " ".join((text or "").split())
    if len(clean) <= max_len:
        return clean
    cut = clean[:max_len].rsplit(" ", 1)[0]
    if not cut:
        cut = clean[:max_len]
    return cut.rstrip(".,;:-") + "..."


def send_daily_email_report(
    db: Database,
    to_email: str,
    crawl_sources: Optional[Dict[str, int]] = None,
    cycle: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    m = collect_report_metrics(db)
    e = m["emails"]
    l = m["leads"]
    recent_leads = db.fetch_all(
        """
        SELECT lead_id, service_category, neighborhood, city, estimated_value_brl, status, service_detail, author_url
        FROM leads
        WHERE status != 'rejected'
        ORDER BY created_at DESC
        LIMIT 10
        """
    )
    leads_list_html = ""
    if recent_leads:
        rows_html = ""
        for item in recent_leads:
            cfg = PROFESSIONS.get(item["service_category"])
            prof_name = cfg.label_pt if cfg else item["service_category"]
            loc = item["neighborhood"] or item["city"]
            link_part = (
                f' &bull; <a href="{item["author_url"]}" style="color:#1E7AFF;">source</a>'
                if item.get("author_url")
                else ""
            )
            detail_clean = _truncate_words(item["service_detail"], 110)
            rows_html += (
                f'<tr style="border-bottom:1px solid #EDF2F8;">'
                f'<td style="padding:8px 4px;"><strong>{prof_name}</strong> ({loc})<br/>'
                f'<span style="font-size:12px;color:#4B5E77;">{detail_clean}{link_part}</span></td>'
                f'<td align="right" style="padding:8px 4px;white-space:nowrap;">~R$ {item["estimated_value_brl"]}</td>'
                f'</tr>'
            )
        leads_list_html = f"""
        <h3 style="margin:20px 0 8px;font-size:15px;color:#0F1B2D;">Latest Leads Found in {ACTIVE_REGION.main_city}</h3>
        <table width="100%" cellpadding="0" cellspacing="0" style="border-collapse:collapse;font-size:13px;">
          {rows_html}
        </table>"""

    crawl_sources_html = ""
    if crawl_sources:
        source_rows = "".join(
            f"<tr><td style=\"padding:6px 4px;\">{source}</td>"
            f"<td align=\"right\" style=\"padding:6px 4px;\">{count}</td></tr>"
            for source, count in crawl_sources.items()
        )
        crawl_sources_html = f"""
        <h3 style="margin:20px 0 8px;font-size:15px;color:#0F1B2D;">New Posts by Source (this run)</h3>
        <table width="100%" cellpadding="0" cellspacing="0" style="border-collapse:collapse;font-size:13px;">
          <tr style="border-bottom:1px solid #EDF2F8;"><th align="left">Source</th><th align="right">New posts</th></tr>
          {source_rows}
        </table>"""

    leads_by_city_html = ""
    if m["by_city"]:
        city_rows = "".join(
            f"<tr><td style=\"padding:6px 4px;\">{row['city']}</td>"
            f"<td align=\"right\" style=\"padding:6px 4px;\">{row['leads_count']}</td></tr>"
            for row in m["by_city"]
        )
        leads_by_city_html = f"""
        <h3 style="margin:20px 0 8px;font-size:15px;color:#0F1B2D;">Approved Leads by City</h3>
        <table width="100%" cellpadding="0" cellspacing="0" style="border-collapse:collapse;font-size:13px;">
          {city_rows}
        </table>"""

    diagnostics_html = ""
    if cycle:
        diagnostics_html = (
            '<h3>Results from this run (not historical totals)</h3>'
            f"<p>New approved leads: <strong>{cycle['approved_leads']}</strong>; "
            f"rejected leads: {len(cycle['rejected_leads'])}</p>"
        )
        for source, stats in cycle.get("crawl_diagnostics", {}).items():
            details = {
                key: stats[key] for key in (
                    "requests", "fetched", "not_evaluated", "candidates", "inserted", "duplicates",
                    "approved_leads", "http_statuses", "rejections", "lead_rejections",
                    "errors", "planned_cities", "searched_cities", "coverage_by_category", "by_city",
                )
            }
            diagnostics_html += (
                f"<h4>{html_lib.escape(source)}</h4>"
                '<pre style="white-space:pre-wrap;font-size:12px;">'
                f"{html_lib.escape(json.dumps(details, ensure_ascii=False, indent=2))}</pre>"
            )

    ev = m["email_verification"]
    skip_reasons_html = "".join(
        f"<tr><td style=\"padding:4px;\">Rejected before sending — {html_lib.escape(reason)}</td>"
        f"<td align=\"right\" style=\"padding:4px;\"><strong>{count}</strong></td></tr>"
        for reason, count in ev["skipped_24h_by_reason"].items()
    )
    email_verification_html = f"""
    <h3 style="margin:20px 0 8px;font-size:15px;color:#0F1B2D;">Email Verification &amp; Deliverability</h3>
    <table width="100%" cellpadding="0" cellspacing="0" style="border-collapse:collapse;font-size:13px;">
      <tr style="border-bottom:1px solid #EDF2F8;"><td style="padding:4px;">Rejected before sending — last 24h (total)</td><td align="right" style="padding:4px;"><strong>{ev['skipped_24h']}</strong> ({ev['skipped_total']})</td></tr>
      {skip_reasons_html}
      <tr style="border-bottom:1px solid #EDF2F8;"><td style="padding:4px;">Bounced — last 24h (total)</td><td align="right" style="padding:4px;"><strong>{ev['delivery_24h']['bounced']}</strong> ({ev['delivery_total']['bounced']})</td></tr>
      <tr style="border-bottom:1px solid #EDF2F8;"><td style="padding:4px;"><strong>Bounce rate</strong> — last 24h (total)</td><td align="right" style="padding:4px;"><strong>{ev['bounce_rate_24h_pct']:.2f}%</strong> ({ev['bounce_rate_total_pct']:.2f}%)</td></tr>
      <tr style="border-bottom:1px solid #EDF2F8;"><td style="padding:4px;">Complained / suppressed by Resend — last 24h</td><td align="right" style="padding:4px;">{ev['delivery_24h']['complained']} / {ev['delivery_24h']['suppressed']}</td></tr>
      <tr><td style="padding:4px;">Suppression list (permanent / soft-bounce pause)</td><td align="right" style="padding:4px;"><strong>{ev['suppressed_permanent']}</strong> / {ev['suppressed_paused']}</td></tr>
    </table>"""

    subject = (
        f"[{ACTIVE_REGION.abbreviation} Daily Report] Leads 24h: {m['last_24h']['leads']['approved']} "
        f"(total {l['approved']}) | Offers Sent 24h: {m['last_24h']['emails']['total_sent']} "
        f"(total {e['total_sent']}) | Paid: {l['sold']}"
    )
    html = f"""<!DOCTYPE html>
<html lang="en">
<body style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;background:#F1F5FA;padding:20px;color:#0F1B2D;">
  <div style="max-width:600px;margin:0 auto;background:#ffffff;border-radius:16px;padding:24px;border:1px solid #DCE8F7;">
    <div style="margin-bottom:14px;">{_brand_logo_html(size=18)}</div>
    <h2 style="margin:0 0 6px;color:#1E7AFF;">Daily Report — ServiceApp Lead Agent ({ACTIVE_REGION.label})</h2>
    <p style="margin:0 0 18px;font-size:13px;color:#6B7A90;">Mode: <strong>{m['mode']}</strong> &bull; {m['generated_at_utc']}</p>
    <table width="100%" cellpadding="10" cellspacing="0" style="border-collapse:collapse;font-size:14px;">
      <tr style="border-bottom:1px solid #EDF2F8;"><td>Raw Posts Found — last 24h (total)</td><td align="right"><strong>{m['last_24h']['raw_posts']}</strong> ({m['raw_total']})</td></tr>
      <tr style="border-bottom:1px solid #EDF2F8;"><td>Approved Leads — last 24h (rejected 24h: {m['last_24h']['leads']['rejected']})</td><td align="right"><strong>{m['last_24h']['leads']['approved']}</strong> (total {l['approved']}, rejected {l['rejected']})</td></tr>
      <tr style="border-bottom:1px solid #EDF2F8;"><td>Providers in database</td><td align="right"><strong>{m['providers_total']}</strong></td></tr>
      <tr style="border-bottom:1px solid #EDF2F8;"><td>Offers Sent — last 24h (total)</td><td align="right"><strong>{m['last_24h']['emails']['total_sent']}</strong> ({e['total_sent']})</td></tr>
      <tr style="border-bottom:1px solid #EDF2F8;"><td>Email Opens — last 24h (total)</td><td align="right"><strong>{m['last_24h']['emails']['opened']}</strong> ({e['opened']})</td></tr>
      <tr style="border-bottom:1px solid #EDF2F8;"><td>BUY (Stripe) Clicks — last 24h (total)</td><td align="right"><strong>{m['last_24h']['emails']['clicked_buy']}</strong> ({e['clicked_buy']})</td></tr>
      <tr style="border-bottom:1px solid #EDF2F8;"><td>DOWNLOAD SERVICEAPP Clicks — last 24h (total)</td><td align="right"><strong>{m['last_24h']['emails']['clicked_download']}</strong> ({e['clicked_download']})</td></tr>
      <tr style="background:#EAF3FF;"><td><strong>Paid Leads (Unlocked Client Contact)</strong></td><td align="right"><strong style="color:#1E7AFF;font-size:16px;">{l['sold']}</strong></td></tr>
    </table>
    {email_verification_html}
    {leads_list_html}
    {leads_by_city_html}
    {crawl_sources_html}
    {diagnostics_html}
    <p style="margin:18px 0 0;font-size:12px;color:#6B7A90;">Full breakdown by service category &amp; A/B subject test is available in the <strong>Actions</strong> tab on GitHub.</p>
  </div>
</body>
</html>"""
    mode = _dispatch_email(to_email, subject, html)
    return {"to": to_email, "subject": subject, "delivery_mode": mode}


def render_cycle_diagnostics(cycle: Dict[str, Any]) -> str:
    lines = [
        "### Search funnel (this run)",
        f"New approved leads: **{cycle['approved_leads']}**; "
        f"rejected leads: **{len(cycle['rejected_leads'])}**.",
        "",
        "| Source | Fetched | Candidates | New posts | Duplicates | Approved | Errors |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for source, stats in cycle.get("crawl_diagnostics", {}).items():
        lines.append(
            f"| {source} | {stats['fetched']} | {stats['candidates']} | {stats['inserted']} "
            f"| {stats['duplicates']} | {stats['approved_leads']} | {len(stats['errors'])} |"
        )
    for source, stats in cycle.get("crawl_diagnostics", {}).items():
        details = {
            key: stats[key] for key in (
                "not_evaluated", "http_statuses", "rejections", "lead_rejections", "errors",
                "planned_cities", "searched_cities", "coverage_by_category", "by_city",
            )
        }
        lines.extend([
            "", f"#### {source}: reasons and coverage",
            "```json", json.dumps(details, ensure_ascii=False, indent=2), "```", "",
        ])
    if cycle.get("leads_by_city"):
        lines.extend([
            "### Lead outcomes by city (this run)",
            "```json", json.dumps(cycle["leads_by_city"], ensure_ascii=False, indent=2), "```",
        ])
    lines.append(
        "\nSearched cities are city names present in executed queries, not a guarantee "
        "that every public post in the city was retrieved."
    )
    return "\n".join(lines)
