"""«SEDIVAL» está en el inventario y el agente respondió que no (provider 36, 2026-12-12).

Transcripción real:

    cliente: Buenos días amiga María, ustedes tendrán SEDIVAL tabletas  avísame si tienen Gracias
    agente : De ustedes sedival avisame no tengo en el catálogo ahora mismo 😕

SEDIVAL X 30 TAB. ($10) SÍ está en el catálogo del provider 36 y `q=sedival` lo devuelve.
El fallo era el TÉRMINO: «maria ustedes sedival tabletas avisame». Con 'maria', 'ustedes' y
'avisame' dentro, el motor exige todos los tokens (0 resultados) y el filtro de relevancia
descarta el producto por no compartir señal con esas palabras.

Además: `_extraer_termino_medicamento` derivaba su lista de exclusión del patrón con
`re.findall`, que con `av[ií]same` solo recupera pedazos ('av', 'i', 'same'), así que las
palabras escritas con clase de caracteres nunca se filtraban.
"""
from __future__ import annotations

import pytest

from app.relevancia import filtrar_relevantes
from app.turn import (
    _es_palabra_del_motivo,
    _extraer_termino_medicamento,
    _medicamentos_enumerados,
    _medicamentos_por_espacios,
    _parsear_medicamentos_receta,
    _sin_motivo,
    _sin_nombre_de_persona,
    _termino_es_medicamento_plausible,
)

MENSAJE = (
    "Buenos días amiga María, ustedes tendrán SEDIVAL tabletas  avísame si tienen Gracias"
)
SEDIVAL = [{"nombre": "SEDIVAL X 30 TAB.", "precio": 10}]


class TestTerminoDelCaso:
    def test_el_nombre_de_la_persona_sale_del_termino(self):
        assert _sin_nombre_de_persona(MENSAJE).startswith("ustedes tendrán SEDIVAL")

    def test_el_termino_es_el_medicamento(self):
        assert _extraer_termino_medicamento(MENSAJE) == "sedival tabletas"

    def test_el_termino_sigue_siendo_plausible(self):
        termino = _extraer_termino_medicamento(MENSAJE) or ""
        assert _termino_es_medicamento_plausible(termino) is True

    def test_ningun_camino_presenta_a_maria_como_medicamento(self):
        assert "maria" not in _sin_motivo(MENSAJE).lower()
        assert _medicamentos_enumerados(MENSAJE) == []
        assert _medicamentos_por_espacios(MENSAJE) == ["sedival"]
        assert _parsear_medicamentos_receta(MENSAJE) == ["sedival tabletas"]

    def test_el_producto_sobrevive_al_filtro_de_relevancia(self):
        termino = _extraer_termino_medicamento(MENSAJE) or ""
        assert filtrar_relevantes(termino, SEDIVAL) == SEDIVAL


class TestVocabularioConClases:
    @pytest.mark.parametrize(
        "palabra",
        ["avisame", "avísame", "ustedes", "aqui", "aquí", "aca", "acá", "dolares",
         "dólares", "cerrada", "amiga", "amigos"],
    )
    def test_las_palabras_con_clase_de_caracteres_se_filtran(self, palabra):
        """`re.findall` sobre el patrón no reconstruye 'av[ií]same': se pregunta al patrón."""
        assert _es_palabra_del_motivo(palabra) is True

    @pytest.mark.parametrize(
        "palabra",
        ["sedival", "losartan", "pramipexol", "tabletas", "metileno", "omeprazol"],
    )
    def test_los_farmacos_no_son_vocabulario_del_motivo(self, palabra):
        assert _es_palabra_del_motivo(palabra) is False


class TestNoRegresion:
    @pytest.mark.parametrize(
        "texto,esperado",
        [
            ("tienes atamel forte?", "atamel forte"),
            ("Precio de valsartan 80 hidroclorotiazida 12.5 y omeprazol",
             "valsartan 80 hidroclorotiazida 12.5 omeprazol"),
            ("bisoprolor 2,5 mg", "bisoprolor 2.5 mg"),
            ("Hola buenos dias tendra el medicamento Meropenen", "meropenen"),
            ("Buenas tardes, brasartan ctdn 160-12,5", "brasartan ctdn 12.5"),
            ("Ponte una oxitocina 20 unid intramuscular", "oxitocina 20"),
        ],
    )
    def test_consultas_simples_siguen_igual(self, texto, esperado):
        assert _extraer_termino_medicamento(texto) == esperado

    @pytest.mark.parametrize(
        "texto",
        ["Atamel, ibuprofeno y loratadina", "atamel, ibuprofeno", "esoz, leprit y evigax"],
    )
    def test_una_lista_no_pierde_su_primer_medicamento(self, texto):
        """La regla del nombre exige SALUDO/APELATIVO antes y COMA después."""
        primero = _medicamentos_por_espacios(texto)[0]
        assert primero.split()[0] in {"atamel", "esoz"}

    def test_el_vocativo_sin_saludo_sigue_funcionando(self):
        assert _extraer_termino_medicamento(
            "Robi, me puedes dar el precio del beprospem"
        ) == "robi del beprospem"
