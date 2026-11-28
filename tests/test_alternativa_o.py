"""«inflapred o biopred» son DOS productos; «tendrán» y «costó» no son el medicamento.

Caso real (providerId 33, 2026-11-28 09:48):
    cliente: "Buenos días! Saludos por favor tendrán disponible inflapred o biopred?
              Y su costó? Gracias"
    agente : "No tengo información confirmada sobre ese medicamento… ¿Cuál es el
              medicamento que buscas?"

Causas: «o» no era separador de alternativas (el término salía "saludos inflapred
biopred"), y «saludos», «tendrán», «costó» y «gracias» no estaban en el vocabulario de
motivo/cortesía.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import turn as T  # noqa: E402

CONSULTA = ("Buenos días! Saludos por favor tendrán disponible inflapred o biopred? "
            "Y su costó? Gracias")


def test_la_alternativa_con_o_da_dos_medicamentos():
    assert T._medicamentos_enumerados(CONSULTA) == ["inflapred", "biopred"]
    assert T._medicamentos_por_espacios(CONSULTA) == ["inflapred", "biopred"]


def test_la_cortesia_no_entra_al_termino():
    limpio = T._sin_motivo(CONSULTA).lower()
    for palabra in ("saludos", "tendran", "costó", "gracias"):
        assert palabra not in limpio, palabra
    assert "inflapred" in limpio and "biopred" in limpio


def test_controles_de_la_o():
    assert T._medicamentos_enumerados("tienes losartan o valsartan") == ["losartan", "valsartan"]
    assert T._medicamentos_enumerados("vitamina c o vitamina d") == ["vitamina c", "vitamina d"]


def test_una_consulta_simple_sigue_siendo_simple():
    assert T._medicamentos_enumerados("busco candesartan 16 mg") == []
    assert T._extraer_termino_medicamento(T._sin_motivo("tienes atamel forte?")) == "atamel forte"
