"""Rio de Janeiro region: config, city detection and a full env-selected run."""
from __future__ import annotations

import json
import os
import subprocess
import sys

from app.config import REGIONS, find_service_area_city


def test_rio_region_cities_and_coordinates():
    rio = REGIONS["rio_de_janeiro"]
    assert rio.main_city == "Rio de Janeiro"
    assert rio.label == "Rio de Janeiro + 100 km"
    assert rio.database_filename == "serviceapp_leads_rio.db"
    for city in (
        "Rio de Janeiro", "Niterói", "São Gonçalo", "Duque de Caxias",
        "Nova Iguaçu", "Belford Roxo", "São João de Meriti", "Nilópolis",
        "Mesquita", "Queimados", "Japeri", "Itaboraí", "Maricá", "Magé",
        "Guapimirim", "Itaguaí", "Seropédica", "Paracambi", "Tanguá",
        "Cachoeiras de Macacu", "Rio Bonito",
    ):
        assert city in rio.cities
        lat, lng = rio.cities[city]
        assert -23.5 < lat < -22.0
        assert -44.5 < lng < -42.0
    assert "Petrópolis" in rio.cities
    assert "Teresópolis" in rio.cities
    assert "Nova Friburgo" in rio.cities
    assert "Araruama" in rio.cities
    assert "Saquarema" in rio.cities
    assert "Cabo Frio" not in rio.cities
    assert "Copacabana" in rio.neighborhoods
    assert "Barra da Tijuca" in rio.neighborhoods


def test_find_city_is_region_scoped():
    rio = REGIONS["rio_de_janeiro"]
    sp = REGIONS["sao_paulo"]
    assert find_service_area_city("preciso de encanador em Niterói", rio) == "Niterói"
    assert find_service_area_city("preciso de encanador em Niterói", sp) == ""
    assert find_service_area_city("preciso de encanador em Osasco", sp) == "Osasco"
    assert find_service_area_city("preciso de encanador em Osasco", rio) == ""


def test_rio_env_selects_region_queries_and_report(tmp_path):
    code = """
import json
from app.config import ACTIVE_REGION, settings
from app.database import Database
from app.modules.cleaner import _clean_with_heuristic
from app.modules.crawler import _BLUESKY_QUERIES, _REDDIT_GLOBAL_QUERIES, _threads_queries_for_area
from app.modules.reporting import render_markdown_report

lead = _clean_with_heuristic("Preciso de encanador urgente em Copacabana, Rio de Janeiro, vazamento hoje")
db = Database()
print(json.dumps({
    "region": ACTIVE_REGION.key,
    "db": settings.database_path,
    "city": lead.city,
    "neighborhood": lead.neighborhood,
    "has_location": lead.has_location,
    "reddit": _REDDIT_GLOBAL_QUERIES[0][0],
    "bluesky": _BLUESKY_QUERIES[1][0],
    "threads_has_rio": any("RJ" in q for q in _threads_queries_for_area()) and not any("São Paulo" in q for q in _threads_queries_for_area()),
    "report_title": render_markdown_report(db).splitlines()[0],
}))
"""
    env = {
        **os.environ,
        "LEAD_AGENT_REGION": "rio_de_janeiro",
        "DATABASE_PATH": str(tmp_path / "rio.db"),
        "DRY_RUN": "true",
    }
    env.pop("GEMINI_API_KEY", None)
    proc = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, env=env,
        cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout.strip().splitlines()[-1])
    assert data["region"] == "rio_de_janeiro"
    assert data["city"] == "Rio de Janeiro"
    assert data["neighborhood"] == "Copacabana"
    assert data["has_location"] is True
    assert "Rio de Janeiro" in data["reddit"]
    assert "Rio de Janeiro" in data["bluesky"]
    assert data["threads_has_rio"] is True
    assert "Rio de Janeiro + 100 km" in data["report_title"]


def test_rio_database_blob_persistence(tmp_path):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    import run_agent

    main_db = str(tmp_path / "serviceapp_leads.db")
    rio_db = str(tmp_path / "serviceapp_leads_rio.db")
    with open(rio_db, "wb") as fh:
        fh.write(b"rio-state")
    run_agent._store_region_database(main_db, rio_db, "rio_de_janeiro")
    os.remove(rio_db)
    run_agent._restore_region_database(main_db, rio_db, "rio_de_janeiro")
    with open(rio_db, "rb") as fh:
        assert fh.read() == b"rio-state"
