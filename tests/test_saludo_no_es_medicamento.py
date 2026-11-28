"""«Hola … tendrá el medicamento X»: el saludo y el verbo no son el medicamento.

Caso real (providerId 33, 2026-11-28 12:21):
    cliente: "Hola buenos días tendrá el medicamento Meropenen ampolla 1 gramo?"
    agente : "⚠️ No disponibles en el catálogo: HOLA TENDRA" + MEROPENEN 1GR
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import turn as T  # noqa: E402


def test_hola_y_tendra_no_son_el_medicamento():
    for texto in (
        "Hola buenos días tendrá el medicamento Meropenen ampolla 1 gramo?",
        "Hola buenos dias tendra el medicamento Meropenen ampolla 1 gramo",
    ):
        term = T._extraer_termino_medicamento(T._sin_motivo(texto)) or ""
        assert "hola" not in term
        assert "tendra" not in term
        assert "meropenen" in term
        assert T._medicamentos_por_espacios(texto) == ["meropenen 1"]


def test_otros_saludos():
    for texto, esperado in (
        ("hola! tienes meropenen 1 gr?", "meropenen 1"),
        ("Hola, buenas tardes, precio de losartan 50", "losartan 50"),
        ("que tal, tienes atamel forte?", "atamel forte"),
    ):
        assert T._extraer_termino_medicamento(T._sin_motivo(texto)) == esperado


def test_el_saludo_no_se_come_un_nombre():
    # «hola» como palabra suelta; no debe tocar palabras que la contengan.
    assert "holoc" in T._sin_motivo("holoc").lower()
