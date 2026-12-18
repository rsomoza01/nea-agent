"""El marcador de la imagen no se busca como medicamento ni se come el mensaje.

provider 36, 2026-12-18 12:27 (foto de una receta manuscrita):

    «Buenas tardes / Me pueden informar el precio de esta medicina porfavor»
    → ⚠️ No tengo CLIENTE. ¿Me confirmas el nombre del producto…?

El término salió de las INSTRUCCIONES del marcador («…del lead…», «consúltalo en el
catálogo…»), no de la receta. Y el regex del marcador se comía todo lo que venía después,
incluido el mensaje del cliente.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.tools import _limpiar_termino_medicamento  # noqa: E402
from app.turn import _texto_cliente_sin_marcadores  # noqa: E402

MARCADOR = (
    "[El lead mandó una imagen — la tienes adjunta, puedes verla. OCR de la imagen: "
    '"TRAPEVID 500 ACETAMINOFEN". Si es un medicamento/receta, consúltalo en el catálogo '
    "(buscar_medicamento) y no inventes precios ni disponibilidad.]"
)


def test_el_mensaje_del_cliente_sobrevive_al_marcador():
    limpio = _texto_cliente_sin_marcadores(MARCADOR + "\nBuenas tardes\nMe pueden informar el precio")
    assert "TRAPEVID" in limpio
    assert "Me pueden informar el precio" in limpio, limpio
    assert "lead" not in limpio.lower(), limpio


def test_las_instrucciones_del_marcador_no_son_termino():
    termino = _limpiar_termino_medicamento(
        "lead adjunta consultalo catalogo inventes disponibilidad cliente imagen"
    )
    assert termino == "", termino
