from __future__ import annotations

import hashlib
import smtplib
import uuid
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Any, Dict, Tuple

import httpx

from app.config import PROFESSIONS, settings
from app.database import Database, utc_now_iso
from app.modules.payments import create_stripe_checkout_session, format_currency_amount


def _choose_ab_version(lead_id: str, provider_id: str) -> str:
    """Deterministyczny podział A/B/C (33% / 33% / 33%)."""
    h = int(hashlib.md5(f"{lead_id}:{provider_id}".encode("utf-8")).hexdigest(), 16)
    return ("A", "B", "C")[h % 3]


def _location_label(lead: Dict[str, Any]) -> str:
    bairro = (lead.get("neighborhood") or "").strip()
    city = (lead.get("city") or "São Paulo").strip()
    return f"{bairro}, {city}" if bairro else city


def _profession_label(slug: str) -> str:
    cfg = PROFESSIONS.get(slug)
    return cfg.label_pt if cfg else slug


def _urgency_label(urgency: str) -> str:
    return {
        "urgente": "Urgente (hoje / imediato)",
        "hoje": "Hoje / amanhã",
        "esta_semana": "Esta semana",
        "flexivel": "Flexível",
    }.get(urgency, urgency)


def _language_label(lang: str) -> str:
    return {
        "pt": "Português",
        "en": "Inglês (English)",
        "es": "Espanhol (Español)",
        "pl": "Polonês (Polski)",
    }.get((lang or "pt").lower(), lang)


def render_email_step(
    email_id: str,
    step: int,
    lead: Dict[str, Any],
    provider: Dict[str, Any],
    distance_km: float,
    weekly_count: int = 3,
) -> Tuple[str, str, str]:
    """
    Zwraca (subject_version, subject, html_body) w języku portugalskim (PT-BR) dla São Paulo.
    Link pobierania aplikacji prowadzi przez tracker bezpośrednio na https://mobile.serviceapp.mobi?ref=lead_id.
    """
    first_name = provider["name"].split()[0]
    prof = _profession_label(lead["service_category"])
    loc = _location_label(lead)
    dist_str = f"{distance_km:.1f} km"
    val_brl = int(lead.get("estimated_value_brl") or 300)
    price_label = format_currency_amount(int(settings.lead_price_brl) * 100, "brl")

    is_public_backend = (
        settings.public_base_url.startswith("https://")
        and "127.0.0.1" not in settings.public_base_url
        and "localhost" not in settings.public_base_url
    )

    # Jeśli ustawiony jest STRIPE_SECRET_KEY -> generujemy bezpośredni link Stripe Checkout
    # z dokładną ceną produktu z Brazylii (STRIPE_PRODUCT_ID = prod_ScqCtPDg6FFrTI).
    stripe_url = None
    if settings.stripe_secret_key:
        try:
            session = create_stripe_checkout_session(lead=lead, provider_id=provider["provider_id"])
            stripe_url = session.get("url")
            if session.get("price_formatted"):
                price_label = session["price_formatted"]
        except Exception:
            stripe_url = None

    if is_public_backend:
        buy_url = stripe_url or f"{settings.public_base_url}/track/click/{email_id}?target=buy"
        download_url = f"{settings.public_base_url}/track/click/{email_id}?target=download"
        unsub_url = f"{settings.public_base_url}/unsubscribe/{provider['provider_id']}"
        open_pixel_html = f'<img src="{settings.public_base_url}/track/open/{email_id}.gif" width="1" height="1" alt="" style="display:none;" />'
    else:
        base_app = settings.serviceapp_download_url.rstrip("/") + "/"
        buy_url = stripe_url or f"{base_app}?ref={lead['lead_id']}&action=buy&pid={provider['provider_id']}"
        download_url = f"{base_app}?ref={lead['lead_id']}&pid={provider['provider_id']}"
        unsub_url = f"mailto:office@serviceapp.mobi?subject=Descadastrar%20ServiceApp%20({provider['email']})"
        open_pixel_html = ""

    if step == 1:
        version = _choose_ab_version(lead["lead_id"], provider["provider_id"])
        if version == "A":
            subject = f"Novo pedido perto de você: {prof} em {loc} ({dist_str})"
        elif version == "B":
            subject = f"URGENTE: Cliente em {loc} procura {prof} ({dist_str})"
        else:
            subject = f"Pedido de ~R$ {val_brl} em {loc} aguardando {prof} ({dist_str})"

        html = f"""<!DOCTYPE html>
<html lang="pt-BR">
<body style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; color: #1f2937; background:#f8fafc; padding: 24px;">
  <div style="max-width: 600px; margin: 0 auto; background: #ffffff; border-radius: 12px; padding: 28px; border: 1px solid #e5e7eb;">
    <p style="margin-top:0; font-size: 16px;">Olá <strong>{first_name}</strong>,</p>
    <p style="font-size: 15px; line-height: 1.5;">
      Encontramos um novo cliente em <strong>{loc}</strong> que combina com a sua especialidade (<strong>{prof}</strong>) e está a apenas <strong>{dist_str}</strong> de você.
    </p>

    <div style="background: #f1f5f9; border-left: 4px solid #2563eb; padding: 16px; border-radius: 8px; margin: 20px 0;">
      <div style="font-size: 12px; text-transform: uppercase; color: #2563eb; font-weight: 700; letter-spacing: 0.05em;">
        PEDIDO #{lead['lead_id'].upper()} — AGUARDANDO CONTATO
      </div>
      <p style="margin: 8px 0 4px;"><strong>Serviço:</strong> {lead['service_detail']}</p>
      <p style="margin: 4px 0;"><strong>Local:</strong> {loc} ({dist_str} de você)</p>
      <p style="margin: 4px 0;"><strong>Prazo:</strong> {_urgency_label(lead['urgency'])}</p>
      <p style="margin: 4px 0;"><strong>Idioma do cliente:</strong> {_language_label(lead['language'])}</p>
      <p style="margin: 4px 0;"><strong>Valor estimado do serviço:</strong> ~R$ {val_brl}</p>
    </div>

    <p style="font-size: 14px; color: #4b5563;">
      O cliente está aguardando retorno. Protegemos o telefone dele até a liberação do contato (LGPD).
    </p>

    <div style="text-align: center; margin: 24px 0;">
      <a href="{buy_url}" style="display: inline-block; background: #2563eb; color: #ffffff; text-decoration: none; font-weight: 700; padding: 14px 24px; border-radius: 8px; font-size: 15px;">
        COMPRAR DADOS DE CONTATO — {price_label}
      </a>
      <p style="font-size: 12px; color: #6b7280; margin-top: 8px;">
        Após a confirmação, você recebe na hora: nome, telefone/WhatsApp e bairro do cliente.
      </p>
    </div>

    <hr style="border: none; border-top: 1px solid #e5e7eb; margin: 24px 0;" />

    <div style="background: #ecfdf5; border: 1px solid #a7f3d0; border-radius: 10px; padding: 18px;">
      <h3 style="margin: 0 0 8px; color: #065f46; font-size: 16px;">
        NÃO PRECISA PAGAR POR CADA LEAD SEPARADO
      </h3>
      <p style="margin: 0 0 10px; font-size: 14px; color: #065f46;">
        Baixe o aplicativo <strong>ServiceApp</strong> gratuitamente e ganhe:
      </p>
      <ul style="margin: 0 0 16px; padding-left: 18px; font-size: 14px; color: #064e3b; line-height: 1.6;">
        <li><strong>3 primeiros leads grátis</strong> para testar (incluindo este!)</li>
        <li>Alertas instantâneos no celular de novos pedidos na sua região</li>
        <li>Recepcionista de IA que atende clientes enquanto você trabalha</li>
        <li>Agenda e pagamentos em 1 só aplicativo</li>
      </ul>
      <div style="text-align: center;">
        <a href="{download_url}" style="display: inline-block; background: #059669; color: #ffffff; text-decoration: none; font-weight: 700; padding: 13px 22px; border-radius: 8px; font-size: 15px;">
          BAIXAR SERVICEAPP — GRÁTIS (3 LEADS)
        </a>
      </div>
    </div>

    <p style="font-size: 12px; color: #9ca3af; margin-top: 24px; text-align: center;">
      Não quer mais receber alertas de pedidos em São Paulo?
      <a href="{unsub_url}" style="color: #6b7280;">Clique aqui para descadastrar</a>.<br/>
      Equipe ServiceApp • mobile.serviceapp.mobi
    </p>
    {open_pixel_html}
  </div>
</body>
</html>"""
        return version, subject, html

    elif step == 2:
        version = "SEQ2"
        subject = f"Esse pedido em {loc} vai para outro {prof} em breve"
        html = f"""<!DOCTYPE html>
<html lang="pt-BR">
<body style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; color: #1f2937; background:#f8fafc; padding: 24px;">
  <div style="max-width: 600px; margin: 0 auto; background: #ffffff; border-radius: 12px; padding: 28px; border: 1px solid #e5e7eb;">
    <p>Olá <strong>{first_name}</strong>,</p>
    <p>
      O pedido de ontem em <strong>{loc}</strong> ({lead['service_detail']}) ainda está disponível, mas também enviamos para outros <strong>2 profissionais de {prof}</strong> na sua região.
    </p>
    <p><strong>Quem liberar o contato ou baixar o ServiceApp primeiro fica com o cliente.</strong></p>
    <div style="text-align: center; margin: 24px 0;">
      <a href="{download_url}" style="display: inline-block; background: #059669; color: #ffffff; text-decoration: none; font-weight: 700; padding: 14px 24px; border-radius: 8px;">
        VER PEDIDO GRÁTIS NO SERVICEAPP
      </a>
    </div>
    <p style="text-align:center; font-size:13px;">
      Ou <a href="{buy_url}" style="color:#2563eb;">comprar apenas este contato por {price_label}</a>.
    </p>
    <p style="font-size: 12px; color: #9ca3af; margin-top: 24px; text-align: center;">
      <a href="{unsub_url}" style="color: #6b7280;">Descadastrar deste tipo de alerta</a> • Equipe ServiceApp
    </p>
    {open_pixel_html}
  </div>
</body>
</html>"""
        return version, subject, html

    else:
        version = "SEQ3"
        subject = f"{weekly_count} novos pedidos em São Paulo esta semana para {prof}"
        html = f"""<!DOCTYPE html>
<html lang="pt-BR">
<body style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; color: #1f2937; background:#f8fafc; padding: 24px;">
  <div style="max-width: 600px; margin: 0 auto; background: #ffffff; border-radius: 12px; padding: 28px; border: 1px solid #e5e7eb;">
    <p>Olá <strong>{first_name}</strong>,</p>
    <p>
      Nesta semana encontramos <strong>{weekly_count} novos pedidos</strong> para <strong>{prof}</strong> em São Paulo.
    </p>
    <p>
      Não enviamos mais cada pedido individual por e-mail — todos os clientes da sua região aparecem em tempo real no aplicativo <strong>ServiceApp</strong> (e você começa com <strong>3 leads grátis</strong>).
    </p>
    <div style="text-align: center; margin: 24px 0;">
      <a href="{download_url}" style="display: inline-block; background: #059669; color: #ffffff; text-decoration: none; font-weight: 700; padding: 14px 24px; border-radius: 8px;">
        BAIXAR SERVICEAPP E VER TODOS OS PEDIDOS
      </a>
    </div>
    <p style="font-size: 12px; color: #9ca3af; margin-top: 24px; text-align: center;">
      <a href="{unsub_url}" style="color: #6b7280;">Descadastrar</a> • Equipe ServiceApp
    </p>
    {open_pixel_html}
  </div>
</body>
</html>"""
        return version, subject, html


def _dispatch_outlook_smtp(to_email: str, subject: str, html_body: str) -> str:
    """
    Wysyłka przez Twoją własną skrzynkę Outlook / Microsoft 365 SMTP
    (np. smtp.office365.com:587 STARTTLS) — zero zewnętrznych opłat.
    """
    if not settings.smtp_username or not settings.smtp_password:
        return "dry_run_no_smtp_credentials"

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = settings.email_from
    msg["To"] = to_email
    msg.attach(MIMEText(html_body, "html", "utf-8"))

    with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=15) as server:
        if settings.smtp_use_tls:
            server.starttls()
        server.login(settings.smtp_username, settings.smtp_password)
        server.sendmail(settings.smtp_username, [to_email], msg.as_string())

    return "outlook_smtp"


def _dispatch_email(to_email: str, subject: str, html_body: str) -> str:
    """Wysyłka przez Twoje istniejące konto Resend lub skrzynkę Outlook SMTP."""
    if settings.email_provider == "resend" and settings.resend_api_key:
        resp = httpx.post(
            "https://api.resend.com/emails",
            headers={"Authorization": f"Bearer {settings.resend_api_key}"},
            json={
                "from": settings.email_from,
                "to": [to_email],
                "subject": subject,
                "html": html_body,
            },
            timeout=10.0,
        )
        if resp.status_code >= 400:
            raise RuntimeError(f"Resend API error {resp.status_code}: {resp.text}")
        return "resend"

    if settings.smtp_username and settings.smtp_password:
        return _dispatch_outlook_smtp(to_email, subject, html_body)

    return "dry_run_no_mail_credentials"


def send_lead_email(
    db: Database,
    lead: Dict[str, Any],
    provider: Dict[str, Any],
    distance_km: float,
    step: int = 1,
    weekly_count: int = 3,
) -> Dict[str, Any]:
    email_id = f"eml_{uuid.uuid4().hex[:10]}"
    version, subject, html_body = render_email_step(
        email_id=email_id,
        step=step,
        lead=lead,
        provider=provider,
        distance_km=distance_km,
        weekly_count=weekly_count,
    )

    if settings.dry_run:
        delivery_mode = "dry_run"
    else:
        delivery_mode = _dispatch_email(provider["email"], subject, html_body)

    db.execute(
        """
        INSERT INTO sent_emails (
            email_id, lead_id, provider_id, sequence_step, subject_version,
            subject, html_body, distance_km, delivery_mode, sent_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            email_id,
            lead["lead_id"],
            provider["provider_id"],
            step,
            version,
            subject,
            html_body,
            distance_km,
            delivery_mode,
            utc_now_iso(),
        ),
    )

    return {
        "email_id": email_id,
        "lead_id": lead["lead_id"],
        "provider_id": provider["provider_id"],
        "provider_email": provider["email"],
        "sequence_step": step,
        "subject_version": version,
        "subject": subject,
        "delivery_mode": delivery_mode,
    }
