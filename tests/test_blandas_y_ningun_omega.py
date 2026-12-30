"""«blandas» no es un medicamento y «ningún omega» no es el nombre de nada.

provider 36, 2026-12-29: la caja de Omexil Ultra Omega 3 (60 cápsulas blandas) terminó cotizando
cinco cápsulas blandas de otra cosa (DEROVIT, CALCITROL, ANGIOFLUX) bajo el encabezado «BLANDAS»,
y al preguntar «¿No tienen ningún omega?» el agente contestó «No tengo NINGÚN OMEGA?» cuando el
catálogo SÍ tiene OMEGA 3,6,9 1000 MG X 60CAPS HERBAPLANT.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.tools import (  # noqa: E402
    _limpiar_termino_medicamento,
    _termino_es_medicamento_plausible,
)


def test_blandas_no_es_un_termino_de_medicamento():
    assert _termino_es_medicamento_plausible("blandas") is False
    assert _termino_es_medicamento_plausible("capsulas blandas") is False


def test_ningun_no_forma_parte_del_nombre():
    assert _limpiar_termino_medicamento("No tienen ningún omega?") == "omega"
    assert _termino_es_medicamento_plausible("omega") is True
    assert _limpiar_termino_medicamento("ningun omega") == "omega"
