"""Verbos de uso que NO son medicamentos.

Caso real (provider 33, 2026-11-28 12:39): «En gotas que se utilizan para la nebulización»
→ «⚠️ No tengo UTILIZAN».
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.turn import _sin_motivo  # noqa: E402


def test_utilizan_no_es_medicamento():
    assert "utilizan" not in _sin_motivo("En gotas que se utilizan para la nebulización")


def test_nebulizacion_es_motivo():
    assert "nebuliz" not in _sin_motivo("gotas para nebulización").lower()


def test_sirve_no_es_medicamento():
    assert "sirve" not in _sin_motivo("me sirve para la tos")


def test_control_el_farmaco_sobrevive():
    term = _sin_motivo("budecort gotas para nebulizar")
    assert "budecort" in term
    assert "gotas" in term


def test_inhalador_es_presentacion_no_verbo():
    # 'inhalador' es la presentación del producto: NO debe eliminarse.
    assert "inhalador" in _sin_motivo("budecort inhalador")


def test_farmaco_correcto_intacto():
    assert _sin_motivo("lozartan 50 mg").strip() == "lozartan 50 mg"
