"""«los otros precios» y los avisos de conteo que el dueño no quiere.

Conversación real (provider 36, 2026-12-24):

    IA: ℹ️ De TAMSULOSINA 0,4 MG en 0.4 MG hay 9 presentaciones y te muestro 5. Dime si quieres ver las demás.
        ℹ️ De LOSARTÁN 50 MG en 50 MG hay 7 presentaciones y te muestro 3. Dime si quieres ver las demás.
    cliente: «Si por favor los otros precios»
    IA: ⚠️ No tengo OTROS. Lo que aparece con el mismo nombre genérico no es el mismo producto…

El dueño pidió explícitamente NO mostrar esos avisos de conteo.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.turn import _pide_mas_opciones  # noqa: E402


def test_los_otros_precios_es_pedir_el_resto_de_la_lista():
    for texto in ("Si por favor los otros precios", "los otros precios por favor",
                  "muestrame las demás", "dame todas las presentaciones",
                  "el resto por favor"):
        assert _pide_mas_opciones(texto), texto


def test_una_consulta_normal_no_es_pedir_el_resto():
    for texto in ("tienen omeprazol 20 mg", "precio del losartan", "otro medicamento"):
        assert not _pide_mas_opciones(texto), texto


def test_el_aviso_de_conteo_no_se_emite():
    """`_aviso_menos_opciones` devuelve "" cuando hay más presentaciones de la misma dosis."""
    from app.tools import ToolRuntime

    assert hasattr(ToolRuntime, "_aviso_menos_opciones")
    fuente = (
        Path(__file__).resolve().parents[1] / "app" / "tools.py"
    ).read_text(encoding="utf-8")
    assert "y te muestro {len(mostrados)}" not in fuente


def test_g1_no_niega_el_precio_si_la_lista_esta_en_la_conversacion():
    """«Una caja precio» recibía «no tengo un precio confirmado… te comunico con un asistente»
    teniendo las dos opciones con su precio delante (provider 36, 2026-12-30 11:16)."""
    from pathlib import Path

    fuente = (Path(__file__).resolve().parents[1] / "app" / "turn.py").read_text(encoding="utf-8")
    # la guarda G1 repite las opciones antes de la plantilla
    assert '_ops = list(getattr(runtime, "last_options", None) or [])' in fuente
    # y la lista se formatea con la función del módulo (un import local dentro de run_turn la
    # volvía variable local y la guarda reventaba el turno)
    assert "_formatear_lista_productos,  # módulo: run_turn la usa en la guarda G1" in fuente
