"""Selección de varios productos SIN números: «esas dos», «ambas», «el vitenol y la berberina».

Caso de origen (provider 36, 2026-12-16 08:04 → 08:05):

    08:04  VITENOL   💊 1. VITENOL CREMA NUTRITIVA 15G  $3,83
           BERBERINA 💊 2. BERBERINA CAP 500 MG X60TAB  $23,00
    08:05  «Sí. Necesito esas dos»  →  el agente volvió a cotizar el VITENOL y la
           berberina desapareció: el pedido nunca se armó.

El parser solo entendía números de opción («la opción 2»). Los controles importan: si dice un
número que no cuadra con la lista, o nombra UN solo producto, no se adivina nada.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.turn import _extraer_eleccion_por_nombre  # noqa: E402

OPS = [
    {"producto": "VITENOL CREMA NUTRITIVA 15G USO TOPICO", "precio": 3.83},
    {"producto": "BERBERINA CAP 500 MG  X60TAB HERBAPLANT", "precio": 23.0},
]


def test_esas_dos_selecciona_las_dos():
    assert _extraer_eleccion_por_nombre("Si. Necesito esas dos", OPS) == [(1, 1), (1, 2)]


def test_ambas_selecciona_las_dos():
    assert _extraer_eleccion_por_nombre("me llevo ambas", OPS) == [(1, 1), (1, 2)]


def test_por_nombre_de_los_dos_productos():
    assert _extraer_eleccion_por_nombre(
        "quiero el vitenol y la berberina", OPS
    ) == [(1, 1), (1, 2)]


def test_un_numero_que_no_cuadra_no_se_advina():
    assert _extraer_eleccion_por_nombre("esas tres", OPS) is None


def test_un_solo_producto_lo_resuelve_la_busqueda_normal():
    assert _extraer_eleccion_por_nombre("solo la berberina", OPS) is None
    assert _extraer_eleccion_por_nombre("cuanto cuesta el vitenol", OPS) is None


def test_sin_lista_previa_no_hay_seleccion():
    assert _extraer_eleccion_por_nombre("esas dos", None) is None
    assert _extraer_eleccion_por_nombre("esas dos", []) is None


def test_preguntar_por_la_molecula_no_agrega_al_carrito():
    """«¿tienen levotiroxina?» metió los TRES productos al carrito (2026-12-16)."""
    levo = [
        {"producto": "LEVOTIROXINA AITIREX 50MCG X50TAB VO DROTACA"},
        {"producto": "LEVOTIROXINA EUTIROX 100MCG X50TAB VO MERCK"},
        {"producto": "LEVOTIROXINA EUTIROX 125MCG X50TAB VO MERCK"},
    ]
    assert _extraer_eleccion_por_nombre("tienen levotiroxina?", levo) is None
    assert _extraer_eleccion_por_nombre("necesito levotiroxina", levo) is None
    # «esas dos» con tres opciones tampoco: no cuadra el número.
    assert _extraer_eleccion_por_nombre("esas dos", levo) is None
