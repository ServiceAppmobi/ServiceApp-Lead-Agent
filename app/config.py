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

# Rio de Janeiro neighbourhoods (bairros) with approximate coordinates.
RIO_DE_JANEIRO_NEIGHBORHOODS: Dict[str, Tuple[float, float]] = {
    "Centro": (-22.9068, -43.1729),
    "Lapa": (-22.9139, -43.1797),
    "Catete": (-22.9258, -43.1770),
    "Flamengo": (-22.9329, -43.1753),
    "Botafogo": (-22.9456, -43.1827),
    "Humaitá": (-22.9547, -43.1969),
    "Urca": (-22.9492, -43.1659),
    "Copacabana": (-22.9711, -43.1822),
    "Ipanema": (-22.9838, -43.2046),
    "Leblon": (-22.9846, -43.2239),
    "Gávea": (-22.9806, -43.2436),
    "Jardim Botânico": (-22.9679, -43.2245),
    "Lagoa": (-22.9700, -43.2050),
    "São Cristóvão": (-22.8989, -43.2211),
    "Tijuca": (-22.9249, -43.2324),
    "Vila Isabel": (-22.9156, -43.2486),
    "Andaraí": (-22.9233, -43.2489),
    "Grajaú": (-22.9239, -43.2656),
    "Méier": (-22.9025, -43.2794),
    "Engenho Novo": (-22.9028, -43.2622),
    "Ilha do Governador": (-22.8099, -43.2105),
    "Penha": (-22.8447, -43.2756),
    "Ramos": (-22.8558, -43.2564),
    "Irajá": (-22.8314, -43.3303),
    "Madureira": (-22.8725, -43.3381),
    "Cascadura": (-22.8819, -43.3303),
    "Pavuna": (-22.8089, -43.3569),
    "Anchieta": (-22.8264, -43.4056),
    "Guadalupe": (-22.8397, -43.3819),
    "Deodoro": (-22.8558, -43.3836),
    "Marechal Hermes": (-22.8611, -43.3839),
    "Vila Valqueire": (-22.8858, -43.3597),
    "Jacarepaguá": (-22.9606, -43.3638),
    "Taquara": (-22.9219, -43.3722),
    "Freguesia": (-22.9394, -43.3419),
    "Pechincha": (-22.9236, -43.3547),
    "Anil": (-22.9611, -43.3353),
    "Curicica": (-22.9417, -43.3853),
    "Barra da Tijuca": (-23.0004, -43.3659),
    "Recreio dos Bandeirantes": (-23.0215, -43.4700),
    "Vargem Grande": (-22.9903, -43.5000),
    "Guaratiba": (-23.0250, -43.5950),
    "Campo Grande": (-22.9035, -43.5597),
    "Cosmos": (-22.9083, -43.6056),
    "Inhoaíba": (-22.9036, -43.5806),
    "Paciência": (-22.9153, -43.6353),
    "Santa Cruz": (-22.9200, -43.6850),
    "Bangu": (-22.8789, -43.4653),
    "Senador Camará": (-22.8917, -43.4917),
    "Padre Miguel": (-22.8789, -43.4472),
    "Realengo": (-22.8792, -43.4336),
    "Sulacap": (-22.8917, -43.3833),
}

# Municipal seats of the Rio de Janeiro metropolitan area (Grande Rio /
# Baixada Fluminense + Leste Fluminense), Rio de Janeiro + 50 km.
RIO_DE_JANEIRO_CENTER = (-22.9068, -43.1729)
RIO_DE_JANEIRO_SEARCH_RADIUS_KM = 50.0
RIO_DE_JANEIRO_AREA_CITIES: Dict[str, Tuple[float, float]] = {
    "Rio de Janeiro": (-22.9068, -43.1729),
    "Niterói": (-22.8832, -43.1034),
    "São Gonçalo": (-22.8268, -43.0634),
    "Duque de Caxias": (-22.7856, -43.3117),
    "Nova Iguaçu": (-22.7592, -43.4511),
    "Belford Roxo": (-22.7642, -43.3993),
    "São João de Meriti": (-22.8036, -43.3729),
    "Nilópolis": (-22.8089, -43.4139),
    "Mesquita": (-22.7826, -43.4297),
    "Queimados": (-22.7158, -43.5553),
    "Japeri": (-22.6431, -43.6531),
    "Itaboraí": (-22.7447, -42.8594),
    "Maricá": (-22.9194, -42.8186),
    "Magé": (-22.6527, -43.0319),
    "Guapimirim": (-22.5361, -42.9819),
    "Itaguaí": (-22.8522, -43.7755),
    "Seropédica": (-22.7442, -43.7036),
    "Paracambi": (-22.6086, -43.7097),
    "Tanguá": (-22.7306, -42.7131),
    "Cachoeiras de Macacu": (-22.4628, -42.6531),
    "Rio Bonito": (-22.7106, -42.6261),
}


@dataclass(frozen=True)
class RegionConfig:
    key: str
    label: str
    main_city: str
    abbreviation: str
    center: Tuple[float, float]
    cities: Dict[str, Tuple[float, float]]
    neighborhoods: Dict[str, Tuple[float, float]]
    geo_terms: Tuple[str, ...]
    city_aliases: Dict[str, str]
    reddit_subreddits: Tuple[str, ...]
    main_subreddit: str
    phone_area_code: str
    database_filename: str


REGIONS: Dict[str, RegionConfig] = {
    "sao_paulo": RegionConfig(
        key="sao_paulo",
        label="São Paulo + 50 km",
        main_city="São Paulo",
        abbreviation="SP",
        center=SAO_PAULO_CENTER,
        cities=SAO_PAULO_AREA_CITIES,
        neighborhoods=SAO_PAULO_NEIGHBORHOODS,
        geo_terms=(
            "são paulo", "sao paulo", "sampa", "zona sul", "zona oeste",
            "zona leste", "zona norte", "abc paulista", "abc",
        ),
        city_aliases={"Embu": "Embu das Artes"},
        reddit_subreddits=("saopaulo", "brasil", "AskBrazil", "expats"),
        main_subreddit="saopaulo",
        phone_area_code="11",
        database_filename="serviceapp_leads.db",
    ),
    "rio_de_janeiro": RegionConfig(
        key="rio_de_janeiro",
        label="Rio de Janeiro + 50 km",
        main_city="Rio de Janeiro",
        abbreviation="RJ",
        center=RIO_DE_JANEIRO_CENTER,
        cities=RIO_DE_JANEIRO_AREA_CITIES,
        neighborhoods=RIO_DE_JANEIRO_NEIGHBORHOODS,
        geo_terms=(
            "rio de janeiro", "zona sul", "zona oeste", "zona norte",
            "baixada fluminense", "grande rio",
            "região metropolitana do rio", "regiao metropolitana do rio",
        ),
        city_aliases={},
        reddit_subreddits=("riodejaneiro", "brasil", "AskBrazil", "expats"),
        main_subreddit="riodejaneiro",
        phone_area_code="21",
        database_filename="serviceapp_leads_rio.db",
    ),
}


def _active_region() -> RegionConfig:
    key = os.getenv("LEAD_AGENT_REGION", "sao_paulo").strip().lower()
    key = {"sp": "sao_paulo", "rj": "rio_de_janeiro", "rio": "rio_de_janeiro"}.get(key, key)
    return REGIONS.get(key, REGIONS["sao_paulo"])


ACTIVE_REGION = _active_region()
REGION_CITIES = ACTIVE_REGION.cities
REGION_NEIGHBORHOODS = ACTIVE_REGION.neighborhoods
REGION_MAIN_CITY = ACTIVE_REGION.main_city
REGION_LABEL = ACTIVE_REGION.label
REGION_ABBREVIATION = ACTIVE_REGION.abbreviation


def _normalize_place_name(value: str) -> str:
    decomposed = unicodedata.normalize("NFKD", value.casefold())
    ascii_name = "".join(char for char in decomposed if not unicodedata.combining(char))
    return re.sub(r"\s+", " ", ascii_name).strip()


def find_service_area_city(text: str, region: RegionConfig | None = None) -> str:
    region = region or ACTIVE_REGION
    normalized_text = _normalize_place_name(text or "")
    aliases = region.city_aliases
    city_names = sorted(
        [*region.cities, *aliases],
        key=lambda name: (name == region.main_city, -len(name)),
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
        "quem indica",
        "urgente",
        "hoje",
        "agora",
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


# Twardy limit wysyłki: max 20 e-maili dziennie na region (São Paulo
# i Rio de Janeiro mają osobne bazy, więc licznik dzienny w verifierze
# liczony jest osobno dla każdego regionu). Wartość z env/sekretu
# MAX_DAILY_EMAILS może limit tylko obniżyć — nigdy podnieść powyżej 20,
# więc np. sekret ustawiony na 50 i tak daje skuteczny limit 20.
MAX_DAILY_EMAILS_HARD_CAP = 20

# Nadawca ofert nowych leadów jest wymuszony w kodzie. Sekret/env
# LEAD_EMAIL_FROM jest celowo IGNOROWANY: w przebiegach 14.12.2026 oferty
# wychodziły jako office@serviceapp.mobi, bo workflow w ogóle nie przekazywał
# LEAD_EMAIL_FROM, a ustawiony sekret mógł nadpisać domyślną wartość.
# Raporty do Pawła nadal idą z email_from (office@serviceapp.mobi).
LEAD_EMAIL_FROM = "ServiceApp <new.lead@serviceapp.mobi>"


def _lead_email_from() -> str:
    configured = os.getenv("LEAD_EMAIL_FROM", "").strip()
    if configured and configured != LEAD_EMAIL_FROM:
        print(
            "[config] LEAD_EMAIL_FROM env/secret ignored; lead offers always "
            f"sent from {LEAD_EMAIL_FROM}"
        )
    return LEAD_EMAIL_FROM


def _max_daily_emails() -> int:
    # Sekret MAX_DAILY_EMAILS=50 (albo domyślne '50' w workflow) NIE podnosi
    # limitu: skuteczny limit to zawsze co najwyżej 20/dzień/region.
    # Wartość z env może limit tylko obniżyć; błędna wartość daje 20.
    try:
        configured = int(os.getenv("MAX_DAILY_EMAILS", str(MAX_DAILY_EMAILS_HARD_CAP)))
    except (TypeError, ValueError):
        configured = MAX_DAILY_EMAILS_HARD_CAP
    return max(0, min(configured, MAX_DAILY_EMAILS_HARD_CAP))


@dataclass
class Settings:
    dry_run: bool = _env_bool("DRY_RUN", True)
    serviceapp_download_url: str = os.getenv(
        "SERVICEAPP_DOWNLOAD_URL", "https://mobile.serviceapp.mobi"
    ).rstrip("/")
    public_base_url: str = os.getenv(
        "PUBLIC_BASE_URL", "http://127.0.0.1:8000"
    ).rstrip("/")
    region: str = ACTIVE_REGION.key
    default_city: str = os.getenv("DEFAULT_CITY", ACTIVE_REGION.main_city)
    default_country: str = os.getenv("DEFAULT_COUNTRY", "Brasil")
    default_timezone: str = os.getenv("DEFAULT_TIMEZONE", "America/Sao_Paulo")
    lead_price_brl: int = int(os.getenv("LEAD_PRICE_BRL", "30"))
    min_estimated_value_brl: int = int(os.getenv("MIN_ESTIMATED_VALUE_BRL", "120"))
    max_daily_emails: int = _max_daily_emails()
    max_providers_per_lead: int = int(os.getenv("MAX_PROVIDERS_PER_LEAD", "3"))
    # On-demand provider web search for leads with no database match.
    enable_provider_web_search: bool = _env_bool("ENABLE_PROVIDER_WEB_SEARCH", True)
    provider_search_max_queries_per_lead: int = int(
        os.getenv("PROVIDER_SEARCH_MAX_QUERIES_PER_LEAD", "6")
    )
    max_distance_km: float = float(os.getenv("MAX_DISTANCE_KM", "25.0"))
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
    # Oferty nowych leadów: zawsze LEAD_EMAIL_FROM (wymuszone, patrz wyżej);
    # raporty do Pawła zostają na email_from.
    lead_email_from: str = _lead_email_from()
    # Weryfikacja adresów przed wysyłką (ochrona jakości domeny):
    # składnia + MX (DNS-over-HTTPS) + SMTP probe (RCPT TO, bez wysyłki),
    # suppression list i pauzy po soft bounce'ach w bazie SQLite.
    # Adresy osobiste (Gmail/Hotmail/...) NIE są odrzucane — drobni
    # przedsiębiorcy często mają tylko taką skrzynkę.
    email_verification_enabled: bool = _env_bool("EMAIL_VERIFICATION_ENABLED", True)
    email_smtp_probe_enabled: bool = _env_bool("EMAIL_SMTP_PROBE_ENABLED", True)
    email_smtp_probe_timeout_seconds: float = float(
        os.getenv("EMAIL_SMTP_PROBE_TIMEOUT_SECONDS", "4")
    )
    email_verification_mail_from: str = os.getenv(
        "EMAIL_VERIFICATION_MAIL_FROM", ""
    ).strip()
    email_verification_cache_ttl_days: int = int(
        os.getenv("EMAIL_VERIFICATION_CACHE_TTL_DAYS", "30")
    )
    email_verification_unverified_ttl_hours: int = int(
        os.getenv("EMAIL_VERIFICATION_UNVERIFIED_TTL_HOURS", "24")
    )
    email_soft_bounce_pause_days: int = int(
        os.getenv("EMAIL_SOFT_BOUNCE_PAUSE_DAYS", "3")
    )
    email_soft_bounce_max: int = int(os.getenv("EMAIL_SOFT_BOUNCE_MAX", "3"))
    # Resend: polling statusów dostaw (bounce/complained/suppressed) na
    # początku cyklu + opcjonalny webhook (podpis Svix) na wdrożonym API.
    resend_delivery_sync_enabled: bool = _env_bool(
        "RESEND_DELIVERY_SYNC_ENABLED", True
    )
    resend_delivery_sync_limit: int = int(
        os.getenv("RESEND_DELIVERY_SYNC_LIMIT", "100")
    )
    resend_webhook_secret: str = os.getenv("RESEND_WEBHOOK_SECRET", "").strip()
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
    database_path: str = os.getenv(
        "DATABASE_PATH", f"./{ACTIVE_REGION.database_filename}"
    )

    def __post_init__(self) -> None:
        # Twardy cap także przy bezpośrednim Settings(max_daily_emails=...).
        try:
            configured = int(self.max_daily_emails)
        except (TypeError, ValueError):
            configured = MAX_DAILY_EMAILS_HARD_CAP
        self.max_daily_emails = max(0, min(configured, MAX_DAILY_EMAILS_HARD_CAP))
        # Nadawca ofert wymuszony także przy Settings(lead_email_from=...).
        self.lead_email_from = LEAD_EMAIL_FROM


settings = Settings()
