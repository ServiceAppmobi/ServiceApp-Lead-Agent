from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Tuple

from app.config import (
    MAX_DAILY_EMAILS_HARD_CAP,
    PROFESSIONS,
    find_service_area_city,
    settings,
)
from app.database import Database
from app.modules import learning
from app.modules.email_verification import pre_send_check


def _current_sao_paulo_hour() -> int:
    # São Paulo (BRT) jest stale UTC-3 (Brazylia nie stosuje obecnie czasu letniego)
    sp_now = datetime.now(timezone.utc) - timedelta(hours=3)
    return sp_now.hour


def verify_lead(db: Database, lead: Dict[str, Any]) -> Tuple[bool, str]:
    """
    Moduł 4: VERIFIER (poziom leada)
    Sprawdza:
    1. Czy lead nie jest spamem i ma intencję zakupową.
    2. Czy kategoria należy do 5 obsługiwanych zawodów.
    3. Czy lead jest kompletny (has_location=1; confidence >= 0.55 przy
       potwierdzonej lokalizacji w regionie +50 km, inaczej >= 0.75).
    4. Czy wartość ma sens ekonomiczny (estimated_value_brl >= MIN_ESTIMATED_VALUE_BRL).
    5. Czy nie jest duplikatem w ostatnich 7 dniach (ten sam author_url + service_category).
    """
    if lead.get("is_spam"):
        return False, "spam_detected"

    if not lead.get("is_buy_intent"):
        return False, "no_buy_intent"

    if lead.get("service_category") not in PROFESSIONS:
        return False, f"unsupported_category:{lead.get('service_category')}"

    if not find_service_area_city(str(lead.get("city") or "")):
        return False, f"unsupported_city:{lead.get('city')}"

    if not lead.get("has_location"):
        return False, "missing_location"

    # A confirmed service-area location is strong evidence on its own, so
    # located leads pass at 0.55 (location in the +50 km area is the
    # strong signal; category+intent already matched upstream); unlocated ones would need 0.75 (they are
    # already rejected above, this keeps the threshold explicit).
    min_confidence = 0.55 if lead.get("has_location") else 0.75
    if float(lead.get("confidence", 0.0)) < min_confidence:
        return False, f"low_confidence:{lead.get('confidence')}"

    if int(lead.get("estimated_value_brl", 0)) < settings.min_estimated_value_brl:
        return False, f"value_too_low:R${lead.get('estimated_value_brl')}<R${settings.min_estimated_value_brl}"

    # Duplikat z ostatnich 7 dni
    author_url = (lead.get("author_url") or "").strip()
    if author_url:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
        dup = db.fetch_one(
            """
            SELECT lead_id FROM leads
            WHERE author_url = ?
              AND service_category = ?
              AND lead_id != ?
              AND created_at >= ?
              AND status IN ('ready_to_send', 'sent', 'sold')
            LIMIT 1
            """,
            (author_url, lead["service_category"], lead["lead_id"], cutoff),
        )
        if dup:
            return False, f"duplicate_7d:{dup['lead_id']}"

    return True, "ok"


def verify_provider_can_receive(
    db: Database, provider: Dict[str, Any], lead_id: str = ""
) -> Tuple[bool, str]:
    """
    Moduł 4: VERIFIER (poziom usługodawcy & wysyłki)
    Sprawdza:
    1. Czy usługodawca nie wypisał się (LGPD / RODO).
    2. Weryfikacja adresu przed wysyłką: suppression list (hard bounce /
       mailbox full / user unknown / complained / suppressed w Resend,
       pauza po soft bounce), składnia, MX i SMTP probe. Wynik
       ``unverified`` (np. zablokowany port 25 w GitHub Actions) NIE
       odrzuca adresu. Adresy osobiste (Gmail itd.) są akceptowane.
    3. Czy nie dostał już dzisiaj maila (max 1 mail/dzień na usługodawcę).
    4. Czy nie przekroczono dziennego limitu regionu (MAX_DAILY_EMAILS,
       twardy cap 20/dzień osobno dla São Paulo i Rio de Janeiro).
    5. Czy jesteśmy w oknie 8:00 - 20:00 czasu lokalnego (BRT) (jeśli ENFORCE_SEND_HOURS=true).
    """
    email = provider["email"].lower().strip()

    unsub = db.fetch_one("SELECT email FROM unsubscribed WHERE email = ?", (email,))
    if unsub:
        return False, "provider_unsubscribed"

    day_ago = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()

    sent_to_provider = db.fetch_one(
        """
        SELECT COUNT(*) as cnt FROM sent_emails
        WHERE provider_id = ? AND sent_at >= ?
        """,
        (provider["provider_id"], day_ago),
    )
    if sent_to_provider and sent_to_provider["cnt"] >= 1:
        return False, "provider_daily_limit_reached"

    total_today = db.fetch_one(
        "SELECT COUNT(*) as cnt FROM sent_emails WHERE sent_at >= ?",
        (day_ago,),
    )
    # Licznik z bazy aktywnego regionu: São Paulo i Rio mają osobne bazy,
    # więc limit 20/dzień obowiązuje osobno dla każdego regionu.
    daily_limit = min(settings.max_daily_emails, MAX_DAILY_EMAILS_HARD_CAP)
    # Learning loop / reputacja domeny: complaint w 7d albo bounce >20%
    # przy >=20 wysyłkach/7d pauzuje wysyłkę (limit 0); bounce >10% przy
    # >=10 wysyłkach tnie limit o połowę. Nigdy nie podnosi limitu.
    daily_limit, reputation = learning.effective_daily_limit(db, daily_limit)
    if reputation["paused"]:
        return False, "learning_reputation_pause:" + "; ".join(reputation["reasons"])
    if total_today and total_today["cnt"] >= daily_limit:
        return False, "global_daily_limit_reached"

    if settings.enforce_send_hours:
        hour = _current_sao_paulo_hour()
        if not (8 <= hour < 20):
            return False, f"outside_local_send_window:{hour}h"

    # Weryfikacja adresu na końcu: nie odpytujemy DNS/SMTP, gdy wysyłka
    # i tak jest zablokowana limitami albo oknem czasowym.
    allowed, verification = pre_send_check(
        db, email, lead_id=lead_id,
        provider_id=str(provider.get("provider_id") or ""),
    )
    if not allowed:
        return False, f"email_verification:{verification.reason}"

    return True, "ok"
