from __future__ import annotations

import json
import re
import uuid
from typing import Any, Dict, List, Optional, Tuple

from app.config import (
    ACTIVE_REGION,
    PROFESSIONS,
    REGION_CITIES,
    REGION_NEIGHBORHOODS,
    find_service_area_city,
    matches_service_keyword,
    settings,
)
import os
from app.ai_provider import chinese_chat_json, chinese_provider
from app.database import Database, utc_now_iso
from app.models import CleanedLeadSchema

CLEANER_SYSTEM_PROMPT = f"""Você é um agente de IA da ServiceApp que transforma postagens de redes sociais/classificados ("Procuro / Preciso / Alguém indica / Looking for") em pedidos de serviço estruturados em JSON para {ACTIVE_REGION.main_city} e cidades próximas, Brasil.

Regras rigorosas:
1. Retorne APENAS JSON válido seguindo exatamente o schema.
2. Categorias permitidas em service_category: "encanador", "eletricista", "ar_condicionado", "chaveiro", "marido_de_aluguel", "limpeza", "pintura_reforma", "automotivo", "mudancas_frete", "tecnologia_eletro", "jardim_pets", "eventos_pessoal", "marceneiro", "vidraceiro", "serralheiro", "telhadista", "impermeabilizacao", "assistencia_tecnica", "piscineiro", "dedetizacao", "cuidador", "beleza", "saude_terapias", "aulas", "foto_video", "eventos_festas", "seguranca", "informatica", "pets", "costura", "outro".
3. Se o post for propaganda de alguém OFERECENDO serviço (ex: "faço serviços", "promoção", "orçamento grátis"), marque is_spam=true e is_buy_intent=false.
4. Estime estimated_value_brl em Reais (BRL) de forma realista para {ACTIVE_REGION.main_city}. Se o autor mencionar um valor explícito (ex: "pago R$ 40"), use esse valor.
5. Extraia o bairro de {ACTIVE_REGION.main_city} em neighborhood se estiver no texto (ex: {", ".join(list(REGION_NEIGHBORHOODS)[:10])}, etc.).
6. Trate abreviações como "{ACTIVE_REGION.abbreviation}", "Zona Sul/Norte/Leste/Oeste" como city="{ACTIVE_REGION.main_city}" e has_location=true. Posts de empresas alugando/anunciando equipamentos ou reclamações genéricas (ex: "conta de luz") devem ter is_buy_intent=false.
7. Se o texto citar um destes municípios, use exatamente o nome correspondente em `city` e marque `has_location=true`: {", ".join(REGION_CITIES)}.
"""


def _resolve_coordinates(neighborhood: str, city: str = "") -> Tuple[float, float]:
    city = city or ACTIVE_REGION.main_city
    if city == ACTIVE_REGION.main_city and neighborhood:
        low = neighborhood.lower()
        for name, coords in REGION_NEIGHBORHOODS.items():
            if name.lower() in low or low in name.lower():
                return coords
    return REGION_CITIES.get(city, REGION_NEIGHBORHOODS["Centro"])


def _clean_with_ai(raw_text: str) -> Tuple[Optional[CleanedLeadSchema], str, Optional[str]]:
    """Chinese text AI first (public post classification, sanitized),
    Gemini fallback, then heuristic in the caller."""
    if chinese_provider():
        schema = json.dumps(CleanedLeadSchema.model_json_schema())
        text, engine, error = chinese_chat_json(
            CLEANER_SYSTEM_PROMPT + f"\nSchema JSON: {schema}",
            f'Postagem: "{raw_text}"',
        )
        if text:
            try:
                return CleanedLeadSchema.model_validate_json(text), engine, None
            except Exception as exc:
                error = f"{engine} invalid JSON: {exc}"
        if os.getenv("AI_TEXT_PROVIDER", "deepseek").strip().lower() in ("deepseek", "qwen", "chinese"):
            return None, "heuristic_fallback", error
        cleaned, gem_engine, gem_error = _clean_with_gemini(raw_text)
        if cleaned is not None:
            return cleaned, gem_engine, None
        return None, "heuristic_fallback", error or gem_error
    return _clean_with_gemini(raw_text)


def _clean_with_gemini(raw_text: str) -> Tuple[Optional[CleanedLeadSchema], str, Optional[str]]:
    if not settings.gemini_api_key:
        return None, "heuristic_fallback", "GEMINI_API_KEY nie jest ustawiony w .env"
    try:
        from google import genai

        client = genai.Client(api_key=settings.gemini_api_key)
        schema = CleanedLeadSchema.model_json_schema()

        if hasattr(client, "interactions"):
            interaction = client.interactions.create(
                model=settings.gemini_model,
                system_instruction=CLEANER_SYSTEM_PROMPT,
                input=f'Postagem: "{raw_text}"',
                response_format={
                    "type": "text",
                    "mime_type": "application/json",
                    "schema": schema,
                },
                store=False,
            )
            text = (interaction.output_text or "").strip()
            engine = "gemini_interactions"
        else:
            from google.genai import types

            resp = client.models.generate_content(
                model=settings.gemini_model,
                contents=f'Postagem: "{raw_text}"',
                config=types.GenerateContentConfig(
                    system_instruction=CLEANER_SYSTEM_PROMPT,
                    response_mime_type="application/json",
                    response_schema=CleanedLeadSchema,
                ),
            )
            text = (resp.text or "").strip()
            engine = "gemini_generate_content"

        if not text:
            return None, "heuristic_fallback", "Gemini zwróciło pustą odpowiedź"
        return CleanedLeadSchema.model_validate_json(text), engine, None
    except Exception as exc:
        return None, "heuristic_fallback", f"{type(exc).__name__}: {exc}"


def test_clean_single_text(raw_text: str, hint_language: str = "pt") -> Dict[str, Any]:
    """Funkcja diagnostyczna do testowania samego modułu Cleaner AI (Gemini vs fallback)."""
    cleaned, engine, error = _clean_with_ai(raw_text)
    if cleaned is None:
        cleaned = _clean_with_heuristic(raw_text, hint_language)
    return {
        "engine": engine,
        "model": settings.gemini_model,
        "gemini_key_configured": bool(settings.gemini_api_key),
        "chinese_provider": (chinese_provider() or [None])[0],
        "error": error,
        "result": cleaned.model_dump(),
    }


def _clean_with_heuristic(raw_text: str, hint_language: str = "pt") -> CleanedLeadSchema:
    """
    Deterministic PT-BR / EN / PL / ES fallback do testów offline (gdy GEMINI_API_KEY nie jest ustawiony).
    """
    low = raw_text.lower()

    # 1. Wykrycie spamu / oferty wykonawcy zamiast klienta
    spam_markers = (
        "promoção",
        "promocao",
        "faço serviços",
        "faco servicos",
        "faço orçamento",
        "faco orcamento",
        "orçamento grátis",
        "orcamento gratis",
        "solicite orçamento",
        "solicite orcamento",
        "ofereço serviços",
        "ofereco servicos",
        "trabalho como",
        "aluga o equipamento",
        "alugamos",
        "24 horas aluga",
        "oferecemos",
        "entre em contato",
        "chame no zap",
        "atendemos em",
        "eu recomendo",
        "vagas de emprego",
    )
    is_spam = any(m in low for m in spam_markers)

    # 2. Wykrycie kategorii z 5 zawodów
    category = "outro"
    best_hits = 0
    for slug, cfg in PROFESSIONS.items():
        hits = sum(1 for kw in cfg.keywords_pt if matches_service_keyword(low, kw))
        # Obsługa angielskich słów kluczowych dla expatów
        if slug == "eletricista" and any(w in low for w in ("electrician", "rewire", "outlets", "lights")):
            hits += 2
        if slug == "encanador" and any(w in low for w in ("plumber", "leak", "faucet", "pipe")):
            hits += 2
        if slug == "ar_condicionado" and any(w in low for w in ("air conditioning", "hvac", "ac unit")):
            hits += 2
        if slug == "chaveiro" and any(w in low for w in ("locksmith", "locked out", "door lock")):
            hits += 2
        if slug == "marido_de_aluguel" and any(w in low for w in ("handyman", "mount tv", "shelves")):
            hits += 2
        if hits > best_hits:
            best_hits = hits
            category = slug

    # 3. Wykrycie dzielnicy (bairro) i miasta
    has_explicit_region = any(
        t in low for t in ACTIVE_REGION.geo_terms
    ) or bool(re.search(rf"\b{ACTIVE_REGION.abbreviation.lower()}\b", low))

    neighborhood = ""
    service_area_city = find_service_area_city(raw_text)
    if service_area_city in ("", ACTIVE_REGION.main_city):
        for name in REGION_NEIGHBORHOODS:
            if name.lower() == "centro" and not has_explicit_region:
                continue
            if name.lower() in low:
                neighborhood = name
                break

    has_location = bool(service_area_city) or has_explicit_region or bool(neighborhood)
    city = service_area_city or (ACTIVE_REGION.main_city if has_location else "")

    # 4. Wykrycie pilności
    if any(w in low for w in ("urgente", "urgently", "hoje", "24h", "agora", "pilnie")):
        urgency = "urgente"
    elif any(w in low for w in ("amanhã", "amanha", "tomorrow")):
        urgency = "hoje"
    else:
        urgency = "esta_semana"

    # 5. Wykrycie języka
    if any(w in low for w in ("looking for", "need an", "urgently", "electrician", "plumber")):
        language = "en"
    elif any(w in low for w in ("szukam", "pilnie", "hydraulik")):
        language = "pl"
    else:
        language = hint_language or "pt"

    # 6. Szacowana wartość w BRL (sprawdź najpierw jawną kwotę R$ XX)
    explicit_price = re.search(r"r\$\s*(\d{2,5})", low)
    if explicit_price:
        estimated_brl = int(explicit_price.group(1))
    elif category in PROFESSIONS:
        estimated_brl = PROFESSIONS[category].default_value_brl
        if "dois" in low or "2 " in low or "digital" in low:
            estimated_brl = int(estimated_brl * 1.4)
        if "lâmpada" in low or "lampada" in low:
            estimated_brl = 80
    else:
        estimated_brl = 100

    # 7. Zwięzły opis usługi
    detail = raw_text.strip()
    if len(detail) > 140:
        detail = detail[:137].rstrip() + "..."

    non_request_markers = (
        "conta de luz",
        "volto a morar",
        "quando o veterinário indica",
        "quando o veterinario indica",
    )
    is_chatter = any(m in low for m in non_request_markers)
    is_buy_intent = (not is_spam) and (not is_chatter) and (category != "outro")
    confidence = 0.93 if (is_buy_intent and has_location) else (0.20 if is_spam else 0.55)

    return CleanedLeadSchema(
        service_category=category,  # type: ignore[arg-type]
        service_detail=detail,
        city=city or settings.default_city,
        neighborhood=neighborhood,
        country=settings.default_country,
        urgency=urgency,  # type: ignore[arg-type]
        language=language,
        has_location=has_location,
        has_contact=bool(re.search(r"\b\d{4,5}[-\s]?\d{4}\b", raw_text)),
        is_spam=is_spam,
        is_buy_intent=is_buy_intent,
        estimated_value_brl=estimated_brl,
        confidence=confidence,
    )


def clean_unprocessed_posts(db: Database, limit: int = 60, deadline: float | None = None) -> List[Dict[str, Any]]:
    """Przetwarza wszystkie nowe wpisy z raw_posts przez Gemini AI (lub fallback) i zapisuje do leads."""
    # Newest first, capped: an unbounded backlog classified one-by-one
    # (15-30s AI call each) starved sending in runs 90/91.
    raw_posts = db.fetch_all(
        "SELECT * FROM raw_posts WHERE processed = 0 ORDER BY found_at DESC LIMIT ?",
        (max(1, int(limit)),),
    )
    created_leads: List[Dict[str, Any]] = []

    import time as _time
    _ai_failures = 0
    for post in raw_posts:
        if deadline is not None and _time.monotonic() > deadline:
            print("[cleaner] time budget reached; remaining posts next run")
            break
        context_city = (
            find_service_area_city(post.get("location_city") or "")
            if post.get("location_evidence") else ""
        )
        cleaning_text = post["text"]
        if context_city:
            cleaning_text += f"\nContexto de localização verificado da postagem: {context_city}."
        if _ai_failures >= 3:
            cleaned, engine, _err = None, "heuristic_fallback", "ai_circuit_open"
        else:
            cleaned, engine, _err = _clean_with_ai(cleaning_text)
            _ai_failures = _ai_failures + 1 if cleaned is None else 0
        if cleaned is None:
            cleaned = _clean_with_heuristic(cleaning_text, post.get("language", "pt"))
            engine = "heuristic_fallback"

        detected_city = find_service_area_city(post["text"]) or context_city
        if detected_city:
            cleaned.city = detected_city
            cleaned.has_location = True
        else:
            model_city = find_service_area_city(cleaned.city)
            if model_city:
                cleaned.city = model_city
                cleaned.has_location = _clean_with_heuristic(post["text"]).has_location
            else:
                cleaned.has_location = False

        # No exact publication date (source only indicated freshness, e.g. a
        # search freshness window): keep the lead but cap its confidence.
        if not str(post.get("post_date") or "").strip():
            cleaned.confidence = min(float(cleaned.confidence), 0.70)

        lat, lng = _resolve_coordinates(cleaned.neighborhood, cleaned.city)
        lead_id = f"lead_{uuid.uuid4().hex[:8]}"

        db.execute(
            """
            INSERT INTO leads (
                lead_id, raw_post_id, service_category, service_detail, city, neighborhood,
                country, lat, lng, urgency, language, has_location, has_contact,
                is_spam, is_buy_intent, estimated_value_brl, confidence,
                author_name, author_url, author_phone, status, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'new', ?)
            """,
            (
                lead_id,
                post["id"],
                cleaned.service_category,
                cleaned.service_detail,
                cleaned.city,
                cleaned.neighborhood,
                cleaned.country,
                lat,
                lng,
                cleaned.urgency,
                cleaned.language,
                1 if cleaned.has_location else 0,
                1 if (cleaned.has_contact or bool(post.get("author_phone"))) else 0,
                1 if cleaned.is_spam else 0,
                1 if cleaned.is_buy_intent else 0,
                int(cleaned.estimated_value_brl),
                float(cleaned.confidence),
                post.get("author_name", "Cliente"),
                post.get("author_url", ""),
                post.get("author_phone", ""),
                utc_now_iso(),
            ),
        )
        db.execute("UPDATE raw_posts SET processed = 1 WHERE id = ?", (post["id"],))

        lead_row = db.fetch_one("SELECT * FROM leads WHERE lead_id = ?", (lead_id,))
        if lead_row:
            lead_row["cleaner_engine"] = engine
            created_leads.append(lead_row)

    return created_leads
