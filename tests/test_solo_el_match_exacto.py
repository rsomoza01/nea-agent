"""Si lo pedido coincide con UNA sola opción, se muestra solo esa.

Caso de origen (provider 36, 2026-12-16 09:16): el cliente tenía la caja en la foto y pidió
**TIROXIN 100**; recibió cuatro levotiroxinas (50, 100, 125 mcg y la de marca) y contestó «Todos
juntos me confunde 😔». Hubo que aclararlo a mano en el turno siguiente.

La regla no sabe de marcas: si el término pedido (nombre + dosis) lo cumple exactamente **un**
producto, las alternativas estorban. Si lo cumplen dos o más, o ninguno, la lista se queda.
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.turn import _solo_el_match_exacto  # noqa: E402

LISTA = """TIROXIN 100
💊 1. LEVOTIROXINA AITIREX 50MCG X50TAB VO DROTACA
   $5,80  |  Bs 5.450,58
💊 2. LEVOTIROXINA EUTIROX 100MCG X50TAB VO MERCK
   $8,72  |  Bs 8.195,62
💊 3. TIROXIN 100MG X 50 TAB
   $23,50  |  Bs 22.084,25
💊 4. LEVOTIROXINA EUTIROX 125MCG X50TAB VO MERCK
   $25,00  |  Bs 23.493,89"""


def _rt(termino: str, cliente: str = ""):
    return SimpleNamespace(last_term=termino, texto_cliente=cliente)


def test_tiroxin_100_deja_solo_su_producto():
    salida = _solo_el_match_exacto(LISTA, _rt("tiroxin 100"))
    assert "TIROXIN 100MG" in salida, salida
    assert salida.count("💊") == 1, salida
    assert "EUTIROX" not in salida and "AITIREX" not in salida, salida
    # Queda como opción 1, que es la que el cliente va a pedir.
    assert "💊 1. TIROXIN 100MG" in salida, salida
    # El precio del producto exacto se conserva.
    assert "22.084,25" in salida, salida


def test_pedir_la_familia_no_recorta():
    assert _solo_el_match_exacto(LISTA, _rt("levotiroxina")) == LISTA


def test_si_no_cumple_ninguna_no_recorta():
    assert _solo_el_match_exacto(LISTA, _rt("omeprazol 20")) == LISTA


def test_sin_numero_en_el_pedido_no_hay_match_exacto():
    """«levotiroxina eutirox» nombra una marca, pero la dosis la elige el cliente."""
    assert _solo_el_match_exacto(LISTA, _rt("levotiroxina eutirox")) == LISTA


def test_una_sola_opcion_no_se_toca():
    una = "TIROXIN 100\n💊 1. TIROXIN 100MG X 50 TAB\n   $23,50  |  Bs 22.084,25"
    assert _solo_el_match_exacto(una, _rt("tiroxin 100")) == una
