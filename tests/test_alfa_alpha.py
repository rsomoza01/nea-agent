"""«Ácido alfa lipoico» y «ALPHA LIPOIC ACID» son lo mismo.

provider 36, 2026-12-22: en una lista de nueve medicamentos, «alfa» no aparecía en el título
«ALPHA LIPOIC ACID 600MG X60 CAP NOW», el guard la marcaba como falta del NOMBRE y el producto —que
es exactamente el pedido— se descartaba. La respuesta acabó diciendo «no tengo» de los nueve.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.tools import _palabra_en_titulos  # noqa: E402

TITULOS = "alpha lipoic acid 600mg x60 cap now"


def test_el_equivalente_en_ingles_cuenta():
    assert _palabra_en_titulos("alfa", TITULOS)
    assert _palabra_en_titulos("lipoico", TITULOS)
    assert _palabra_en_titulos("acido", TITULOS)


def test_lo_que_de_verdad_falta_sigue_faltando():
    assert not _palabra_en_titulos("romero", TITULOS)
    assert not _palabra_en_titulos("metformina", TITULOS)
