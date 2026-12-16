"""Sin lista no hay bloque de cierre, y «ppr» no es parte del nombre.

Respuesta real (provider 36, 2026-12-16 16:13):

    cliente: «Hola burnas tardes azitromicina jarabe ppr favor»
    agente : ⚠️ No tengo AZITROMICINA PPR.

                Ejemplo: quiero 2 cajas de la opción 3

- «ppr» es un typo de «por»; se colaba en el nombre y el cliente leía «No tengo AZITROMICINA PPR».
- El «Ejemplo: quiero 2 cajas de la opción 3» pide elegir una opción de una lista que no existe.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.tools import _MULETILLAS_CONVERSACION  # noqa: E402
from app.turn import _sin_cierre_sin_lista  # noqa: E402

SIN_LISTA = """⚠️ No tengo AZITROMICINA PPR.

   Ejemplo: quiero 2 cajas de la opción 3

👉 Para agregar al carrito: quiero X cajas de la opción Z
🛒 ¿Otro medicamento? Escríbeme el nombre y lo busco.
✅ Cuando termines, escribe LISTO y te muestro el resumen de tu pedido."""


def test_sin_opciones_el_cierre_se_cae():
    salida = _sin_cierre_sin_lista(SIN_LISTA)
    assert "Ejemplo:" not in salida, salida
    assert "opción 3" not in salida, salida
    assert "escribe LISTO" not in salida, salida
    # El aviso verdadero se conserva.
    assert "No tengo AZITROMICINA" in salida, salida


def test_con_opciones_el_cierre_se_queda():
    texto = (
        "AZITROMICINA\n💊 1. AZITROMICINA 200MG/5ML\n   $5,00\n\n"
        "👉 Para agregar al carrito: quiero X cajas de la opción Z\n"
        "🛒 ¿Otro medicamento? Escríbeme el nombre y lo busco."
    )
    assert _sin_cierre_sin_lista(texto) == texto


def test_ppr_es_una_muletilla():
    for grafia in ("ppr", "xfa", "xfavor", "porfa"):
        assert grafia in _MULETILLAS_CONVERSACION, grafia


def test_la_forma_pedida_no_es_palabra_del_nombre():
    """«azitromicina jarabe» está en el catálogo como «AZITROMICINA 200MG/5ML»."""
    from types import SimpleNamespace

    from app.turn import _sin_productos_de_otro_farmaco

    lista = "AZITROMICINA JARABE\n💊 1. AZITROMICINA 200MG/5ML SUSP\n   $3,50  |  Bs 3.290,00"
    rt = SimpleNamespace(
        texto_cliente="azitromicina jarabe por favor",
        last_term="azitromicina jarabe",
        last_products_term="",
        proposito_pedido=None,
    )
    assert _sin_productos_de_otro_farmaco(lista, rt) == lista


def test_el_aviso_nombra_el_medicamento_no_el_mensaje():
    """«No tengo BUENA TARDE PRECIO DE LA AZITROMICINA PEDIÁTRICA» no es una frase humana."""
    from app.tools import _termino_para_mostrar

    assert _termino_para_mostrar(
        "BUENA TARDE PRECIO DE LA AZITROMICINA PEDIÁTRICA"
    ) == "AZITROMICINA"
    assert _termino_para_mostrar("azitromicina jarabe ppr") == "azitromicina jarabe"


def test_los_descriptores_no_invalidan_el_producto():
    """«pediátrica» es el segmento, no el nombre: el catálogo la titula 200MG/5ML."""
    from types import SimpleNamespace

    from app.turn import _sin_productos_de_otro_farmaco

    lista = (
        "AZITROMICINA PEDIATRICA\n"
        "💊 1. AZITROMICINA 200MG/5ML X15ML QUIM-FAR\n   $3,50  |  Bs 3.289,14"
    )
    rt = SimpleNamespace(
        texto_cliente="Buena tarde precio de la Azitromicina pediátrica",
        last_term="azitromicina",
        last_products_term="",
        proposito_pedido=None,
    )
    assert _sin_productos_de_otro_farmaco(lista, rt) == lista
