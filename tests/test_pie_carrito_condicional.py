"""El pie del carrito solo cuando hay un medicamento CON precio.

Caso real (providerId 33, 2026-11-28 12:36):
    cliente: "tendrás imazol spray y zolpidex?"
    agente : "De Imazol no manejo spray… Y Zolpidex no me aparece en el catálogo…
              👉 Para agregar al carrito: quiero X cajas de la opción Z …"
    — el pie invitaba a agregar algo que no se ofreció.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import turn as T  # noqa: E402

PIE = T.MENSAJE_SUGERIDO_CARRITO


def test_no_hay_medicamento_con_precio_en_una_negativa():
    texto = (
        "De Imazol no manejo spray: en clotrimazol todo lo que tengo es crema.\n"
        "Y Zolpidex no me aparece en el catálogo."
    )
    assert not T._tiene_medicamento_con_precio(texto)


def test_si_hay_lista_numerada_con_precio():
    texto = (
        "MEROPENEN 1 G\n"
        "💊 1. MEROPENEN 1GR AMP I.V. DROTAFARMA\n"
        "   $9,20  |  Bs 8.522,51"
    )
    assert T._tiene_medicamento_con_precio(texto)


def test_una_lista_sin_precio_no_cuenta():
    texto = "X\n💊 1. MEDICAMENTO SIN PRECIO\n   $—  |  Bs —"
    assert not T._tiene_medicamento_con_precio(texto)


def test_el_pie_se_quita_cuando_no_hay_nada_que_agregar():
    texto = "No tengo Zolpidex.\n\n" + PIE
    limpio = T._quitar_pie_carrito_duplicado(texto).rstrip()
    assert "Para agregar al carrito" not in limpio
    assert "No tengo Zolpidex." in limpio


def test_el_pie_se_conserva_cuando_hay_productos():
    texto = "X\n💊 1. X 1GR\n   $9,20 | Bs 1\n\n" + PIE
    assert T._tiene_medicamento_con_precio(texto)
