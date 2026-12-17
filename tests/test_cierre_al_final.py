"""El cierre del carrito va AL FINAL: nada después de él, nada pegado en su línea.

Visto en producción (provider 36, 2026-12-17 17:44):

    💊 1. TAMSULOSINA+DUTASTERIDA  0.4/0.5 MG TAMSULON DUO X30 CAP TECNOFARMA
    👉 Para agregar al carrito: …  🛒 …  ✅ Cuando termines…
    ✅ … resumen de tu pedido. Lo tengo en: 50 mg.

    ⚠️ No disponibles en el catálogo: AMIKACINA BIGLIN 500 MG

El mensaje se leía como dos respuestas pegadas.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.turn import _cierre_al_final  # noqa: E402

ROTO = """💊 1. TAMSULON
   $22,85

👉 Para agregar al carrito: quiero X cajas de la opción Z
   Ejemplo: quiero 2 cajas de la opción 3
🛒 ¿Otro medicamento? Escríbeme el nombre y lo busco.
✅ Cuando termines, escribe LISTO y te muestro el resumen de tu pedido. Lo tengo en: 50 mg.

⚠️ No disponibles en el catálogo: AMIKACINA BIGLIN 500 MG"""


def test_lo_que_sigue_al_cierre_se_sube_antes():
    salida = _cierre_al_final(ROTO)
    assert salida.rstrip().endswith("resumen de tu pedido."), salida
    assert salida.index("No disponibles") < salida.index("Para agregar al carrito")
    assert salida.index("Lo tengo en: 50 mg.") < salida.index("Para agregar al carrito")
    # el cierre queda completo
    for linea in ("👉 Para agregar al carrito", "🛒 ¿Otro medicamento?", "✅ Cuando termines"):
        assert linea in salida


def test_un_cierre_limpio_no_se_toca():
    limpio = """💊 1. TAMSULON
   $22,85

👉 Para agregar al carrito: quiero X cajas de la opción Z
   Ejemplo: quiero 2 cajas de la opción 3
🛒 ¿Otro medicamento? Escríbeme el nombre y lo busco.
✅ Cuando termines, escribe LISTO y te muestro el resumen de tu pedido."""
    assert _cierre_al_final(limpio) == limpio


def test_sin_cierre_no_se_toca():
    texto = "⚠️ No tengo CINCHA PÉLVICA. ¿Me confirmas el nombre?"
    assert _cierre_al_final(texto) == texto
