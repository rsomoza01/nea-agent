"""«Benutrex ampolla»: el pre-vuelo ofrecía multivitamínicos en tableta, no la ampolla.

Caso real (provider 36, 2026-12-26 18:12):

    cliente: «tendrá disponible Benutrex ampolla»
    IA: ⚠️ No tengo BENUTREX. Es VITAMINAS DEL COMPLEJO B:
        💊 PROVIM VITAMINAS Y MINERALES X30TAB · VITAMINAS PRENATALES 60TAB ·
           VITAMINAS Y MINERALES X60 CAPS · CENTAB-BETA VITAMINAS Y MINERALES X 30CAPS

El catálogo SÍ tiene complejo B en ampolla (NEUROMIX COMPLEJO B X3 AMP I.M, DECA LENTERMINA
COMPLEJO B + LIDOCAINA X3 AMP). Los cuatro de la respuesta solo compartían «vitaminas».
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.turn import _acotar_al_pa  # noqa: E402

PRODUCTOS = [
    {"producto": "PROVIM VITAMINAS Y MINERALES X30TAB  PLUSANDEX"},
    {"producto": "VITAMINAS PRENATALES 60TAB VO ETERNAL"},
    {"producto": "NEUROMIX COMPLEJO B X3 AMP I.M LETI"},
    {"producto": "DECA LENTERMINA COMPLEJO B + LIDOCAINA  X3 AMP I.M BIOTECH"},
    {"producto": "CENTAB-BETA VITAMINAS Y MINERALES X 30CAPS VO PHARMATECH"},
]


def test_el_pa_generico_no_deja_pasar_multivitaminicos():
    acotado = _acotar_al_pa(PRODUCTOS, "vitaminas del complejo b")
    assert len(acotado) == 2
    for p in acotado:
        assert "COMPLEJO B" in p["producto"]
    assert not any("MINERALES" in p["producto"] for p in acotado)


def test_si_no_hay_ninguno_que_case_no_se_vacia():
    """Mejor dejar la lista como vino que quedarse sin nada."""
    assert _acotar_al_pa(PRODUCTOS, "sacarosa") == PRODUCTOS


def test_el_filtro_por_palabra_especifica_del_pa():
    from app.tools import _palabras_especificas_del_pa

    assert _palabras_especificas_del_pa("vitaminas del complejo b") == ["complejo"]
    assert _palabras_especificas_del_pa("sacubitrilo valsartan") == ["sacubitrilo", "valsartan"]
    assert _palabras_especificas_del_pa("diclofenaco sodico") == ["diclofenaco"]


def test_la_muletilla_disponible_no_es_parte_del_nombre():
    """«tendrá disponible Benutrex ampolla» → el aviso decía «No tengo DISPONIBLE BENUTREX»."""
    from app.tools import _termino_para_mostrar, _termino_sin_forma

    for texto in ("disponible benutrex ampolla", "tendrá disponible Benutrex ampolla"):
        limpio = _termino_para_mostrar(_termino_sin_forma(texto) or texto).strip().upper()
        assert limpio == "BENUTREX", limpio


def test_el_encabezado_es_lo_que_comparten_los_titulos():
    from app.tools import _cabeza_comun_de_productos

    assert _cabeza_comun_de_productos([
        {"producto": "DECA LENTERMINA COMPLEJO B + LIDOCAINA  X3 AMP I.M BIOTECH"},
        {"producto": "NEUROMIX COMPLEJO B X3 AMP I.M LETI"},
    ]) == "COMPLEJO B"
    assert _cabeza_comun_de_productos([
        {"producto": "SACUBITRILO/VALSARTAN 24,3MG/25.7MGx30 TAB DISTRILAB"},
        {"producto": "SACUBITRILO/VALSARTAN 49MG/51MG X 30 TAB LETI"},
    ]) == "SACUBITRILO/VALSARTAN"
