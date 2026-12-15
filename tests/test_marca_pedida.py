"""Si el cliente pide una MARCA, decirle cuando la que hay es de otro laboratorio.

Caso de origen (provider 36, 2026-12-14):

    «Busco acetato de ciproterona 0.035 marca ci farma ?»
    CIPROTERONA ETINILESTRADIOL
    💊 1. CIPROTERONA+ETINILESTRADIOL DANI pill 35/2MG X 21 GRAG

La respuesta era correcta en el producto, pero no aclaraba que DANI es OTRO laboratorio.
El cliente preguntó por una marca: callarlo es hacerle creer que le dan lo que pidió.

Reglas:
  · la marca se extrae del mensaje («marca ci farma» → «ci farma»);
  · si la marca aparece en el título de algún producto mostrado, no hay nada que avisar;
  · si no aparece, se antepone una línea que lo dice.
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.turn import _con_aviso_de_marca, _marca_pedida  # noqa: E402

PRODUCTO = {"producto": "CIPROTERONA+ETINILESTRADIOL DANI pill 35/2MG X 21 GRAG"}


def test_la_marca_se_extrae_del_mensaje():
    assert _marca_pedida("Busco acetato de ciproterona 0.035 marca ci farma ?") == "ci farma"
    assert _marca_pedida("tienen de la marca genven?") == "genven"
    assert _marca_pedida("es de laboratorio Calox") == "Calox"
    # Sin marca en el mensaje no hay nada que avisar.
    assert _marca_pedida("precio del omeprazol") == ""


def test_avisa_cuando_la_marca_pedida_no_esta():
    rt = SimpleNamespace(
        texto_cliente="Busco acetato de ciproterona 0.035 marca ci farma ?",
        last_products=[PRODUCTO],
    )
    salida = _con_aviso_de_marca("CIPROTERONA\n💊 1. DANI pill 35/2MG", rt)
    assert "CI FARMA" in salida
    assert "otro laboratorio" in salida
    assert salida.index("CI FARMA") < salida.index("CIPROTERONA\n")


def test_no_avisa_si_la_marca_pedida_es_la_que_hay():
    rt = SimpleNamespace(
        texto_cliente="tienen ciproterona marca dani", last_products=[PRODUCTO]
    )
    assert _con_aviso_de_marca("CIPROTERONA\n💊 1. DANI pill 35/2MG", rt) == (
        "CIPROTERONA\n💊 1. DANI pill 35/2MG"
    )


def test_no_avisa_sin_productos_mostrados():
    rt = SimpleNamespace(texto_cliente="marca ci farma", last_products=[])
    assert _con_aviso_de_marca("⚠️ No tengo eso.", rt) == "⚠️ No tengo eso."
