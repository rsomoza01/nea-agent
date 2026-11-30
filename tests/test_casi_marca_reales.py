"""Batería de 12 casos reales: nombre mal escrito vs «no lo tengo».

Criterio de aceptación del plan: **0 casos** donde el cliente lee «No tengo X» y X existe
en el catálogo a distancia 1 (o 2, con el extremo de la palabra conservado).
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.turn import _lista_con_aviso, _sin_motivo  # noqa: E402
from app.typo_marca import alternativas_de_marca, casi_coincidencia  # noqa: E402


def P(nombre, precio, bs=None):
    return {"nombre": nombre, "producto": nombre, "precio": precio,
            "precioBs": bs if bs is not None else round(precio * 926.36, 2)}


BUDECORT = [P("BUDECORT SOL P. INHAL 15ML", 10.42, 9650.0)]
BUDECORT2 = BUDECORT + [P("BUDECORT GOTAS X 10 ML", 15.51, 14368.0)]


def respuesta(term: str, prods: list) -> str:
    return _lista_con_aviso(prods, term, "")


# 1
def test_budecor_confirma_sin_negar():
    texto = respuesta("budecor", BUDECORT2)
    assert "¿Escribías" in texto and "No tengo" not in texto
    assert texto.count("💊") == 2


# 2
def test_budecor_gotas_confirma_con_precio():
    texto = respuesta("budecor gotas", BUDECORT)
    assert "¿Escribías" in texto and "10,42" in texto


# 3
def test_budecort_correcto_sin_vecina_es_normal():
    assert casi_coincidencia("budecort", BUDECORT) is None
    texto = respuesta("budecort", BUDECORT)
    assert "¿Escribías" not in texto
    assert "BUDECORT SOL P. INHAL 15ML" in texto


# 4
def test_budecort_con_marca_vecina_desambigua():
    prods = BUDECORT + [P("BUDECORTE 200MG", 9.0)]
    r = casi_coincidencia("budecort", prods)
    assert r is not None and r["marca"] == "BUDECORTE" and r["existe_literal"] is True


# 5
def test_lozartan_confirma():
    prods = [P("LOSARTAN 50MG X 30 COMP", 4.5)]
    texto = respuesta("lozartan 50", prods)
    assert "¿Escribías" in texto and "LOSARTAN" in texto


# 6
def test_omeprasol_confirma():
    prods = [P("OMEPRAZOL 20MG X 30 CAPS", 3.2)]
    texto = respuesta("omeprasol 20", prods)
    assert "¿Escribías" in texto and "OMEPRAZOL" in texto


# 7
def test_vivacina_no_se_ofrece_otro_farmaco():
    prods = [P("VITAMINA C 500MG", 2.0)]
    assert casi_coincidencia("vivacina", prods) is None
    assert alternativas_de_marca("vivacina", prods) == []


# 8
def test_flebosmin_sin_stock_no_inventa():
    prods = [P("GULAPER 250 MG", 7.0)]
    assert casi_coincidencia("flebosmin 450", prods) is None


# 9
def test_utilizan_no_se_busca():
    assert "utilizan" not in _sin_motivo("En gotas que se utilizan para la nebulización")


# 10
def test_sirve_no_se_busca():
    assert "sirve" not in _sin_motivo("me sirve para la tos")


# 11
def test_inhalador_sobrevive_como_presentacion():
    assert "inhalador" in _sin_motivo("budecort inhalador")


# 12
def test_receta_ocr_con_typo_confirma_una_vez():
    # el OCR lee "BUDECOR 15ML SOL"; el camino de receta usa la misma lista con aviso
    texto = respuesta("BUDECOR 15ML SOL", BUDECORT)
    assert "¿Escribías" in texto
    assert texto.lower().count("confirma") == 0   # no se duplica la nota de la foto
    assert texto.count("?") <= 2
