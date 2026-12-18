"""Un saludo después de una lista RETOMA la lista, no pregunta «¿qué medicamento necesitas?».

provider 36, 2026-12-17 17:44: la clienta mandó cinco medicamentos, recibió la cotización y
escribió «Buenas tardes». La respuesta fue:

    ¡Hola! 👋 ¿Qué medicamento necesitas?

Empezar de cero después de cotizar cinco medicamentos es no haber escuchado nada.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.turn import MENSAJE_SALUDO, MENSAJE_SALUDO_CON_OPCIONES  # noqa: E402


def test_el_saludo_con_opciones_retoma_la_lista():
    assert "opción" in MENSAJE_SALUDO_CON_OPCIONES
    assert "¿Qué medicamento necesitas?" not in MENSAJE_SALUDO_CON_OPCIONES
    assert "Sigo con lo que te mostré" in MENSAJE_SALUDO_CON_OPCIONES


def test_el_saludo_normal_sigue_igual():
    assert "¿Qué medicamento necesitas?" in MENSAJE_SALUDO
