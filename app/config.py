from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Dict, List, Tuple

from dotenv import load_dotenv

load_dotenv()


@dataclass(frozen=True)
class ProfessionConfig:
    slug: str
    label_pt: str
    label_pl: str
    default_value_brl: int
    keywords_pt: Tuple[str, ...]


# 5 zawodów na pilotaż w São Paulo
PROFESSIONS: Dict[str, ProfessionConfig] = {
    "encanador": ProfessionConfig(
        slug="encanador",
        label_pt="Encanador",
        label_pl="Hydraulik",
        default_value_brl=350,
        keywords_pt=(
            "encanador",
            "vazamento",
            "cano",
            "torneira",
            "desentupir",
            "entupido",
            "descarga",
            "caixa d'água",
            "hidráulica",
            "hidraulica",
            "pia vazando",
        ),
    ),
    "eletricista": ProfessionConfig(
        slug="eletricista",
        label_pt="Eletricista",
        label_pl="Elektryk",
        default_value_brl=380,
        keywords_pt=(
            "eletricista",
            "curto",
            "disjuntor",
            "tomada",
            "chuveiro elétrico",
            "chuveiro eletrico",
            "fiação",
            "fiacao",
            "quadro elétrico",
            "sem luz",
            "instalar luminária",
            "lâmpada",
            "lampada",
        ),
    ),
    "ar_condicionado": ProfessionConfig(
        slug="ar_condicionado",
        label_pt="Técnico de Ar-Condicionado",
        label_pl="Klimatyzacja",
        default_value_brl=550,
        keywords_pt=(
            "ar condicionado",
            "ar-condicionado",
            "split",
            "higienização de ar",
            "gás do ar",
            "climatização",
            "instalar ar",
            "manutenção ar",
        ),
    ),
    "chaveiro": ProfessionConfig(
        slug="chaveiro",
        label_pt="Chaveiro 24h",
        label_pl="Ślusarz",
        default_value_brl=280,
        keywords_pt=(
            "chaveiro",
            "trancado",
            "fechadura",
            "chave quebrou",
            "abrir porta",
            "fechadura digital",
            "perdi a chave",
        ),
    ),
    "marido_de_aluguel": ProfessionConfig(
        slug="marido_de_aluguel",
        label_pt="Marido de Aluguel",
        label_pl="Złota rączka",
        default_value_brl=300,
        keywords_pt=(
            "marido de aluguel",
            "faz tudo",
            "instalar tv",
            "suporte de tv",
            "montar móvel",
            "montador",
            "prateleira",
            "cortina",
            "pequenos reparos",
        ),
    ),
}

# Główne dzielnice (bairros) São Paulo z przybliżonymi współrzędnymi do wyliczania odległości (km)
SAO_PAULO_NEIGHBORHOODS: Dict[str, Tuple[float, float]] = {
    "Pinheiros": (-23.5667, -46.6914),
    "Vila Madalena": (-23.5505, -46.6917),
    "Itaim Bibi": (-23.5847, -46.6784),
    "Moema": (-23.6033, -46.6637),
    "Vila Mariana": (-23.5895, -46.6347),
    "Jardins": (-23.5646, -46.6689),
    "Paulista": (-23.5614, -46.6559),
    "Perdizes": (-23.5364, -46.6788),
    "Tatuapé": (-23.5406, -46.5766),
    "Santana": (-23.5015, -46.6249),
    "Morumbi": (-23.5978, -46.7219),
    "Brooklin": (-23.6122, -46.6963),
    "Lapa": (-23.5276, -46.7044),
    "Mooca": (-23.5542, -46.5973),
    "Centro": (-23.5505, -46.6333),
}

INTENT_KEYWORDS: Dict[str, List[str]] = {
    "pt": [
        "procuro",
        "preciso",
        "alguém indica",
        "alguem indica",
        "indicação",
        "indicacao",
        "procuro urgente",
        "quem recomenda",
        "busco",
    ],
    "es": ["busco", "necesito", "alguien recomienda", "busco urgente"],
    "pl": ["szukam", "poszukuję", "kto poleci", "potrzebuję", "pilnie szukam"],
    "en": ["looking for", "need", "anyone recommend", "urgently looking"],
}


def _env_bool(name: str, default: bool) -> bool:
    val = os.getenv(name)
    if val is None:
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


@dataclass
class Settings:
    dry_run: bool = _env_bool("DRY_RUN", True)
    serviceapp_download_url: str = os.getenv(
        "SERVICEAPP_DOWNLOAD_URL", "https://mobile.serviceapp.mobi"
    ).rstrip("/")
    public_base_url: str = os.getenv(
        "PUBLIC_BASE_URL", "http://127.0.0.1:8000"
    ).rstrip("/")
    default_city: str = os.getenv("DEFAULT_CITY", "São Paulo")
    default_country: str = os.getenv("DEFAULT_COUNTRY", "Brasil")
    default_timezone: str = os.getenv("DEFAULT_TIMEZONE", "America/Sao_Paulo")
    lead_price_brl: int = int(os.getenv("LEAD_PRICE_BRL", "30"))
    min_estimated_value_brl: int = int(os.getenv("MIN_ESTIMATED_VALUE_BRL", "120"))
    max_daily_emails: int = int(os.getenv("MAX_DAILY_EMAILS", "100"))
    max_providers_per_lead: int = int(os.getenv("MAX_PROVIDERS_PER_LEAD", "3"))
    max_distance_km: float = float(os.getenv("MAX_DISTANCE_KM", "15.0"))
    enforce_send_hours: bool = _env_bool("ENFORCE_SEND_HOURS", False)
    gemini_api_key: str = os.getenv("GEMINI_API_KEY", "").strip()
    gemini_model: str = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip()
    # Wysyłka maili: resend (masz już podpięty) | outlook_smtp (Twoja skrzynka Outlook)
    email_provider: str = os.getenv("EMAIL_PROVIDER", "resend").strip().lower()
    resend_api_key: str = os.getenv("RESEND_API_KEY", "").strip()
    smtp_host: str = os.getenv("SMTP_HOST", "smtp.office365.com").strip()
    smtp_port: int = int(os.getenv("SMTP_PORT", "587"))
    smtp_username: str = os.getenv("SMTP_USERNAME", "").strip()
    smtp_password: str = os.getenv("SMTP_PASSWORD", "").strip()
    smtp_use_tls: bool = _env_bool("SMTP_USE_TLS", True)
    email_from: str = os.getenv(
        "EMAIL_FROM", "ServiceApp <office@serviceapp.mobi>"
    )
    # Firmowe Twilio (SMS / WhatsApp)
    twilio_account_sid: str = os.getenv("TWILIO_ACCOUNT_SID", "").strip()
    twilio_auth_token: str = os.getenv("TWILIO_AUTH_TOKEN", "").strip()
    twilio_sms_from: str = os.getenv("TWILIO_SMS_FROM", "").strip()
    twilio_whatsapp_from: str = os.getenv("TWILIO_WHATSAPP_FROM", "").strip()
    enable_twilio_alerts: bool = _env_bool("ENABLE_TWILIO_ALERTS", False)
    # AWS WebService (SQL Express + Dynamics CRM)
    aws_providers_api_url: str = os.getenv("AWS_PROVIDERS_API_URL", "").strip().rstrip("/")
    aws_providers_api_key: str = os.getenv("AWS_PROVIDERS_API_KEY", "").strip()
    aws_auth_header: str = os.getenv("AWS_AUTH_HEADER", "Authorization").strip()
    # Stripe
    stripe_secret_key: str = os.getenv("STRIPE_SECRET_KEY", "").strip()
    stripe_webhook_secret: str = os.getenv("STRIPE_WEBHOOK_SECRET", "").strip()
    stripe_product_id: str = os.getenv("STRIPE_PRODUCT_ID", "prod_ScqCtPDg6FFrTI").strip()
    database_path: str = os.getenv("DATABASE_PATH", "./serviceapp_leads.db")


settings = Settings()
