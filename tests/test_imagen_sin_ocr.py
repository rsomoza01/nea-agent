"""La numeración del OCR no es parte del nombre, y una foto ilegible no se inventa.

provider 36, 2026-12-22 09:25: foto con CUATRO cajas (Ácido Fólico 10 mg, Biotalol HCT, Rivaroxaban
10 mg, Clofa C). El OCR falló (402 de OpenRouter: la llamada de visión no llevaba `max_tokens`), el
modelo «leyó» Magnavit, Breinox 800 y Centrum —que no están en la foto— y cotizó un solo
medicamento, con un «No tengo de 500 mg» que no venía de nada.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.tools import _limpiar_termino_medicamento  # noqa: E402

OCR = (
    "1. Ácido Fólico 10 mg\n2. Biotalol HCT 2.5 mg, 6.25 mg\n"
    "3. Rivaroxaban 10 mg\n4. Clofa C Vitamina C 100 mg"
)


def test_la_numeracion_del_ocr_no_entra_al_termino():
    assert _limpiar_termino_medicamento("1. Ácido Fólico 10 mg") == "acido folico 10 mg"
    assert _limpiar_termino_medicamento("2) Biotalol HCT") == "biotalol hct"
    assert _limpiar_termino_medicamento("3- rivaroxaban 10 mg") == "rivaroxaban 10 mg"


def test_cada_renglon_del_ocr_es_un_medicamento():
    from app.turn import _medicamentos_enumerados

    piezas = _medicamentos_enumerados(OCR)
    assert len(piezas) >= 3
    assert any("acido folico" in p for p in piezas)
    assert any("rivaroxaban" in p for p in piezas)
