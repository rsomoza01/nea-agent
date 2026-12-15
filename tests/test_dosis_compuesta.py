"""La dosis COMPUESTA («50/500») se lee entera, no por su primer número.

Caso de origen (provider 36, 2026-12-15). El cliente pidió:

    ●Crisomet 50/500

y el agente contestó:

    CRISOMET 50
    ⚠️ No tengo de 500 mg. Lo tengo en: 50 mg.
    💊 1. SITAGLIPTINA+METF CRISOMET 50MG/850 MG X 30 TAB FARMA

Dos cosas mal: el título perdía el «/500» y el aviso hablaba de «500 mg» y de «50 mg» cuando
la presentación es 50/850. La concentración de una combinación es el PAR: sitagliptina 50 +
metformina 500. Lo correcto es «no tengo 50/500; lo tengo en 50/850».

Reglas:
  · «50/500» es UN token, no dos;
  · la dosis compuesta se extrae entera, con o sin unidad;
  · `_concentracion_de_nombre` conserva el par del catálogo («50MG/850 MG» → «50 mg/850 mg»);
  · el aviso compara el par, no el primer número.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.tools import _extraer_dosis, _tokens_con_decimal  # noqa: E402
from app.turn import (  # noqa: E402
    _aviso_dosis_agotada,
    _concentracion_de_nombre,
    _extraer_termino_medicamento,
)

CRISOMET = [{"producto": "SITAGLIPTINA+METF CRISOMET 50MG/850 MG X 30 TAB FARMA"}]


def test_la_dosis_compuesta_es_un_solo_token():
    assert _tokens_con_decimal("crisomet 50/500") == ["crisomet", "50/500"]
    assert _extraer_termino_medicamento("Crisomet 50/500") == "crisomet 50/500"


def test_la_dosis_compuesta_se_extrae_entera():
    assert _extraer_dosis("crisomet 50/500 mg") == "50/500 mg"
    # Sin unidad: el catálogo la escribe en mg.
    assert _extraer_dosis("Crisomet 50/500") == "50/500"
    # Las de siempre no cambian.
    assert _extraer_dosis("omeprazol 20 mg") == "20 mg"
    assert _extraer_dosis("ciproterona 0.035 mg") == "0.035 mg"


def test_la_concentracion_del_catalogo_conserva_el_par():
    assert _concentracion_de_nombre(CRISOMET[0]["producto"]) == "50 mg/850 mg"


def test_el_aviso_habla_del_par_y_no_del_primer_numero():
    aviso = _aviso_dosis_agotada(CRISOMET, _extraer_dosis("Crisomet 50/500"))
    assert aviso == "⚠️ No tengo de 50/500 mg. Lo tengo en: 50/850 mg.", aviso
    # Si el par SÍ está, no hay nada que avisar.
    assert _aviso_dosis_agotada(CRISOMET, "50/850 mg") == ""
