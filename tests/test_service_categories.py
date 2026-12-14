"""All service categories must be wired through config, models and search."""
from typing import get_args

from app.config import PROFESSIONS, SAO_PAULO_NEIGHBORHOODS, RIO_DE_JANEIRO_NEIGHBORHOODS
from app.models import ProfessionSlug
from app.modules.cleaner import _clean_with_heuristic
from app.modules.crawler import _facebook_search_queries


def test_every_profession_is_a_valid_slug():
    slugs = set(get_args(ProfessionSlug))
    assert set(PROFESSIONS) <= slugs
    assert len(PROFESSIONS) >= 30


def test_new_categories_detected_by_heuristic():
    cases = {
        "Preciso de marceneiro para armário sob medida em Moema, São Paulo": "marceneiro",
        "Quem indica vidraceiro? Box de banheiro quebrou na Vila Mariana": "vidraceiro",
        "Preciso de cuidadora de idosos em Pinheiros, São Paulo": "cuidador",
        "Alguém indica manicure a domicílio no Tatuapé?": "beleza",
        "Procuro fotógrafo para aniversário em Santana, São Paulo": "foto_video",
        "Preciso de dedetização, muito cupim em casa na Lapa": "dedetizacao",
    }
    for text, expected in cases.items():
        cleaned = _clean_with_heuristic(text)
        assert cleaned.service_category == expected, (text, cleaned.service_category)
        assert cleaned.is_buy_intent


def test_neighborhoods_expanded():
    assert len(SAO_PAULO_NEIGHBORHOODS) >= 55
    assert len(RIO_DE_JANEIRO_NEIGHBORHOODS) >= 65
    assert "Itaquera" in SAO_PAULO_NEIGHBORHOODS
    assert "São Conrado" in RIO_DE_JANEIRO_NEIGHBORHOODS


def test_facebook_queries_cover_new_categories():
    joined = " ".join(_facebook_search_queries('"São Paulo"'))
    for term in ("marceneiro", "vidraceiro", "cuidador de idosos", "fotógrafo", "dedetização"):
        assert term in joined
