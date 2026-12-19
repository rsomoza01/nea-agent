"""El typo del cliente no puede vaciar la lista que la búsqueda sí encontró.

provider 36, 2026-12-19 14:04: cotización de ocho medicamentos. El cliente escribió
«Empaglifozina 10mg» y el catálogo tiene EMPAGLIFLOZINA 25 mg. El guard de «otro fármaco»
comparaba palabra exacta, no casaba y borraba la opción: el cliente veía
«⚠️ No tengo de 10 mg. Lo tengo en: 25 mg.» y ningún precio.
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.turn import _sin_productos_de_otro_farmaco  # noqa: E402

TEXTO = """⚠️ No tengo de 10 mg. Lo tengo en: 25 mg.

EMPAGLIFLOZINA 10 MG
💊 1. EMPAGLIFLOZINA 25MG X 30 TAB KMPLUS
   $25,00  |  Bs 23.600,00"""


def _rt(cliente: str):
    return SimpleNamespace(
        texto_cliente=cliente, alias_usado=None, last_products=None, productos_turno=None,
        proposito_pedido="", last_products_term=cliente,
    )


def test_el_typo_del_cliente_conserva_la_lista():
    salida = _sin_productos_de_otro_farmaco(TEXTO, _rt("Favor cotizar: Empaglifozina 10mg"))
    assert "EMPAGLIFLOZINA 25MG" in salida, salida


def test_otro_farmaco_de_verdad_si_se_quita():
    salida = _sin_productos_de_otro_farmaco(TEXTO, _rt("precio de la aspirina"))
    assert "EMPAGLIFLOZINA 25MG" not in salida, salida
