"""«blandas» no es un medicamento y «ningún omega» no es el nombre de nada.

provider 36, 2026-12-29: la caja de Omexil Ultra Omega 3 (60 cápsulas blandas) terminó cotizando
cinco cápsulas blandas de otra cosa (DEROVIT, CALCITROL, ANGIOFLUX) bajo el encabezado «BLANDAS»,
y al preguntar «¿No tienen ningún omega?» el agente contestó «No tengo NINGÚN OMEGA?» cuando el
catálogo SÍ tiene OMEGA 3,6,9 1000 MG X 60CAPS HERBAPLANT.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.tools import (  # noqa: E402
    _limpiar_termino_medicamento,
    _termino_es_medicamento_plausible,
)


def test_blandas_no_es_un_termino_de_medicamento():
    assert _termino_es_medicamento_plausible("blandas") is False
    assert _termino_es_medicamento_plausible("capsulas blandas") is False


def test_ningun_no_forma_parte_del_nombre():
    assert _limpiar_termino_medicamento("No tienen ningún omega?") == "omega"
    assert _termino_es_medicamento_plausible("omega") is True
    assert _limpiar_termino_medicamento("ningun omega") == "omega"


def test_la_cadena_del_titulo_no_es_una_dosis():
    """«omega 3» contra OMEGA 3,6,9 1000 MG: el 3 está en la cadena, no es una dosis."""
    from app.turn import _aviso_dosis_agotada

    omega = [{"producto": "OMEGA 3,6,9 1000  MG X 60CAPS HERBAPLANT"}]
    assert _aviso_dosis_agotada(omega, "3") == ""

    # ...pero un decimal del título SIGUE siendo una concentración que puede faltar
    bisop = [{"producto": f"BISOPROLOL {d} MG X 30 TAB"} for d in ("1.25", "2.5", "5")]
    assert _aviso_dosis_agotada(bisop, "2").startswith("⚠️ No tengo de 2 mg")


def test_la_forma_que_se_ofrece_es_la_que_se_va_a_listar():
    """«Lo tengo en: crema, gel… ¿Te sirve en crema?» y la lista eran tabletas y una ampolla
    (provider 36, 2026-12-29 17:53): la forma ofrecida tiene que ser la del primer producto."""
    from app.tools import _aviso_forma

    solo_tabletas = [
        {"producto": "DICLOFENAC POTASICO 50MG X10 TAB VO DROTAFARMA"},
        {"producto": "DICLOFENAC SODICO 75MG/3 ML IM-IV X1 AMP VITALIS"},
    ]
    aviso = _aviso_forma(solo_tabletas, "diclofenac granulado", "granulado")
    assert "¿Te sirve en tabletas?" in aviso, aviso

    con_crema = [
        {"producto": "DICLOFENAC SOD CAMPAL 50GR CREMA MEYER"},
        {"producto": "DICLOFENAC POTASICO 50MG X10 TAB VO DROTAFARMA"},
    ]
    assert "¿Te sirve en crema?" in _aviso_forma(con_crema, "diclofenac granulado", "granulado")


def test_igual_no_es_parte_del_nombre():
    """«Es granulada esa Diclofenac es igual?» → «⚠️ No tengo DICLOFENAC IGUAL en polvo»."""
    assert _limpiar_termino_medicamento("DICLOFENAC IGUAL") == "diclofenac"
    assert _limpiar_termino_medicamento("es granulada esa diclofenac es igual") == (
        "granulada diclofenac"
    )
    # la forma pedida sigue en el término
    assert _limpiar_termino_medicamento("diclofenac granulado") == "diclofenac granulado"


def test_una_pregunta_de_seguimiento_no_manda_a_elegir_el_numero():
    """«Es granulada esa Diclofenac es igual?» recibía «Respóndeme el número de la opción»
    cuando ya tenía la lista delante (provider 36, 2026-12-29 17:53)."""
    from app.turn import _es_pregunta_del_cliente, _resumen_de_opciones_por_forma

    class R:
        last_options = [
            {"producto": "DICLOFENAC POTASICO 50MG X10 TAB VO DROTAFARMA"},
            {"producto": "DICLOFENAC SODICO 75MG/3 ML IM-IV X1 AMP VITALIS"},
            {"producto": "DICLOFENAC SOD CAMPAL 50GR CREMA MEYER"},
        ]
        opciones_frescas = True
        last_term = "diclofenac"

    resumen = _resumen_de_opciones_por_forma(R())
    assert resumen.startswith("De DICLOFENAC tengo: tabletas (1)"), resumen
    assert "inyectable (2)" in resumen and "crema (3)" in resumen
    assert _es_pregunta_del_cliente("Es granulada esa Diclofenac es igual?") is True
    # elegir no es preguntar
    assert _es_pregunta_del_cliente("quiero 2 cajas de la opcion 3") is False
    assert _es_pregunta_del_cliente("3") is False


def test_el_color_y_el_trae_no_son_medicamentos():
    """«la que trae 10 pastillas» y «caja blanca con verde» daban
    «⚠️ No disponibles en el catálogo: TRAE, BLANCA» (provider 36, 2026-12-30 18:57)."""
    assert _limpiar_termino_medicamento("cripsomet 50/500mg caja blanca con verde") == (
        "cripsomet 50/500 mg"
    )
    assert _limpiar_termino_medicamento("la que trae 10 pastillas") == ""
    assert _limpiar_termino_medicamento("caja blanca con verde") == ""
    # el nombre que SÍ lleva color en el catálogo conserva su sustantivo
    assert _limpiar_termino_medicamento("pericraneal verde 21g") == "pericraneal 21g"


def test_el_resumen_de_opciones_dice_cual_y_cuanto():
    """Con UNA opción el anti-repetición ya no manda a «respóndeme el número de la opción»."""
    from app.turn import _precio_ve, _resumen_de_opciones_por_forma

    assert _precio_ve(22.7) == "$22,70"
    assert _precio_ve(1234.5) == "$1.234,50"

    class R:
        last_term = "crisomet"
        opciones_frescas = True
        last_options = [
            {"producto": "SITAGLIPTINA+METF CRISOMET 50MG/850 MG X 30 TAB FARMA", "precio": 22.7}
        ]

    texto = _resumen_de_opciones_por_forma(R())
    assert "CRISOMET" in texto and "$22,70" in texto and "¿Te lo aparto?" in texto
