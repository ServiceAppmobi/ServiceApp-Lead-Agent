from __future__ import annotations

import base64
import hashlib
import os
import re
import smtplib
import time
import uuid
from email.mime.image import MIMEImage
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

import httpx

from app.config import ACTIVE_REGION, LEAD_EMAIL_FROM, PROFESSIONS, settings
from app.database import Database, utc_now_iso
from app.modules.email_verification import pre_send_check, record_suppression
from app.modules.payments import create_stripe_checkout_session, format_currency_amount

BRAND_BLUE = "#1E7AFF"
BRAND_BLUE_2 = "#2A9DFF"
BRAND_SOFT = "#EAF3FF"
BRAND_INK = "#0F1B2D"
BRAND_MUTED = "#6B7A90"
BRAND_SURFACE = "#F1F5FA"
BRAND_FOOTER = "#F4F7FB"

LOGO_PATH = Path(__file__).resolve().parent.parent / "assets" / "serviceapp_logo.jpg"
LOGO_CID = "serviceapp-logo"

# --- Guardraile reputacji domeny (learning loop, 24.12.2026) ---
LIST_UNSUBSCRIBE = "<mailto:office@serviceapp.mobi?subject=Descadastrar%20ServiceApp>"
_last_dispatch_monotonic: Optional[float] = None


def assert_list_unsubscribe(headers: Dict[str, Any]) -> None:
    """Twardy warunek wysyłki: nagłówek List-Unsubscribe musi istnieć.
    Brak = błąd programisty, wysyłka jest zatrzymywana, nie 'naprawiana'
    po cichu."""
    value = ""
    for key, val in (headers or {}).items():
        if key.lower() == "list-unsubscribe":
            value = str(val or "")
    if "mailto:" not in value and "https://" not in value:
        raise RuntimeError(
            "List-Unsubscribe header missing/invalid; refusing to send "
            "(domain reputation guardrail)"
        )


def _send_spacing_seconds() -> float:
    try:
        return max(0.0, float(os.getenv("LEAD_SEND_SPACING_SECONDS", "15")))
    except ValueError:
        return 15.0


def _respect_send_spacing() -> None:
    """Minimalny odstęp między realnymi wysyłkami (rate limit/spacing)."""
    global _last_dispatch_monotonic
    spacing = _send_spacing_seconds()
    now = time.monotonic()
    if spacing > 0 and _last_dispatch_monotonic is not None:
        wait = spacing - (now - _last_dispatch_monotonic)
        if wait > 0:
            time.sleep(wait)
            now = time.monotonic()
    _last_dispatch_monotonic = now


def _load_logo_bytes() -> Optional[bytes]:
    if LOGO_PATH.exists():
        return LOGO_PATH.read_bytes()
    return None


def _download_button_label(lang: str) -> str:
    return {
        "pt": "Baixar o app",
        "pl": "Pobierz aplikację",
        "es": "Descargar la app",
        "en": "Download the app",
    }.get((lang or "pt").lower(), "Baixar o app")


def _download_app_button_html(url: str, lang: str = "pt", compact: bool = False) -> str:
    """Przycisk gradientowy 1:1 ze zdjęcia: biały trójkąt ▶ + napis w języku maila."""
    label = _download_button_label(lang)
    pad = "8px 14px" if compact else "11px 20px"
    font_size = "13px" if compact else "14.5px"
    return (
        f'<a href="{url}" style="display:inline-block;'
        f'background:#1E7AFF;'
        f'background-image:linear-gradient(90deg,#4DC1FF 0%,#2484F5 55%,#124FC4 100%);'
        f'color:#ffffff;text-decoration:none;font-weight:800;font-size:{font_size};'
        f'line-height:1.2;padding:{pad};border-radius:10px;white-space:nowrap;">'
        f'<span style="font-size:11px;margin-right:6px;vertical-align:middle;">&#9654;</span>'
        f'<span style="vertical-align:middle;">{label}</span>'
        f'</a>'
    )


def _choose_ab_version(lead_id: str, provider_id: str) -> str:
    """Deterministyczny podział A/B/C (33% / 33% / 33%)."""
    h = int(hashlib.md5(f"{lead_id}:{provider_id}".encode("utf-8")).hexdigest(), 16)
    return ("A", "B", "C")[h % 3]


def _location_label(lead: Dict[str, Any]) -> str:
    bairro = (lead.get("neighborhood") or "").strip()
    city = (lead.get("city") or ACTIVE_REGION.main_city).strip()
    return f"{bairro}, {city}" if bairro else city


def _profession_label(slug: str) -> str:
    cfg = PROFESSIONS.get(slug)
    return cfg.label_pt if cfg else slug


def _urgency_label(urgency: str) -> str:
    return {
        "urgente": "Urgente, hoje / amanhã",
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


def _brand_logo_html(size: int = 20) -> str:
    """Prawdziwe logo ServiceApp (cid:serviceapp-logo) + wordmark ServiceApp."""
    img_size = 34 if size >= 18 else 24
    return (
        f'<table role="presentation" cellpadding="0" cellspacing="0" border="0" style="display:inline-table;vertical-align:middle;">'
        f'<tr>'
        f'<td align="center" valign="middle" width="{img_size}" height="{img_size}">'
        f'<img src="cid:{LOGO_CID}" alt="ServiceApp" width="{img_size}" height="{img_size}" '
        f'style="display:block;width:{img_size}px;height:{img_size}px;border-radius:8px;object-fit:contain;" />'
        f'</td>'
        f'<td style="padding-left:8px;font-size:{size}px;font-weight:900;letter-spacing:-0.02em;color:{BRAND_INK};white-space:nowrap;">'
        f'Service<span style="color:{BRAND_BLUE};">App</span>'
        f'</td>'
        f'</tr></table>'
    )


def _lead_row_html(label: str, value: str, is_last: bool = False) -> str:
    border_style = "" if is_last else "border-bottom:1px solid #EDF2F8;"
    return f"""
      <tr>
        <td valign="top" width="22" style="padding:11px 0;{border_style}">
          <div style="width:10px;height:10px;border-radius:50%;background:{BRAND_BLUE};border:4px solid {BRAND_SOFT};margin-top:2px;"></div>
        </td>
        <td valign="top" style="padding:11px 0 11px 10px;{border_style}font-size:14.5px;line-height:1.45;color:{BRAND_INK};">
          <strong style="font-weight:800;">{label}:</strong> <span style="font-weight:500;">{value}</span>
        </td>
      </tr>"""


def _check_item_html(text: str) -> str:
    return f"""
      <tr>
        <td valign="top" width="28" style="padding:5px 0;">
          <div style="width:20px;height:20px;border-radius:50%;background:{BRAND_BLUE};color:#ffffff;font-size:12px;font-weight:900;line-height:20px;text-align:center;">&#10003;</div>
        </td>
        <td valign="top" style="padding:5px 0 5px 8px;font-size:14px;font-weight:600;line-height:1.4;color:{BRAND_INK};">
          {text}
        </td>
      </tr>"""


def render_email_step(
    email_id: str,
    step: int,
    lead: Dict[str, Any],
    provider: Dict[str, Any],
    distance_km: float,
    weekly_count: int = 3,
    track_links: bool = True,
) -> Tuple[str, str, str]:
    """
    Zwraca (subject_version, subject, html_body) w języku portugalskim (PT-BR) dla aktywnego regionu,
    w nowoczesnej szacie graficznej ServiceApp (zgodnej z przesłanym szablonem).
    """
    first_name = provider["name"].split()[0]
    prof = _profession_label(lead["service_category"])
    loc = _location_label(lead)
    dist_str = f"{distance_km:.1f} km"
    val_brl = int(lead.get("estimated_value_brl") or 300)
    price_label = format_currency_amount(int(settings.lead_price_brl) * 100, "brl")
    match_pct = min(98, max(88, int(round(float(lead.get("confidence") or 0.95) * 100))))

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

    app_url = settings.serviceapp_download_url.rstrip("/") + "/"
    if is_public_backend and track_links:
        buy_url = stripe_url or f"{settings.public_base_url}/track/click/{email_id}?target=buy"
        download_url = f"{settings.public_base_url}/track/click/{email_id}?target=download"
        unsub_url = f"{settings.public_base_url}/unsubscribe/{provider['provider_id']}"
        open_pixel_html = (
            f'<img src="{settings.public_base_url}/track/open/{email_id}.gif" '
            f'width="1" height="1" alt="" style="display:none;" />'
        )
    else:
        buy_url = stripe_url or f"{app_url}?ref={lead['lead_id']}&action=buy&pid={provider['provider_id']}"
        download_url = f"{app_url}?ref={lead['lead_id']}&pid={provider['provider_id']}"
        unsub_url = f"mailto:office@serviceapp.mobi?subject=Descadastrar%20ServiceApp%20({provider['email']})"
        open_pixel_html = ""

    footer_html = f"""
      <!-- 7. FOOTER -->
      <tr>
        <td style="padding-top:24px;">
          <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="background:{BRAND_FOOTER};border-radius:0 0 20px 20px;">
            <tr>
              <td align="center" style="padding:22px 20px;">
                {_brand_logo_html(size=15)}
                <p style="margin:12px 0 0;font-size:12.5px;font-weight:700;line-height:1.6;color:{BRAND_INK};">
                  <a href="{unsub_url}" style="color:{BRAND_INK};text-decoration:none;">Descadastrar</a>
                </p>
                <p style="margin:12px auto 0;max-width:440px;font-size:11.5px;line-height:1.6;color:{BRAND_MUTED};">
                  Não exibimos o telefone do cliente no e-mail para proteger sua privacidade (LGPD). O número é liberado imediatamente após a confirmação.
                </p>
                <p style="margin:10px 0 0;font-size:11.5px;font-weight:600;color:{BRAND_MUTED};">
                  &copy; 2026 ServiceApp &bull; mobile.serviceapp.mobi
                </p>
              </td>
            </tr>
          </table>
        </td>
      </tr>"""

    email_lang = "pt"
    top_bar_html = f"""
      <!-- 1. TOP BAR -->
      <tr>
        <td style="padding:18px 20px 14px;">
          <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0">
            <tr>
              <td align="left" valign="middle">{_brand_logo_html(size=18)}</td>
            </tr>
          </table>
        </td>
      </tr>"""

    if step == 1:
        version = _choose_ab_version(lead["lead_id"], provider["provider_id"])
        if version == "A":
            subject = f"{first_name}, pedido de {prof} em {loc}?"
        elif version == "B":
            subject = f"{first_name}, cliente em {loc} procura {prof}"
        else:
            subject = f"{first_name}, tem um pedido perto de você ({dist_str})"

        lead_rows = (
            _lead_row_html("Serviço", lead["service_detail"])
            + _lead_row_html("Local", f"{loc} — {dist_str} de você")
            + _lead_row_html("Prazo", _urgency_label(lead["urgency"]))
            + _lead_row_html("Idioma do cliente", _language_label(lead["language"]))
            + _lead_row_html("Valor estimado", f"~R$ {val_brl}")
            + _lead_row_html("Especialidade", prof, is_last=True)
        )

        body_rows = f"""
      <!-- 2. HERO -->
      <tr>
        <td style="padding:0 20px;">
          <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"
            style="background:{BRAND_BLUE};background-image:linear-gradient(135deg,{BRAND_BLUE} 0%,{BRAND_BLUE_2} 100%);border-radius:20px;">
            <tr>
              <td style="padding:24px 22px;color:#ffffff;">
                <div style="display:inline-block;background:rgba(255,255,255,0.2);border-radius:999px;padding:6px 12px;font-size:11px;font-weight:900;letter-spacing:0.08em;color:#ffffff;">
                  &#9679; AGUARDANDO &bull; URGENTE
                </div>
                <h1 style="margin:14px 0 0;font-size:28px;font-weight:900;line-height:1.08;letter-spacing:-0.02em;color:#ffffff;">
                  Olá {first_name}, você tem um novo pedido por perto!
                </h1>
                <p style="margin:12px 0 0;font-size:14.5px;line-height:1.5;color:#F0F6FF;">
                  O Agente ServiceApp encontrou este cliente agora — <strong>{dist_str} de você</strong>
                </p>
                <p style="margin:14px 0 0;font-size:12.5px;font-weight:700;color:#EAF3FF;">
                  &#128205; {loc} &bull; Compatibilidade {match_pct}%
                </p>
              </td>
            </tr>
          </table>
        </td>
      </tr>

      <!-- 3. MAIN CARD -->
      <tr>
        <td style="padding:16px 20px 0;">
          <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"
            style="background:#ffffff;border:1.5px solid {BRAND_SOFT};border-radius:20px;">
            <tr>
              <td style="padding:20px;">
                <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0">
                  <tr>
                    <td align="left" valign="top">
                      <p style="margin:0;font-size:11px;font-weight:900;letter-spacing:0.16em;color:{BRAND_BLUE};">
                        PEDIDO #{lead['lead_id'].upper()}
                      </p>
                      <h2 style="margin:6px 0 0;font-size:19px;font-weight:900;line-height:1.2;color:{BRAND_INK};">
                        {lead['service_detail']}
                      </h2>
                    </td>
                    <td align="right" valign="top" style="padding-left:10px;">
                      <span style="display:inline-block;background:{BRAND_SOFT};color:{BRAND_BLUE};border-radius:999px;padding:5px 10px;font-size:11px;font-weight:900;white-space:nowrap;">
                        &#9889; URGENTE
                      </span>
                    </td>
                  </tr>
                </table>

                <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="margin-top:10px;">
                  {lead_rows}
                </table>

                <!-- Progress bar -->
                <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"
                  style="margin-top:16px;background:{BRAND_SOFT};border-radius:16px;">
                  <tr>
                    <td style="padding:14px 16px;">
                      <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0">
                        <tr>
                          <td align="left" style="font-size:13px;font-weight:800;color:{BRAND_INK};">Compatibilidade: {match_pct}%</td>
                          <td align="right" style="font-size:12px;font-weight:700;color:{BRAND_BLUE};">Muito alta</td>
                        </tr>
                      </table>
                      <div style="margin-top:9px;height:10px;background:#ffffff;border-radius:999px;overflow:hidden;">
                        <div style="width:{match_pct}%;height:10px;background:linear-gradient(90deg,{BRAND_BLUE},{BRAND_BLUE_2});border-radius:999px;"></div>
                      </div>
                      <p style="margin:8px 0 0;font-size:12px;color:#4B5E77;">
                        Localização + Especialidade + Idioma
                      </p>
                    </td>
                  </tr>
                </table>
              </td>
            </tr>
          </table>
        </td>
      </tr>

      <!-- 4. CTA BUTTONS -->
      <tr>
        <td style="padding:16px 20px 0;">
          <a href="{buy_url}"
            style="display:block;background:{BRAND_BLUE};color:#ffffff;text-decoration:none;text-align:center;font-size:15px;font-weight:900;padding:16px 20px;border-radius:16px;">
            COMPRAR DADOS DE CONTATO &mdash; {price_label}
          </a>
          <p style="margin:10px 0 0;text-align:center;font-size:12px;line-height:1.5;color:{BRAND_MUTED};">
            Pagamento seguro via Stripe &bull; Cartão &bull; Apple Pay &bull; Google Pay &bull; Pix
          </p>
        </td>
      </tr>

      <!-- 5. LIGHT BLUE CARD -->
      <tr>
        <td style="padding:20px 20px 0;">
          <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"
            style="background:{BRAND_SOFT};border-radius:20px;">
            <tr>
              <td style="padding:20px;">
                <h3 style="margin:0;font-size:17px;font-weight:900;line-height:1.25;color:{BRAND_INK};">
                  &#10024; Não quer pagar por cada lead?
                </h3>
                <p style="margin:6px 0 14px;font-size:13px;line-height:1.5;color:#4B5E77;">
                  Comece com leads grátis no aplicativo e receba alertas antes da concorrência.
                </p>
                <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0">
                  {_check_item_html("3 primeiros leads grátis para testar (incluindo este!)")}
                  {_check_item_html("Notificações de novos pedidos na hora no celular")}
                  {_check_item_html("Recepcionista de IA atende por você enquanto trabalha")}
                </table>
              </td>
            </tr>
          </table>
        </td>
      </tr>

      <!-- 6. WHAT YOU GET -->
      <tr>
        <td style="padding:22px 20px 0;">
          <h3 style="margin:0 0 12px;font-size:17px;font-weight:900;color:{BRAND_INK};">
            O que você recebe após a confirmação?
          </h3>
          <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0">
            <tr>
              <td width="33%" valign="top" style="padding-right:6px;">
                <div style="background:#F7FAFF;border:1px solid {BRAND_SOFT};border-radius:16px;padding:14px;">
                  <div style="font-size:18px;margin-bottom:8px;">&#128222;</div>
                  <p style="margin:0;font-size:13.5px;font-weight:800;color:{BRAND_INK};">Nome e telefone</p>
                  <p style="margin:4px 0 0;font-size:12px;line-height:1.4;color:{BRAND_MUTED};">Contato direto do cliente.</p>
                </div>
              </td>
              <td width="33%" valign="top" style="padding:0 3px;">
                <div style="background:#F7FAFF;border:1px solid {BRAND_SOFT};border-radius:16px;padding:14px;">
                  <div style="font-size:18px;margin-bottom:8px;">&#128205;</div>
                  <p style="margin:0;font-size:13.5px;font-weight:800;color:{BRAND_INK};">Local exato</p>
                  <p style="margin:4px 0 0;font-size:12px;line-height:1.4;color:{BRAND_MUTED};">{loc}.</p>
                </div>
              </td>
              <td width="33%" valign="top" style="padding-left:6px;">
                <div style="background:#F7FAFF;border:1px solid {BRAND_SOFT};border-radius:16px;padding:14px;">
                  <div style="font-size:18px;margin-bottom:8px;">&#9889;</div>
                  <p style="margin:0;font-size:13.5px;font-weight:800;color:{BRAND_INK};">Ligue na hora</p>
                  <p style="margin:4px 0 0;font-size:12px;line-height:1.4;color:{BRAND_MUTED};">Não espere &mdash; fale primeiro.</p>
                </div>
              </td>
            </tr>
          </table>
        </td>
      </tr>"""

    elif step == 2:
        version = "SEQ2"
        subject = f"{first_name}, o pedido em {loc} ainda está aberto"
        body_rows = f"""
      <tr>
        <td style="padding:0 20px;">
          <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"
            style="background:{BRAND_BLUE};background-image:linear-gradient(135deg,{BRAND_BLUE} 0%,{BRAND_BLUE_2} 100%);border-radius:20px;">
            <tr>
              <td style="padding:24px 22px;color:#ffffff;">
                <div style="display:inline-block;background:rgba(255,255,255,0.2);border-radius:999px;padding:6px 12px;font-size:11px;font-weight:900;letter-spacing:0.08em;color:#ffffff;">
                  &#9200; ÚLTIMA CHAMADA
                </div>
                <h1 style="margin:14px 0 0;font-size:24px;font-weight:900;line-height:1.15;color:#ffffff;">
                  Olá {first_name}, este cliente em {loc} ainda aguarda contato
                </h1>
              </td>
            </tr>
          </table>
        </td>
      </tr>
      <tr>
        <td style="padding:18px 20px 0;font-size:15px;line-height:1.6;color:{BRAND_INK};">
          <p style="margin:0 0 12px;">
            O pedido de ontem em <strong>{loc}</strong> (<em>{lead['service_detail']}</em>) ainda está disponível, mas também enviamos para outros <strong>2 profissionais de {prof}</strong> na sua região.
          </p>
          <p style="margin:0 0 18px;">
            <strong>Quem liberar o contato ou baixar o ServiceApp primeiro fica com o cliente.</strong>
          </p>
          <a href="{download_url}"
            style="display:block;background:{BRAND_BLUE};color:#ffffff;text-decoration:none;text-align:center;font-size:15px;font-weight:900;padding:15px 20px;border-radius:16px;">
            VER PEDIDO GRÁTIS NO SERVICEAPP
          </a>
          <a href="{buy_url}"
            style="display:block;margin-top:12px;background:#ffffff;color:{BRAND_BLUE};border:2px solid {BRAND_BLUE};text-decoration:none;text-align:center;font-size:13.5px;font-weight:900;padding:13px 20px;border-radius:16px;">
            COMPRAR APENAS ESTE CONTATO &mdash; {price_label}
          </a>
        </td>
      </tr>"""

    else:
        version = "SEQ3"
        subject = f"{first_name}, pedidos de {prof} esta semana"
        body_rows = f"""
      <tr>
        <td style="padding:0 20px;">
          <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"
            style="background:{BRAND_BLUE};background-image:linear-gradient(135deg,{BRAND_BLUE} 0%,{BRAND_BLUE_2} 100%);border-radius:20px;">
            <tr>
              <td style="padding:24px 22px;color:#ffffff;">
                <div style="display:inline-block;background:rgba(255,255,255,0.2);border-radius:999px;padding:6px 12px;font-size:11px;font-weight:900;letter-spacing:0.08em;color:#ffffff;">
                  &#128293; RESUMO DA SEMANA &bull; {ACTIVE_REGION.main_city.upper()}
                </div>
                <h1 style="margin:14px 0 0;font-size:24px;font-weight:900;line-height:1.15;color:#ffffff;">
                  {weekly_count} novos pedidos para {prof} esta semana
                </h1>
              </td>
            </tr>
          </table>
        </td>
      </tr>
      <tr>
        <td style="padding:18px 20px 0;font-size:15px;line-height:1.6;color:{BRAND_INK};">
          <p style="margin:0 0 12px;">Olá <strong>{first_name}</strong>,</p>
          <p style="margin:0 0 16px;">
            Não enviamos mais cada pedido individual por e-mail &mdash; todos os clientes de <strong>{prof}</strong> em {ACTIVE_REGION.main_city} aparecem em tempo real no aplicativo <strong>ServiceApp</strong> (e você começa com <strong>3 leads grátis</strong>).
          </p>
          <a href="{download_url}"
            style="display:block;background:{BRAND_BLUE};color:#ffffff;text-decoration:none;text-align:center;font-size:15px;font-weight:900;padding:15px 20px;border-radius:16px;">
            BAIXAR SERVICEAPP E VER TODOS OS PEDIDOS
          </a>
        </td>
      </tr>"""

    html = f"""<!DOCTYPE html>
<html lang="pt-BR">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{subject}</title>
</head>
<body style="margin:0;padding:20px 10px;background:{BRAND_SURFACE};font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;color:{BRAND_INK};">
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="max-width:600px;margin:0 auto;background:#ffffff;border-radius:20px;border:1px solid #DCE8F7;">
    {top_bar_html}
    {body_rows}
    {footer_html}
  </table>
  {open_pixel_html}
</body>
</html>"""
    return version, subject, html


def _plain_text(html_body: str) -> str:
    text=re.sub(r'<(script|style)[^>]*>.*?</\1>','',html_body,flags=re.S|re.I)
    text=re.sub(r'<br\s*/?>|</p>|</tr>|</h[1-6]>','\n',text,flags=re.I)
    text=re.sub(r'<[^>]+>',' ',text)
    import html as _h; text=_h.unescape(text)
    return re.sub(r'\n[ \t]+','\n',re.sub(r'[ \t]+',' ',text)).strip()+"\n\nAbraço,\nPawel — ServiceApp\nPara não receber mais: responda DESCADASTRAR.\n"

def _dispatch_outlook_smtp(to_email: str, subject: str, html_body: str, from_address: str = "", text_body: str = "") -> str:
    """
    Wysyłka przez Twoją własną skrzynkę Outlook / Microsoft 365 SMTP
    (np. smtp.office365.com:587 STARTTLS) — zero zewnętrznych opłat.
    """
    if not settings.smtp_username or not settings.smtp_password:
        return "dry_run_no_smtp_credentials"

    msg = MIMEMultipart("related")
    msg["Subject"] = subject
    msg["From"] = from_address or settings.email_from
    msg["Reply-To"] = os.getenv("EMAIL_REPLY_TO","office@serviceapp.mobi")
    msg["List-Unsubscribe"] = LIST_UNSUBSCRIBE
    assert_list_unsubscribe({"List-Unsubscribe": msg["List-Unsubscribe"]})
    msg["To"] = to_email
    alt = MIMEMultipart("alternative")
    alt.attach(MIMEText(text_body or _plain_text(html_body), "plain", "utf-8"))
    alt.attach(MIMEText(html_body, "html", "utf-8"))
    msg.attach(alt)

    logo_bytes = _load_logo_bytes()
    if logo_bytes and f"cid:{LOGO_CID}" in html_body:
        img = MIMEImage(logo_bytes, _subtype="jpeg")
        img.add_header("Content-ID", f"<{LOGO_CID}>")
        img.add_header("Content-Disposition", "inline", filename="serviceapp_logo.jpg")
        msg.attach(img)

    with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=15) as server:
        if settings.smtp_use_tls:
            server.starttls()
        server.login(settings.smtp_username, settings.smtp_password)
        server.sendmail(settings.smtp_username, [to_email], msg.as_string())

    return "outlook_smtp"


def _dispatch_email(to_email: str, subject: str, html_body: str, from_address: str = "") -> str:
    """Wysyłka przez Twoje istniejące konto Resend lub skrzynkę Outlook SMTP (z inline logo)."""
    mode, _message_id = _dispatch_email_with_id(to_email, subject, html_body, from_address=from_address)
    return mode


def _dispatch_email_with_id(
    to_email: str, subject: str, html_body: str, from_address: str = ""
) -> Tuple[str, str]:
    """Jak _dispatch_email, ale zwraca też ID wiadomości u dostawcy
    (Resend), potrzebne do pollingu bounce/complained/suppressed."""
    if settings.email_provider == "resend" and settings.resend_api_key:
        payload: Dict[str, Any] = {
            "from": from_address or settings.email_from,
            "reply_to": os.getenv("EMAIL_REPLY_TO","office@serviceapp.mobi"),
            "text": _plain_text(html_body),
            "headers": {"List-Unsubscribe": LIST_UNSUBSCRIBE},
            "to": [to_email],
            "subject": subject,
            "html": html_body,
        }
        logo_bytes = _load_logo_bytes()
        if logo_bytes and f"cid:{LOGO_CID}" in html_body:
            payload["attachments"] = [
                {
                    "filename": "serviceapp_logo.jpg",
                    "content": base64.b64encode(logo_bytes).decode("ascii"),
                    "content_id": LOGO_CID,
                }
            ]
        assert_list_unsubscribe(payload["headers"])
        _respect_send_spacing()
        resp = httpx.post(
            "https://api.resend.com/emails",
            headers={"Authorization": f"Bearer {settings.resend_api_key}"},
            json=payload,
            timeout=10.0,
        )
        if resp.status_code >= 400:
            raise RuntimeError(f"Resend API error {resp.status_code}: {resp.text}")
        message_id = ""
        try:
            message_id = str((resp.json() or {}).get("id") or "")
        except Exception:
            message_id = ""
        return "resend", message_id

    if settings.smtp_username and settings.smtp_password:
        _respect_send_spacing()
        return _dispatch_outlook_smtp(to_email, subject, html_body, from_address=from_address), ""

    return "dry_run_no_mail_credentials", ""


def send_lead_email(
    db: Database,
    lead: Dict[str, Any],
    provider: Dict[str, Any],
    distance_km: float,
    step: int = 1,
    weekly_count: int = 3,
) -> Dict[str, Any]:
    # Ostatnia bramka przed wysyłką (też dla follow-upów i usługodawców
    # znalezionych on-demand): suppression list + składnia/MX/SMTP probe.
    # Adres odrzucony tutaj nie trafia do sent_emails, nie zużywa limitu
    # dziennego i nie dostaje kolejnych maili z sekwencji.
    # Learning loop: pauza reputacji zatrzymuje też follow-upy (nie tylko
    # nowe oferty przez verifier). Dry-run nie wysyła, więc nie pauzuje.
    if not settings.dry_run:
        from app.modules import learning

        state = learning.reputation_state(db)
        if state["paused"]:
            return {
                "email_id": "", "lead_id": lead["lead_id"],
                "provider_id": provider["provider_id"],
                "provider_email": provider["email"],
                "sequence_step": step, "subject_version": "", "subject": "",
                "delivery_mode": "skipped_reputation_pause",
                "skipped": True,
                "skip_reason": "learning_reputation_pause:"
                + "; ".join(state["reasons"]),
                "verification": {},
            }
    allowed, verification = pre_send_check(
        db, provider["email"], lead_id=lead["lead_id"],
        provider_id=provider["provider_id"],
    )
    if not allowed:
        return {
            "email_id": "",
            "lead_id": lead["lead_id"],
            "provider_id": provider["provider_id"],
            "provider_email": provider["email"],
            "sequence_step": step,
            "subject_version": "",
            "subject": "",
            "delivery_mode": "skipped_email_verification",
            "skipped": True,
            "skip_reason": verification.reason,
            "verification": verification.as_dict(),
        }

    email_id = f"eml_{uuid.uuid4().hex[:10]}"
    version, subject, html_body = render_email_step(
        email_id=email_id,
        step=step,
        lead=lead,
        provider=provider,
        distance_km=distance_km,
        weekly_count=weekly_count,
    )

    provider_message_id = ""
    if settings.dry_run:
        delivery_mode = "dry_run"
    else:
        try:
            delivery_mode, provider_message_id = _dispatch_email_with_id(
                provider["email"], subject, html_body,
                # Wymuszone w kodzie: sekret LEAD_EMAIL_FROM nie może
                # zmienić nadawcy ofert (zawsze new.lead@serviceapp.mobi).
                from_address=LEAD_EMAIL_FROM,
            )
        except RuntimeError as exc:
            # Resend odrzucił adres odbiorcy (nieprawidłowy / suppressed):
            # dopisujemy do suppression i pomijamy tylko tego usługodawcę,
            # zamiast wywalać cały godzinny cykl. Inne błędy (auth, quota)
            # propagujemy jak dotychczas.
            message = str(exc).lower()
            recipient_error = (
                "invalid" in message and ("to" in message or "recipient" in message or "email" in message)
            ) or "suppress" in message
            if not recipient_error:
                raise
            reason = "resend_suppressed" if "suppress" in message else "user_unknown"
            record_suppression(
                db, provider["email"], reason, source="resend_api_error",
                detail=str(exc)[:500],
            )
            return {
                "email_id": "",
                "lead_id": lead["lead_id"],
                "provider_id": provider["provider_id"],
                "provider_email": provider["email"],
                "sequence_step": step,
                "subject_version": version,
                "subject": subject,
                "delivery_mode": "skipped_email_verification",
                "skipped": True,
                "skip_reason": reason,
                "verification": verification.as_dict(),
            }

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
        "provider_message_id": provider_message_id,
        "verification": verification.as_dict(),
    }
