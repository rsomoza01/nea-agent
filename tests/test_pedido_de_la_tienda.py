"""El pedido que manda la TIENDA ONLINE no se contesta: ya está cerrado.

Caso real: al WhatsApp de la farmacia entra el bloque que arma el ecommerce cuando el cliente
terminó de comprar en la tienda online:

    Hola, ¡quiero realizar un pedido!

    *RESUMEN DE COMPRA:*
    * 1x OMEGA 3 1000MG X 60 CAP NATURIST - $15.00
    * 1x GLICINATO DE MAGNESIO 500MG X 30 CAP NATURISTIK - $8.00
    *Total:* $23.00 (21,559.14 Bs)

    *DATOS DE FACTURACIÓN:*
    *Nombre:* Antonio blanco
    *Cédula:* 25737079
    *Teléfono:* 04127294995

    *MÉTODO DE ENTREGA:* Retirar en Farmacia

y el agente contestó un guard interno:

    ⚠️ Ojo: esas opciones no coinciden con la última lista que te envié.
    ¿Me repites los números, o mejor me dices el nombre del medicamento y lo busco?

El pedido ya existe: lo único que falta es que un humano lo despache. El guard ahora lo
detecta, NO responde (ni manda el «escribiendo…») y deja la conversación en handoff para el
equipo.
"""

from app.turn import _es_pedido_de_la_tienda

PEDIDO_TIENDA = """Hola, ¡quiero realizar un pedido!

*RESUMEN DE COMPRA:*
* 1x OMEGA 3 1000MG X 60 CAP NATURIST - $15.00
* 1x GLICINATO DE MAGNESIO 500MG X 30 CAP NATURISTIK - $8.00

*Total:* $23.00 (21,559.14 Bs)

*DATOS DE FACTURACIÓN:*
*Nombre:* Antonio blanco
*Cédula:* 25737079
*Teléfono:* 04127294995

*MÉTODO DE ENTREGA:*
Retirar en Farmacia"""


def test_el_pedido_de_la_tienda_se_reconoce():
    assert _es_pedido_de_la_tienda(PEDIDO_TIENDA) is True


def test_tambien_sin_las_negritas_y_sin_tildes():
    sin_formato = (
        "hola quiero realizar un pedido\n\nresumen de compra:\n1x atamel 500 - $4,20\n"
        "total: $4,20\ndatos de facturacion:\nnombre: x\ncedula: 1\n"
        "metodo de entrega: retirar en farmacia"
    )
    assert _es_pedido_de_la_tienda(sin_formato) is True
    # con facturación pero sin método de entrega (otras tiendas mandan menos bloques)
    solo_facturacion = "resumen de compra: 2 productos\ndatos de facturacion: nombre x"
    assert _es_pedido_de_la_tienda(solo_facturacion) is True


def test_un_cliente_que_quiere_pedir_sigue_siendo_consulta():
    """«Quiero realizar un pedido» a secas NO basta: eso lo escribe cualquiera."""
    for texto in (
        "hola, quiero realizar un pedido",
        "quiero hacer un pedido de atamel",
        "tienes atamel? quiero pedir 2 cajas",
        "buenas, quiero realizar un pedido, me ayudas?",
        "",
    ):
        assert _es_pedido_de_la_tienda(texto) is False, texto


def test_no_confunde_un_resumen_de_la_propia_lista():
    """El agente manda «RESUMEN» del carrito; que el cliente lo repita no es una tienda."""
    eco = "🛒 Productos:\n• ATAMEL X 10 TAB\nCantidad: 1\nTotal: $4,20"
    assert _es_pedido_de_la_tienda(eco) is False
