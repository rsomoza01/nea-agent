"""«30 tabletas» es presentación, y «Calox» es la marca de lo que ya se mostró.

Caso real (provider 36, 2026-12-16 11:43):

    cliente: «Buenas tardes porfis tendrás Pregnisona de 5 mg de 30 tabletas?»
    agente : PREGNISONA ⚠️ No tengo de 5 mg. Lo tengo en: 50 mg.
             💊 1. PREDNISONA 50MG X10 TAB VO CALOX

             30 TABLETAS
             💊 2. VITALIT NATAL D CALCIO +D  X 30 TABLETAS   ← no tiene nada que ver

    cliente: «Calox»
    agente : ⚠️ No tengo CALOX. No te ofrezco otro medicamento parecido…

Dos fallos distintos: la PRESENTACIÓN se tomó como un segundo medicamento, y el LABORATORIO de
la lista que se acababa de mostrar se negó como si fuera otro fármaco.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.tools import _es_solo_presentacion  # noqa: E402


def test_la_presentacion_sola_no_es_medicamento():
    for t in ("30 tabletas", "de 30 tabletas", "caja de 30", "x 30 tab", "30", "blister de 10"):
        assert _es_solo_presentacion(t) is True, t


def test_un_medicamento_con_presentacion_no_es_solo_presentacion():
    for t in ("prednisona 30 tabletas", "clorotrimazol 1 crema", "losartan 50 mg",
              "vitamina c", "metformina x 30 tab"):
        assert _es_solo_presentacion(t) is False, t


def test_una_forma_sola_si_es_refinamiento():
    """«jarabe» a secas no nombra fármaco: refina el último medicamento buscado."""
    assert _es_solo_presentacion("jarabe") is True
    assert _es_solo_presentacion("crema") is True
