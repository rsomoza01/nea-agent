"""«Pediátrica» = suspensión/jarabe/gotas, no tabletas de 500 mg.

Caso de origen (provider 36, 2026-12-16): «Buena tarde precio de la Azitromicina pediátrica»
devolvía tres opciones —dos cajas de tabletas de 500 mg y la suspensión 200MG/5ML—. La lista no
estaba mal: estaba de más.

Si NINGÚN producto es presentación líquida, la lista se conserva: mostrar tabletas diciendo que
es lo único que hay es mejor que negar todo.
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.turn import _solo_del_segmento_pedido  # noqa: E402

LISTA = """AZITROMICINA PEDIATRICA
💊 1. AZITROMICINA 500MG X 3TAB CALOX
   $1,60  |  Bs 1.503,61
💊 2. AZITROMICINA 500MG X 5TAB CALOX
   $2,50  |  Bs 2.349,39
💊 3. AZITROMICINA 200MG/5ML X15ML QUIM-FAR
   $3,50  |  Bs 3.289,14"""


def _rt(cliente: str):
    return SimpleNamespace(texto_cliente=cliente)


def test_pediatrica_deja_solo_la_suspension():
    salida = _solo_del_segmento_pedido(LISTA, _rt("precio de la Azitromicina pediátrica"))
    assert "200MG/5ML" in salida, salida
    assert "500MG" not in salida, salida
    assert salida.count("💊") == 1, salida
    assert "💊 1. AZITROMICINA 200MG/5ML" in salida, salida
    assert "3.289,14" in salida, salida


def test_sin_segmento_no_se_toca():
    assert _solo_del_segmento_pedido(LISTA, _rt("precio de la azitromicina")) == LISTA


def test_si_solo_hay_tabletas_se_conservan():
    solo_tab = "AZITROMICINA\n💊 1. AZITROMICINA 500MG X 3TAB CALOX\n   $1,60  |  Bs 1.503,61"
    assert _solo_del_segmento_pedido(solo_tab, _rt("azitromicina pediátrica")) == solo_tab


def test_una_sola_opcion_nunca_se_toca():
    una = "AZITROMICINA\n💊 1. AZITROMICINA 500MG X 3TAB CALOX\n   $1,60"
    assert _solo_del_segmento_pedido(una, _rt("azitromicina pediátrica")) == una
