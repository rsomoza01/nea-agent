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
    # En el turno real hubo término buscado (el cliente nombró «yelco 24»), y es lo que habilita
    # el filtro: sin ningún término del turno, la válvula de escape lo deja pasar a propósito.
    salida = _solo_lo_del_turno(
        TEXTO,
        _rt(
            "Buenas tardes, tienen el yelco número 24 Kx medical??",
            last_term="jelco 24",
            last_products_term="jelco 24",
            alias_usado=("yelco", "jelco"),
        ),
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


def test_si_ninguna_opcion_es_del_producto_pedido_se_reemplaza():
    """Elsa Bolívar (provider 36, 2026-12-17 18:33): foto de un glucómetro BLOODGOOD y el agente
    contestó con ALIVET FORTE FRÍO CALIENTE LIMÓN."""
    texto = "ALIVET\n💊 1. ALIVET FORTE FRIO CALIENTE LIMON   X1 SOBRES\n   $1,40  |  Bs 1.315,88"
    rt = _rt(
        "Buenas tardes preciosa de cada uno por favor",
        last_term="bloodgood",
        last_products_term="bloodgood",
        last_ocr_term="bloodgood medidor de glucosa",
    )
    salida = _solo_lo_del_turno(texto, rt)
    assert "ALIVET" not in salida, salida
    assert "No tengo BLOODGOOD" in salida, salida


def test_una_recomendacion_con_opciones_raras_no_se_toca():
    """«algo para el dolor» → el agente recomienda: la válvula de escape sigue viva."""
    texto = "IBUPROFENO\n💊 1. IBUPROFENO 400MG X 10 TAB\n   $2,00"
    rt = _rt("tienen algo para el dolor?", pide_recomendacion=True)
    assert _solo_lo_del_turno(texto, rt) == texto


def test_la_receta_no_ofrece_lo_que_el_cliente_no_pidio():
    """«la estamos buscando urgente y no la hemos conseguido» → TOALLAS POST PARTO."""
    from app.turn import _formatear_receta  # noqa: F401  (documenta el camino que falló)
    texto = "TOALLAS\n💊 1. TOALLAS SANITARIAS POST PARTO CLINICAS 15UND\n   $4,29  |  Bs 4.034,12"
    rt = _rt(
        "La estamos buscando urgente por todas partes y no la hemos conseguido",
        last_term="cincha pelvica",
        last_products_term="cincha pelvica",
    )
    salida = _solo_lo_del_turno(texto, rt)
    assert "TOALLAS" not in salida, salida
    assert "No tengo CINCHA PELVICA" in salida, salida
