"""La primera línea de una lista con viñetas TAMBIÉN es un medicamento.

Visto en producción (provider 36, 2026-12-17 17:44):

    Amikacina, Biglin EV  500 MG      ← sin viñeta: se descartaba como «encabezado»
    *Macrodantina 100 MG
    *Analper Fem plus 10 MG /200 MG
    *Tamsulom 0,4 MG
    *Genurin 200 MG

Terminó en un solo término «AMIKACINA BIGLIN MACRODANTINA ANALPER…» y una respuesta confusa.
Un encabezado de verdad («Y también contarán con:») sigue descartándose.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.turn import _medicamentos_enumerados  # noqa: E402


def test_la_primera_linea_sin_vineta_cuenta():
    items = _medicamentos_enumerados(
        "Amikacina, Biglin EV  500 MG \n*Macrodantina 100 MG \n"
        "*Analper Fem plus 10 MG /200 MG \n*Tamsulom 0,4 MG \n*Genurin 200 MG"
    )
    assert len(items) == 5, items
    assert items[0] == "amikacina biglin 500 mg", items
    assert any("tamsulom" in i for i in items), items


def test_el_encabezado_de_verdad_sigue_fuera():
    items = _medicamentos_enumerados("Y también contarán con:\n-Convulsin 200 mg\n-Tapsin 500 mg")
    assert items == ["convulsin 200 mg", "tapsin 500 mg"], items
