"""Las viñetas separan medicamentos aunque vengan en UNA sola línea.

Caso de origen (provider 36, 2026-12-15 07:22). La clienta escribió:

    Buenos días. Precio de
    ●Crisomet 50/500
    ●Glimepiride 4mg
    ●Tensomax l.p. 60mg
    ●Candesartan 32mg
    ●Empaglifozina 25mg

y recibió SOLO la empagliflozina. La viñeta «●» se conocía como PREFIJO de línea, pero no
como SEPARADOR: cuando WhatsApp entrega la lista en una sola línea

    «Precio de ●Crisomet 50/500 ●Glimepiride 4mg ●Tensomax l.p. 60mg ●Candesartan 32mg
     ●Empaglifozina 25mg»

«CRISOMET 50 GLIMEPIRIDE 4MG» se leía como UN medicamento inexistente y la clienta recibía
dos de cinco.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.turn import _lineas_lista_medicamentos, _medicamentos_enumerados  # noqa: E402

UNA_LINEA = (
    "Buenos días. Precio de ●Crisomet 50/500 ●Glimepiride 4mg ●Tensomax l.p. 60mg "
    "●Candesartan 32mg ●Empaglifozina 25mg"
)
VARIAS_LINEAS = """Buenos días.  Precio de
●Crisomet 50/500
●Glimepiride 4mg
●Tensomax l.p. 60mg
●Candesartan 32mg
●Empaglifozina 25mg"""


def test_vinetas_en_una_sola_linea_separan_los_medicamentos():
    assert _lineas_lista_medicamentos(UNA_LINEA) == [
        "Buenos días. Precio de",
        "Crisomet 50/500",
        "Glimepiride 4mg",
        "Tensomax l.p. 60mg",
        "Candesartan 32mg",
        "Empaglifozina 25mg",
    ]
    meds = _medicamentos_enumerados(UNA_LINEA)
    assert len(meds) == 5, meds
    assert meds[0].startswith("crisomet")
    assert meds[-1].startswith("empaglifozina")


def test_vinetas_en_varias_lineas_siguen_funcionando():
    meds = _medicamentos_enumerados(VARIAS_LINEAS)
    assert len(meds) == 5, meds


def test_otras_vinetas_tambien_separan():
    for vineta in ("○", "▪", "■", "‣", "➤", "▶", "•"):
        texto = f"Precio de {vineta}omeprazol 20 mg {vineta}naproxeno 275 mg"
        meds = _medicamentos_enumerados(texto)
        assert len(meds) == 2, (vineta, meds)
