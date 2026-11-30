"""Casi-coincidencia de marca: el cliente escribe «budecor» y el catálogo tiene BUDECORT.

Caso real (provider 33, 2026-11-28 12:36). El catálogo devolvió el producto (result=2) y el
agente igual respondió «No tengo BUDECOR».
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.typo_marca import alternativas_de_marca, casi_coincidencia  # noqa: E402

PRODS = [
    {"nombre": "BUDECORT SOL P. INHAL 15ML", "producto": "BUDECORT SOL P. INHAL 15ML",
     "precio": 10.42},
]


def test_budecor_es_typo_de_budecort():
    r = casi_coincidencia("budecor", PRODS)
    assert r is not None
    assert r["marca"] == "BUDECORT"
    assert r["distancia"] == 1


def test_el_nombre_correcto_sin_otra_marca_no_confirma():
    assert casi_coincidencia("budecort", PRODS) is None


def test_el_nombre_correcto_con_marca_vecina_si_confirma():
    # DECISIÓN: se confirma siempre que haya casi-coincidencia, aunque el término exista.
    prods = PRODS + [{"nombre": "BUDECORTE 200MG", "producto": "BUDECORTE 200MG"}]
    r = casi_coincidencia("budecort", prods)
    assert r is not None and r["existe_literal"] is True
    assert r["marca"] == "BUDECORTE"


def test_la_forma_no_estorba():
    # "budecor gotas": la marca es el primer token; la forma se evalúa aparte.
    r = casi_coincidencia("budecor gotas", PRODS)
    assert r is not None and r["marca"] == "BUDECORT"


def test_parecido_falso_no_pasa():
    prods = [{"nombre": "VITAMINA C 500MG", "producto": "VITAMINA C 500MG"}]
    assert casi_coincidencia("vivacina", prods) is None


def test_marca_corta_no_se_adivina():
    prods = [{"nombre": "IBUPROFENO 400MG", "producto": "IBUPROFENO 400MG"}]
    assert casi_coincidencia("ibu", prods) is None


def test_dos_presentaciones_ordenadas_por_precio():
    prods = [
        {"nombre": "BUDECORT INHALADOR 200MCG", "producto": "BUDECORT INHALADOR 200MCG",
         "precio": 12.88},
        {"nombre": "BUDECORT GOTAS X 10 ML", "producto": "BUDECORT GOTAS X 10 ML",
         "precio": 15.51},
    ]
    alts = alternativas_de_marca("budecor", prods)
    assert [a["precio"] for a in alts] == [12.88, 15.51]
    assert len(alts) == 2


def test_una_sola_presentacion():
    prods = [{"nombre": "BUDECORT GOTAS X 10 ML", "producto": "BUDECORT GOTAS X 10 ML",
              "precio": 15.51}]
    assert len(alternativas_de_marca("budecor", prods)) == 1


def test_no_mas_de_dos_presentaciones():
    prods = [
        {"nombre": f"BUDECORT PRES{i}", "producto": f"BUDECORT PRES{i}", "precio": 10 + i}
        for i in range(5)
    ]
    assert len(alternativas_de_marca("budecor", prods)) == 2
