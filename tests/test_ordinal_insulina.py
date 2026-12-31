"""Caso insulina 70/30 (provider 36, 2026-12-31 12:24-12:26).

1. «Disculpe la primera es la 70/30 ???» se buscaba como término de catálogo
   («PRIMERA 70/30») y el registro lo resolvía a ACICLOVIR.
2. La jeringa de insulina aparecía como opción 1 de la lista de insulinas.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.tools import _es_accesorio_medico  # noqa: E402
from app.turn import (  # noqa: E402
    _es_pregunta_por_ordinal,
    _es_producto_accesorio,
    _es_solo_accesorio_de_aplicacion,
    _opcion_por_ordinal,
    _respuesta_opcion_por_ordinal,
)

OPS = [
    {"producto": "JERINGA 1ML INSULINA GDG", "precio": 0.17},
    {"producto": "INSULINA INSULEX R 100U/ML", "precio": 20.0},
    {"producto": "INSULINA LANTUS 100U/ML GLARGINA X1", "precio": 20.0},
]


def test_la_pregunta_por_la_primera_se_entiende_como_opcion():
    assert _opcion_por_ordinal("Disculpe la primera es la 70/30 ???", OPS) == (1, ["70/30"])
    assert _es_pregunta_por_ordinal("Disculpe la primera es la 70/30 ???") is True


def test_la_ultima_es_la_del_final():
    assert _opcion_por_ordinal("y la ultima?", OPS) == (3, [])
    assert _opcion_por_ordinal("la segunda", OPS) == (2, [])


def test_un_ordinal_fuera_de_la_lista_no_es_opcion():
    assert _opcion_por_ordinal("la septima?", OPS) is None


def test_sin_lista_no_hay_ordinal():
    assert _opcion_por_ordinal("la primera es la 70/30", None) is None
    assert _opcion_por_ordinal("la primera es la 70/30", []) is None


def test_elegir_no_es_preguntar():
    assert _es_pregunta_por_ordinal("quiero 2 cajas de la primera") is False


def test_la_respuesta_corrige_si_la_confunde():
    r = _respuesta_opcion_por_ordinal(1, OPS, ["70/30"])
    assert r.startswith("No, la opción 1 es JERINGA 1ML INSULINA GDG")
    assert "$0,17" in r


def test_la_respuesta_confirma_si_coincide():
    r = _respuesta_opcion_por_ordinal(2, OPS, ["100u"])
    assert r.startswith("Sí, la opción 2 es INSULINA INSULEX R 100U/ML")


def test_la_jeringa_de_insulina_es_accesorio():
    # «JERINGA 1ML INSULINA GDG» no puede encabezar la lista de insulinas.
    assert _es_producto_accesorio("JERINGA 1ML INSULINA GDG") is True
    assert _es_producto_accesorio("AGUA INYECTABLE 5ML") is True
    assert _es_producto_accesorio("INSULINA INSULEX R 100U/ML") is False
    assert _es_producto_accesorio("INSULINA LANTUS 100U/ML GLARGINA X1") is False
    # la jeringa como PRESENTACIÓN no convierte el producto en accesorio
    assert _es_producto_accesorio("SEMAVIC (SEMAGLUTIDA) 0.25MG/0.19ML JERINGA PRELLENADA") is False
    assert _es_solo_accesorio_de_aplicacion("jeringa") is True
