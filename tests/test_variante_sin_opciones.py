"""No se pregunta por «el número de la opción» si nunca hubo una lista que elegir.

Caso real (provider 04, 2026-12-09):

    16:50  cliente: "Tienen pastillas del día después?"
           agente : "⚠️ No tengo PASTILLAS DEL DESPUES. No te ofrezco otro medicamento
                     parecido para no confundirte…"
    16:52  cliente: "Diad"
           agente : "Sigo con tu consulta 👌 Respóndeme el *número de la opción* (1, 2…)
                     y te lo agrego al pedido."

El cliente nunca vio una lista numerada: el turno anterior fue una NEGATIVA. `_variante_sin_repetir`
miraba `runtime.last_options` sin preguntarse si esa lista seguía vigente ni si se había
mostrado, así que mandaba al cliente a elegir de un menú inexistente.

La condición ahora es `last_options` **y** `opciones_frescas` (la misma ventana de 2 h que usa
G6 para preguntar «¿cuál de las opciones que te mostré?»).
"""

from app.turn import _mostro_lista_numerada, _variante_sin_repetir


class _Conv:
    def __init__(self, previo=""):
        self.last_reply_text = previo


class _Runtime:
    def __init__(self, last_options=None, frescas=False, resumen="", previo=""):
        self.last_options = last_options
        self.opciones_frescas = frescas
        self.cart_summary_text = resumen
        self._conv = _Conv(previo)


LISTA = "LEVONORGESTREL\n💊 1. LEVONORGESTREL 1.5 X 1 OVERNOL\n   $6,00  |  Bs 5.580,00"


PRODUCTOS = [{"id": "a", "producto": "LEVONORGESTREL 1.5 X 1 OVERNOL", "precio": 6.0}]
TEXTO_OPCION = "número de la opción"


def test_sin_lista_no_se_pregunta_por_la_opcion():
    """El caso reportado: no hay lista, así que no hay número que pedir."""
    texto = _variante_sin_repetir(_Runtime())
    assert TEXTO_OPCION not in texto
    assert "nombre del medicamento" in texto


def test_con_lista_vieja_tampoco():
    texto = _variante_sin_repetir(_Runtime(last_options=PRODUCTOS, frescas=False))
    assert TEXTO_OPCION not in texto


def test_con_lista_fresca_si():
    texto = _variante_sin_repetir(_Runtime(last_options=PRODUCTOS, frescas=True, previo=LISTA))
    assert TEXTO_OPCION in texto


def test_si_el_mensaje_anterior_no_fue_una_lista_no_se_pide_numero():
    """El caso real: el turno anterior fue «⚠️ No tengo PASTILLAS DEL DESPUES»."""
    negativo = "⚠️ No tengo PASTILLAS DEL DESPUES. No te ofrezco otro medicamento parecido."
    texto = _variante_sin_repetir(
        _Runtime(last_options=PRODUCTOS, frescas=True, previo=negativo)
    )
    assert TEXTO_OPCION not in texto


def test_el_detector_de_lista_numerada():
    assert _mostro_lista_numerada(LISTA) is True
    assert _mostro_lista_numerada("1. ATAMEL X 10 TAB") is True
    assert _mostro_lista_numerada(negativo := "⚠️ No tengo PASTILLAS DEL DESPUES.") is False
    assert _mostro_lista_numerada("") is False


def test_el_resumen_del_carrito_sigue_mandando_cuando_toca():
    texto = _variante_sin_repetir(_Runtime(last_options=None, resumen="🛒 Productos: …"))
    assert "¿Confirmas el pedido" in texto
