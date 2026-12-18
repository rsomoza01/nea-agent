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
