"""La forma pedida no se pierde en la segunda búsqueda del mismo medicamento.

Caso real (provider 36, 2026-12-26 17:13): «Diclofenac inyectable y precio» → el agente
contestó «te dejo el catálogo completo de diclofenaco» y listó 9 presentaciones (tabletas, gel,
crema, colirio) aunque la ampolla estaba. La línea del mensaje se marcaba como «usada» en la
primera búsqueda, así que la segunda («diclofenac» a secas) se quedaba sin forma pedida.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.tools import ToolRuntime, _aplicar_forma  # noqa: E402

TEXTOS = [
    {"producto": "DICLOFENAC POTASICO 50MG X10 TAB VO DROTAFARMA"},
    {"producto": "DICLOFENAC SODICO 75MG/3 ML IM-IV X1 AMP VITALIS"},
    {"producto": "DICLOFENAC GEL 1% 20 GR DROTAFARMA"},
    {"producto": "DICLOFENAC POTASICO DICLORET 1.8MG/ML X60ML OFTALMI"},
]


def test_solo_la_ampolla_cuando_piden_inyectable():
    filtrados, _aviso = _aplicar_forma(
        list(TEXTOS), "diclofenac", ("inyectable", "inyectable")
    )
    assert len(filtrados) == 1
    assert "AMP" in filtrados[0]["producto"]


def test_la_segunda_busqueda_del_mismo_termino_conserva_la_forma():
    rt = ToolRuntime.__new__(ToolRuntime)  # sin __init__: solo lo que usa el método
    rt.texto_cliente = "Buenas tardes, por favor disponen Diclofenac inyectable y precio"
    rt.lineas_forma_usadas = {}
    assert rt._forma_del_pedido("diclofenac") == ("inyectable", "inyectable")
    # la SEGUNDA vez (el modelo vuelve a buscar sin la forma) sigue siendo inyectable
    assert rt._forma_del_pedido("diclofenac") == ("inyectable", "inyectable")


def test_dos_medicamentos_en_lineas_distintas_conservan_su_forma():
    rt = ToolRuntime.__new__(ToolRuntime)
    rt.texto_cliente = "precio de la buscapina amp\ny de la buscapina grageas"
    rt.lineas_forma_usadas = {}
    assert rt._forma_del_pedido("buscapina") == ("inyectable", "inyectable")
    # la segunda búsqueda toma la OTRA línea (grageas), no reusa la primera
    assert rt._forma_del_pedido("buscapina")[0] != "inyectable"
