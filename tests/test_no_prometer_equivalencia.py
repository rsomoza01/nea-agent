"""Mismo principio activo no es «equivalente».

Caso de origen (provider 36, 2026-12-16): el cliente enseñó **SEMAVIC** —semaglutida 0,25 mg /
0,19 mL de **Geropharm**, pluma de 3 mL con dosis de 0,25 / 0,5 y 1 mg— y preguntó si era
equivalente a **OZEMPIC** (Novo Nordisk).

La farmacia puede decir «mismo principio activo, otra marca»; «equivalente» es una afirmación
regulatoria (biosimilaridad) que no le corresponde hacer.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.tools import _es_biologico_sensible  # noqa: E402
from app.turn import _sin_prometer_equivalencia  # noqa: E402


def test_los_biologicos_piden_confirmacion():
    for pa in ("semaglutida", "Insulina glargina", "heparina sodica", "adalimumab"):
        assert _es_biologico_sensible(pa) is True, pa


def test_un_generico_normal_no_la_pide():
    for pa in ("paracetamol", "losartan", "amoxicilina", "omeprazol"):
        assert _es_biologico_sensible(pa) is False, pa


def test_no_se_promete_equivalencia_entre_marcas():
    salida = _sin_prometer_equivalencia("Semavic es equivalente a Ozempic, y lo tengo")
    assert "equivalente" not in salida.lower(), salida
    assert "mismo principio activo" in salida.lower(), salida
    assert "otro producto" in salida.lower(), salida


def test_tampoco_es_lo_mismo_que():
    salida = _sin_prometer_equivalencia("Ese es lo mismo que Ozempic")
    assert "lo mismo" not in salida.lower(), salida
    assert "no es el mismo producto" in salida.lower(), salida


def test_una_respuesta_correcta_no_se_toca():
    texto = "Semavic tiene semaglutida 0,25 mg: mismo principio activo que Ozempic, otra marca."
    assert _sin_prometer_equivalencia(texto) == texto
