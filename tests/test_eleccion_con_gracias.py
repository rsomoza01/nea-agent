"""Un «gracias» con una elección NO es un cierre, y la frase del envase no es un medicamento.

provider 36, 2026-12-18:

    cliente: «Estoy interesada en 1 caja de la opción 3. Gracias.»
    agente : «¡Con gusto! 🙌 Si necesitas algo más, aquí estoy.»   ← la opción 3 nunca se agregó

    cliente: «…EN LA CAJA DICE ALPRAN QUE ES EL NOMBRE QUE LE PONE EL LABORATORIO»
    agente : «⚠️ No disponibles en el catálogo: PONE LABORATORIO»
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.tools import _limpiar_termino_medicamento  # noqa: E402


def test_la_frase_del_envase_no_llega_al_termino():
    termino = _limpiar_termino_medicamento(
        "principio activo clonazepam alpran pone laboratorio"
    )
    assert "laboratorio" not in termino, termino
    assert "pone" not in termino, termino
    assert "clonazepam" in termino and "alpran" in termino, termino


def test_creo_haber_leido_no_es_parte_del_nombre():
    assert _limpiar_termino_medicamento("creo haber clonazepam 2 mg x20") == "clonazepam 2 mg x20"


def test_despues_de_agregar_no_se_duda_del_producto():
    from app.turn import _sin_duda_despues_de_agregar

    texto = (
        "✅ Agregado al carrito: ALPRAM TAB 2 MG X 30 ×1\n\n"
        "No tengo información confirmada sobre la composición o equivalencia genérica de ese "
        "medicamento en este momento y no quiero darte datos incorrectos. Puedo buscarlo en el "
        "catálogo para darte las opciones reales. ¿Lo buscamos?\n\n"
        "🛒 *En el pedido:*\n• 1× ALPRAM TAB 2 MG X 30 — $10,50"
    )
    salida = _sin_duda_despues_de_agregar(texto)
    assert "¿Lo buscamos?" not in salida, salida
    assert "No tengo información" not in salida, salida
    assert "Agregado al carrito" in salida and "En el pedido" in salida, salida


def test_sin_agregado_no_se_toca():
    from app.turn import _sin_duda_despues_de_agregar

    texto = "No tengo información de ese producto. ¿Lo buscamos?"
    assert _sin_duda_despues_de_agregar(texto) == texto
