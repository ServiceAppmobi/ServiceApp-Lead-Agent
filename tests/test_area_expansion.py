"""Rozszerzanie obszaru aż do dziennego limitu 20/dzień/region."""
from __future__ import annotations

from app.config import ACTIVE_REGION, REGIONS, find_service_area_city
from app.modules.matcher import haversine_km
from app.modules.area_expansion import apply_ring, expansion_rings, restore_base_area
from app import pipeline
from app.database import Database
from datetime import datetime, timezone


def test_rings_grow_to_brazil_for_both_regions():
    for key in ("sao_paulo", "rio_de_janeiro"):
        rings = expansion_rings(key)
        radii = [r.radius_km for r in rings]
        assert radii == sorted(radii)
        assert len(rings) == 1
        assert rings[0].radius_km == 200.0
        assert "Brasília" not in rings[0].added_cities
        center = REGIONS[key].center
        assert all(
            haversine_km(*center, *coords) <= 200.0
            for coords in rings[0].added_cities.values()
        )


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


def test_cycle_stays_at_100km_before_ten_day_trigger(monkeypatch):
    db = _FakeDb(sent=0)
    monkeypatch.setattr(pipeline.learning, "effective_daily_limit", lambda db_, base: (base, {}))
    monkeypatch.setattr(pipeline, "_run_cycle_once", lambda db_, **kw: {"emails_sent": []})
    monkeypatch.setattr(pipeline, "_area_expansion_policy", lambda *a, **k: {
        "expanded_to_200km": False, "under_target_days": 0
    })
    monkeypatch.setattr(pipeline.settings, "max_daily_emails", 20)
    summary = pipeline.run_full_cycle(db, crawl_free_web=True)
    assert len(summary["area_expansion"]) == 1
    assert summary["area_expansion"][0]["radius_km"] == 100.0


def test_cycle_uses_200km_ring_after_ten_under_target_days(monkeypatch):
    db = _FakeDb(sent=0)
    monkeypatch.setattr(pipeline.learning, "effective_daily_limit", lambda db_, base: (base, {}))
    monkeypatch.setattr(pipeline, "_run_cycle_once", lambda db_, **kw: {"emails_sent": []})
    monkeypatch.setattr(pipeline, "_area_expansion_policy", lambda *a, **k: {
        "expanded_to_200km": True, "under_target_days": 10
    })
    monkeypatch.setattr(pipeline.settings, "max_daily_emails", 20)
    summary = pipeline.run_full_cycle(db, crawl_free_web=True)
    assert len(summary["area_expansion"]) == 2
    assert summary["area_expansion"][1]["radius_km"] == 200.0
    assert summary["area_expansion"][1]["cities_added"]


def test_no_expansion_without_search_or_when_limit_reached(monkeypatch):
    db = _FakeDb(sent=20)
    monkeypatch.setattr(pipeline.learning, "effective_daily_limit", lambda db_, base: (base, {}))
    monkeypatch.setattr(pipeline, "_run_cycle_once", lambda db_, **kw: {"emails_sent": []})
    monkeypatch.setattr(pipeline.settings, "max_daily_emails", 20)
    monkeypatch.setattr(pipeline, "_area_expansion_policy", lambda *a, **k: {
        "expanded_to_200km": True, "under_target_days": 10
    })
    summary = pipeline.run_full_cycle(db, crawl_free_web=True)
    assert len(summary["area_expansion"]) == 1

    db2 = _FakeDb(sent=0)
    summary2 = pipeline.run_full_cycle(db2)  # bez wyszukiwania: jeden cykl
    assert len(summary2["area_expansion"]) == 1


def test_200km_policy_starts_after_ten_completed_days(tmp_path):
    db = Database(db_path=str(tmp_path / "policy.db"))
    started = datetime(2026, 12, 31, 13, 0, tzinfo=timezone.utc)
    first = pipeline._area_expansion_policy(db, daily_target=1, now=started)
    assert first["expanded_to_200km"] is False
    assert first["completed_days"] == 0

    after_ten_days = datetime(2027, 1, 11, 13, 0, tzinfo=timezone.utc)
    state = pipeline._area_expansion_policy(db, daily_target=1, now=after_ten_days)
    assert state["completed_days"] == 10
    assert state["under_target_days"] == 10
    assert state["expanded_to_200km"] is True

    # Once expanded, the wider area remains active even after a later day reaches the cap.
    db.execute("UPDATE area_expansion_policy SET expanded_to_200km = 1 WHERE region = ?", (pipeline.ACTIVE_REGION.key,))
    latched = pipeline._area_expansion_policy(db, daily_target=0, now=datetime(2027, 1, 12, 13, 0, tzinfo=timezone.utc))
    assert latched["expanded_to_200km"] is True
