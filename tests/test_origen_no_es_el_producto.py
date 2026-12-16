"""El país de origen es una CONDICIÓN, no el nombre del producto.

Caso de origen (provider 36, 2026-12-16 13:08):

    «Losartan de 100 no india»
    ⚠️ No tengo LOSARTAN DE 100 NO INDIA. Lo que aparece con el mismo nombre genérico no es
    el mismo producto, así que no te lo ofrezco.
    LOSARTAN
       Ejemplo: quiero 2 cajas de la opción 3

El cliente pedía losartán 100 mg **excluyendo** el de la India, y se quedó sin nada. Un país no
es el nombre del fármaco —y el catálogo ni siquiera trae el origen—, así que la condición no
puede invalidar la lista.
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.turn import (  # noqa: E402
    _grupos_con_el_encabezado_correcto,
    _sin_encabezado_huerfano,
    _sin_productos_de_otro_farmaco,
)

LISTA = """LOSARTAN
💊 1. LOSARTAN 100MG X 30 TAB CALOX
   $3,50  |  Bs 3.290,00
💊 2. LOSARTAN 100MG X 30TAB GENVEN
   $4,20  |  Bs 3.948,00"""


def _rt(cliente: str):
    return SimpleNamespace(
        texto_cliente=cliente,
        last_term="losartan 100",
        last_products_term="",
        proposito_pedido=None,
    )


def test_no_india_conserva_la_lista():
    assert _sin_productos_de_otro_farmaco(LISTA, _rt("Losartan de 100 no india")) == LISTA


def test_la_palabra_ausente_de_verdad_sigue_mandando():
    """El control que no se puede perder: «aceite de romero» no lista aceites."""
    lista = """ACEITE
💊 1. ACEITE DE COCO X90SOF GEL
   $30,00  |  Bs 28.186,74"""
    salida = _sin_productos_de_otro_farmaco(lista, _rt("aceite de romero"))
    assert "ACEITE DE COCO" not in salida, salida


def test_encabezado_sin_opciones_se_quita():
    texto = """⚠️ No tengo LOSARTAN DE 100 NO INDIA.

LOSARTAN

   Ejemplo: quiero 2 cajas de la opción 3"""
    salida = _sin_encabezado_huerfano(texto)
    assert "LOSARTAN\n" not in salida, salida
    assert "Ejemplo:" in salida, salida


def test_con_opciones_el_encabezado_se_queda():
    texto = "LOSARTAN\n💊 1. LOSARTAN 100MG X 30 TAB CALOX\n   $3,50  |  Bs 3.290,00"
    assert _sin_encabezado_huerfano(texto) == texto
    assert _grupos_con_el_encabezado_correcto(texto) == texto


def test_encabezado_sin_opciones_con_otras_listas_en_el_mensaje():
    """Un grupo vacío se cae aunque el mensaje tenga opciones de otro grupo."""
    texto = """LOSARTAN 50MG X 30 TAB
💊 1. LOSARTAN POTASICO 50MG  X30 COMP ELTER
   $1,70  |  Bs 1.597,58

OMEPRAZOL 20 MG 14 CAPSULAS
⚠️ No tengo envase de 14 unidades. Lo tengo en: 8 unidades, 30 unidades.

👉 Para agregar al carrito: quiero X cajas de la opción Z"""
    salida = _sin_encabezado_huerfano(texto)
    assert "OMEPRAZOL 20 MG 14 CAPSULAS" not in salida, salida
    assert "LOSARTAN 50MG X 30 TAB" in salida, salida
    assert "💊 1. LOSARTAN" in salida, salida
