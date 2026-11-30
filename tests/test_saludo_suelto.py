"""Un saludo es un saludo, aunque haya un pedido de hace siete horas.

Caso real (provider 04 = Farmacia VIP, 2026-11-30):

    07:39  agente : [resumen del pedido: KETOPROFENO x3, Delivery, "¿Confirmas con un SI?"]
    15:02  cliente: "hola"
    15:02  agente : "Para no darte un precio equivocado, dime cuál de las opciones que te
                     mostré quieres (la 1, la 2…) y te lo confirmo."

Dos cosas mal: (1) el cliente no preguntó ningún precio — saludó; (2) el agente le habla
de «las opciones» de una lista que ya no está en pantalla. El texto es la plantilla de
cierre de G6, que se dispara cuando el modelo afirma un precio sin respaldo (lo hace al
ver el resumen viejo en el historial) y encuentra `last_options` guardadas.

Lo que se fija aquí:
  · «hola» y sus variantes se reconocen como saludo suelto, sin consulta detrás;
  · una frase con consulta («hola, tienes atamel») NO es saludo suelto;
  · la plantilla de G6 que pregunta por las opciones solo se usa si la lista es reciente.
"""

import re
from datetime import datetime, timedelta, timezone

from app import guards
from app.turn import (
    MENSAJE_SALUDO,
    MENSAJE_SALUDO_CON_PEDIDO,
    MENSAJE_SALUDO_PEDIDO_VIEJO,
    OPCIONES_VIGENTES_HORAS,
    PEDIDO_VIEJO_HORAS,
    _es_saludo_suelto,
    _horas_del_pedido,
)


def test_hola_es_saludo_suelto():
    for texto in ("hola", "Hola", "HOLA", "hola!", "hola de nuevo", "hola otra vez",
                  "buenas tardes", "buen dia", "saludos", "saludos, disculpe",
                  "buen dia amigo", "hola, disculpa"):
        assert _es_saludo_suelto(texto), texto


def test_un_saludo_con_consulta_no_es_saludo_suelto():
    for texto in ("hola, tienes atamel", "hola, quiero el resumen",
                  "hola me das el precio del ketoprofeno", "hola, retomamos?",
                  "buenas tardes, precio del ketoprofeno", ""):
        assert not _es_saludo_suelto(texto), texto


def test_las_palabras_del_flujo_no_son_saludo():
    """«listo» abre el resumen, «si» confirma, «1» elige: ninguna es un saludo.

    Medido al desplegar la primera versión del guard (que se apoyaba en `_es_solo_saludo`
    de tools.py, donde estas cortesías están): «listo» y «1» recibieron la respuesta de
    saludo y el pedido se quedó sin resumen.
    """
    for texto in ("listo", "LISTO", "si", "sí", "ok", "dale", "claro", "gracias",
                  "1", "2", "no", "no gracias", "opcion 1"):
        assert not _es_saludo_suelto(texto), texto


def test_el_saludo_no_nombra_opciones_ni_cifras():
    """No puede hablar de «las opciones que te mostré» ni afirmar un monto.

    Ofrecer «te digo precio y disponibilidad» sí es correcto: es una propuesta de
    servicio, no la afirmación de un precio que el turno no puede respaldar.
    """
    for texto in (MENSAJE_SALUDO, MENSAJE_SALUDO_CON_PEDIDO):
        bajo = texto.lower()
        assert "opci" not in bajo
        assert "$" not in texto and not re.search(r"\bbss?\b", bajo)
        assert not re.search(r"\d+[.,]\d{2}", texto)


def test_el_saludo_con_pedido_recuerda_lo_pendiente_sin_repetir_el_resumen():
    texto = MENSAJE_SALUDO_CON_PEDIDO.format(n=3, entrega=" (con delivery a tu dirección)")
    assert "3 producto" in texto
    assert "¿Lo confirmas con un *SI*" in texto
    # No repite el bloque entero de productos/precios.
    assert "Subtotal" not in texto and "Total:" not in texto


def test_la_plantilla_de_opciones_no_se_usa_con_lista_vieja():
    """La decisión que toma el turno: `last_options` + frescura."""
    ahora = datetime.now(timezone.utc)

    def plantilla(last_options, at):
        frescas = bool(last_options)
        if at is not None:
            if at.tzinfo is None:
                at = at.replace(tzinfo=timezone.utc)
            frescas = (ahora - at) <= timedelta(hours=OPCIONES_VIGENTES_HORAS)
        opciones_al_dia = bool(last_options) and frescas
        return (guards.TPL_VERIFICACION_CATALOGO_CON_LISTA
                if opciones_al_dia else guards.TPL_VERIFICACION_CATALOGO)

    lista = [{"producto": "KETOPROFENO X 20 CAP GV", "precio": 6.5}]
    # lista de hace siete horas (el caso del 04) → plantilla genérica
    assert plantilla(lista, ahora - timedelta(hours=7)) == guards.TPL_VERIFICACION_CATALOGO
    # lista de hace un rato → pregunta por la opción, que es lo útil
    assert plantilla(lista, ahora - timedelta(minutes=10)) == guards.TPL_VERIFICACION_CATALOGO_CON_LISTA
    # sin lista → genérica
    assert plantilla([], None) == guards.TPL_VERIFICACION_CATALOGO


def test_pedido_viejo_se_saluda_como_retomable():
    """Un pedido de la mañana no se da por vivo: se pregunta si lo retomamos."""
    class _Conv:
        pass

    ahora = datetime.now(timezone.utc)
    conv = _Conv()

    conv.avance_at = ahora - timedelta(hours=7, minutes=23)   # el caso del 04
    horas = _horas_del_pedido(conv)
    assert horas is not None and horas > PEDIDO_VIEJO_HORAS
    texto = MENSAJE_SALUDO_PEDIDO_VIEJO.format(n=1, entrega=" (con delivery a tu dirección)")
    assert "La última vez quedó un pedido" in texto
    assert "¿Lo retomamos o buscas otro medicamento?" in texto
    # Un pedido viejo NO se ofrece confirmar: eso supone que sigue en curso.
    assert "¿Lo confirmas" not in texto

    conv.avance_at = ahora - timedelta(minutes=25)
    horas = _horas_del_pedido(conv)
    assert horas is not None and horas <= PEDIDO_VIEJO_HORAS
    texto = MENSAJE_SALUDO_CON_PEDIDO.format(n=1, entrega="")
    assert "¿Lo confirmas con un *SI*" in texto


def test_sin_sello_de_avance_no_se_puede_afirmar_que_sea_viejo():
    class _Conv:
        avance_at = None

    assert _horas_del_pedido(_Conv()) is None


def test_el_umbral_del_pedido_viejo_es_razonable():
    """Ni tan corto que un pedido en curso parezca abandonado, ni tan largo que sea de ayer."""
    assert 2 <= PEDIDO_VIEJO_HORAS <= 8


def test_la_ventana_de_vigencia_es_corta():
    """El TTL de resolución es 24 h; el de «¿cuál de las opciones?» tiene que ser corto."""
    assert OPCIONES_VIGENTES_HORAS <= 4
