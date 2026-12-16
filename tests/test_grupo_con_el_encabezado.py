"""El grupo solo lista los productos que nombran lo del ENCABEZADO.

Caso de origen (provider 36, 2026-12-16 07:18) — la clienta pidió tiamina (B1) y piridoxina (B6):

    Tiamina ( V- B1)
    …
    TIAMINA B1
    💊 1. VITADOLL  VITAMINA B12 500MCG  X30 CAPS
    💊 2. VITAMINA B12 INY 1000 MCG /ML  3AMP
    💊 3. VITAMINA B12/ ACID FOLIC  250TAB NOW
    💊 4. SULBUTIAMINA 200MG X30COMP VO CALOX

«tiamina» y «vitamina» se parecen demasiado para el corrector, pero son fármacos distintos: tres
B12 bajo un encabezado B1. Se queda la SULBUTIAMINA, que sí es B1, y la numeración se corre.

Los dos controles importan tanto como el caso: un typo del catálogo (clorotrimazol →
CLOTRIMAZOL) y una sustitución AVISADA por principio activo no se tocan; y el respaldo de una
lista de varios medicamentos (una ficha de otro fármaco bajo un encabezado suelto) tampoco.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.turn import _grupos_con_el_encabezado_correcto  # noqa: E402

TIAMINA = """⚠️ No disponibles en el catálogo: BENFOTIAMINA, PIRIDOXINA B6

TIAMINA B1
💊 1. VITADOLL  VITAMINA B12 500MCG  X30 CAPS
   $5,00  |  Bs 4.698,78
💊 2. VITAMINA B12 INY 1000 MCG /ML  3AMP
   $9,50  |  Bs 8.927,68
💊 3. VITAMINA B12/ ACID FOLIC  250TAB NOW
   $17,70  |  Bs 16.633,67
💊 4. SULBUTIAMINA 200MG X30COMP VO CALOX
   $40,00  |  Bs 37.590,22

👉 Para agregar al carrito: quiero X cajas de la opción Z"""


def test_la_b12_no_se_lista_bajo_tiamina_b1():
    salida = _grupos_con_el_encabezado_correcto(TIAMINA)
    assert "VITAMINA B12" not in salida, salida
    assert "SULBUTIAMINA" in salida, "se llevó por delante la B1 de verdad"
    # Sin huecos en la numeración: el cliente pide «la opción 1».
    assert "💊 1. SULBUTIAMINA" in salida, salida


def test_un_typo_del_catalogo_se_conserva():
    """clorotrimazol → CLOTRIMAZOL comparte solo tres letras, y es el mismo fármaco."""
    texto = """CLOROTRIMAZOL 1 CREMA VAHINAL
💊 1. CLOTRIMAZOL 1% GYNO CLODENAC  50GR CREMA USO VAGINAL
   $5,00  |  Bs 4.697,79"""
    assert _grupos_con_el_encabezado_correcto(texto) == texto


def test_la_sustitucion_avisada_se_conserva():
    """Si el texto dice «por principio activo tengo», la sustitución es legítima."""
    texto = """GOTAS DEL CARMEN
⚠️ No tengo GOTAS CARMEN. Por principio activo (multivitaminico) tengo:

💊 1. MULTIVITAMINICO  X10 CAPS  VO NATURAL SYSTEMS
   $3,20  |  Bs 3.006,59"""
    assert _grupos_con_el_encabezado_correcto(texto) == texto


def test_el_respaldo_de_varios_medicamentos_no_se_recorta():
    """Una ficha de OTRO fármaco bajo un encabezado suelto no es una sustitución."""
    texto = """AMOXICILINA 500 MG
💊 1. IBUPROFENO 400 mg x 20 tabletas
   $1,80  |  Bs 60,00
💊 2. METFORMINA 850 mg x 30 tabletas
   $2,10  |  Bs 70,00
💊 3. AMOXICILINA 500 mg x 21 cápsulas
   $3,00  |  Bs 100,00"""
    assert _grupos_con_el_encabezado_correcto(texto) == texto
