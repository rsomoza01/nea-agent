"""Una lista de seis medicamentos en una línea, sin comas ni viñetas.

provider 36, 2026-12-21 08:19:

    «Buenos días amiga cuánto tiene disponible esto medicamento calcort de 6mg eterobic 60 MG
     colchicina de 5 mg metformina de 500 MG Omega 3.6.9. gilbenclamida de 5mg»

→ una sola respuesta («de colchicina no tengo»), y al insistir «dame el precio de las otras
pastillas», otra sola (GLIBENCLAMIDA). El troceador por dosis SÍ los separaba; el gate que decide
si el mensaje es una lista decía que no, así que el backstop multi-medicamento no corría.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.turn import _medicamentos_por_dosis, _parece_lista_medicamentos  # noqa: E402

TEXTO = (
    "Buenos días amiga cuánto tiene disponible esto medicamento calcort de 6mg eterobic 60 MG "
    "colchicina de 5 mg metformina de 500 MG Omega 3.6.9. gilbenclamida de 5mg"
)


def test_el_troceo_por_dosis_ve_los_medicamentos():
    piezas = _medicamentos_por_dosis(TEXTO)
    assert len(piezas) >= 4
    for esperado in ("calcort", "eterobic", "colchicina", "metformina"):
        assert any(esperado in p for p in piezas), esperado


def test_el_gate_usa_el_troceo_por_dosis_cuando_no_parece_lista():
    """El gate del backstop es `_parece_lista_medicamentos(...) or len(por_dosis) >= 2`."""
    assert len(_medicamentos_por_dosis(TEXTO)) >= 2


def test_un_solo_medicamento_no_dispara_la_lista():
    assert len(_medicamentos_por_dosis("tienen omeprazol de 20 mg")) < 2


def test_omega_369_no_se_lleva_el_medicamento_siguiente():
    from app.turn import _separar_dos_nombres

    assert _separar_dos_nombres("omega 3.6 9 gilbenclamida 5mg") == [
        "omega 3.6 9", "gilbenclamida 5mg",
    ]
    # Sin cifras entre los dos nombres NO se parte.
    assert _separar_dos_nombres("acido folico 10 mg") == ["acido folico 10 mg"]
    piezas = _medicamentos_por_dosis(TEXTO)
    assert any("omega" in p for p in piezas)
    assert any("gilbenclamida" in p for p in piezas)


def test_omega_369_no_es_una_dosis():
    from app.tools import _dosis_sin_unidad, _extraer_dosis

    assert _extraer_dosis("omega 3.6.9") == ""
    assert _dosis_sin_unidad("omega 3.6.9") == ""
    assert _dosis_sin_unidad("omega 3-6-9") == ""
    # La dosis del medicamento que va detrás sí se lee.
    assert _extraer_dosis("Omega 3.6.9. gilbenclamida de 5mg") == "5 mg"
