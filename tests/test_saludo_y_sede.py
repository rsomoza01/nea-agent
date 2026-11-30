"""Saludos y sucursales que NO son medicamentos — hallados en el replay 33 → 04.

Replay en vivo (2026-11-30, mensajes reales del provider 33 enviados al agente del provider
04 desde la instancia PruebasNEA):

    "Buenas tardes, brasartan ctdn 160-12,5"
      → "⚠️ No disponibles en el catálogo: TARDES"
    "Y en otra sede?"
      → "⚠️ No tengo SEDE. No te ofrezco otro medicamento parecido…"
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.turn import _sin_motivo  # noqa: E402


def test_tardes_no_es_medicamento():
    assert "tardes" not in _sin_motivo("Buenas tardes, brasartan ctdn 160-12,5")


def test_noches_no_es_medicamento():
    assert "noches" not in _sin_motivo("Buenas noches, tienes enalapril")


def test_sede_no_es_medicamento():
    assert "sede" not in _sin_motivo("Y en otra sede?")


def test_sucursal_no_es_medicamento():
    assert "sucursal" not in _sin_motivo("tienen otra sucursal?")


def test_control_el_farmaco_sobrevive_al_saludo():
    term = _sin_motivo("Buenas tardes, brasartan ctdn 160-12,5")
    assert "brasartan" in term


def test_control_sedal_no_se_destruye():
    # \b protege las marcas que empiezan por 'sede'
    assert "sedal" in _sin_motivo("tienes sedal 50 mg")
