"""Dos nombres del cliente para el mismo producto → un grupo con LOS DOS nombres.

provider 36, 2026-12-18 09:12:

    cliente: Tansudex Plus
             Dutasterida - Tamsulosina
    agente : TANSUDEX PLUS
             💊 1. TAMSULOSINA 0.4 mg +DUTASTERIDA 0.5 mg TANSUDEX PLUS X30 CAP

El segundo renglón desapareció: el cliente no sabe si se le contestó o no.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.turn import _formatear_receta  # noqa: E402

P = [{
    "producto": "TAMSULOSINA 0.4 mg  +DUTASTERIDA 0.5 mg TANSUDEX PLUS  X30 CAP",
    "precio": 15.5,
    "precioBs": 14581.94,
}]


def test_un_solo_grupo_con_los_dos_nombres():
    texto = _formatear_receta([
        ("TANSUDEX PLUS", P, "tansudex plus"),
        ("DUTASTERIDA - TAMSULOSINA", P, "dutasterida - tamsulosina"),
    ])
    assert texto.split("\n")[0] == "TANSUDEX PLUS · DUTASTERIDA - TAMSULOSINA", texto
    assert texto.count("💊 1.") == 1, texto
    assert "💊 2." not in texto, texto
    # el nombre no se repite dos veces
    assert texto.count("DUTASTERIDA - TAMSULOSINA") == 1, texto


def test_productos_distintos_no_se_fusionan():
    otro = [{"producto": "OMEPRAZOL 20MG X 10CAP", "precio": 0.6, "precioBs": 564.46}]
    texto = _formatear_receta([
        ("TANSUDEX PLUS", P, "tansudex plus"),
        ("OMEPRAZOL", otro, "omeprazol"),
    ])
    assert "TANSUDEX PLUS" in texto and "OMEPRAZOL" in texto
    assert "💊 2." in texto
