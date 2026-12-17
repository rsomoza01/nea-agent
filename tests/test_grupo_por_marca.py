"""En una receta, el grupo se juzga por su ENCABEZADO, no por el título del producto.

Quien pide «Macrodantina» recibe NITROFURANTOINA 100MG. El filtro por producto borraba la
opción, vaciaba el grupo y se llevaba el encabezado: de cinco medicamentos quedó uno
(provider 36, 2026-12-17 23:39). El grupo que NADIE pidió sí se cae.
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.turn import _solo_los_grupos_pedidos  # noqa: E402

TEXTO = """⚠️ No tengo de 100 mg. Lo tengo en: 50 mg.

MACRODANTINA 100 MG
💊 1. NITROFURANTOINA 100MG X 20 CAP
   $3,20  |  Bs 3.007,73

GENURIN 200 MG
💊 2. FENAZOPIRIDINA 200MG X 10 TAB
   $2,10  |  Bs 1.973,82

TOALLAS
💊 3. TOALLAS SANITARIAS POST PARTO CLINICAS 15UND
   $4,29  |  Bs 4.034,12"""


def _rt(cliente: str, meds: list[str]):
    return SimpleNamespace(texto_cliente=cliente, medicamentos_receta=meds, terminos_receta=[])


def test_la_marca_pide_el_generico_y_el_grupo_se_queda():
    cliente = "Macrodantina 100 MG\n*Genurin 200 MG"
    salida = _solo_los_grupos_pedidos(TEXTO, _rt(cliente, ["macrodantina 100 mg", "genurin 200 mg"]))
    assert "NITROFURANTOINA 100MG" in salida, salida
    assert "FENAZOPIRIDINA 200MG" in salida, salida
    assert "TOALLAS" not in salida, salida


def test_sin_medicamentos_pedidos_no_se_toca():
    salida = _solo_los_grupos_pedidos(TEXTO, _rt("", []))
    assert salida == TEXTO
