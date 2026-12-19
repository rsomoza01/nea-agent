"""El envase y la cantidad que pide el cliente no son el nombre del medicamento.

provider 36, 2026-12-19 09:31 — cotización de ocho medicamentos:

    - Rivaroxaban 20mg
    - Ketorolaco 30mg 6 Blíster
    - Omeprazol 6 Blíster
    - Tadalafilo 5mg 1 caja 30 pastillas
    - Sacubitril Valsartan 24mg + 26mg 1 Caja 100 pastillas
    - Olmesartan 40mg 1 Caja de 100 Pastillas

    → ⚠️ No disponibles: RIVAROXABAN 20MG, EMPAGLIFOZINA 10MG, KETOROLACO 30MG 6,
       OMEPRAZOL 6, TADALAFILO 5MG 1 30 PASTILLAS, SACUBITRIL VALSARTAN 1 PASTILLAS,
       OLMESARTAN 40MG 1 PASTILLAS

Siete de siete estaban en el catálogo: el matcher hace AND y exigía «6», «1» y
«100 pastillas» en el título del producto.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.tools import _limpiar_termino_medicamento  # noqa: E402


def test_el_envase_sale_del_termino():
    assert _limpiar_termino_medicamento("ketorolaco 30mg 6 blister") == "ketorolaco 30mg"
    assert _limpiar_termino_medicamento("omeprazol 6 blister") == "omeprazol"
    assert _limpiar_termino_medicamento("tadalafilo 5mg 1 caja 30 pastillas") == "tadalafilo 5mg"
    assert _limpiar_termino_medicamento("olmesartan 40mg 1 caja de 100 pastillas") == "olmesartan 40mg"


def test_la_dosis_se_conserva():
    assert _limpiar_termino_medicamento("rivaroxaban 20mg") == "rivaroxaban 20mg"
    assert _limpiar_termino_medicamento("omeprazol 20 mg") == "omeprazol 20 mg"
    assert _limpiar_termino_medicamento("atorvastatina 20 mg") == "atorvastatina 20 mg"


def test_el_doble_principio_se_conserva():
    termino = _limpiar_termino_medicamento("sacubitril valsartan 24mg + 26mg 1 caja 100 pastillas")
    assert "sacubitril" in termino and "valsartan" in termino and "24mg" in termino, termino
    assert "pastillas" not in termino and "caja" not in termino, termino


def test_el_envase_se_quita_antes_de_trocear_la_lista():
    from app.turn import _medicamentos_enumerados

    msg = (
        "- Rivaroxaban 20mg \n- Ketorolaco 30mg 6 Blíster \n- Omeprazol 6 Blíster \n"
        "- Tadalafilo 5mg 1 caja 30 pastillas \n"
        "- Olmesartan 40mg 1 Caja de 100 Pastillas"
    )
    items = _medicamentos_enumerados(msg)
    assert items == [
        "rivaroxaban 20mg", "ketorolaco 30mg", "omeprazol",
        "tadalafilo 5mg", "olmesartan 40mg",
    ], items
