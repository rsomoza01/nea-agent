"""«Si.» a la pregunta de agregar, y la opción nombrada cuando el número no encaja.

Conversación real (provider 36, 2026-12-26):

    IA: ALPRAZOLAM  💊 1..5 (LOGAT 1 y 2 MG, ALPRAM 0,5 / 1 / 2 MG)
    cliente: «LOGAT 2MG.»      → IA: ALPRAZOLAM LOGAT 2 MG  💊 1.
    cliente: «LISTO»           → IA: «¿Te aparto 1 caja de ALPRAZOLAM LOGAT 2 MG ($6,00)?»
    cliente: «Si.»             → IA: «Todavía no tienes nada en el pedido»   ← BUG
    cliente: «Quiero 1 caja de la opción 3. Logat» → «⚠️ Ojo: esas opciones no coinciden…» ← BUG
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.turn import (  # noqa: E402
    _eleccion_por_un_solo_nombre,
    _es_afirmacion_seca,
    _pregunta_por_agregar,
)

OPS = [{"producto": "ALPRAZOLAM LOGAT  2 MG X 20TAB LP", "precio": 6.0}]


def test_una_afirmacion_seca_no_trae_numero_ni_nombre():
    for texto in ("Si.", "Si", "sí", "dale", "ok", "por favor"):
        assert _es_afirmacion_seca(texto), texto
    for texto in ("no", "quiero 2 cajas de la opción 3", "tienen omeprazol?"):
        assert not _es_afirmacion_seca(texto), texto


def test_el_asistente_acaba_de_ofrecer_agregar():
    ofrecio = [{"role": "assistant", "content": "¿Te aparto 1 caja de ALPRAZOLAM LOGAT 2 MG ($6,00) o prefieres otra cantidad?"}]
    otro = [{"role": "assistant", "content": "🛒 ¿Otro medicamento? Escríbeme el nombre y lo busco."}]
    assert _pregunta_por_agregar(ofrecio)
    assert not _pregunta_por_agregar(otro)


def test_el_numero_de_la_lista_vieja_se_resuelve_por_el_nombre():
    """El 3 era de la lista de cinco; «Logat» es la única opción de la lista actual."""
    assert _eleccion_por_un_solo_nombre("Quiero 1 caja de la opción 3. Logat", OPS) == [(1, 1)]
    assert _eleccion_por_un_solo_nombre("Quiero 2 cajas de la opción 3. Logat", OPS) == [(2, 1)]
    # sin nombre que case, no se adivina
    assert _eleccion_por_un_solo_nombre("Quiero 1 caja de la opción 3", OPS) is None
    assert _eleccion_por_un_solo_nombre("tienen omeprazol?", OPS) is None
