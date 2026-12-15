"""Cada viñeta de WhatsApp es un medicamento, sea cual sea el carácter.

Caso de origen (provider 36, 2026-12-15 07:22):

    Buenos días.  Precio de
    ●Crisomet 50/500
    ●Glimepiride 4mg
    ●Tensomax l.p. 60mg
    ●Candesarán 32mg
    ●Empaglifozina 25mg

El agente contestó SOLO por EMPAGLIFLOZINA: el separador de viñetas conocía `-`, `•`, `*`, `·`
y `⁃`, pero no `●` (U+25CF), así que la lista entera cayó en un único término y el backstop
no la reconoció como consulta múltiple.

Además de `●` hay que aceptar:
  · las otras viñetas que mete WhatsApp/Word: ○ ◦ ▪ ▫ ■ □ ‣ ∙ ❖ ► ▶ ◆ ◇;
  · el WORD JOINER (U+2060) que WhatsApp pega detrás de la viñeta (`●⁠Crisomet`): `\\s*` no lo
    come porque no es un espacio, y el término quedaba empezando por un carácter invisible.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.turn import _medicamentos_enumerados, _medicamentos_por_dosis  # noqa: E402

LISTA = (
    "Buenos días.  Precio de\n"
    "●Crisomet 50/500\n"
    "●Glimepiride 4mg\n"
    "●Tensomax l.p. 60mg\n"
    "●Candesarán 32mg\n"
    "●Empaglifozina 25mg"
)


def test_la_vineta_de_circulo_negro_separa_medicamentos():
    meds = _medicamentos_enumerados(LISTA)
    assert len(meds) == 5, meds
    assert meds[0].startswith("crisomet")
    assert meds[-1].startswith("empaglifozina")


def test_el_word_joiner_de_whatsapp_no_rompe_la_vineta():
    con_joiner = LISTA.replace("●", "●\u2060")
    meds = _medicamentos_enumerados(con_joiner)
    assert len(meds) == 5, meds
    # Ningún término empieza por un carácter invisible.
    assert all(not m.startswith(("\u2060", "\u200b", "\ufeff")) for m in meds), meds


def test_las_demas_vinetas_tambien_cuentan():
    for vineta in ("●", "○", "◦", "▪", "▫", "■", "□", "‣", "∙", "❖", "►", "▶", "◆", "◇", "•", "-", "*"):
        texto = f"Precio de\n{vineta}Omeprazol 20mg\n{vineta}Naproxeno 275mg"
        meds = _medicamentos_enumerados(texto)
        assert len(meds) == 2, f"{vineta!r} → {meds}"


def test_el_encabezado_antes_de_la_primera_vineta_no_es_medicamento():
    meds = _medicamentos_enumerados(LISTA)
    assert all("precio" not in m and "buenos" not in m for m in meds), meds


def test_el_camino_por_dosis_ve_lo_mismo():
    meds = _medicamentos_por_dosis(LISTA)
    assert len(meds) == 5, meds
