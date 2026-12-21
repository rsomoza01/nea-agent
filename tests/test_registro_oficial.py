"""El registro se resuelve ANTES del prompt.

El término de búsqueda lo elige el modelo, y con una marca que la farmacia no tiene inventa la
equivalencia («Neblum es marca de nebivolol» — es sacubitrilo/valsartán). Aquí se comprueba que el
bloque que recibe el modelo lleva el principio activo del registro, las dosis que hay y el aviso de
la dosis que falta.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.turn import _bloque_registro_oficial  # noqa: E402


class _Crm:
    def __init__(self, respuesta):
        self.respuesta = respuesta
        self.llamadas = []

    async def get_equivalente(self, provider_id, termino):
        self.llamadas.append((provider_id, termino))
        return self.respuesta


def _ctx(respuesta):
    return SimpleNamespace(crm=_Crm(respuesta))


def test_resuelve_el_principio_activo_y_la_dosis_que_falta():
    crm = _Crm(
        {
            "principioActivo": ["valsartan", "sacubitrilo"],
            "dosis": "50 mg",
            "presentaciones": {"porDosis": {"24.3 mg": 3, "49 mg": 2}},
        }
    )
    bloque = asyncio.run(
        _bloque_registro_oficial(SimpleNamespace(crm=crm), "36", "tienen Neblum de 50 mg")
    )
    assert "SACUBITRILO" in bloque and "VALSARTAN" in bloque
    assert "24,3 mg" in bloque
    assert "50 mg — NO está" in bloque
    assert 'Frase EXACTA' in bloque
    assert "NUNCA cambies el principio activo" in bloque


def test_sin_principio_activo_no_se_inventa_nada():
    crm = _Crm({"principioActivo": []})
    bloque = asyncio.run(
        _bloque_registro_oficial(SimpleNamespace(crm=crm), "36", "hola buenas tardes")
    )
    assert bloque == ""


def test_una_consulta_sin_medicamento_no_llama_al_registro():
    crm = _Crm({"principioActivo": ["x"]})
    bloque = asyncio.run(
        _bloque_registro_oficial(SimpleNamespace(crm=crm), "36", "buenas tardes, gracias")
    )
    assert bloque == ""
    assert crm.llamadas == []
