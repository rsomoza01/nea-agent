"""La línea del aviso NO es el encabezado del grupo.

En la receta el grupo se imprime así:

    EMPAGLIFOZINA
    ⚠️ No tengo de 10 mg. Lo tengo en: 25 mg.
    💊 1. EMPAGLIFLOZINA 25MG X 30 TAB KMPLUS

y el guard tomaba como encabezado la línea del aviso: `cabeza` pasaba a ser «tengo», ningún
producto casaba y el grupo se quedaba sin opciones aunque la presentación de 25 mg esté en
catálogo (provider 36, 2026-12-19 15:27: empagliflozina y tadalafilo salieron sin precio).
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.turn import _grupos_con_el_encabezado_correcto  # noqa: E402

TEXTO = """EMPAGLIFOZINA
⚠️ No tengo de 10 mg. Lo tengo en: 25 mg.

💊 1. EMPAGLIFLOZINA 25MG X 30 TAB KMPLUS
   $25,00  |  Bs 23.685,07

ALIVET
⚠️ No tengo ALIVET.

💊 2. TOALLAS SANITARIAS POST PARTO CLINICAS 15UND
   $4,29  |  Bs 4.034,12
💊 3. TOALLAS HUMEDAS ADULTOS X 40
   $3,00  |  Bs 2.842,00"""


def test_el_aviso_no_pisa_el_encabezado():
    salida = _grupos_con_el_encabezado_correcto(TEXTO)
    assert "EMPAGLIFLOZINA 25MG" in salida, salida
    assert "No tengo de 10 mg" in salida, salida


def test_el_guard_sigue_quitando_el_otro_farmaco():
    salida = _grupos_con_el_encabezado_correcto(TEXTO)
    assert "TOALLAS" not in salida, salida
