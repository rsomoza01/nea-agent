"""«Ponte una oxitocina 20 unid intramuscular» + «por davor» (provider 36, 2026-12-11).

Transcripción real:

    cliente: Feliz dia
    cliente: Ponte una oxitocina 20 unid intramuscular
    cliente: Disponen de ese medicamento por davor
    agente : ⚠️ No disponibles en el catálogo: DAVOR
             DENCORUB / OVERSKIN
             ⚠️ No tengo UNID. De PONTE OXITOCINA 20 hay esto:
             💊 1. DENCORUB ICE 40GR GEL PONCE …

Tres defectos, ninguno en el catálogo (OXITOCINA 10 U.I/1 ML VITALIS está ahí):

1. «ponte» (imperativo de *poner*) entraba en el término de búsqueda y el catálogo lo
   resolvía por typo contra la marca PONCE de DENCORUB/OVERSKIN.
2. «unid» (unidades de dosis) entraba como señal y el cliente leía «No tengo UNID».
3. «por davor» (typo de «por favor») dejaba «davor» como medicamento agotado.
"""
from __future__ import annotations

import pytest

from app.relevancia import es_relevante, filtrar_relevantes, tokens_farmaco
from app.turn import (
    _extraer_termino_medicamento,
    _medicamentos_por_espacios,
    _sin_motivo,
    _termino_es_medicamento_plausible,
)

OXITOCINA = "Ponte una oxitocina 20 unid intramuscular"
DAVOR = "Disponen de ese medicamento por davor"

PONCE = [
    {"nombre": "DENCORUB ICE 40GR GEL PONCE", "precio": 3.48},
    {"nombre": "DENCORUB 40 GR.POM. PONCE", "precio": 4.0},
    {"nombre": "DENCORUB 40 GR GEL PONCE", "precio": 4.5},
    {"nombre": "OVERSKIN 2 EN 1 CHAMPU Y GEL DE BAÑO 280ML PONCE", "precio": 5.45},
]


class TestTerminoDeLaOxitocina:
    def test_ponte_y_unid_no_son_el_farmaco(self):
        assert _extraer_termino_medicamento(OXITOCINA) == "oxitocina 20"

    def test_sin_motivo_quita_ponte(self):
        assert "ponte" not in _sin_motivo(OXITOCINA).lower()

    def test_la_rafaga_deja_solo_oxitocina(self):
        assert _medicamentos_por_espacios(OXITOCINA) == ["oxitocina 20"]

    def test_el_termino_sigue_siendo_un_medicamento(self):
        termino = _extraer_termino_medicamento(OXITOCINA) or ""
        assert _termino_es_medicamento_plausible(termino) is True

    @pytest.mark.parametrize(
        "texto",
        [
            "Ponte una inyeccion de oxitocina 20 unid intramuscular",
            "coloca 2 ampollas de dexametasona",
            "ponle una ampolla de ketorolaco",
            "inyecta diclofenac 75 mg",
        ],
    )
    def test_el_verbo_de_aplicar_no_entra_en_el_termino(self, texto):
        termino = _extraer_termino_medicamento(texto) or ""
        for verbo in ("ponte", "coloca", "ponle", "inyecta"):
            assert verbo not in termino.split()

    def test_la_unidad_no_se_convierte_en_farmaco_faltante(self):
        """'unid' no puede ser un token de fármaco: el aviso «No tengo UNID» sale de ahí."""
        assert "unid" not in tokens_farmaco("oxitocina 20 unid")
        assert tokens_farmaco("oxitocina 20 unid") == ["oxitocina"]


class TestUnidNoValidaPonce:
    def test_ponte_no_trae_dencorub(self):
        """El typo de una edición sin parentesco (ponte→ponce) no valida la marca."""
        assert filtrar_relevantes("ponte", PONCE) == []

    def test_el_producto_que_si_esta_entra(self):
        ovi = [{"nombre": "OXITOCINA 10 U.I/1 ML VITALIS", "precio": 2.9}]
        assert filtrar_relevantes("oxitocina 20 unid", ovi) == ovi

    def test_la_busqueda_sucia_tampoco(self):
        ovi = [{"nombre": "OXITOCINA 10 U.I/1 ML VITALIS", "precio": 2.9}]
        assert filtrar_relevantes("oxitocina 20", ovi + PONCE) == ovi


class TestPorDavor:
    def test_davor_no_es_un_medicamento(self):
        assert _extraer_termino_medicamento(DAVOR) is None

    def test_sin_motivo_lo_quita(self):
        assert "davor" not in _sin_motivo(DAVOR).lower()

    @pytest.mark.parametrize(
        "texto",
        [
            "Disponen de ese medicamento por davor",
            "tienen ese medicamento porfis",
            "me confirma el precio por favor",
            "y el otro por fa",
        ],
    )
    def test_cortesia_con_typo_no_pide_un_farmaco(self, texto):
        assert _extraer_termino_medicamento(texto) is None


class TestNoRegresion:
    @pytest.mark.parametrize(
        "texto,esperado",
        [
            ("tienes atamel forte?", "atamel forte"),
            ("Precio de valsartan 80 hidroclorotiazida 12.5 y omeprazol",
             "valsartan 80 hidroclorotiazida 12.5 omeprazol"),
            ("bisoprolor 2,5 mg", "bisoprolor 2.5 mg"),
            ("tienes acido folico de 10 mg", "acido folico 10 mg"),
            ("Hola buenos dias tendra el medicamento Meropenen", "meropenen"),
            ("necesito insulina 10 ui", "insulina 10"),
        ],
    )
    def test_consultas_simples_siguen_igual(self, texto, esperado):
        assert _extraer_termino_medicamento(texto) == esperado

    @pytest.mark.parametrize(
        "termino,producto",
        [
            ("omeprasol", "OMEPRAZOL 20 MG X 30 CAP"),
            ("metmorfina", "METFORMINA 850 MG X 30 TAB"),
            ("clonacepan", "CLONAZEPAM 2 MG X 30 TAB"),
            ("solunoval", "SOLUNOVAR SOLUCION BUCAL X 1 FCO"),
            ("fexofenasina", "FEXOFENADINA 120 MG X 10 TAB"),
            ("lorsatan", "LOSARTAN POTASICO 50 MG"),
            ("budecor", "BUDECORT SOL P. INHAL 15ML"),
        ],
    )
    def test_los_typos_reales_siguen_encontrando(self, termino, producto):
        assert es_relevante(termino, producto) is True
