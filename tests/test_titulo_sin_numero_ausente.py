"""El encabezado no puede llevar la cantidad que el propio mensaje acaba de negar."""
from __future__ import annotations

from app.turn import _titulo_sin_dosis_negada

OXITOCINA = """Lo más parecido que tengo es esta presentación (la de 20 unidades no la manejamos):

OXITOCINA 20
💊 1. OXITOCINA 10 U.I/1 ML VITALIS
   $2,90  |  Bs 2.724,04

👉 Para agregar al carrito: quiero X cajas de la opción Z
   Ejemplo: quiero 2 cajas de la opción 3"""


def test_el_encabezado_pierde_el_numero_que_no_hay():
    salida = _titulo_sin_dosis_negada(OXITOCINA)
    assert "OXITOCINA\n💊 1. OXITOCINA 10 U.I/1 ML VITALIS" in salida
    assert "OXITOCINA 20\n" not in salida


def test_la_prosa_no_se_toca():
    salida = _titulo_sin_dosis_negada(OXITOCINA)
    assert "la de 20 unidades no la manejamos" in salida
    assert "Ejemplo: quiero 2 cajas de la opción 3" in salida


def test_si_la_dosis_esta_en_la_lista_el_encabezado_se_queda():
    texto = (
        "OMEPRAZOL 20\n"
        "💊 1. OMEPRAZOL 20 MG X 30 CAP\n"
        "   $3,00  |  Bs 3.000,00"
    )
    assert _titulo_sin_dosis_negada(texto) == texto


def test_el_codigo_del_nombre_no_se_rompe():
    """'B12' no es una dosis suelta: el número va pegado a letras."""
    texto = (
        "VITAMINA B12\n"
        "💊 1. VIT B12 1000 MCG X 10 AMP\n"
        "   $4,00  |  Bs 4.000,00"
    )
    assert _titulo_sin_dosis_negada(texto) == texto
