"""No negar una forma que los títulos simplemente no declaran.

Caso de origen (provider 36, 2026-12-15):

    «Acetaminofén jarabe»
    ⚠️ No tengo ACETAMINOFEN en jarabe.
    ¡Buenas! 😀 Sí hay acetaminofén pediátrico en jarabe, en dos concentraciones…
    💊 1. ACETAMINOFEN PEDIATRICO 120MG X 120ML BIOQUIMICA
    💊 2. ACETAMINOFEN PEDIATRICO 180MG X 120 ML BIOQUIMICA

Los dos frascos SON jarabe, pero el título no usa la palabra: `_etiqueta_de_forma` los manda
al cajón genérico «líquido». El aviso comparaba «jarabe» contra ese cajón y negaba la forma
que estaba mostrando dos líneas más abajo.

Reglas que se fijan aquí:
  · si TODOS los títulos caen en el cajón «líquido» y lo pedido es un líquido, no se avisa;
  · si de verdad no hay líquidos (solo tabletas), el aviso sigue;
  · suspensión pedida con solución oral sigue avisando (son formas distintas para el cliente).
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.tools import _aplicar_forma, _forma_pedida  # noqa: E402

JARABES = [
    {"nombre": "ACETAMINOFEN PEDIATRICO 120MG X 120ML BIOQUIMICA"},
    {"nombre": "ACETAMINOFEN PEDIATRICO 180MG X 120 ML BIOQUIMICA"},
]
TABLETAS = [
    {"nombre": "ACETAMINOFEN 500MG X 10COMP VO DROTACA"},
    {"nombre": "ACETAMINOFEN 650MG X 10TAB VO SANTE"},
]


def _aplicar(productos, termino):
    return _aplicar_forma(productos, termino, _forma_pedida(termino))


def test_los_frascos_sin_la_palabra_jarabe_no_se_niegan():
    filtrados, aviso = _aplicar(JARABES, "acetaminofen jarabe")
    assert aviso == "", aviso
    assert len(filtrados) == 2


def test_si_solo_hay_tabletas_el_aviso_sigue():
    filtrados, aviso = _aplicar(TABLETAS, "acetaminofen jarabe")
    assert "No tengo ACETAMINOFEN en jarabe" in aviso
    assert "tabletas" in aviso
    assert len(filtrados) == 2  # nunca se esconde el medicamento


def test_suspension_pedida_con_solucion_oral_avisa():
    solucion = [{"nombre": "APIRET 120MG/5ML SOLUCION ORAL"}]
    _, aviso = _aplicar(solucion, "acetaminofen suspension")
    assert "suspensión" in aviso.lower(), aviso
