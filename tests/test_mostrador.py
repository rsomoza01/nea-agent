"""Compra en el mostrador: elegir por PRECIO y decir que el local está cerrado.

Casos reales (providerId 36, 2026-11-29):
  10:26 "Si el de 4 dólares estoy aki afuera"
        → "⚠️ No tengo 4 DOLARES AKI AFUERA"   (contexto de compra tomado como fármaco)
  10:28 "Es un paquetito verde  no tengo la caja aki"
        → "⚠️ No tengo PAQUETITO VERDE AKI"
  10:31 "Estoy aki afuera la farmacia está cerrada"
        → "El horario es de 8:00 am a 6:00 pm, así que a esta hora debería estar abierta"
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import turn as T  # noqa: E402

OPS = [{"producto": "CANDESARTAN 16MG X30 TAB DISTRILAB", "precio": 4.00},
       {"producto": "CANDESARTAN 16MG X10 TAB ELTER", "precio": 4.40}]


def test_elegir_por_precio():
    assert T._opcion_por_precio("Si el de 4 dólares estoy aki afuera", OPS) == 1
    assert T._opcion_por_precio("el de 4,40", OPS) == 2
    assert T._opcion_por_precio("quiero el de por 4", OPS) == 1


def test_el_precio_no_se_confunde_con_cantidad_u_opcion():
    assert T._opcion_por_precio("quiero 2 cajas de la opción 1", OPS) is None
    assert T._opcion_por_precio("tienes candesartan?", OPS) is None
    assert T._opcion_por_precio("el de 4 dólares", []) is None


def test_el_contexto_de_compra_no_es_un_medicamento():
    for texto in (
        "Si el de 4 dólares estoy aki afuera",
        "Es un paquetito verde  no tengo la caja aki",
        "Retirar en farmacia estoy aki afuera de la farmacia",
    ):
        assert T._extraer_termino_medicamento(T._sin_motivo(texto)) is None, texto
        assert T._medicamentos_por_espacios(texto) == [], texto


def test_el_cliente_reportando_cerrado_se_detecta():
    for texto in (
        "Estoy aki afuera la farmacia está cerrada",
        "bueno gracias me voy esto está cerrado",
        "la farmacia no está abierta",
    ):
        assert T._RE_REPORTA_CERRADO.search(texto), texto


def test_una_consulta_normal_no_reporta_cierre():
    for texto in ("tienes candesartan?", "precio del gulaper", "quiero 2 cajas"):
        assert not T._RE_REPORTA_CERRADO.search(texto), texto
