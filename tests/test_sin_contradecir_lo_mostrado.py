"""No negar lo que el mensaje anterior cotizó.

Caso de origen (provider 36, 2026-12-16 08:04 → 08:05):

    08:04  VITENOL      💊 1. VITENOL CREMA NUTRITIVA 15G USO TOPICO  $3,83
           BERBERINA    💊 2. BERBERINA CAP 500 MG X60TAB HERBAPLANT  $23,00
    08:05  «De Vitenol sí tengo; la berberina no aparece en el catálogo,
            te la puedo dejar encargada al equipo.»

Se contradice con 60 segundos de diferencia. La frase falsa se cae y se pone el producto real.

El control también importa: «no tengo BERBERINA de 1000 mg, lo tengo en 500 mg» es una
respuesta CORRECTA sobre una dosis, y no se toca.
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.turn import _sin_contradecir_lo_mostrado  # noqa: E402

PREVIAS = [
    {"producto": "VITENOL CREMA NUTRITIVA 15G USO TOPICO", "precio": 3.83, "precio_bs": 3597.38},
    {"producto": "BERBERINA CAP 500 MG  X60TAB HERBAPLANT", "precio": 23.0, "precio_bs": 21614.37},
]

RESPUESTA = """Hola 🍀Vixleria, con gusto. De Vitenol sí tengo; la berberina no aparece en el catálogo, te la puedo dejar encargada al equipo.

VITENOL
💊 1. VITENOL CREMA NUTRITIVA 15G USO TOPICO
   $3,83  |  Bs 3.597,38"""


def _rt(texto_cliente: str):
    return SimpleNamespace(opciones_previas_turno=PREVIAS, texto_cliente=texto_cliente)


def test_no_niega_la_berberina_que_ya_cotizo():
    salida = _sin_contradecir_lo_mostrado(RESPUESTA, _rt("Si. Necesito esas dos"))
    assert "no aparece en el catálogo" not in salida, salida
    # El producto que sí existe queda con su precio, y numerado corrido.
    assert "💊 2. BERBERINA CAP 500 MG" in salida, salida
    assert "21.614,37" in salida, salida
    # Y lo verdadero de la frase se conserva.
    assert "Vitenol" in salida, salida


def test_una_dosis_que_no_existe_no_es_contradiccion():
    resp = "⚠️ No tengo BERBERINA de 1000 mg. Lo tengo en: 500 mg."
    assert _sin_contradecir_lo_mostrado(resp, _rt("tienen berberina de 1000 mg?")) == resp


def test_sin_opciones_previas_no_toca_nada():
    rt = SimpleNamespace(opciones_previas_turno=[], texto_cliente="hola")
    assert _sin_contradecir_lo_mostrado(RESPUESTA, rt) == RESPUESTA
