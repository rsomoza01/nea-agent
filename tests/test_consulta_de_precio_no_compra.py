"""Una consulta de precios no toca el carrito.

Caso de origen (provider 36, 2026-12-16 16:45), mensaje real:

    ME pueden decir precio:
    Adhesivo
    Alcohol absoluto
    Cefadroxilo

y la respuesta empezó con

    ✅ Agregado al carrito:
    • ADHESIVO KM MEDICAL  1.25X4.5 M ×1
    • ADHESIVO MICROPORE 1/2 X 10 YDS ×1
    • ADHESIVO MICROPORE 3 M  2.5X5CM ×1
    • ADHESIVO CUREBAND  2.50X4.5 M ×1

El cliente nunca eligió nada: pidió tres precios y recibió cuatro adhesivos en el pedido.

Los controles también cuentan: una CANTIDAD no es una compra («cuánto cuesta la caja de 10»
pregunta por una presentación), y las elecciones de verdad sí deben pasar.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.turn import _es_consulta_sin_compra  # noqa: E402


def test_tres_precios_no_son_una_compra():
    msg = "ME pueden decir precio:\nAdhesivo\nAlcohol absoluto\nCefadroxilo"
    assert _es_consulta_sin_compra(msg) is True


def test_precio_de_un_medicamento():
    assert _es_consulta_sin_compra("precio del omeprazol") is True
    assert _es_consulta_sin_compra("cuánto cuesta la caja de 10") is True


def test_las_elecciones_de_verdad_pasan():
    assert _es_consulta_sin_compra("Si. Necesito esas dos") is False
    assert _es_consulta_sin_compra("quiero 2 cajas de la opción 3") is False
    assert _es_consulta_sin_compra("me llevo la 2") is False


def test_preguntar_por_un_medicamento_no_es_pedir_precio():
    assert _es_consulta_sin_compra("tienen levotiroxina?") is False
    assert _es_consulta_sin_compra("Buenas, tienen Tiroxin 100?") is False
