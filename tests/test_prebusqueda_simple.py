"""Pre-búsqueda determinista para consultas simples.

Medición de origen (provider 36, 2026-12-14, logs instrumentados): «¿Tienen omeprazol de
20 mg?» tardaba 9,4 s, de los cuales ~6,0 s eran el PRIMER viaje al modelo solo para que
decidiera llamar a `buscar_medicamento`; la búsqueda en el CRM eran ~1,5 s. La capa de
comprensión, en cambio, costaba 0,70-1,04 s: no era el cuello.

Regla: si el mensaje es UN medicamento claro, se busca antes del modelo y se le entrega el
resultado ya hecho, para que solo redacte. Ante cualquier duda se devuelve None y decide el
modelo (el camino de siempre). La autorización F15 no se salta: la búsqueda pasa por
`buscar_medicamento`, que la consulta igual.
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.turn import _preseleccion_simple  # noqa: E402


def rt(last_term: str | None = None):
    return SimpleNamespace(last_term=last_term)


def test_una_consulta_simple_se_resuelve_antes_del_modelo():
    assert _preseleccion_simple("¿Tienen omeprazol de 20 mg?", rt(), True) == "omeprazol 20 mg"
    assert _preseleccion_simple("precio del naproxeno", rt(), True) == "naproxeno"
    assert _preseleccion_simple("¿tienen mionit?", rt(), True) == "mionit"
    # El saludo no forma parte del término.
    assert (
        _preseleccion_simple("Buenas tardes tendrán ácido fólico jarabe", rt(), True)
        == "ácido fólico jarabe"
    )


def test_no_se_prebusca_cuando_hay_accion_de_pedido():
    for texto in (
        "quiero 2 cajas de la opción 3",
        "LISTO",
        "agrégame la opción 2 al carrito",
        "¿el delivery es en moto?",
        "quiero pagar con pago móvil",
    ):
        assert _preseleccion_simple(texto, rt(), True) is None, texto


def test_no_se_prebusca_sin_medicamento_claro():
    # Sin ninguna palabra de 5+ letras que pueda ser un fármaco.
    assert _preseleccion_simple("me sirve el de 650 mg", rt(), True) is None
    assert _preseleccion_simple("hola buenos días", rt(), True) is None
    # «delivery», «horario»… se preguntan a la farmacia pero no son medicamentos.
    assert _preseleccion_simple("¿Tienen delivery?", rt(), True) is None
    assert _preseleccion_simple("¿cuál es el horario?", rt(), True) is None


def test_un_refinamiento_lo_resuelve_el_backstop_no_la_prebusqueda():
    assert _preseleccion_simple("de 40 mg", rt("omeprazol"), True) is None


def test_sin_farmacia_no_hay_prebusqueda():
    assert _preseleccion_simple("¿tienen omeprazol de 20 mg?", rt(), False) is None
