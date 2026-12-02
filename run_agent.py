from __future__ import annotations

import argparse
import json
import re

from app.database import Database
from app.modules.aws_sync import sync_providers_from_aws_webservice
from app.modules.sender import _dispatch_email, render_email_step
from app.pipeline import run_followup_sequence, run_full_cycle


def main() -> None:
    parser = argparse.ArgumentParser(
        description="ServiceApp Lead Agent — standalone runner (AWS cron / GitHub Actions)."
    )
    parser.add_argument("--demo", action="store_true", help="Załaduj paczkę testową São Paulo")
    parser.add_argument("--free-web", action="store_true", help="Uruchom darmowy własny crawler webowy SP")
    parser.add_argument("--reddit", action="store_true", help="Przeszukaj r/saopaulo")
    parser.add_argument("--sync-aws", action="store_true", help="Zsynchronizuj usługodawców z AWS WebService")
    parser.add_argument("--followups", action="store_true", help="Wyślij zaległe Mail 2 (+24h) i Mail 3 (+72h)")
    parser.add_argument("--test-email", default="", help="Wyślij 1 próbnego maila na podany adres i zakończ")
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
        crawl_reddit=args.reddit,
        crawl_free_web=args.free_web,
    )

    if args.followups:
        report["followups"] = run_followup_sequence(db, force_test=False)

    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
