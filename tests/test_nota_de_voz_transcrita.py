"""Una nota de voz mal transcrita no convierte el relleno en medicamento.

provider 36, 2026-12-18 11:32:

    «Buenos días, una , un formación, tendrá estás pastillas,  y, cuánto cuestan, caricel»
    → ⚠️ No disponibles en el catálogo: FORMACION

El medicamento era CARICEL.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.tools import _limpiar_termino_medicamento  # noqa: E402


def test_el_relleno_de_la_transcripcion_sale_del_termino():
    termino = _limpiar_termino_medicamento(
        "formacion tendra estas pastillas cuanto cuestan caricel"
    )
    assert termino == "caricel", termino


def test_no_rompe_una_consulta_normal():
    assert _limpiar_termino_medicamento("cuanto cuesta la amoxicilina 500") == "amoxicilina 500"
    assert _limpiar_termino_medicamento("precio del omeprazol 20 mg") == "omeprazol 20 mg"


def test_un_producto_inexistente_no_recibe_la_respuesta_de_otro():
    """'caricel' se «recuperó» como 'carbatil' (ratio 0.667, margen 0.042): no es un typo, es
    otro medicamento (provider 36, 2026-12-18 16:44)."""
    from app.tools import _mejor_token_catalogo

    token, ratio, margen = _mejor_token_catalogo("caricel", {"caribán", "carbatil", "carvedilol"})
    assert not (ratio >= 0.78 or margen >= 0.12) or token != "carbatil", (token, ratio, margen)
