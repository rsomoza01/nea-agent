"""Un laboratorio de DOS palabras también es un laboratorio.

Cliente (provider 36, 2026-12-24): «precio de la tamsulosina 0,4 la cajita azul (blue medical)».
«blue medical» se buscaba como medicamento y su catálogo entero (acetaminofén, amoxicilina,
clotrimazol…) reemplazaba las opciones del turno; «los otros precios» re-mostraba eso.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.tools import _es_nombre_de_laboratorio  # noqa: E402

BLUE = [
    {"producto": "ACEBLU ACETAMINOFEN 650MG X10 TAB VO BLUE MEDICAL"},
    {"producto": "AMOXICILINA 500MG X12 CAPS BLUE MEDICAL"},
    {"producto": "SANA CLOTRIMAZOL 2% 20GR VA BLUE MEDICAL"},
]
FARMACOS = [
    {"producto": "LOSARTAN POTASICO 50MG X30 COMP ALPHARMA"},
    {"producto": "LOSARTAN POTASICO HCT 50/12,5MG X15 COMP GENVEN"},
    {"producto": "LOSARTAN POTASICO 100MG X30 TAB KIMICEG"},
]


def test_la_marca_de_dos_palabras_se_reconoce():
    assert _es_nombre_de_laboratorio("blue medical", BLUE)


def test_una_consulta_de_farmaco_no_se_confunde_con_laboratorio():
    assert not _es_nombre_de_laboratorio("losartan hct", FARMACOS)
    assert not _es_nombre_de_laboratorio("losartan", FARMACOS)
