"""El prompt prohíbe indagar el motivo de la compra.

Caso real (providerId 36, 2026-11-29): ante la caja de Fenitoína que no está en catálogo, el
agente preguntó "¿es para un tratamiento de alguien de la casa o lo estás buscando para
llevarlo a otro lado?". El motivo de la compra no es asunto del negocio.

La respuesta correcta es: confirmar lo que vio (2) decir que no está (3) ofrecer UNA salida.
"""
import inspect
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import prompt  # noqa: E402


def test_el_prompt_prohibe_indagar_el_motivo():
    src = inspect.getsource(prompt)
    assert "INDAGUES PARA QUÉ O PARA QUIÉN ES EL MEDICAMENTO" in src
    assert "alguien de la casa" in src          # el ejemplo real que hay que evitar
    assert "llevarlo a otro lado" in src


def test_el_prompt_da_la_secuencia_correcta_para_un_faltante():
    src = inspect.getsource(prompt)
    assert "confirmar lo que entendiste" in src
    assert "no está en el catálogo" in src
    assert "encargo al equipo o auxiliar" in src
