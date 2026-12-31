"""Rozszerzanie obszaru aż do dziennego limitu 20/dzień/region."""
from __future__ import annotations

from app.config import ACTIVE_REGION, find_service_area_city
from app.modules.area_expansion import apply_ring, expansion_rings, restore_base_area
from app import pipeline


def test_rings_grow_to_brazil_for_both_regions():
    for key in ("sao_paulo", "rio_de_janeiro"):
        rings = expansion_rings(key)
        radii = [r.radius_km for r in rings]
        assert radii == sorted(radii)
        assert rings[0].radius_km == (200.0 if key == "rio_de_janeiro" else 100.0)
        assert rings[-1].label == "Brasil"
        assert "Brasília" in rings[-1].added_cities


def test_apply_ring_makes_city_resolvable_and_restores():
    snapshot = dict(ACTIVE_REGION.cities)
    try:
        added = apply_ring(expansion_rings()[0])
        assert added
        city = added[0]
        assert find_service_area_city(f"preciso de eletricista em {city}") == city
    finally:
        restore_base_area(snapshot)
    assert dict(ACTIVE_REGION.cities) == snapshot


class _FakeDb:
    def __init__(self, sent):
        self.sent = sent

    def fetch_one(self, query, params=()):
        return {"cnt": self.sent}


def test_cycle_expands_until_daily_limit(monkeypatch):
    db = _FakeDb(sent=0)
    calls = []

    def fake_once(db_, **kwargs):
        calls.append(len(ACTIVE_REGION.cities))
        db.sent += 7  # każdy pierścień dokłada wysyłki
        return {"emails_sent": []}

    monkeypatch.setattr(pipeline, "_run_cycle_once", fake_once)
    monkeypatch.setattr(pipeline.settings, "max_daily_emails", 20)
    summary = pipeline.run_full_cycle(db, crawl_free_web=True)
    steps = summary["area_expansion"]
    # 0 -> 7 -> 14 -> 21: stop po osiągnięciu limitu, bez dalszych pierścieni
    assert len(steps) == 3
    assert steps[-1]["emails_sent_last_24h"] >= 20
    assert steps[-1]["remaining"] == 0
    assert steps[1]["cities_added"]
    # obszar bazowy przywrócony po cyklu
    assert "Campinas" not in ACTIVE_REGION.cities


def test_no_expansion_without_search_or_when_limit_reached(monkeypatch):
    db = _FakeDb(sent=20)
    monkeypatch.setattr(pipeline, "_run_cycle_once", lambda db_, **kw: {"emails_sent": []})
    monkeypatch.setattr(pipeline.settings, "max_daily_emails", 20)
    summary = pipeline.run_full_cycle(db, crawl_free_web=True)
    assert len(summary["area_expansion"]) == 1

    db2 = _FakeDb(sent=0)
    summary2 = pipeline.run_full_cycle(db2)  # bez wyszukiwania: jeden cykl
    assert len(summary2["area_expansion"]) == 1
