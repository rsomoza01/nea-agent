"""«¡Con gusto! 🙌 Si necesitas algo más, aquí estoy.» ante una CONSULTA real (provider 36).

Transcripción real (2026-12-12):

    cliente: Buenos días. ¿Tienen disponible Pramipexol de 1 mg? Estoy buscando este
             medicamento con urgencia Muchas gracias.
    agente : ¡Con gusto! 🙌 Si necesitas algo más, aquí estoy.

    cliente: Hola buenos días! Quisiera saber si tienen disponible:
             - Olmesartan 40 mg blister / - Hidroclorotiazida 12.5 mg (blister)
             — tanto por separado como juntos— / - Diosmina + Hespiridina
             - Omeprazol 20 mg blister / - Esomeprazol 40 mg blister
             De antemano gracias
    agente : ¡Con gusto! 🙌 Si necesitas algo más, aquí estoy.

Los dos mensajes ACABAN en «gracias», y `_CIERRE_DEL_LEAD` mira el final del mensaje: el
cierre puro se comía la consulta completa. El cliente pedía cinco medicamentos y recibía una
despedida.
"""
from __future__ import annotations

import pytest

from app.tools import _limpiar_termino_medicamento, _termino_es_medicamento_plausible
from app.turn import (
    _extraer_termino_medicamento,
    _lead_esta_cerrando,
    _medicamentos_enumerados,
    _pide_medicamento_en_el_texto,
)

CASO1 = (
    "Buenos días. ¿Tienen disponible Pramipexol de 1 mg? Estoy buscando este "
    "medicamento con urgencia Muchas gracias."
)
CASO2 = (
    "Hola buenos días!\nQuisiera saber si tienen disponible:\n"
    "- \u2060Olmesartan 40 mg blister \n- \u2060Hidroclorotiazida 12.5 mg (blister)\n"
    "— tanto por separado como juntos—\n- \u2060Diosmina + Hespiridina \n"
    "- \u2060Omeprazol 20 mg blister\n- \u2060Esomeprazol 40 mg blister\n"
    "De antemano gracias"
)


class TestLaCortesiaNoTapaLaConsulta:
    def test_pramipexol_con_gracias_no_es_un_cierre(self):
        assert _lead_esta_cerrando(CASO1) is False

    def test_la_lista_con_gracias_no_es_un_cierre(self):
        assert _lead_esta_cerrando(CASO2) is False

    def test_se_detecta_el_medicamento_detras_de_la_cortesia(self):
        assert _pide_medicamento_en_el_texto(CASO1) is True
        assert _pide_medicamento_en_el_texto(CASO2) is True

    @pytest.mark.parametrize(
        "texto",
        ["gracias", "ok gracias", "Muchas gracias!", "listo", "perfecto, gracias",
         "ok", "de nada", "Buenas tardes", "que tengas buen día"],
    )
    def test_los_cierres_reales_siguen_cerrando(self, texto):
        assert _lead_esta_cerrando(texto) is True

    @pytest.mark.parametrize(
        "texto",
        ["gracias, me puedes decir el precio del atamel?",
         "gracias! y tienen losartan 50 mg?",
         "buenas, precio de la metformina por favor"],
    )
    def test_consulta_con_cortesia_delante_tampoco_cierra(self, texto):
        assert _lead_esta_cerrando(texto) is False


class TestTerminoDeLaConsulta:
    def test_la_prisa_no_entra_en_el_termino(self):
        assert _extraer_termino_medicamento(CASO1) == "pramipexol 1 mg"

    def test_la_lista_no_produce_falsos_medicamentos(self):
        items = _medicamentos_enumerados(CASO2)
        assert items == [
            "olmesartan 40 mg",
            "hidroclorotiazida 12.5 mg",
            "diosmina hespiridina",
            "omeprazol 20 mg",
            "esomeprazol 40 mg",
        ]
        assert "tanto juntos" not in items

    @pytest.mark.parametrize("palabra", ["urgencia", "urgente", "prisa", "tanto juntos",
                                         "de antemano", "por separado", "juntos"])
    def test_la_prisa_y_el_modo_no_son_buscables(self, palabra):
        assert _limpiar_termino_medicamento(palabra) == ""
        assert _termino_es_medicamento_plausible(palabra) is False

    @pytest.mark.parametrize(
        "termino",
        ["pramipexol 1 mg", "olmesartan 40 mg", "losartan 50", "atamel forte",
         "acido folico 10 mg", "omeprazol 20 mg blister"],
    )
    def test_los_medicamentos_reales_siguen_siendo_plausibles(self, termino):
        assert _termino_es_medicamento_plausible(termino) is True


def test_un_codigo_de_vitamina_no_es_un_cierre():
    """«Amigos disponen de D3+K2 … me indica costo y presentación. De antemano gracias.»

    provider 36, 2026-12-19 15:40 → «¡Con gusto! 🙌 Si necesitas algo más, aquí estoy.»

    «D3+K2» es letra+número, así que no pasaba el filtro de medicamento plausible y el «gracias»
    final se comía la consulta.
    """
    from app.turn import _lead_esta_cerrando

    consulta = (
        "Hola. Buenas tardes \n\nAmigos disponen de D3+K2\nPor favor me indica costo y "
        "presentación.\n\nDe antemano gracias."
    )
    assert not _lead_esta_cerrando(consulta)
    assert not _lead_esta_cerrando("tienen omega 3? gracias")
    assert not _lead_esta_cerrando("precio de la vitamina b12, gracias")


def test_un_gracias_solo_sigue_siendo_cierre():
    from app.turn import _lead_esta_cerrando

    for texto in ("gracias", "ok gracias", "muchas gracias!", "perfecto, gracias",
                  "de antemano gracias"):
        assert _lead_esta_cerrando(texto), texto


def test_d3_mas_k2_encuentra_el_producto():
    """«VITAMINA D3 + K2 X 60 TAB» es lo que pide «D3+K2»: los CÓDIGOS son palabras."""
    from types import SimpleNamespace

    from app.turn import _palabras_de, _solo_lo_del_turno

    assert _palabras_de("disponen de D3+K2") == ["disponen", "de", "d3", "k2"]
    texto = "D3 K2\n💊 1. VITAMINA D3 + K2 X 60 TAB VO FITOSANA\n   $7,00  |  Bs 6.600,00"
    rt = SimpleNamespace(
        texto_cliente="Amigos disponen de D3+K2", last_term="d3 k2",
        last_products_term="d3 k2", last_ocr_term="", medicamentos_receta=[],
        alias_usado=None, pide_recomendacion=False,
    )
    assert "VITAMINA D3 + K2" in _solo_lo_del_turno(texto, rt)
