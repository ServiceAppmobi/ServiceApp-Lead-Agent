from __future__ import annotations

import os
from datetime import datetime, timezone
from typing import Any, Dict

from app.config import PROFESSIONS, settings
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

    return {
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "mode": "DRY_RUN" if settings.dry_run else "PRODUCTION",
        "raw_total": raw_total,
        "providers_total": providers_total,
        "leads": leads_stats,
        "emails": emails_stats,
        "revenue_brl": revenue_brl,
        "by_profession": by_profession,
        "ab_test": ab_rows,
        "sold_leads": sold_leads,
    }


def render_markdown_report(db: Database) -> str:
    m = collect_report_metrics(db)
    e = m["emails"]
    l = m["leads"]

    lines = [
        f"## 📊 Raport ServiceApp Lead Agent — São Paulo ({m['mode']})",
        f"_Wygenerowano: {m['generated_at_utc']}_",
        "",
        "### Podsumowanie ogólne",
        "| Metryka | Wynik |",
        "|---|---:|",
        f"| Przeskanowane wpisy (`raw_posts`) | **{m['raw_total']}** |",
        f"| Zatwierdzone leady (5 zawodów) | **{l['approved']}** (odrzucone: {l['rejected']}) |",
        f"| Usługodawcy w bazie SP | **{m['providers_total']}** |",
        f"| **Wysłane oferty (maile łącznie)** | **{e['total_sent']}** (Mail 1: {e['step1']}, Mail 2: {e['step2']}, Mail 3: {e['step3']}) |",
        f"| Otwarcia maili | **{e['opened']}** |",
        f"| Kliknięcia **KUP (Stripe)** | **{e['clicked_buy']}** |",
        f"| Kliknięcia **POBIERZ SERVICEAPP** | **{e['clicked_download']}** |",
        f"| **Opłacone leady (dostali dane klienta)** | **{l['sold']}** |",
        f"| Szacowany przychód z leadów | **R$ {m['revenue_brl']:.2f}** |",
        f"| Wypisania (LGPD) | {e['unsubscribed']} |",
        "",
        "### Wyniki wg zawodu (São Paulo)",
        "| Zawód | Leady | Wysłane oferty | Opłacone (dostali dane) |",
        "|---|---:|---:|---:|",
    ]

    if m["by_profession"]:
        for row in m["by_profession"]:
            cfg = PROFESSIONS.get(row["service_category"])
            label = f"{cfg.label_pt} ({cfg.label_pl})" if cfg else row["service_category"]
            lines.append(
                f"| {label} | {row['leads_count']} | {row['emails_sent']} | **{row['sold_count']}** |"
            )
    else:
        lines.append("| _Brak jeszcze zatwierdzonych leadów_ | 0 | 0 | 0 |")

    if m["ab_test"]:
        lines.extend(
            [
                "",
                "### Test A/B/C tematów (Mail 1)",
                "| Wersja | Wysłane | Otwarte | Klik KUP | Klik POBIERZ |",
                "|---|---:|---:|---:|---:|",
            ]
        )
        for ab in m["ab_test"]:
            lines.append(
                f"| {ab['subject_version']} | {ab['sent']} | {ab['opened']} | {ab['clicked_buy']} | {ab['clicked_download']} |"
            )

    if m["sold_leads"]:
        lines.extend(
            [
                "",
                "### Ostatnio opłacone zlecenia (odblokowane dane)",
                "| Lead ID | Zawód | Dzielnica | Klient | Kupujący (Provider ID) |",
                "|---|---|---|---|---|",
            ]
        )
        for s in m["sold_leads"]:
            lines.append(
                f"| `{s['lead_id']}` | {s['service_category']} | {s['neighborhood'] or s['city']} | {s['author_name']} | `{s['sold_to_provider_id'] or '-'}` |"
            )

    return "\n".join(lines) + "\n"


def write_github_step_summary(markdown: str) -> bool:
    summary_path = os.getenv("GITHUB_STEP_SUMMARY", "").strip()
    if not summary_path:
        return False
    with open(summary_path, "a", encoding="utf-8") as fh:
        fh.write(markdown + "\n")
    return True


def send_daily_email_report(db: Database, to_email: str) -> Dict[str, Any]:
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
                f' &bull; <a href="{item["author_url"]}" style="color:#1E7AFF;">źródło</a>'
                if item.get("author_url")
                else ""
            )
            rows_html += (
                f'<tr style="border-bottom:1px solid #EDF2F8;">'
                f'<td style="padding:8px 4px;"><strong>{prof_name}</strong> ({loc})<br/>'
                f'<span style="font-size:12px;color:#4B5E77;">{item["service_detail"][:90]}{link_part}</span></td>'
                f'<td align="right" style="padding:8px 4px;white-space:nowrap;">~R$ {item["estimated_value_brl"]}</td>'
                f'</tr>'
            )
        leads_list_html = f"""
        <h3 style="margin:20px 0 8px;font-size:15px;color:#0F1B2D;">Ostatnio znalezione leady w São Paulo</h3>
        <table width="100%" cellpadding="0" cellspacing="0" style="border-collapse:collapse;font-size:13px;">
          {rows_html}
        </table>"""

    subject = (
        f"[Raport SP] Leady: {l['approved']} | Wysłane oferty: {e['total_sent']} | "
        f"Opłacone: {l['sold']}"
    )
    html = f"""<!DOCTYPE html>
<html lang="pl">
<body style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;background:#F1F5FA;padding:20px;color:#0F1B2D;">
  <div style="max-width:600px;margin:0 auto;background:#ffffff;border-radius:16px;padding:24px;border:1px solid #DCE8F7;">
    <div style="margin-bottom:14px;">{_brand_logo_html(size=18)}</div>
    <h2 style="margin:0 0 6px;color:#1E7AFF;">Raport dzienny — ServiceApp Lead Agent (São Paulo)</h2>
    <p style="margin:0 0 18px;font-size:13px;color:#6B7A90;">Tryb: <strong>{m['mode']}</strong> &bull; {m['generated_at_utc']}</p>
    <table width="100%" cellpadding="10" cellspacing="0" style="border-collapse:collapse;font-size:14px;">
      <tr style="border-bottom:1px solid #EDF2F8;"><td>Znalezione wpisy (łącznie)</td><td align="right"><strong>{m['raw_total']}</strong></td></tr>
      <tr style="border-bottom:1px solid #EDF2F8;"><td>Zatwierdzone leady (odrzucone: {l['rejected']})</td><td align="right"><strong>{l['approved']}</strong></td></tr>
      <tr style="border-bottom:1px solid #EDF2F8;"><td>Wysłane oferty (maile łącznie)</td><td align="right"><strong>{e['total_sent']}</strong></td></tr>
      <tr style="border-bottom:1px solid #EDF2F8;"><td>Otwarcia maili</td><td align="right"><strong>{e['opened']}</strong></td></tr>
      <tr style="border-bottom:1px solid #EDF2F8;"><td>Kliknięcia KUP (Stripe)</td><td align="right"><strong>{e['clicked_buy']}</strong></td></tr>
      <tr style="border-bottom:1px solid #EDF2F8;"><td>Kliknięcia POBIERZ SERVICEAPP</td><td align="right"><strong>{e['clicked_download']}</strong></td></tr>
      <tr style="background:#EAF3FF;"><td><strong>Opłacone leady (dostali dane klienta)</strong></td><td align="right"><strong style="color:#1E7AFF;font-size:16px;">{l['sold']}</strong></td></tr>
    </table>
    {leads_list_html}
    <p style="margin:18px 0 0;font-size:12px;color:#6B7A90;">Pełna tabela (rozbicie na 5 zawodów + test A/B) znajduje się w zakładce <strong>Actions</strong> na GitHubie.</p>
  </div>
</body>
</html>"""
    mode = _dispatch_email(to_email, subject, html)
    return {"to": to_email, "subject": subject, "delivery_mode": mode}
