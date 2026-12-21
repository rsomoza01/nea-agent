"""La sustitución por principio activo la compone el código, no el modelo.

Tres corridas idénticas de «tienen Neblum de 50 mg» dieron: aviso + 5 opciones; aviso + 5 opciones
precedidas de un «no te puedo dar precio» contradictorio; y aviso con la lista de dosis truncada y
SIN opciones. Con la respuesta compuesta por código las tres son la misma.
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.turn import _respuesta_de_la_sustitucion  # noqa: E402

PRODUCTOS = [
    {
        "producto": "SACUBITRILO/VALSARTAN 24,3MG/25.7MGx30 TAB DISTRILAB",
        "precio": 20.0,
        "precioBs": 18948.06,
        "disponible": True,
    },
    {
        "producto": "SACUBITRILO/VALSARTAN 49MG/51MGX30 TAB ZORIAK",
        "precio": 30.0,
        "precioBs": 28422.08,
        "disponible": True,
    },
]


def _runtime(aviso: str, productos):
    return SimpleNamespace(
        sustitucion_pa=aviso, last_products=productos, last_products_term="sacubitrilo valsartan"
    )


def test_compone_aviso_lista_y_cierre():
    aviso = (
        "⚠️ No tengo NEBLUM 50 MG. Es SACUBITRILO, VALSARTAN; de 50 mg no hay, "
        "y de eso tengo en 24,3 mg, 49 mg."
    )
    texto = _respuesta_de_la_sustitucion(_runtime(aviso, PRODUCTOS))
    assert texto.startswith("⚠️ No tengo NEBLUM 50 MG.")
    assert texto.count("💊") == 2
    assert "$20,00" in texto or "20,00" in texto
    assert "👉" in texto and "✅" in texto


def test_sin_sustitucion_no_compone_nada():
    assert _respuesta_de_la_sustitucion(_runtime("", PRODUCTOS)) == ""


def test_sin_productos_no_compone_nada():
    assert _respuesta_de_la_sustitucion(_runtime("⚠️ No tengo X.", [])) == ""
