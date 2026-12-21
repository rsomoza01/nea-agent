"""La dosis sin unidad también cuenta, y la X de una MARCA no es la X del envase.

provider 36, 2026-12-21: «tienen eutirox de 100» devolvía las presentaciones de 50/75/125/150 mcg
sin avisar de que la de 100 no existe. Dos causas:

1. `_extraer_dosis` no leía una dosis sin unidad («de 100»).
2. `_concentracion_de_nombre` se saltaba «50MCG» porque los 3 caracteres anteriores eran «X » —
   la X final de EUTIROX parecía la X del envase.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.tools import _dosis_sin_unidad, _extraer_dosis  # noqa: E402
from app.turn import _aviso_dosis_agotada, _concentracion_de_nombre  # noqa: E402

EUTIROX = [
    {"producto": "LEVOTIROXINA EUTIROX 50MCG X50TAB VO MERCK"},
    {"producto": "LEVOTIROXINA EUTIROX 75MCG X50TAB VO MERCK"},
    {"producto": "LEVOTIROXINA EUTIROX 125MCG X50TAB VO MERCK"},
    {"producto": "LEVOTIROXINA EUTIROX 150MCG X50TAB VO MERCK"},
]


def test_la_marca_que_termina_en_x_no_tapa_la_concentracion():
    assert _concentracion_de_nombre("LEVOTIROXINA EUTIROX 50MCG X50TAB VO MERCK") == "50 mcg"
    # El envase sí se sigue saltando: «X 120ML» no es concentración.
    assert _concentracion_de_nombre("ACETAMINOFEN 120MG/5ML X 120ML") == "120 mg/5 ml"


def test_la_dosis_sin_unidad_se_lee():
    assert _extraer_dosis("tienen eutirox de 100") == ""
    assert _dosis_sin_unidad("tienen eutirox de 100") == "100"
    assert _dosis_sin_unidad("quiero 2 cajas de la opcion 1") == ""


def test_avisa_de_la_dosis_que_no_esta_y_calla_si_esta():
    aviso = _aviso_dosis_agotada(EUTIROX, "100")
    assert "No tengo de 100 mcg" in aviso
    assert "50 mcg" in aviso and "150 mcg" in aviso
    assert _aviso_dosis_agotada(EUTIROX, "75") == ""


def test_el_encabezado_pierde_la_dosis_sin_unidad_que_el_aviso_niega():
    from app.turn import _titulo_sin_dosis_negada

    texto = (
        "⚠️ No tengo de 100 mcg. Lo tengo en: 50 mcg, 75 mcg, 125 mcg, 150 mcg.\n\n"
        "EUTIROX 100\n\n"
        "💊 1. LEVOTIROXINA EUTIROX 50MCG X50TAB VO MERCK\n   $7,76"
    )
    salida = _titulo_sin_dosis_negada(texto)
    assert "EUTIROX\n" in salida and "EUTIROX 100" not in salida
    # Con unidad sigue funcionando igual.
    con_unidad = _titulo_sin_dosis_negada(
        "RIVAROXABAN 20 MG\n⚠️ No tengo de 20 mg. Lo tengo en: 15 mg.\n\n💊 1. RIVAROXABAN 15MG X 14"
    )
    assert "RIVAROXABAN\n" in con_unidad
