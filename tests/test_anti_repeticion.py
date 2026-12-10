"""Anti-repetición y dirección repetida.

Casos reales del replay 33 → 04 (2026-11-30), hilo de armado de carrito:

    cliente: "Que estoy ubicada en la sambisente con 53"
    agente : "Para no darte un precio equivocado, dime cuál de las opciones que te mostré…"
    cliente: "Ok"
    agente : "Para no darte un precio equivocado, dime cuál de las opciones que te mostré…"
    cliente: "🙄🙄"

Dos defectos: la MISMA respuesta dos turnos seguidos, y pedir la opción cuando el cliente
estaba dando una dirección.
"""

from __future__ import annotations

from types import SimpleNamespace

from app import turn
from app.guards import TPL_DIRECCION_ANOTADA


def test_misma_respuesta_exacta():
    t = "Para no darte un precio equivocado, dime cuál de las opciones que te mostré quieres."
    assert turn._misma_respuesta(t, t) is True


def test_misma_respuesta_casi_igual():
    # el modelo cambia una coma y cree que dijo algo distinto
    a = "Sí está, Roberto. BRASARTAN 160 con precio de 5,00 dólares"
    b = "Sí está Roberto, BRASARTAN 160 con precio de 5.00 dólares"
    assert turn._misma_respuesta(a, b) is True


def test_respuestas_distintas_no_se_pisan():
    a = "Sí lo tengo: BRASARTAN 160 💊 $5,00"
    b = "No tengo DIU en catálogo. ¿Te lo anoto como encargo?"
    assert turn._misma_respuesta(a, b) is False


def test_sin_texto_previo_no_dispara():
    assert turn._misma_respuesta("cualquier cosa", "") is False


def test_variante_avanza_con_opciones():
    """Con una lista FRESCA se puede pedir «el número de la opción».

    La condición incluye `opciones_frescas` desde el caso de la píldora del día después
    (provider 04, 2026-12-09): con `last_options` de un turno en el que NO se mostró lista
    —o de hace horas— la pregunta mandaba al cliente a un menú que nunca vio.
    """
    # además de fresca, la lista tiene que haberse MOSTRADO numerada en el turno anterior
    runtime = SimpleNamespace(
        last_options=[{"nombre": "A"}, {"nombre": "B"}],
        opciones_frescas=True,
        cart_summary_text="",
        _conv=SimpleNamespace(last_reply_text="💊 1. A\n💊 2. B"),
    )
    v = turn._variante_sin_repetir(runtime)
    assert "número de la opción" in v.lower() or "numero de la opcion" in v.lower()
    assert "para no darte un precio equivocado" not in v.lower()


def test_variante_no_pide_opcion_si_la_lista_no_es_fresca():
    runtime = SimpleNamespace(
        last_options=[{"nombre": "A"}], opciones_frescas=False, cart_summary_text=""
    )
    v = turn._variante_sin_repetir(runtime).lower()
    assert "opción" not in v and "opcion" not in v
    assert "nombre del medicamento" in v


def test_variante_avanza_con_carrito():
    runtime = SimpleNamespace(last_options=None, cart_summary_text="Productos: X")
    assert "confirmas" in turn._variante_sin_repetir(runtime).lower()


def test_opcion_numerada_no_es_direccion():
    for t in ["2", "la 3", "opción 1", "opcion 4"]:
        assert turn._es_opcion_numerada(t) is True, t
    for t in ["sambisente con 53", "calle 5 casa 12", "Ok"]:
        assert turn._es_opcion_numerada(t) is False, t


def test_direccion_confirmada_no_pide_opcion():
    """El texto de la plantilla de dirección NO repite la pregunta de la opción."""
    assert "opciones que te mostré" not in TPL_DIRECCION_ANOTADA
    assert "confirmas el pedido" in TPL_DIRECCION_ANOTADA.lower()
