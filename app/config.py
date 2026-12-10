from __future__ import annotations

import os
import re
import unicodedata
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


# 12 głównych klastrów pokrywających cały katalog ~450 usług ServiceApp (São Paulo)
PROFESSIONS: Dict[str, ProfessionConfig] = {
    "encanador": ProfessionConfig(
        slug="encanador",
        label_pt="Encanador / Hidráulica",
        label_pl="Hydraulika / Gaz",
        default_value_brl=350,
        keywords_pt=(
            "encanador",
            "vazamento",
            "cano",
            "torneira",
            "desentupir",
            "desentupimento",
            "entupido",
            "esgoto",
            "fossa",
            "descarga",
            "caixa d'água",
            "hidráulica",
            "hidraulica",
            "pia vazando",
            "botijão de gás",
            "falha de gás",
        ),
    ),
    "eletricista": ProfessionConfig(
        slug="eletricista",
        label_pt="Eletricista",
        label_pl="Elektryk / Fotowoltaika",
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
            "falha elétrica",
            "instalar luminária",
            "lâmpada",
            "lampada",
            "painéis fotovoltaicos",
            "wallbox",
        ),
    ),
    "ar_condicionado": ProfessionConfig(
        slug="ar_condicionado",
        label_pt="Ar-Condicionado / Refrigeração",
        label_pl="Klimatyzacja / AGD",
        default_value_brl=500,
        keywords_pt=(
            "ar condicionado",
            "ar-condicionado",
            "split",
            "higienização de ar",
            "gás do ar",
            "climatização",
            "instalar ar",
            "manutenção ar",
            "geladeira",
            "frigorífico",
            "máquina de lavar",
            "maquina de lavar",
            "ventilação",
        ),
    ),
    "chaveiro": ProfessionConfig(
        slug="chaveiro",
        label_pt="Chaveiro 24h",
        label_pl="Ślusarz 24h",
        default_value_brl=250,
        keywords_pt=(
            "chaveiro",
            "trancado",
            "fechadura",
            "chave quebrou",
            "abrir porta",
            "abrir carro",
            "fechadura digital",
            "perdi a chave",
            "duplicar chave",
        ),
    ),
    "marido_de_aluguel": ProfessionConfig(
        slug="marido_de_aluguel",
        label_pt="Marido de Aluguel / Montador",
        label_pl="Złota rączka / Montaż",
        default_value_brl=280,
        keywords_pt=(
            "marido de aluguel",
            "faz tudo",
            "montador de móveis",
            "montar móvel",
            "instalar tv",
            "suporte de tv",
            "prateleira",
            "cortina",
            "persiana",
            "vidraceiro",
            "serralheiro",
            "portão",
            "reparo de porta",
            "reparo de janela",
            "pequenos reparos",
        ),
    ),
    "limpeza": ProfessionConfig(
        slug="limpeza",
        label_pt="Limpeza / Diarista / Dedetização",
        label_pl="Sprzątanie / Dezynsekcja",
        default_value_brl=260,
        keywords_pt=(
            "diarista",
            "faxineira",
            "limpeza de apartamento",
            "limpeza pós-obra",
            "limpeza após a reforma",
            "limpeza de escritório",
            "limpeza de estofados",
            "lavar sofá",
            "limpeza de carpete",
            "limpeza de piscina",
            "dedetização",
            "controle de pragas",
            "desinfestação",
        ),
    ),
    "pintura_reforma": ProfessionConfig(
        slug="pintura_reforma",
        label_pt="Pintor / Pedreiro / Reforma",
        label_pl="Malarstwo / Remonty",
        default_value_brl=650,
        keywords_pt=(
            "pintor",
            "pintura",
            "pedreiro",
            "estucador",
            "reforma",
            "gesso",
            "teto falso",
            "drywall",
            "azulejo",
            "ladrilho",
            "piso",
            "carpinteiro",
            "arquiteto",
            "design de interiores",
        ),
    ),
    "automotivo": ProfessionConfig(
        slug="automotivo",
        label_pt="Mecânico / Socorro Automotivo",
        label_pl="Motoryzacja / Pomoc drogowa",
        default_value_brl=350,
        keywords_pt=(
            "mecânico",
            "mecanico",
            "guincho",
            "reboque",
            "assistência rodoviária",
            "troca de bateria",
            "eletricista automotivo",
            "borracheiro móvel",
            "pneu furado",
            "estética automotiva",
            "polimento",
            "ar condicionado carro",
            "oficina de moto",
        ),
    ),
    "mudancas_frete": ProfessionConfig(
        slug="mudancas_frete",
        label_pt="Mudanças / Frete / Carreto",
        label_pl="Przeprowadzki / Transport",
        default_value_brl=450,
        keywords_pt=(
            "mudança",
            "mudanca",
            "carreto",
            "frete",
            "transporte de móveis",
            "motoboy",
            "retirada de entulho",
            "descarte de móveis",
        ),
    ),
    "tecnologia_eletro": ProfessionConfig(
        slug="tecnologia_eletro",
        label_pt="Informática / Celulares / Câmeras",
        label_pl="IT / Elektronika / Monitoring",
        default_value_brl=300,
        keywords_pt=(
            "técnico de informática",
            "conserto de celular",
            "reparo de celular",
            "conserto de tv",
            "instalação de câmeras",
            "videovigilância",
            "cftv",
            "criar site",
            "desenvolvedor",
        ),
    ),
    "jardim_pets": ProfessionConfig(
        slug="jardim_pets",
        label_pt="Jardineiro / Pets / Veterinário",
        label_pl="Ogród / Zwierzęta",
        default_value_brl=250,
        keywords_pt=(
            "jardineiro",
            "cortar grama",
            "poda de árvore",
            "paisagismo",
            "veterinário",
            "banho e tosa",
            "dog walker",
            "pet sitter",
            "adestrador",
        ),
    ),
    "eventos_pessoal": ProfessionConfig(
        slug="eventos_pessoal",
        label_pt="Eventos / Aulas / Serviços Pessoais",
        label_pl="Eventy / Korepetycje / Usługi osobiste",
        default_value_brl=350,
        keywords_pt=(
            "fotógrafo",
            "dj",
            "buffet",
            "catering",
            "decoração de festa",
            "maquiadora",
            "cabeleireiro",
            "manicure",
            "massagista",
            "fisioterapeuta",
            "personal trainer",
            "aula particular",
            "professor particular",
            "tradutor",
            "advogado",
            "contador",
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

# Municipal seats within 50 km of central São Paulo, using straight-line distance.
# Coordinates are from the PNLBrasil/Municipios-Brasileiros municipal dataset.
SAO_PAULO_CENTER = (-23.5505, -46.6333)
SAO_PAULO_SEARCH_RADIUS_KM = 50.0
SAO_PAULO_AREA_CITIES: Dict[str, Tuple[float, float]] = {
    "São Paulo": (-23.53290, -46.63950),
    "São Caetano do Sul": (-23.62290, -46.55480),
    "Taboão da Serra": (-23.60190, -46.75260),
    "Diadema": (-23.68130, -46.62050),
    "Guarulhos": (-23.45380, -46.53330),
    "Osasco": (-23.53240, -46.79160),
    "Santo André": (-23.67370, -46.54320),
    "São Bernardo do Campo": (-23.69140, -46.56460),
    "Carapicuíba": (-23.52350, -46.84070),
    "Mauá": (-23.66770, -46.46130),
    "Caieiras": (-23.36070, -46.73970),
    "Embu das Artes": (-23.64370, -46.85790),
    "Barueri": (-23.50570, -46.87900),
    "Mairiporã": (-23.31710, -46.58970),
    "Ferraz de Vasconcelos": (-23.54106, -46.37097),
    "Franco da Rocha": (-23.32290, -46.72900),
    "Jandira": (-23.52750, -46.90230),
    "Ribeirão Pires": (-23.70670, -46.40580),
    "Poá": (-23.53330, -46.34730),
    "Itapecerica da Serra": (-23.71610, -46.85720),
    "Cotia": (-23.60220, -46.91900),
    "Itaquaquecetuba": (-23.48350, -46.34570),
    "Itapevi": (-23.54880, -46.93270),
    "Santana de Parnaíba": (-23.44389, -46.91778),
    "Francisco Morato": (-23.27920, -46.74480),
    "Rio Grande da Serra": (-23.74370, -46.39710),
    "Suzano": (-23.54480, -46.31120),
    "Cajamar": (-23.35500, -46.87810),
    "Embu-Guaçu": (-23.82970, -46.81360),
    "Arujá": (-23.39650, -46.32000),
    "Vargem Grande Paulista": (-23.59930, -47.02200),
    "Pirapora do Bom Jesus": (-23.39650, -46.99910),
    "Campo Limpo Paulista": (-23.20780, -46.78890),
    "Várzea Paulista": (-23.21360, -46.82340),
    "Cubatão": (-23.89110, -46.42400),
    "Araçariguama": (-23.43660, -47.06080),
    "Mogi das Cruzes": (-23.52080, -46.18540),
    "São Lourenço da Serra": (-23.84910, -46.94320),
    "Nazaré Paulista": (-23.17470, -46.39830),
    "Jundiaí": (-23.18520, -46.89740),
    "Atibaia": (-23.11710, -46.55630),
    "Bom Jesus dos Perdões": (-23.13560, -46.46750),
    "Santa Isabel": (-23.31720, -46.22370),
}


def _normalize_place_name(value: str) -> str:
    decomposed = unicodedata.normalize("NFKD", value.casefold())
    ascii_name = "".join(char for char in decomposed if not unicodedata.combining(char))
    return re.sub(r"\s+", " ", ascii_name).strip()


def find_service_area_city(text: str) -> str:
    normalized_text = _normalize_place_name(text or "")
    aliases = {"Embu": "Embu das Artes"}
    city_names = sorted(
        [*SAO_PAULO_AREA_CITIES, *aliases],
        key=lambda name: (name == "São Paulo", -len(name)),
    )
    for name in city_names:
        normalized_name = _normalize_place_name(name)
        if re.search(rf"(?<![\w-]){re.escape(normalized_name)}(?![\w-])", normalized_text):
            return aliases.get(name, name)
    return ""


def matches_service_keyword(text: str, keyword: str) -> bool:
    return bool(re.search(
        rf"(?<!\w){re.escape(keyword.casefold())}s?(?!\w)", text.casefold(),
    ))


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
    # Meta / Facebook Webhook verification token
    meta_webhook_verify_token: str = os.getenv("META_WEBHOOK_VERIFY_TOKEN", "serviceapp_sp_verify").strip()
    # Optional shared token for syncing leads from GitHub Actions cron -> AWS
    cron_sync_token: str = os.getenv("CRON_SYNC_TOKEN", "").strip()
    # Required token for private administrative API routes; never expose this publicly.
    admin_api_token: str = os.getenv("ADMIN_API_TOKEN", "").strip()
    # Optional free/freemium search APIs (Reddit OAuth, Brave Search, Serper.dev)
    reddit_client_id: str = os.getenv("REDDIT_CLIENT_ID", "").strip()
    reddit_client_secret: str = os.getenv("REDDIT_CLIENT_SECRET", "").strip()
    brave_search_api_key: str = os.getenv("BRAVE_SEARCH_API_KEY", "").strip()
    serper_api_key: str = os.getenv("SERPER_API_KEY", "").strip()
    marketing_crm_audience_url: str = os.getenv("MARKETING_CRM_AUDIENCE_URL", "").strip()
    marketing_crm_sync_token: str = os.getenv("MARKETING_CRM_SYNC_TOKEN", "").strip()
    marketing_crm_provider_sync_token: str = os.getenv("MARKETING_CRM_PROVIDER_SYNC_TOKEN", "").strip()
    whatsapp_marketing_cost_per_message_brl: float = float(os.getenv("WHATSAPP_MARKETING_COST_PER_MESSAGE_BRL", "0.3217"))
    database_path: str = os.getenv("DATABASE_PATH", "./serviceapp_leads.db")


settings = Settings()
