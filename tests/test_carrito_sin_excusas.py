"""El carrito no inventa limitaciones ni promete que «el equipo lo suma»."""

from app.turn import _carrito_sin_limitaciones_inventadas


class _R:
    last_options = [{"producto": "OMEGA 3,6,9 1000 MG X 60CAPS HERBAPLANT"}]


class _R0:
    last_options = []


def test_la_excusa_inventada_se_dice_tal_cual():
    """Provider 36, 2026-12-12: «El Omega 3,6,9 te lo dejo anotado en el pedido para que el
    equipo lo sume al procesarlo, porque desde aquí no me deja cargarlo al carrito».

    No había ninguna limitación: el producto estaba en la lista y `agregar_al_carrito`
    funciona. Un pedido que dice tener algo que el carrito no tiene es un pedido roto.
    """
    texto = (
        "El Omega 3,6,9 te lo dejo anotado en el pedido para que el equipo lo sume al "
        "procesarlo, porque desde aquí no me deja cargarlo al carrito."
    )
    salida = _carrito_sin_limitaciones_inventadas(texto, _R())
    assert "anotado" not in salida.lower()
    assert "no me deja" not in salida.lower()
    assert salida.startswith("⚠️ No pude agregarlo al pedido.")
    assert "¿Me confirmas la opción?" in salida


def test_lo_agregado_de_verdad_se_conserva():
    texto = (
        "✅ Agregado: NAPROXENO 275 MG X10TAB GENVEN ×1. El Omega queda anotado para que "
        "el equipo lo agregue al procesarlo."
    )
    salida = _carrito_sin_limitaciones_inventadas(texto, _R())
    assert "✅ Agregado: NAPROXENO" in salida           # lo que sí ocurrió, se queda
    assert "equipo lo agregue" not in salida            # la promesa falsa, no
    assert "⚠️ No pude agregarlo al pedido." in salida


def test_sin_lista_a_la_vista_pregunta_cual_producto():
    salida = _carrito_sin_limitaciones_inventadas(
        "Desde aquí no me deja agregarlo al carrito.", _R0()
    )
    assert "¿Me confirmas cuál es el producto?" in salida


def test_las_respuestas_normales_no_se_tocan():
    for texto in (
        "Listo, quedó 1 caja de Prednisona 5 mg en tu pedido ✅",
        "No tengo Omega 3 en blíster. Lo tengo en: cápsulas. ¿Te sirve en cápsulas?",
        "✅ Agregado al carrito: PREDNISONA 5MG X30 TAB VO CALOX ×1",
    ):
        assert _carrito_sin_limitaciones_inventadas(texto, _R()) == texto
