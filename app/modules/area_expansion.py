"""Stopniowe rozszerzanie obszaru poszukiwań leadów.

Reguła (Pawel, 17.12.2026): jeżeli w bieżącym obszarze (São Paulo /
Rio de Janeiro + 50 km) nie ma wystarczającej liczby leadów, żeby
wykorzystać dzienny limit wysyłki (20 e-maili/dzień/region, twardy
cap), agent ma samoczynnie powiększać obszar działania — większe
pierścienie miast, potem cały stan, potem cała Brazylia — aż limit
zostanie osiągnięty albo skończą się pierścienie. Limit nigdy nie
jest przekraczany (pilnuje go verifier), trafność i wyszukiwanie
usługodawców w pobliżu leada działają tak samo na każdym pierścieniu,
a duplikaty odsiewa ingest (raw_id) i verifier (7 dni).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Tuple

from app.config import ACTIVE_REGION

Coords = Tuple[float, float]

# Miasta dokładane na kolejnych pierścieniach (współrzędne siedzib).
_SP_RINGS: List[Tuple[str, float, Dict[str, Coords]]] = [
    ("São Paulo + 100 km", 100.0, {
        "Campinas": (-22.9099, -47.0626), "Santos": (-23.9608, -46.3336),
        "São José dos Campos": (-23.2237, -45.9009),
        "Jundiaí": (-23.1864, -46.8842), "Sorocaba": (-23.5015, -47.4526),
        "São Vicente": (-23.9631, -46.3919), "Praia Grande": (-24.0089, -46.4124),
        "Guarujá": (-23.9939, -46.2564), "Indaiatuba": (-23.0903, -47.2181),
        "Itu": (-23.2642, -47.2993),
    }),
    ("São Paulo + 200 km", 200.0, {
        "Piracicaba": (-22.7253, -47.6492), "Limeira": (-22.5646, -47.4017),
        "Rio Claro": (-22.4114, -47.5614), "Araraquara": (-21.7947, -48.1756),
        "São Carlos": (-22.0174, -47.8908), "Bauru": (-22.3246, -49.0292),
        "Botucatu": (-22.8858, -48.4450), "Taubaté": (-23.0264, -45.5553),
        "Guaratinguetá": (-22.8166, -45.1925), "Itapetininga": (-23.5917, -48.0531),
    }),
    ("Estado de São Paulo", 800.0, {
        "Ribeirão Preto": (-21.1704, -47.8103),
        "São José do Rio Preto": (-20.8113, -49.3758),
        "Presidente Prudente": (-22.1256, -51.3889),
        "Araçatuba": (-21.2089, -50.4321), "Marília": (-22.2139, -49.9458),
        "Franca": (-20.5386, -47.4009), "Barretos": (-20.5573, -48.5675),
    }),
]
_RIO_RINGS: List[Tuple[str, float, Dict[str, Coords]]] = [
    ("Rio de Janeiro + 100 km", 100.0, {
        "Petrópolis": (-22.5112, -43.1779), "Teresópolis": (-22.4122, -42.9660),
        "Nova Friburgo": (-22.2819, -42.5311),
        "Volta Redonda": (-22.5231, -44.1042), "Barra Mansa": (-22.5448, -44.1719),
        "Angra dos Reis": (-23.0067, -44.3181), "Cabo Frio": (-22.8794, -42.0186),
        "Araruama": (-22.8747, -42.3428), "Saquarema": (-22.9335, -42.5102),
    }),
    ("Rio de Janeiro + 200 km", 200.0, {
        "Macaé": (-22.3708, -41.7869), "Campos dos Goytacazes": (-21.7545, -41.3244),
        "Resende": (-22.4686, -44.4467), "Juiz de Fora": (-21.7642, -43.3496),
        "Nova Iguaçu": (-22.7592, -43.4511), "Rio das Ostras": (-22.5269, -41.9450),
    }),
    ("Estado do Rio de Janeiro", 400.0, {
        "Itaperuna": (-21.2056, -41.8878), "Santo Antônio de Pádua": (-21.5392, -42.1806),
        "Três Rios": (-22.1164, -43.2094), "Valença": (-22.2458, -43.7031),
        "Paraty": (-23.2178, -44.7131),
    }),
]
_BRAZIL: Dict[str, Coords] = {
    "Belo Horizonte": (-19.9167, -43.9345), "Curitiba": (-25.4284, -49.2733),
    "Brasília": (-15.7939, -47.8828), "Salvador": (-12.9714, -38.5124),
    "Fortaleza": (-3.7319, -38.5267), "Recife": (-8.0539, -34.8811),
    "Porto Alegre": (-30.0346, -51.2177), "Manaus": (-3.1190, -60.0217),
    "Belém": (-1.4558, -48.4902), "Goiânia": (-16.6869, -49.2648),
    "Florianópolis": (-27.5954, -48.5480), "Vitória": (-20.3155, -40.3128),
    "Campo Grande": (-20.4697, -54.6201), "Cuiabá": (-15.6014, -56.0979),
    "João Pessoa": (-7.1195, -34.8450), "Natal": (-5.7945, -35.2110),
    "Maceió": (-9.6658, -35.7353), "Aracaju": (-10.9472, -37.0731),
    "Teresina": (-5.0892, -42.8016), "São Luís": (-2.5307, -44.3068),
    "Palmas": (-10.2491, -48.3243), "Porto Velho": (-8.7608, -63.8999),
    "Rio Branco": (-9.9754, -67.8249), "Boa Vista": (2.8235, -60.6758),
    "Macapá": (0.0349, -51.0694),
}


@dataclass(frozen=True)
class ExpansionRing:
    label: str
    radius_km: float
    added_cities: Dict[str, Coords]


def expansion_rings(region_key: str | None = None) -> List[ExpansionRing]:
    """Pierścienie poza bazowym +50 km, w kolejności rozszerzania."""
    key = region_key or ACTIVE_REGION.key
    rings = _RIO_RINGS if key == "rio_de_janeiro" else _SP_RINGS
    result = [ExpansionRing(label, radius, dict(cities)) for label, radius, cities in rings]
    result.append(ExpansionRing("Brasil", 4000.0, dict(_BRAZIL)))
    return result


def apply_ring(ring: ExpansionRing) -> List[str]:
    """Dokłada miasta pierścienia do aktywnego obszaru (w miejscu, żeby
    wszystkie moduły widziały ten sam słownik REGION_CITIES).
    Zwraca nazwy faktycznie dodanych miast."""
    added = []
    for city, coords in ring.added_cities.items():
        if city not in ACTIVE_REGION.cities:
            ACTIVE_REGION.cities[city] = coords
            added.append(city)
    return added


def restore_base_area(snapshot: Dict[str, Coords]) -> None:
    ACTIVE_REGION.cities.clear()
    ACTIVE_REGION.cities.update(snapshot)
