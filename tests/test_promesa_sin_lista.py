"""No se anuncia una lista que no viene, ni se vuelve a pedir el nombre que el cliente acaba de dar.

provider 36, 2026-12-18 14:55:

    cliente: Glucómetro por favor precio
    agente : En glucómetro esto es lo que manejo (lancetas y kit de repuesto):
             ⚠️ No tengo GLUCOMETRO. ¿Me confirmas el nombre del producto…?

    cliente: Blood Good
    agente : ⚠️ No tengo BLOOD GOOD. ¿Me confirmas el nombre del producto como aparece en la caja?
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.turn import _sin_promesa_sin_lista  # noqa: E402


def test_el_anuncio_de_una_lista_que_no_viene_se_va():
    texto = (
        "En glucómetro esto es lo que manejo (lancetas y kit de repuesto):\n\n"
        "⚠️ No tengo GLUCOMETRO. ¿Me confirmas el nombre del producto como aparece en la caja?"
    )
    salida = _sin_promesa_sin_lista(texto)
    assert "esto es lo que manejo" not in salida, salida
    assert "No tengo GLUCOMETRO" in salida, salida


def test_con_lista_no_se_toca():
    texto = "Estas son las opciones 👇\n\nGLUCOMETRO\n💊 1. GLUCOMETRO X 1\n   $20,00"
    assert _sin_promesa_sin_lista(texto) == texto


def test_sin_promesa_no_se_toca():
    texto = "⚠️ No tengo BLOOD GOOD."
    assert _sin_promesa_sin_lista(texto) == texto


def test_la_negativa_no_se_repite_en_prosa():
    from app.turn import _una_sola_negativa_en_prosa

    texto = (
        "⚠️ No tengo TIRAS REACTIVAS.\n\n"
        "Qué lástima, las tiras reactivas tampoco aparecen en el catálogo que manejo ahora.\n\n"
        "Puedo dejarle el encargo al equipo. ¿Le parece?"
    )
    salida = _una_sola_negativa_en_prosa(texto)
    assert salida.lower().count("tiras reactivas") == 1, salida
    assert "Puedo dejarle el encargo" in salida, salida


def test_sin_aviso_no_se_toca():
    from app.turn import _una_sola_negativa_en_prosa

    texto = "Las tiras reactivas tampoco aparecen en el catálogo. ¿Le parece si lo anoto?"
    assert _una_sola_negativa_en_prosa(texto) == texto


def test_otras_formas_de_anunciar_una_lista():
    from app.turn import _sin_promesa_sin_lista

    for anuncio in (
        "Aquí está lo que tenemos en glucómetros:",
        "Lo que manejamos para el dolor:",
        "Tenemos estas opciones:",
    ):
        salida = _sin_promesa_sin_lista(f"{anuncio}\n\n⚠️ No tengo GLUCOMETRO.")
        assert anuncio not in salida, (anuncio, salida)
        assert "No tengo GLUCOMETRO" in salida, salida


def test_la_puntuacion_pegada_a_la_palabra_no_rompe_el_termino():
    """«Buenos días. Tensiómetro? Precio x favor gracias.» llegaba como «días. tensiómetro» y
    el guard de nombre ausente marcaba ['dias.', 'gracias.']: «No tengo TENSIOMETRO» con el
    tensiómetro en catálogo (provider 36, 2026-12-19 07:10)."""
    import re

    pat = re.compile(r"(?<=[^\W\d_])[.,;:!?]+(?=\s|$)")
    assert pat.sub("", "días. tensiómetro") == "días tensiómetro"
    assert pat.sub("", "gracias. tensiómetro") == "gracias tensiómetro"
    # las dosis no se tocan
    assert pat.sub("", "tamsulom 0,4 mg") == "tamsulom 0,4 mg"
    assert pat.sub("", "dexametasona 4.5 mg x 1") == "dexametasona 4.5 mg x 1"
