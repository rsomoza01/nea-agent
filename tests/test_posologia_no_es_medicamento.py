"""La posología y la cortesía mal escrita no son medicamentos.

provider 36, 2026-12-19 09:32:

    cliente: Progyn v capsula, una capsula cada 12 horas por 3 meses
    agente : ⚠️ No disponibles en el catálogo: CAPSULA CADA 12 HORAS, 3 MESES
             PROGIN-V 💊 1. PROGIN-V X30TAB VO NATURLIFES

    cliente: Disculoa ese tambien lo tendras??
    agente : ⚠️ No tengo DISCULOA. …
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.tools import _limpiar_termino_medicamento, _sin_posologia  # noqa: E402


def test_la_posologia_sale_del_texto():
    assert _sin_posologia(
        "Progyn v capsula, una capsula cada 12 horas por 3 meses"
    ).strip() == "Progyn v capsula,"
    assert _sin_posologia("CalciBon Natal una tableta cada 8 horas por 5 dias").strip() == (
        "CalciBon Natal"
    )


def test_la_dosis_se_conserva():
    assert _limpiar_termino_medicamento("omeprazol 20 mg cada 12 horas") == "omeprazol 20 mg"
    assert _limpiar_termino_medicamento(
        "Progyn v capsula, una capsula cada 12 horas por 3 meses"
    ) == "progyn"


def test_las_disculpas_mal_escritas_son_relleno():
    assert _limpiar_termino_medicamento("Disculoa ese tambien lo tendras") == ""
    assert _limpiar_termino_medicamento("disculpe, tendras calcibon natal") == "calcibon natal"
