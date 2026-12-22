"""Una lista de 4+ medicamentos la responde el código, con un encabezado por medicamento.

provider 36, 2026-12-22: nueve medicamentos + `MAX_TOOL_ROUNDS` agotadas → 34 opciones seguidas bajo
un solo encabezado; con rondas de más, el modelo devolvió texto vacío y el turno acabó en silencio.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.turn import _respuesta_de_lista_larga  # noqa: E402

CATALOGO = {
    "losartan 50 mg": [{"producto": "LOSARTAN 50 mg x 30 tabletas", "precio": 2.0,
                        "precioBs": 100.0, "disponible": True}],
    "metformina 850 mg": [{"producto": "METFORMINA 850 mg x 30 tabletas", "precio": 2.1,
                           "precioBs": 70.0, "disponible": True}],
    "amoxicilina 500 mg": [{"producto": "AMOXICILINA 500 mg x 21 cápsulas", "precio": 3.0,
                            "precioBs": 100.0, "disponible": True}],
}


class _Runtime:
    def __init__(self):
        self.last_products: list[dict] = []
        self.buscados: list[str] = []

    async def execute(self, nombre_tool, args):
        term = args["nombre"]
        self.buscados.append(term)
        self.last_products = list(CATALOGO.get(term, []))
        return {"ok": True}


def test_cada_medicamento_sale_en_su_grupo():
    rt = _Runtime()
    texto = asyncio.run(
        _respuesta_de_lista_larga(
            SimpleNamespace(), rt,
            ["losartan 50 mg", "metformina 850 mg", "amoxicilina 500 mg", "sedival"],
        )
    )
    assert texto.count("💊") == 3
    for esperado in ("LOSARTAN", "METFORMINA", "AMOXICILINA"):
        assert esperado in texto, esperado
    # El que no está se declara, no se inventa.
    assert "SEDIVAL" in texto
    assert rt.buscados == ["losartan 50 mg", "metformina 850 mg", "amoxicilina 500 mg", "sedival"]


def test_sin_ninguna_opcion_no_compone_nada():
    class _Vacio(_Runtime):
        async def execute(self, nombre_tool, args):
            self.last_products = []
            return {"ok": True}

    assert asyncio.run(
        _respuesta_de_lista_larga(SimpleNamespace(), _Vacio(), ["a 1 mg", "b 2 mg"])
    ) == ""


def test_la_letra_de_la_vitamina_delante_de_una_dosis_se_conserva():
    """«farma d 2000 ui» se reducía a «farma» (laboratorio) y el FARMA D3 salía no disponible."""
    from app.tools import _limpiar_termino_medicamento

    assert _limpiar_termino_medicamento("farma d 2000 UI") == "farma d 2000 ui"
    assert _limpiar_termino_medicamento("vitamina d 2000 ui") == "vitamina d 2000 ui"
