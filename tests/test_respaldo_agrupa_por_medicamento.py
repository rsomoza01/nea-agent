"""El respaldo determinista agrupa por medicamento, no vuelca una lista única.

provider 36, 2026-12-22 16:19: nueve medicamentos en el mensaje; el modelo agotó las rondas de
herramientas y saltó el respaldo. El cliente recibió 34 opciones SEGUIDAS, ordenadas por precio y
encabezadas «ATORVASTATINA 20 MG» — sin forma de saber qué precio era de qué medicamento.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.turn import _medicamentos_enumerados  # noqa: E402

LISTA = """Muy buenas tardes por favor el precio de estos medicamentos por favor
*Izaban duo 50/1000mg
*Sitaglipina 100 MG
*Atorvastatina Aduanta Dio 10mg
*Euthyrox 125mg
*Pregabalina 75mg
*Ácido alfa lipoico 600mg
*Farma D 2000 UI
*Sedival
*Diosmina/hesperidina"""


def test_los_nueve_renglones_se_leen_como_nueve_medicamentos():
    piezas = _medicamentos_enumerados(LISTA)
    assert len(piezas) == 9, piezas


def test_cada_medicamento_conserva_su_dosis():
    piezas = _medicamentos_enumerados(LISTA)
    assert "sitaglipina 100 mg" in piezas
    assert "pregabalina 75mg" in piezas
    assert any("diosmina" in p for p in piezas)
