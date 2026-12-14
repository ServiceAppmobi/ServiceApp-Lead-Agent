from __future__ import annotations

from typing import List, Literal, Optional
from pydantic import BaseModel, Field


ProfessionSlug = Literal[
    "encanador",
    "eletricista",
    "ar_condicionado",
    "chaveiro",
    "marido_de_aluguel",
    "limpeza",
    "pintura_reforma",
    "automotivo",
    "mudancas_frete",
    "tecnologia_eletro",
    "jardim_pets",
    "eventos_pessoal",
    "marceneiro",
    "vidraceiro",
    "serralheiro",
    "telhadista",
    "impermeabilizacao",
    "assistencia_tecnica",
    "piscineiro",
    "dedetizacao",
    "cuidador",
    "beleza",
    "saude_terapias",
    "aulas",
    "foto_video",
    "eventos_festas",
    "seguranca",
    "informatica",
    "pets",
    "costura",
    "outro",
]


class RawPostIn(BaseModel):
    source: str = Field(..., description="Źródło wpisu np. OLX Brasil, Reddit r/saopaulo, Facebook Group")
    text: str = Field(..., min_length=5)
    author_name: str = "Cliente"
    author_url: str = ""
    author_phone: str = ""
    language: str = "pt"
    location_city: str = ""
    location_evidence: str = ""
    post_date: str = ""


class CleanedLeadSchema(BaseModel):
    service_category: ProfessionSlug
    service_detail: str
    city: str
    neighborhood: str = ""
    country: str = "Brasil"
    urgency: Literal["urgente", "hoje", "esta_semana", "flexivel"] = "esta_semana"
    language: str = "pt"
    has_location: bool = True
    has_contact: bool = False
    is_spam: bool = False
    is_buy_intent: bool = True
    estimated_value_brl: int = 300
    confidence: float = Field(ge=0.0, le=1.0)


class ProviderIn(BaseModel):
    name: str
    email: str
    phone: str = ""
    service_category: str
    city: str = "São Paulo"
    neighborhood: str = "Centro"
    lat: float
    lng: float
    languages: List[str] = Field(default_factory=lambda: ["pt"])
    has_serviceapp: bool = False
    source: str = "google_maps"
