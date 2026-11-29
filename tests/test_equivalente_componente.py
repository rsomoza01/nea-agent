"""Equivalente por componente: resolver el principio activo en el catálogo del INHRR.

Caso real (providerId 36, 2026-11-28 09:54): "ASI LOGANIL PERO, MISMOS COMPONENTES
PREFERIBLEMENTE 100ML". La farmacia no tiene LOGANIL; el INHRR dice que es
"S- CARBOXIMETILCISTEINA" y con eso se busca el equivalente en el catálogo del tenant.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import turn as T  # noqa: E402


def test_detecta_la_peticion_de_equivalente():
    for texto in (
        "ASI LOGANIL PERO, MISMOS COMPONENTES PREFERIBLEMENTE 100ML",
        "algo que tenga los mismos componentes",
        "lo mismo pero de 100 ml",
        "quiero un equivalente",
        "tienes algo similar?",
    ):
        assert T._pide_equivalente(texto), texto


def test_una_consulta_normal_no_pide_equivalente():
    for texto in ("tienes loganil?", "precio del gulaper", "busco carboximetilcisteina"):
        assert not T._pide_equivalente(texto), texto


def test_el_principio_activo_se_pela_para_buscar():
    # El INHRR guarda la sal delante; el catálogo del tenant usa el nombre pelado.
    assert T._principio_activo_buscable("S- CARBOXIMETILCISTEINA") == "CARBOXIMETILCISTEINA"
    assert T._principio_activo_buscable("CLORHIDRATO DE METFORMINA") == "METFORMINA"
    assert T._principio_activo_buscable("CARBOXIMETILCISTEINA") == "CARBOXIMETILCISTEINA"


def test_las_combinaciones_usan_el_primer_componente():
    assert T._principio_activo_buscable("LORATADINA - PSEUDOEFEDRINA") == "LORATADINA"


def test_el_nombre_sin_dosis():
    assert T._nombre_sin_dosis("loganil 100ml") == "loganil"
    assert T._nombre_sin_dosis("loganil") == "loganil"
