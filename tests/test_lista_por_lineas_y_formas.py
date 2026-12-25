"""Lista escrita a mano (un artículo por línea) y formas farmacéuticas abreviadas.

Pedido real (provider 36, 2026-12-25 16:33):

    Jabones:            Medicina:                    Alcohol absoluto
    Isorgan             Notolac subligual 30mg       Gasas
    Decomed             Supositorio Evigax           Betadine
                                                     Adhesivo

La respuesta anunció «⚠️ No disponibles: JABONES, MEDICINA, NOTOLAC SUBLIGUAL 30MG» y se comió
Isorgan, Alcohol absoluto y Gasas. Notolac SL 30 mg SÍ está en el catálogo.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.tools import _abreviar_formas_farmaceuticas  # noqa: E402
from app.turn import _terminos_por_lineas  # noqa: E402

PEDIDO = """Buenas tarde tienen disponible porf precio 

Jabones:
Isorgan
Decomed

Medicina:
Notolac subligual 30mg
Supositorio Evigax

Alcohol absoluto
Gasas
Betadine
Adhesivo"""


def test_la_lista_por_lineas_trae_los_ocho_articulos():
    terminos = _terminos_por_lineas(PEDIDO)
    assert len(terminos) == 8, terminos
    for esperado in ("isorgan", "decomed", "alcohol absoluto", "gasas", "betadine", "adhesivo"):
        assert esperado in terminos, esperado


def test_los_encabezados_de_categoria_no_son_articulos():
    terminos = _terminos_por_lineas(PEDIDO)
    for etiqueta in ("jabones", "medicina"):
        assert etiqueta not in terminos, etiqueta


def test_una_frase_no_es_una_lista():
    assert _terminos_por_lineas("Buenas tardes, tienen omeprazol de 20 mg?") == []


def test_la_forma_escrita_entera_se_prueba_abreviada():
    """El catálogo titula «KETOROLAC NOTOLAC SL 30MG»: «sublingual» no aparece, «SL» sí."""
    assert _abreviar_formas_farmaceuticas("notolac subligual 30mg") == "notolac sl 30mg"
    assert _abreviar_formas_farmaceuticas("ketorolac sublingual 30 mg") == "ketorolac sl 30 mg"
    assert _abreviar_formas_farmaceuticas("losartan 50 mg") == "losartan 50 mg"


def test_el_encabezado_corrige_el_typo_de_la_forma():
    """«NOTOLAC SUBLIGUAL 30MG» se le ofrecía bien, pero el encabezado repetía el typo."""
    from app.tools import _corregir_forma_farmaceutica

    assert _corregir_forma_farmaceutica("notolac subligual 30mg") == "notolac sublingual 30mg"
    # el plural NO es un typo: no se le come la ese
    assert _corregir_forma_farmaceutica("omeprazol capsulas 20 mg") == "omeprazol capsulas 20 mg"
    # los nombres de fármaco no se tocan
    for nombre in ("losartan 50 mg", "metformina 850", "insulina glargina", "sertralina 50 mg"):
        assert _corregir_forma_farmaceutica(nombre) == nombre
