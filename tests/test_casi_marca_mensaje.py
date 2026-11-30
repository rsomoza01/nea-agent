"""El mensaje de casi-marca: confirmar en vez de negar.

Caso real (provider 33, 2026-11-28 12:36) — lo que el cliente leyó:

    ⚠️ No tengo BUDECOR en gotas con ese nombre. En gotas tengo: BUDECORT SOL P. INHAL 15ML.
    ⚠️ No tengo BUDECOR en gotas.
    BUDECOR
    💊 1. BUDECORT SOL P. INHAL 15ML   $10,42

El producto estaba. Ahora la respuesta es una confirmación.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.turn import _lista_con_aviso, respuesta_casi_marca  # noqa: E402

P1 = [{"nombre": "BUDECORT SOL P. INHAL 15ML", "producto": "BUDECORT SOL P. INHAL 15ML",
       "precio": 10.42, "precioBs": 9650.0}]
P2 = P1 + [{"nombre": "BUDECORT GOTAS X 10 ML", "producto": "BUDECORT GOTAS X 10 ML",
            "precio": 15.51, "precioBs": 14368.0}]


def test_no_dice_no_lo_tengo():
    texto = respuesta_casi_marca("budecor", "BUDECORT", P1)
    assert "No tengo" not in texto
    assert "No disponible" not in texto


def test_nombra_la_marca_real_y_el_precio():
    texto = respuesta_casi_marca("budecor", "BUDECORT", P1)
    assert "¿Escribías *BUDECORT*?" in texto
    assert "10,42" in texto
    assert "BUDECORT SOL P. INHAL 15ML" in texto


def test_dos_presentaciones_ordenadas_por_precio():
    texto = respuesta_casi_marca("budecor", "BUDECORT", P2)
    assert texto.count("💊") == 2
    assert texto.index("10,42") < texto.index("15,51")


def test_una_sola_presentacion_cierra_con_pregunta():
    texto = respuesta_casi_marca("budecor", "BUDECORT", P1)
    # dos preguntas como máximo: la de la marca y la del cierre
    assert texto.count("?") <= 2
    assert "¿Es ese?" in texto


def test_lista_con_aviso_usa_la_confirmacion():
    texto = _lista_con_aviso(P1, "BUDECOR gotas", "\n\n👉 cierre")
    assert "¿Escribías" in texto
    assert "No tengo" not in texto
    assert texto.count("BUDECOR") >= 1
    # el cierre de carrito se conserva
    assert "👉 cierre" in texto


def test_aviso_unico_para_termino_sin_casi_match():
    # control: hay un token ausente real ('amoxicilina') y no es casi-match de GULAPER.
    prods = [{"nombre": "GULAPER 250 MG", "producto": "GULAPER 250 MG", "precio": 7.0}]
    texto = _lista_con_aviso(prods, "amoxicilina 500", "")
    assert "¿Escribías" not in texto
    assert texto.lower().count("no tengo") <= 1
