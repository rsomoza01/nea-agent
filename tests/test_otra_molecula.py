"""Mismo final de palabra y arranque distinto = OTRO fármaco.

provider 36, 2026-12-19: buscando «empaglifozina» (typo del cliente) el catálogo devuelve
DAPAGLIFLOZINA mezclada con la empagliflozina real. Comparten `–gliflozina` y el fuzzy las da
por buenas, pero son fármacos distintos.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.tools import _es_otra_molecula  # noqa: E402


def test_la_otra_gliflozina_se_detecta():
    assert _es_otra_molecula("empaglifozina 10mg", "DAPAGLIFLOZINA 10MG X30TAB DAC")
    assert _es_otra_molecula("empaglifozina 10mg", "DUNIXI ( DAPAGLIFLOZINA ) 5 MG X 30 COMP")


def test_la_mia_se_conserva():
    assert not _es_otra_molecula("empaglifozina 10mg", "EMPAGLIFLOZINA 25MG X 30 TAB KMPLUS")


def test_otra_estatina_se_detecta():
    assert _es_otra_molecula("atorvastatina 20", "ROSUVASTATINA 20MG X 30")
    assert not _es_otra_molecula("atorvastatina 20", "ATORVASTATINA 20MG X 30COMP VO GENVEN")


def test_los_casos_legitimos_no_caen():
    assert not _es_otra_molecula("tadalafilo 5mg", "TADALAFIL 20MG X1 TAB PLUSANDEX")
    assert not _es_otra_molecula("losartan 50", "LOSARTANA POTASSICA 50MG")
    assert not _es_otra_molecula("omeprazol", "OMEPRAZOL 20MG X 10CAP VO SAGA")
