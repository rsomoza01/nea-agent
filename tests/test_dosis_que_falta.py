"""La dosis pedida que no está tiene que sonar en el mensaje.

provider 36, 2026-12-21: «tienen Neblum de 50 mg» → cinco presentaciones de 24,3 / 49 / 26 /
48,6 mg con el aviso «No tengo NEBLUM» y sin decir que NINGUNA es de 50 mg. La búsqueda ya lo
sabía (`sustitucion_pa`), pero el mensaje lo redacta el modelo y lo tiraba.
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.turn import _con_la_dosis_que_falta  # noqa: E402

LISTA = (
    "⚠️ No tengo NEBLUM.\n\nSACUBITRILO/VALSARTAN\n"
    "💊 1. SACUBITRILO/VALSARTAN 24,3MG/25.7MGx30 TAB DISTRILAB\n   $20,00"
)


def test_la_dosis_que_falta_aparece_pegada_al_aviso():
    rt = SimpleNamespace(
        sustitucion_pa=(
            "⚠️ No tengo NEBLUM 50 MG. De 50 mg no hay. Es SACUBITRILO, VALSARTAN; de eso tengo:"
        )
    )
    salida = _con_la_dosis_que_falta(LISTA, rt)
    assert salida.splitlines()[1] == "De 50 mg no hay."


def test_sin_dosis_no_se_toca_nada():
    rt = SimpleNamespace(sustitucion_pa="⚠️ No tengo X. Es Y; de eso tengo:")
    assert _con_la_dosis_que_falta(LISTA, rt) == LISTA


def test_sin_lista_no_se_inventa_nada():
    rt = SimpleNamespace(sustitucion_pa="⚠️ No tengo X. De 50 mg no hay.")
    assert _con_la_dosis_que_falta("Sin lista", rt) == "Sin lista"
