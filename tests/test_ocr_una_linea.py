"""Receta OCR en UNA línea: se parte en sus medicamentos.

Caso de origen (provider 36, 2026-12-16 13:27): el OCR crudo entrega la receta sin saltos de
línea —

    OCR de la imagen: "IBECAR 150MG ( IRBESARTAN 150MG ) GLUTAPTIN MET 50/500MG ROZETIM 20/10 MG"

y el agente buscaba ese texto como UN término gigante, que no existe; el encabezado acababa
mostrando un `VITALIT NATAL D CALCIO +D` que no tenía nada que ver. Cada medicamento es
«NOMBRE + dosis», y lo que va entre paréntesis es el genérico del mismo fármaco.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.turn import _extraer_terminos_ocr, _partir_ocr_en_medicamentos  # noqa: E402

UNA_LINEA = (
    "IBECAR 150MG ( IRBESARTAN 150MG ) GLUTAPTIN MET 50/500MG "
    "ROZETIM 20/10 MG DIOSMINA -HESPERIDINA 450/50 MG"
)


def test_parte_la_receta_en_sus_cuatro_medicamentos():
    partes = _partir_ocr_en_medicamentos(UNA_LINEA)
    assert len(partes) == 4, partes
    assert partes[0] == "ibecar 150mg", partes
    assert "glutaptin met 50/500 mg" in partes, partes
    assert any("rozetim 20/10 mg" == p for p in partes), partes
    assert any(p.startswith("diosmina") for p in partes), partes


def test_el_generico_entre_parentesis_no_duplica():
    partes = _partir_ocr_en_medicamentos(UNA_LINEA)
    assert not any(p.startswith("irbesartan") for p in partes), partes


def test_un_solo_medicamento_no_se_parte():
    assert _partir_ocr_en_medicamentos("ACIDO FOLICO 5 MG X 10 TABLETAS") == [
        "acido folico 5 mg"
    ]


def test_el_marcador_compuesto_devuelve_los_tres():
    terminos = _extraer_terminos_ocr(
        'OCR de la imagen: "IBECAR 150MG ( IRBESARTAN 150MG ) '
        'GLUTAPTIN MET 50/500MG ROZETIM 20/10 MG"'
    )
    assert terminos == ["ibecar 150mg", "glutaptin met 50/500 mg", "rozetim 20/10 mg"], terminos
