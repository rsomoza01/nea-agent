"""Ninguna opción de un medicamento que el cliente no nombró en ESTE turno.

Caso real (provider 36, 2026-12-17 12:38), en un hilo largo:

    cliente: «Buenas tardes, tienen el yelco número 24 Kx medical??»
    agente : ⚠️ No disponibles en el catálogo: CUALQUIER COSAS LLEVES, PENDIENTE LLEGAN
             BESATAN 300 MG, SEA DEL LABORATORIO PORTUGAL, ESTARE PENDIENTE…
             MANTECA
             💊 1. MANTECA DE CACAO BIOVITALE LIPSTICK  $1,97

El modelo arrastró frases de mensajes anteriores del hilo y cotizó una manteca de cacao.

Los controles importan: una RECOMENDACIÓN sin medicamento nombrado no se filtra (no tiene por qué
compartir palabras con el mensaje), y si el filtro dejaría la respuesta sin ninguna opción, no se
toca.
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.turn import _solo_lo_del_turno  # noqa: E402

TEXTO = """MANTECA
💊 1. MANTECA DE CACAO BIOVITALE  LIPSTICK
   $1,97  |  Bs 1.853,51

JELCO 24
💊 2. JELCO N° 24 YELLOW
   $1,10  |  Bs 1.033,91"""


def _rt(cliente: str, **extra):
    base = dict(texto_cliente=cliente, last_term="", last_products_term="",
                medicamentos_receta=[], last_ocr_term="", alias_usado=None)
    base.update(extra)
    return SimpleNamespace(**base)


def test_la_manteca_que_nadie_pidio_se_cae():
    salida = _solo_lo_del_turno(
        TEXTO, _rt("Buenas tardes, tienen el yelco número 24 Kx medical??", alias_usado=("yelco", "jelco"))
    )
    assert "MANTECA" not in salida, salida
    assert "JELCO N° 24" in salida, salida
    assert "💊 1. JELCO N° 24" in salida, salida
    assert "1.033,91" in salida, salida


def test_el_alias_hace_que_el_producto_si_entre():
    """«yelco» → JELCO: el producto se queda aunque el título diga JELCO."""
    salida = _solo_lo_del_turno(TEXTO, _rt("tienen yelco 24?", alias_usado=("yelco", "jelco")))
    assert "JELCO N° 24" in salida, salida


def test_una_recomendacion_no_se_filtra():
    """«algo para el dolor» → IBUPROFENO: no comparten palabras y no se toca."""
    texto = "IBUPROFENO\n💊 1. IBUPROFENO 400MG X 10 TAB\n   $2,00"
    assert _solo_lo_del_turno(texto, _rt("tienen algo para el dolor?")) == texto


def test_si_dejaria_la_respuesta_vacia_no_se_toca():
    texto = "MANTECA\n💊 1. MANTECA DE CACAO BIOVITALE LIPSTICK\n   $1,97"
    # El cliente nombró «manteca»: se queda.
    assert _solo_lo_del_turno(texto, _rt("precio de la manteca de cacao")) == texto
