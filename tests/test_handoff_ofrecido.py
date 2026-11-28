"""«¿Te comunico con un asistente?» + «Sí» ⇒ derivar, no «no tienes nada en el pedido».

Caso real (providerId 36, 2026-11-28 12:53):
    agente : "… Te puedo comunicar con un asistente de la farmacia para que te lo
              confirme. ¿Lo deseas?"
    cliente: "Si"
    agente : "Todavía no tienes nada en el pedido 🙂 Dime qué medicamento buscas…"
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import turn as T  # noqa: E402


def test_detecta_la_oferta_de_pase():
    for texto in (
        "Te puedo comunicar con un asistente de la farmacia para que te lo confirme. ¿Lo deseas?",
        "¿Deseas que te comunique con un asesor?",
        "Te paso con una compañera que te ayuda con eso.",
        "Puedo derivarte: te contacto con un farmacéutico.",
    ):
        assert T._ofrece_handoff(texto), texto


def test_no_detecta_una_respuesta_normal():
    for texto in (
        "No tengo ese producto en el catálogo.",
        "Te contacto con el laboratorio si quieres.",
        "Todavía no tienes nada en el pedido 🙂",
    ):
        assert not T._ofrece_handoff(texto), texto


def test_hay_mensaje_de_confirmacion_del_pase():
    assert "auxiliar" in T.MENSAJE_HANDOFF_CONFIRMADO.lower()
    assert "nada en el pedido" not in T.MENSAJE_HANDOFF_CONFIRMADO.lower()
