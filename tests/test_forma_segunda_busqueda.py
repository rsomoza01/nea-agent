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


def test_el_termino_y_la_linea_pueden_escribirse_distinto():
    """El cliente escribe «Diclofenac» y el modelo busca «diclofenaco»: misma palabra.

    Con `in` a secas no casaban, la forma pedida se perdía y la lista salía con las nueve
    presentaciones (Famifarma, 2026-12-26 21:52).
    """
    rt = ToolRuntime.__new__(ToolRuntime)
    rt.texto_cliente = "Buenas tardes, por favor disponen Diclofenac inyectable y precio"
    rt.lineas_forma_usadas = {}
    assert rt._forma_del_pedido("diclofenaco") == ("inyectable", "inyectable")


def test_la_red_de_seguridad_recorta_la_lista_a_la_forma_pedida():
    from app.turn import _acotar_lista_a_la_forma

    texto = (
        "Sí, tengo diclofenaco inyectable 👇\n\nDICLOFENACO\n"
        "💊 1. DICLOFENAC POTASICO 50MG X10 TAB VO DROTAFARMA\n   $0,40  |  Bs 379,69\n"
        "💊 2. DICLOFENAC SODICO 75MG/3 ML IM-IV X1 AMP VITALIS\n   $0,90  |  Bs 854,30\n"
        "💊 3. DICLOFENAC GEL 1% 20 GR DROTAFARMA\n   $2,02  |  Bs 1.913,89\n"
        "💊 4. DICLOFENAC SOD CAMPAL 50GR CREMA MEYER\n   $13,11  |  Bs 12.440,31\n\n"
        "👉 Para agregar al carrito: quiero X cajas de la opción Z"
    )
    recortado = _acotar_lista_a_la_forma(texto, "inyectable")
    assert recortado.count("💊") == 1
    assert "AMP" in recortado
    assert "TAB" not in recortado and "GEL" not in recortado and "CREMA" not in recortado
    # el precio de la opción que se fue tampoco queda
    assert "379,69" not in recortado and "854,30" in recortado
