"""«Me pueden mandar una foto» no es pedir el envío del pedido.

El guard de envío se disparaba con «mandar» y contestaba con el mensaje de delivery
(«Hacemos entregas a domicilio…») en vez de acusar recibo de la foto (medido 2026-12-21).
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.turn import _es_peticion_de_envio  # noqa: E402


def test_pedir_una_foto_no_es_pedir_envio():
    for texto in ("Me pueden mandar una foto del producto?",
                  "me manda una foto?",
                  "¿me envías una imagen del medicamento?"):
        assert not _es_peticion_de_envio(texto), texto


def test_pedir_envio_sigue_siendo_envio():
    for texto in ("quiero que me lo envíen por favor",
                  "me lo manda a domicilio?",
                  "¿tienen delivery?"):
        assert _es_peticion_de_envio(texto), texto
