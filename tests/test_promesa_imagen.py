"""G14 — el agente no puede prometer fotos: el canal solo le permite escribir.

Caso real del replay 33 → 04 (2026-11-30), hilo de carrito:

    cliente: "Me puede mandar una foto del que tiene asi"
    agente : "¡Con gusto! En un momento le enviaremos la foto del producto solicitado. 🙌"
    cliente: "Yo soy de la sambisente con 53"
    agente : "Por acá no puedo enviar imágenes, Roberto — el chat solo me deja escribir."

Prometió algo que nunca llega y se desdijo al turno siguiente.
"""

from __future__ import annotations

import pytest

from app import guards


@pytest.mark.parametrize(
    "texto",
    [
        "¡Con gusto! En un momento le enviaremos la foto del producto solicitado. 🙌",
        "Te envío la foto del producto ahora mismo",
        "Le mando una imagen del blister",
        "Te paso la captura del catálogo",
        "Aquí te va la foto",
        "En un momento te envío la imagen",
        "Le compartimos la foto del medicamento",
    ],
)
def test_promete_imagen_dispara(texto: str):
    assert guards.promete_envio_de_imagen(texto) is True


@pytest.mark.parametrize(
    "texto",
    [
        "Por acá no puedo enviar imágenes, Roberto — el chat solo me deja escribir.",
        "No puedo mandarte fotos por este medio",
        "Te doy el detalle: KETOPROFENO X 20 CAP GV, $6,50",
        "El pedido sale para Sambisente con 53",
        "Te paso con un asesor que sí puede enviarte la foto",
    ],
)
def test_no_dispara_en_negaciones_ni_otros_envios(texto: str):
    assert guards.promete_envio_de_imagen(texto) is False


def test_plantilla_no_promete_y_ofrece_salida():
    t = guards.TPL_SIN_IMAGENES.lower()
    assert "no enviar fotos" in t
    assert "asesor" in t
    # no puede contener la fórmula que veta
    assert guards.promete_envio_de_imagen(guards.TPL_SIN_IMAGENES) is False
