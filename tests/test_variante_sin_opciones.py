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

from app.turn import _variante_sin_repetir


class _Runtime:
    def __init__(self, last_options=None, frescas=False, resumen=""):
        self.last_options = last_options
        self.opciones_frescas = frescas
        self.cart_summary_text = resumen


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
    texto = _variante_sin_repetir(_Runtime(last_options=PRODUCTOS, frescas=True))
    assert TEXTO_OPCION in texto


def test_el_resumen_del_carrito_sigue_mandando_cuando_toca():
    texto = _variante_sin_repetir(_Runtime(last_options=None, resumen="🛒 Productos: …"))
    assert "¿Confirmas el pedido" in texto
