"""Weryfikacja adresów e-mail przed wysyłką ofert + suppression list.

Cel: nie wysyłać na adresy nieaktualne, nieistniejące ani na zapchane
skrzynki, żeby chronić jakość domeny nadawczej (bounce rate).

Warstwy, w kolejności:
1. Suppression list w SQLite (``email_suppressions``) — hard bounce,
   mailbox full, user unknown, complained, suppressed w Resend oraz
   nieprawidłowa składnia oznaczają "nigdy więcej". Soft bounce daje
   pauzę na kilka dni; po ``EMAIL_SOFT_BOUNCE_MAX`` próbach adres też
   trafia na stałe na listę.
2. Walidacja składni adresu.
3. MX domeny odbiorcy przez DNS-over-HTTPS (Cloudflare, zapasowo
   Google), z fallbackiem implicit-MX (A/AAAA) i wykryciem Null MX.
   Definicjny brak MX/A odrzuca adres; błąd samego zapytania DNS
   NIE odrzuca (wynik ``unverified``) — awaria DNS nie może zatrzymać
   wysyłki do dobrych adresów.
4. SMTP probe: połączenie na port 25 serwera MX, ``MAIL FROM`` +
   ``RCPT TO`` bez wysyłania wiadomości (``RSET``/``QUIT``). Wykrywa
   user unknown i mailbox full oraz catch-all (losowy adres w tej
   samej domenie też jest przyjmowany). W GitHub Actions wychodzący
   port 25 jest zwykle zablokowany (Azure), więc probe najczęściej
   kończy się wynikiem ``unverified`` i adres NIE jest odrzucany —
   wtedy decydują składnia + MX + suppression/bounce z Resend.

Adresy osobiste (Gmail, Hotmail, Outlook, Yahoo, UOL, ...) są w pełni
akceptowane: drobni przedsiębiorcy często mają tylko taką skrzynkę.
Adresy rolowe (contato@, atendimento@, info@, ...) i catch-all są
oznaczane niższą pewnością, ale nie odrzucane.

Wyniki są cache'owane w ``email_verification_cache`` (domyślnie 30 dni,
``unverified`` 24 h), żeby godzinne skanowanie nie odpytywało w kółko
tych samych serwerów. Suppression jest sprawdzana zawsze przed cache.

Zdarzenia dostaw z Resend trafiają tu dwiema drogami:
- polling na początku cyklu (``sync_resend_delivery_statuses``):
  lista suppressions Resend + statusy ostatnio wysłanych maili.
  To działa w GitHub Actions, gdzie baza jest cache'owana między
  przebiegami, a webhook nie ma dokąd trafić.
- webhook ``POST /api/webhooks/resend`` na wdrożonym API
  (``handle_resend_event``), podpis Svix weryfikowany w ``app.main``.
"""

from __future__ import annotations

import json
import logging
import re
import secrets
import smtplib
import time as _time
import socket
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import httpx

from app.config import settings
from app.database import Database, utc_now_iso

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Składnia / adresy rolowe
# ---------------------------------------------------------------------------

_LOCAL_RE = re.compile(r"^[A-Za-z0-9!#$%&'*+/=?^_`{|}~.-]+$")
_LABEL_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?$")
_TLD_RE = re.compile(r"^[A-Za-z]{2,}$")

ROLE_LOCALPARTS = {
    "abuse", "admin", "administracao", "atendimento", "comercial",
    "contato", "contact", "financeiro", "hello", "info", "mail",
    "marketing", "no-reply", "noreply", "office", "orcamento",
    "orcamentos", "postmaster", "sac", "sales", "service", "suporte",
    "support", "vendas", "webmaster",
}

# Powody permanentnej suppression (nigdy więcej nie wysyłamy).
PERMANENT_REASONS = {
    "hard_bounce", "mailbox_full", "user_unknown", "complained",
    "resend_suppressed", "syntax_invalid", "unsubscribed",
}


def normalize_email(email: str) -> str:
    return (email or "").strip().lower().strip("<>").rstrip(".")


def is_valid_syntax(email: str) -> bool:
    clean = normalize_email(email)
    if not clean or len(clean) > 254 or clean.count("@") != 1:
        return False
    local, domain = clean.split("@")
    if not local or len(local) > 64 or not domain or len(domain) > 253:
        return False
    if local.startswith(".") or local.endswith(".") or ".." in local:
        return False
    if not _LOCAL_RE.match(local):
        return False
    labels = domain.split(".")
    if len(labels) < 2 or not _TLD_RE.match(labels[-1]):
        return False
    return all(0 < len(label) <= 63 and _LABEL_RE.match(label) for label in labels)


def is_role_address(email: str) -> bool:
    local = normalize_email(email).split("@")[0]
    # contato.vendas@ / vendas-sp@ też traktujemy jako rolowe.
    base = re.split(r"[._+-]", local)[0]
    return local in ROLE_LOCALPARTS or base in ROLE_LOCALPARTS


# ---------------------------------------------------------------------------
# Wynik weryfikacji
# ---------------------------------------------------------------------------

@dataclass
class VerificationResult:
    email: str
    status: str  # valid | catch_all | unverified | invalid | suppressed | soft_paused
    reason: str
    confidence: str = "medium"  # high | medium | low | none
    is_role: bool = False
    is_catch_all: bool = False
    mx_hosts: List[str] = field(default_factory=list)
    smtp_code: Optional[int] = None
    detail: str = ""
    from_cache: bool = False

    @property
    def allowed(self) -> bool:
        # unverified = nie udało się potwierdzić (np. zablokowany port 25
        # w Actions, greylisting, awaria DNS) — nie odrzucamy dobrych adresów.
        return self.status in ("valid", "catch_all", "unverified")

    def as_dict(self) -> Dict[str, Any]:
        return {
            "email": self.email,
            "status": self.status,
            "reason": self.reason,
            "confidence": self.confidence,
            "is_role": self.is_role,
            "is_catch_all": self.is_catch_all,
            "mx_hosts": self.mx_hosts,
            "smtp_code": self.smtp_code,
            "detail": self.detail,
            "from_cache": self.from_cache,
            "allowed": self.allowed,
        }


# ---------------------------------------------------------------------------
# Suppression list
# ---------------------------------------------------------------------------

def _now() -> datetime:
    return datetime.now(timezone.utc)


def check_suppression(db: Database, email: str) -> Optional[Dict[str, Any]]:
    """Aktywny wpis suppression (permanentny albo trwająca pauza) lub None."""
    clean = normalize_email(email)
    row = db.fetch_one("SELECT * FROM email_suppressions WHERE email = ?", (clean,))
    if not row:
        return None
    if row["permanent"]:
        return row
    paused_until = row.get("paused_until") or ""
    if paused_until and paused_until > utc_now_iso():
        return row
    return None


def record_suppression(
    db: Database,
    email: str,
    reason: str,
    source: str = "",
    detail: str = "",
    permanent: bool = True,
) -> bool:
    """Dodaje/aktualizuje wpis suppression. Zwraca True, gdy wpis jest nowy
    albo zmienił się na permanentny."""
    clean = normalize_email(email)
    if not clean:
        return False
    now = utc_now_iso()
    existing = db.fetch_one(
        "SELECT * FROM email_suppressions WHERE email = ?", (clean,)
    )
    if existing and existing["permanent"] and permanent:
        db.execute(
            "UPDATE email_suppressions SET last_seen_at = ? WHERE email = ?",
            (now, clean),
        )
        return False
    if existing:
        db.execute(
            """
            UPDATE email_suppressions
            SET reason = ?, source = ?, detail = ?, permanent = ?,
                paused_until = CASE WHEN ? THEN NULL ELSE paused_until END,
                last_seen_at = ?
            WHERE email = ?
            """,
            (reason, source, detail[:500], 1 if permanent else existing["permanent"],
             1 if permanent else 0, now, clean),
        )
        return bool(permanent and not existing["permanent"])
    db.execute(
        """
        INSERT INTO email_suppressions
            (email, reason, source, detail, permanent, soft_bounce_count,
             paused_until, first_seen_at, last_seen_at)
        VALUES (?, ?, ?, ?, ?, 0, NULL, ?, ?)
        """,
        (clean, reason, source, detail[:500], 1 if permanent else 0, now, now),
    )
    return True


def record_soft_bounce(
    db: Database, email: str, source: str = "", detail: str = ""
) -> Dict[str, Any]:
    """Soft bounce: pauza na kilka dni; po limicie prób — suppression na stałe."""
    clean = normalize_email(email)
    now = utc_now_iso()
    existing = db.fetch_one(
        "SELECT * FROM email_suppressions WHERE email = ?", (clean,)
    )
    if existing and existing["permanent"]:
        return {"email": clean, "permanent": True, "soft_bounce_count": existing["soft_bounce_count"]}
    count = (int(existing["soft_bounce_count"]) if existing else 0) + 1
    max_tries = max(1, int(settings.email_soft_bounce_max))
    if count >= max_tries:
        record_suppression(
            db, clean, "soft_bounce_limit", source=source,
            detail=f"{count} soft bounces; last: {detail}"[:500], permanent=True,
        )
        db.execute(
            "UPDATE email_suppressions SET soft_bounce_count = ? WHERE email = ?",
            (count, clean),
        )
        return {"email": clean, "permanent": True, "soft_bounce_count": count}
    paused_until = (_now() + timedelta(days=max(1, int(settings.email_soft_bounce_pause_days)))).isoformat()
    if existing:
        db.execute(
            """
            UPDATE email_suppressions
            SET reason = 'soft_bounce', source = ?, detail = ?,
                soft_bounce_count = ?, paused_until = ?, last_seen_at = ?
            WHERE email = ?
            """,
            (source, detail[:500], count, paused_until, now, clean),
        )
    else:
        db.execute(
            """
            INSERT INTO email_suppressions
                (email, reason, source, detail, permanent, soft_bounce_count,
                 paused_until, first_seen_at, last_seen_at)
            VALUES (?, 'soft_bounce', ?, ?, 0, ?, ?, ?, ?)
            """,
            (clean, source, detail[:500], count, paused_until, now, now),
        )
    return {
        "email": clean, "permanent": False,
        "soft_bounce_count": count, "paused_until": paused_until,
    }


def clear_soft_bounce_state(db: Database, email: str) -> None:
    """Udostarczony mail kasuje licznik soft bounce'ów i pauzę (nie permanent)."""
    db.execute(
        """
        UPDATE email_suppressions
        SET soft_bounce_count = 0, paused_until = NULL
        WHERE email = ? AND permanent = 0
        """,
        (normalize_email(email),),
    )


# ---------------------------------------------------------------------------
# Zdarzenia dostaw (Resend webhook / polling) -> suppression
# ---------------------------------------------------------------------------

_MAILBOX_FULL_HINTS = (
    "mailboxfull", "mailbox full", "over quota", "quota exceeded",
    "insufficient storage", "5.2.2", "4.2.2", "mailbox is full",
    "user is over quota", "storage full",
)
_USER_UNKNOWN_HINTS = (
    "noemail", "user unknown", "unknown user", "no such user",
    "no such mailbox", "mailbox unavailable", "mailbox not found",
    "recipient address rejected", "invalid recipient", "user not found",
    "does not exist", "5.1.1", "5.1.2", "5.1.3", "5.1.10", "no mailbox",
)
_SUPPRESSED_HINTS = (
    "suppressed", "suppression list", "onaccountsuppressionlist",
)


def classify_bounce(
    bounce_type: str = "", sub_type: str = "", message: str = ""
) -> str:
    """Zwraca kategorię: mailbox_full | user_unknown | resend_suppressed |
    hard_bounce | soft_bounce."""
    text = f"{sub_type} {message}".lower().replace("_", "").replace("-", " ")
    compact = text.replace(" ", "")
    if any(h.replace(" ", "") in compact for h in _MAILBOX_FULL_HINTS):
        return "mailbox_full"
    if any(h.replace(" ", "") in compact for h in _SUPPRESSED_HINTS):
        return "resend_suppressed"
    if any(h.replace(" ", "") in compact for h in _USER_UNKNOWN_HINTS):
        return "user_unknown"
    if (bounce_type or "").strip().lower() == "permanent":
        return "hard_bounce"
    # Transient i Undetermined: pauza, po limicie prób suppression.
    return "soft_bounce"


def record_delivery_event(
    db: Database,
    email: str,
    event_type: str,
    bounce_type: str = "",
    detail: str = "",
    provider_message_id: str = "",
) -> Dict[str, Any]:
    """Zapisuje zdarzenie dostawy (z deduplikacją) i stosuje suppression.

    event_type: bounced | complained | suppressed | delivered |
    delivery_delayed | failed | opened | clicked.
    """
    clean = normalize_email(email)
    event = (event_type or "").strip().lower()
    if not clean or not event:
        return {"recorded": False, "action": "ignored"}
    if provider_message_id:
        dup = db.fetch_one(
            """
            SELECT id FROM email_delivery_events
            WHERE provider_message_id = ? AND event_type = ? AND email = ?
            """,
            (provider_message_id, event, clean),
        )
        if dup:
            return {"recorded": False, "action": "duplicate"}
    db.execute(
        """
        INSERT OR IGNORE INTO email_delivery_events
            (email, event_type, bounce_type, detail, provider_message_id, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (clean, event, bounce_type, detail[:500], provider_message_id, utc_now_iso()),
    )

    action = "none"
    if event == "complained":
        record_suppression(db, clean, "complained", source="resend", detail=detail)
        action = "suppressed_permanent"
    elif event == "suppressed":
        record_suppression(db, clean, "resend_suppressed", source="resend", detail=detail)
        action = "suppressed_permanent"
    elif event == "bounced":
        category = classify_bounce(bounce_type, "", detail)
        if category == "soft_bounce":
            outcome = record_soft_bounce(db, clean, source="resend", detail=detail)
            action = "suppressed_permanent" if outcome["permanent"] else "soft_bounce_paused"
        else:
            record_suppression(db, clean, category, source="resend", detail=detail)
            action = "suppressed_permanent"
    elif event in ("delivered", "opened", "clicked"):
        clear_soft_bounce_state(db, clean)
        action = "soft_state_cleared"
    elif event == "failed":
        lowered = detail.lower()
        if "invalid" in lowered and ("recipient" in lowered or "email" in lowered or "to" in lowered):
            record_suppression(db, clean, "user_unknown", source="resend_failed", detail=detail)
            action = "suppressed_permanent"
        elif "suppress" in lowered:
            record_suppression(db, clean, "resend_suppressed", source="resend_failed", detail=detail)
            action = "suppressed_permanent"
    # delivery_delayed: Resend jeszcze próbuje — bez pauzy/suppression.
    return {"recorded": True, "action": action, "email": clean, "event_type": event}


def handle_resend_event(db: Database, payload: Dict[str, Any]) -> Dict[str, Any]:
    """Obsługa payloadu webhooka Resend ({type, created_at, data})."""
    event_type = str(payload.get("type") or "")
    data = payload.get("data") or {}
    recipients = data.get("to") or []
    if isinstance(recipients, str):
        recipients = [recipients]
    message_id = str(data.get("email_id") or data.get("id") or "")
    bounce = data.get("bounce") or {}
    detail_parts = [
        str(bounce.get("subType") or ""),
        str(bounce.get("message") or ""),
        " ".join(bounce.get("diagnosticCode") or [])
        if isinstance(bounce.get("diagnosticCode"), list)
        else str(bounce.get("diagnosticCode") or ""),
        str((data.get("failed") or {}).get("reason") or ""),
        str((data.get("suppressed") or {}).get("reason") or ""),
    ]
    detail = " ".join(p for p in detail_parts if p).strip()

    if event_type == "suppression.added":
        email = normalize_email(str(data.get("email") or ""))
        if email:
            record_suppression(
                db, email, "resend_suppressed", source="resend_webhook",
                detail=str(data.get("origin") or ""),
            )
            return {"handled": True, "type": event_type,
                    "results": [{"recorded": True, "action": "suppressed_permanent",
                                 "email": email}]}
        return {"handled": False, "type": event_type, "results": []}
    mapped = {
        "email.bounced": "bounced",
        "email.complained": "complained",
        "email.suppressed": "suppressed",
        "email.delivered": "delivered",
        "email.delivery_delayed": "delivery_delayed",
        "email.failed": "failed",
        "email.opened": "opened",
        "email.clicked": "clicked",
    }.get(event_type)
    if not mapped:
        return {"handled": False, "type": event_type, "results": []}
    results = [
        record_delivery_event(
            db, str(rcpt), mapped,
            bounce_type=str(bounce.get("type") or ""),
            detail=detail, provider_message_id=message_id,
        )
        for rcpt in recipients
    ]
    return {"handled": True, "type": event_type, "results": results}


# ---------------------------------------------------------------------------
# DNS-over-HTTPS (MX)
# ---------------------------------------------------------------------------

_DOH_ENDPOINTS = (
    "https://cloudflare-dns.com/dns-query",
    "https://dns.google/resolve",
)


def _dns_lookup(domain: str, record_type: str) -> Optional[List[Dict[str, Any]]]:
    """Zapytanie DoH. None = zapytanie się nie powiodło (nie odrzucamy),
    [] = definitywnie brak rekordów / NXDOMAIN."""
    for endpoint in _DOH_ENDPOINTS:
        try:
            resp = httpx.get(
                endpoint,
                params={"name": domain, "type": record_type},
                headers={"Accept": "application/dns-json"},
                timeout=5.0,
            )
            if resp.status_code != 200:
                continue
            payload = resp.json()
            status = payload.get("Status")
            if status == 3:  # NXDOMAIN
                return []
            if status != 0:  # SERVFAIL itd. — spróbuj drugi resolver
                continue
            return payload.get("Answer") or []
        except Exception:
            continue
    return None


_MX_CACHE: Dict[str, Tuple[float, Optional[List[str]], str]] = {}
_MX_CACHE_TTL_SECONDS = 3600.0


def lookup_mx_hosts(domain: str) -> Tuple[Optional[List[str]], str]:
    """(hosty MX posortowane wg priorytetu | None przy błędzie DNS, powód).

    Powód: ok | implicit_mx | null_mx | no_mx | dns_lookup_failed.
    Wynik cache'owany w procesie na godzinę (godzinny przebieg sprawdza
    wielu usługodawców z tej samej domeny, np. gmail.com).
    """
    cached = _MX_CACHE.get(domain)
    if cached and cached[0] > _time.monotonic():
        return cached[1], cached[2]
    hosts, reason = _lookup_mx_hosts_uncached(domain)
    if hosts is not None:  # błędów DNS nie cache'ujemy
        _MX_CACHE[domain] = (_time.monotonic() + _MX_CACHE_TTL_SECONDS, hosts, reason)
    return hosts, reason


def _lookup_mx_hosts_uncached(domain: str) -> Tuple[Optional[List[str]], str]:
    answers = _dns_lookup(domain, "MX")
    if answers is None:
        return None, "dns_lookup_failed"
    hosts: List[Tuple[int, str]] = []
    for answer in answers:
        if int(answer.get("type") or 15) != 15:
            continue
        data = str(answer.get("data") or "").strip()
        parts = data.split()
        if len(parts) != 2:
            continue
        try:
            priority = int(parts[0])
        except ValueError:
            continue
        host = parts[1].rstrip(".").lower()
        if host in ("", "."):
            return [], "null_mx"  # RFC 7505: domena nie przyjmuje poczty
        hosts.append((priority, host))
    if hosts:
        return [h for _, h in sorted(hosts)], "ok"
    # Brak MX: RFC 5321 implicit MX — domena sama przyjmuje pocztę (A/AAAA).
    for record_type in ("A", "AAAA"):
        records = _dns_lookup(domain, record_type)
        if records is None:
            return None, "dns_lookup_failed"
        if records:
            return [domain], "implicit_mx"
    return [], "no_mx"


# ---------------------------------------------------------------------------
# SMTP probe (RCPT TO bez wysyłki)
# ---------------------------------------------------------------------------

def _probe_mail_from() -> str:
    configured = settings.email_verification_mail_from
    if configured and is_valid_syntax(configured):
        return normalize_email(configured)
    match = re.search(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+", settings.email_from or "")
    domain = match.group(0).split("@")[-1] if match else "serviceapp.mobi"
    return f"postmaster@{domain}"


def _classify_rcpt(code: int, message: str) -> Tuple[str, str]:
    """(status, reason) dla odpowiedzi na RCPT TO."""
    text = (message or "").lower()
    compact = text.replace(" ", "").replace("-", "").replace("_", "")
    if code in (250, 251):
        return "accepted", "ok"
    if code == 252:
        return "accepted_unverified", "smtp_cannot_verify"
    if any(h.replace(" ", "") in compact for h in _MAILBOX_FULL_HINTS) or code == 552:
        return "invalid", "mailbox_full"
    if any(h.replace(" ", "") in compact for h in _USER_UNKNOWN_HINTS):
        return "invalid", "user_unknown"
    if code in (550, 551, 553) and "mailbox" in text:
        return "invalid", "user_unknown"
    if 400 <= code < 500:
        # Greylisting / chwilowa niedostępność / rate limit — nie odrzucamy.
        return "unverified", "smtp_temporary"
    if code >= 500:
        # Polityka serwera (SPF/IP/reputacja probe'a) — nie dowód, że
        # skrzynka nie istnieje. Nie odrzucamy.
        return "unverified", "smtp_policy_rejected"
    return "unverified", "smtp_unexpected_response"


def _smtp_probe_one_host(
    host: str, email: str, timeout: float
) -> Tuple[str, str, Optional[int], str, bool]:
    """Probe jednego MX. Zwraca (status, reason, smtp_code, detail, catch_all).

    status: accepted | accepted_unverified | invalid | unverified
    """
    mail_from = _probe_mail_from()
    helo_domain = mail_from.split("@")[-1]
    try:
        with smtplib.SMTP(host, 25, timeout=timeout) as server:
            server.ehlo(helo_domain)
            code, msg = server.mail(mail_from)
            if code >= 400:
                return (
                    "unverified", "smtp_policy_rejected", code,
                    f"MAIL FROM rejected: {code} {msg!r}"[:300], False,
                )
            code, msg = server.rcpt(email)
            message = msg.decode("utf-8", "replace") if isinstance(msg, bytes) else str(msg)
            status, reason = _classify_rcpt(code, message)
            if status != "accepted":
                try:
                    server.rset()
                except Exception:
                    pass
                return status, reason, code, f"RCPT TO: {code} {message}"[:300], False
            # Catch-all: losowy, na pewno nieistniejący adres w tej domenie.
            catch_all = False
            try:
                server.rset()
                server.mail(mail_from)
                probe_local = f"serviceapp-verify-{secrets.token_hex(6)}"
                domain = email.split("@")[-1]
                probe_code, _ = server.rcpt(f"{probe_local}@{domain}")
                catch_all = probe_code in (250, 251)
                server.rset()
            except Exception:
                catch_all = False
            return "accepted", "ok", code, f"RCPT TO accepted: {code}", catch_all
    except (socket.timeout, TimeoutError, ConnectionError, OSError,
            smtplib.SMTPException) as exc:
        # Zablokowany port 25 (GitHub Actions/Azure), timeout, odmowa
        # połączenia: wynik unverified, adres NIE jest odrzucany.
        return "unverified", "smtp_unreachable", None, f"{type(exc).__name__}: {exc}"[:300], False


def smtp_probe(
    email: str, mx_hosts: List[str]
) -> Tuple[str, str, Optional[int], str, bool]:
    """Probe maks. 2 pierwszych MX; definitywna odpowiedź kończy sprawdzanie."""
    timeout = max(1.0, float(settings.email_smtp_probe_timeout_seconds))
    last: Tuple[str, str, Optional[int], str, bool] = (
        "unverified", "smtp_unreachable", None, "no MX hosts", False,
    )
    for host in mx_hosts[:2]:
        started = _time.monotonic()
        last = _smtp_probe_one_host(host, email, timeout)
        if last[0] in ("accepted", "accepted_unverified", "invalid"):
            return last
        if last[1] == "smtp_temporary":
            return last  # greylisting: drugi MX powie to samo
        if _time.monotonic() - started >= timeout * 0.9:
            # Timeout połączenia (typowo zablokowany port 25 w GitHub
            # Actions): drugi MX skończy tak samo, nie palimy kolejnego
            # timeoutu na każdego usługodawcę.
            return last
    return last


# ---------------------------------------------------------------------------
# Cache + główna weryfikacja
# ---------------------------------------------------------------------------

def _cache_get(db: Database, email: str) -> Optional[VerificationResult]:
    row = db.fetch_one(
        "SELECT * FROM email_verification_cache WHERE email = ?", (email,)
    )
    if not row or (row.get("expires_at") or "") <= utc_now_iso():
        return None
    try:
        mx_hosts = json.loads(row.get("mx_hosts") or "[]")
    except Exception:
        mx_hosts = []
    return VerificationResult(
        email=email, status=row["status"], reason=row["reason"],
        confidence=row["confidence"], is_role=bool(row["is_role"]),
        is_catch_all=bool(row["is_catch_all"]), mx_hosts=mx_hosts,
        smtp_code=row.get("smtp_code"), detail=row.get("detail") or "",
        from_cache=True,
    )


def _cache_put(db: Database, result: VerificationResult) -> None:
    if result.status == "unverified":
        ttl = timedelta(hours=max(1, int(settings.email_verification_unverified_ttl_hours)))
    else:
        ttl = timedelta(days=max(1, int(settings.email_verification_cache_ttl_days)))
    now = _now()
    db.execute(
        """
        INSERT INTO email_verification_cache
            (email, status, reason, confidence, is_role, is_catch_all,
             mx_hosts, smtp_code, detail, checked_at, expires_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(email) DO UPDATE SET
            status=excluded.status, reason=excluded.reason,
            confidence=excluded.confidence, is_role=excluded.is_role,
            is_catch_all=excluded.is_catch_all, mx_hosts=excluded.mx_hosts,
            smtp_code=excluded.smtp_code, detail=excluded.detail,
            checked_at=excluded.checked_at, expires_at=excluded.expires_at
        """,
        (
            result.email, result.status, result.reason, result.confidence,
            1 if result.is_role else 0, 1 if result.is_catch_all else 0,
            json.dumps(result.mx_hosts), result.smtp_code,
            result.detail[:500], now.isoformat(), (now + ttl).isoformat(),
        ),
    )


def _downgrade(confidence: str) -> str:
    return {"high": "medium", "medium": "low"}.get(confidence, confidence)


def verify_email_address(
    db: Database, email: str, force: bool = False
) -> VerificationResult:
    """Pełna weryfikacja przed wysyłką (suppression -> składnia -> MX -> SMTP)."""
    clean = normalize_email(email)
    role = is_role_address(clean) if "@" in clean else False

    if not settings.email_verification_enabled:
        return VerificationResult(
            clean, "unverified", "verification_disabled",
            confidence="low", is_role=role,
        )

    suppression = check_suppression(db, clean)
    if suppression:
        status = "suppressed" if suppression["permanent"] else "soft_paused"
        return VerificationResult(
            clean, status, str(suppression["reason"]), confidence="none",
            is_role=role,
            detail=(
                f"suppression source={suppression.get('source') or ''} "
                f"paused_until={suppression.get('paused_until') or ''} "
                f"{suppression.get('detail') or ''}"
            ).strip(),
        )

    if not is_valid_syntax(clean):
        record_suppression(
            db, clean, "syntax_invalid", source="pre_send_verification",
            detail="invalid email syntax",
        )
        return VerificationResult(
            clean, "invalid", "syntax_invalid", confidence="none", is_role=role,
        )

    if not force:
        cached = _cache_get(db, clean)
        if cached:
            return cached

    domain = clean.split("@")[-1]
    mx_hosts, mx_reason = lookup_mx_hosts(domain)
    if mx_hosts is None:
        result = VerificationResult(
            clean, "unverified", "dns_lookup_failed", confidence="low",
            is_role=role, detail="DNS-over-HTTPS lookup failed; not rejecting",
        )
        _cache_put(db, result)
        return result
    if not mx_hosts:
        result = VerificationResult(
            clean, "invalid", mx_reason, confidence="none", is_role=role,
            detail=f"domain {domain} does not accept mail ({mx_reason})",
        )
        _cache_put(db, result)
        return result

    if not settings.email_smtp_probe_enabled:
        result = VerificationResult(
            clean, "valid", "mx_ok_smtp_probe_disabled",
            confidence="low" if role else "medium", is_role=role,
            mx_hosts=mx_hosts, detail=f"MX ok ({mx_reason}); SMTP probe disabled",
        )
        _cache_put(db, result)
        return result

    status, reason, code, detail, catch_all = smtp_probe(clean, mx_hosts)
    if status == "invalid":
        # user_unknown / mailbox_full z probe'a: nigdy więcej nie wysyłamy.
        record_suppression(
            db, clean, reason, source="smtp_probe", detail=detail,
        )
        result = VerificationResult(
            clean, "invalid", reason, confidence="none", is_role=role,
            mx_hosts=mx_hosts, smtp_code=code, detail=detail,
        )
    elif status == "accepted":
        confidence = "low" if catch_all else "high"
        if role:
            confidence = _downgrade(confidence)
        result = VerificationResult(
            clean, "catch_all" if catch_all else "valid",
            "catch_all" if catch_all else "ok",
            confidence=confidence, is_role=role, is_catch_all=catch_all,
            mx_hosts=mx_hosts, smtp_code=code, detail=detail,
        )
    elif status == "accepted_unverified":
        result = VerificationResult(
            clean, "unverified", reason, confidence="low", is_role=role,
            mx_hosts=mx_hosts, smtp_code=code, detail=detail,
        )
    else:
        # Port 25 zablokowany / greylisting / polityka serwera: MX jest OK,
        # więc wysyłamy, ale z niższą pewnością i krótkim TTL cache.
        result = VerificationResult(
            clean, "unverified", reason,
            confidence="low" if role else "medium", is_role=role,
            mx_hosts=mx_hosts, smtp_code=code,
            detail=f"MX ok ({mx_reason}); SMTP probe inconclusive: {detail}",
        )
    _cache_put(db, result)
    return result


def log_send_skip(
    db: Database, email: str, reason: str,
    lead_id: str = "", provider_id: str = "",
) -> None:
    db.execute(
        """
        INSERT INTO email_send_skips (email, reason, lead_id, provider_id, created_at)
        VALUES (?, ?, ?, ?, ?)
        """,
        (normalize_email(email), reason, lead_id or "", provider_id or "", utc_now_iso()),
    )
    logger.info(
        "email verification: skipping send to %s reason=%s lead=%s provider=%s",
        normalize_email(email), reason, lead_id, provider_id,
    )


def pre_send_check(
    db: Database, email: str, lead_id: str = "", provider_id: str = "",
    log_skip: bool = True,
) -> Tuple[bool, VerificationResult]:
    """Bramka przed wysyłką. Loguje powód pominięcia do raportu dziennego."""
    result = verify_email_address(db, email)
    if result.status == "unverified":
        # Learning loop: przy podwyższonym bounce rate (slow/pause)
        # zaostrzamy weryfikację — 'unverified' (np. zablokowany port 25)
        # nie przechodzi, dopóki reputacja się nie poprawi.
        from app.modules import learning

        if learning.reputation_state(db)["strict_verification"]:
            result = VerificationResult(
                result.email, "unverified_strict",
                "strict_verification_bounce_elevated",
                confidence="none", is_role=result.is_role,
                detail="learning loop strict mode: unverified address rejected",
            )
    if not result.allowed and log_skip:
        log_send_skip(db, result.email, result.reason, lead_id, provider_id)
    return result.allowed, result


# ---------------------------------------------------------------------------
# Polling Resend (działa w GitHub Actions, bez webhooka)
# ---------------------------------------------------------------------------

def sync_resend_delivery_statuses(db: Database) -> Dict[str, Any]:
    """Pobiera z Resend suppression listę i statusy ostatnich wysyłek.

    Hard bounce/complaint/manual z listy suppressions Resend oraz
    bounced/complained/suppressed z pollingu trafiają do lokalnej
    suppression list, zanim wyślemy kolejne oferty. Błędy API nie
    blokują cyklu (fail open, liczone w wyniku). 429 zatrzymuje polling.
    """
    summary: Dict[str, Any] = {
        "enabled": bool(settings.resend_delivery_sync_enabled),
        "suppressions_imported": 0,
        "emails_polled": 0,
        "events_recorded": 0,
        "errors": 0,
    }
    if (
        not settings.resend_delivery_sync_enabled
        or not settings.resend_api_key
        or settings.dry_run
        or settings.email_provider != "resend"
    ):
        summary["skipped"] = True
        return summary

    headers = {"Authorization": f"Bearer {settings.resend_api_key}"}
    limit = max(1, int(settings.resend_delivery_sync_limit))

    # 1) Suppression list Resend (bounce / complaint / manual), z paginacją.
    try:
        seen_ids = set()
        after = ""
        for _page in range(5):
            params: Dict[str, Any] = {"limit": min(limit, 100)}
            if after:
                params["after"] = after
            resp = httpx.get(
                "https://api.resend.com/suppressions",
                params=params, headers=headers, timeout=10.0,
            )
            if resp.status_code == 429:
                summary["errors"] += 1
                summary["rate_limited"] = True
                return summary
            if resp.status_code >= 400:
                summary["errors"] += 1
                break
            payload = resp.json()
            entries = payload.get("data") if isinstance(payload, dict) else payload
            entries = [e for e in (entries or []) if isinstance(e, dict)]
            new_entries = [
                e for e in entries if str(e.get("id") or "") not in seen_ids
            ]
            if not new_entries:
                break
            seen_ids.update(str(e.get("id") or "") for e in entries)
            after = str(entries[-1].get("id") or "")
            for entry in new_entries:
                email = normalize_email(str(entry.get("email") or ""))
                if not email:
                    continue
                origin = str(entry.get("origin") or entry.get("reason") or "").lower()
                reason = {
                    "bounce": "hard_bounce",
                    "complaint": "complained",
                }.get(origin, "resend_suppressed")
                if record_suppression(
                    db, email, reason, source="resend_suppressions_api",
                    detail=f"origin={origin}",
                ):
                    summary["suppressions_imported"] += 1
            if len(entries) < min(limit, 100) or not after:
                break
    except Exception as exc:  # sieć/API — nie blokujemy wysyłki
        summary["errors"] += 1
        logger.warning("Resend suppressions sync failed: %s", exc)

    # 2) Statusy ostatnio wysłanych maili bez finalnego wyniku.
    cutoff = (_now() - timedelta(days=14)).isoformat()
    rows = db.fetch_all(
        """
        SELECT se.email_id, se.provider_message_id, p.email AS provider_email
        FROM sent_emails se
        JOIN providers p ON p.provider_id = se.provider_id
        WHERE se.provider_message_id != ''
          AND se.delivery_status IN ('', 'sent', 'delivery_delayed', 'queued', 'scheduled')
          AND se.sent_at >= ?
        ORDER BY se.sent_at DESC
        LIMIT ?
        """,
        (cutoff, limit),
    )
    for row in rows:
        message_id = row["provider_message_id"]
        try:
            resp = httpx.get(
                f"https://api.resend.com/emails/{message_id}",
                headers=headers, timeout=10.0,
            )
        except Exception as exc:
            summary["errors"] += 1
            logger.warning("Resend email status poll failed: %s", exc)
            continue
        if resp.status_code == 429:
            summary["errors"] += 1
            summary["rate_limited"] = True
            break
        if resp.status_code >= 400:
            summary["errors"] += 1
            continue
        summary["emails_polled"] += 1
        payload = resp.json() if resp.content else {}
        last_event = str(payload.get("last_event") or "").strip().lower()
        if not last_event:
            continue
        db.execute(
            "UPDATE sent_emails SET delivery_status = ? WHERE email_id = ?",
            (last_event, row["email_id"]),
        )
        if last_event in (
            "bounced", "complained", "suppressed", "delivered",
            "delivery_delayed", "failed", "opened", "clicked",
        ):
            bounce = payload.get("bounce") or {}
            detail = " ".join(
                str(bounce.get(k) or "") for k in ("subType", "message")
            ).strip()
            outcome = record_delivery_event(
                db, row["provider_email"], last_event,
                bounce_type=str(bounce.get("type") or ""),
                detail=detail, provider_message_id=message_id,
            )
            if outcome.get("recorded"):
                summary["events_recorded"] += 1
    return summary


# ---------------------------------------------------------------------------
# Wspólna suppression dla São Paulo i Rio (osobne bazy SQLite)
# ---------------------------------------------------------------------------

def merge_suppression_state(db_a: Database, db_b: Database) -> Dict[str, int]:
    """Scala suppression listę i cache weryfikacji między dwiema bazami
    (SP i Rio), w obie strony. Permanentny wpis zawsze wygrywa, licznik
    soft bounce'ów bierze większą wartość, pauza — późniejszą datę."""
    merged = {"suppressions": 0, "cache_entries": 0}
    for source, target in ((db_a, db_b), (db_b, db_a)):
        for row in source.fetch_all("SELECT * FROM email_suppressions"):
            existing = target.fetch_one(
                "SELECT * FROM email_suppressions WHERE email = ?", (row["email"],)
            )
            if not existing:
                target.execute(
                    """
                    INSERT INTO email_suppressions
                        (email, reason, source, detail, permanent,
                         soft_bounce_count, paused_until, first_seen_at, last_seen_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (row["email"], row["reason"], row["source"], row["detail"],
                     row["permanent"], row["soft_bounce_count"],
                     row["paused_until"], row["first_seen_at"], row["last_seen_at"]),
                )
                merged["suppressions"] += 1
                continue
            permanent = 1 if (existing["permanent"] or row["permanent"]) else 0
            winner = row if row["permanent"] and not existing["permanent"] else existing
            paused_until = None if permanent else max(
                existing["paused_until"] or "", row["paused_until"] or ""
            ) or None
            target.execute(
                """
                UPDATE email_suppressions
                SET reason = ?, source = ?, detail = ?, permanent = ?,
                    soft_bounce_count = ?, paused_until = ?,
                    first_seen_at = ?, last_seen_at = ?
                WHERE email = ?
                """,
                (
                    winner["reason"], winner["source"], winner["detail"],
                    permanent,
                    max(int(existing["soft_bounce_count"]), int(row["soft_bounce_count"])),
                    paused_until,
                    min(existing["first_seen_at"], row["first_seen_at"]),
                    max(existing["last_seen_at"], row["last_seen_at"]),
                    row["email"],
                ),
            )
        for row in source.fetch_all("SELECT * FROM email_verification_cache"):
            existing = target.fetch_one(
                "SELECT checked_at FROM email_verification_cache WHERE email = ?",
                (row["email"],),
            )
            if existing and (existing["checked_at"] or "") >= (row["checked_at"] or ""):
                continue
            target.execute(
                """
                INSERT INTO email_verification_cache
                    (email, status, reason, confidence, is_role, is_catch_all,
                     mx_hosts, smtp_code, detail, checked_at, expires_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(email) DO UPDATE SET
                    status=excluded.status, reason=excluded.reason,
                    confidence=excluded.confidence, is_role=excluded.is_role,
                    is_catch_all=excluded.is_catch_all, mx_hosts=excluded.mx_hosts,
                    smtp_code=excluded.smtp_code, detail=excluded.detail,
                    checked_at=excluded.checked_at, expires_at=excluded.expires_at
                """,
                (row["email"], row["status"], row["reason"], row["confidence"],
                 row["is_role"], row["is_catch_all"], row["mx_hosts"],
                 row["smtp_code"], row["detail"], row["checked_at"],
                 row["expires_at"]),
            )
            merged["cache_entries"] += 1
    return merged
