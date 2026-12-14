"""Una receta NO se interpreta: cada línea es un medicamento que el cliente pide.

Caso de origen (provider 36, 2026-12-14): el cliente mandó la FOTO de una receta y el OCR
leyó ocho medicamentos —Fergonio, Omega 3, D3, Mionit, Acetaminofen, Polivitamínicos,
Frutacof, Biotalol—. La capa de comprensión vetó la búsqueda de «acetaminofen» con este
motivo:

    búsqueda NO autorizada por la capa: 'acetaminofen' (acto=otro, consulta=False):
    El cliente pide Omega 3, Biotalol y Plaquinol, no acetaminofén

y el cliente recibió «⚠️ No disponibles en el catálogo: MIONIT, ACETAMINOFEN,
POLIVITAMINICOS» — negando un medicamento que el catálogo tiene seis veces.

Reglas que se fijan aquí:
  · en un turno de RECETA (`runtime.en_receta`) la puerta F15 autoriza sin preguntar al
    modelo, porque no hay intención que interpretar;
  · fuera de una receta la puerta sigue siendo la puerta (no se relaja nada);
  · el plural se busca en singular: «polivitaminicos» → «polivitaminico».
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.tools import ToolRuntime, _singularizar  # noqa: E402


class LlmQueVeta:
    """Modelo que siempre dice «no es una consulta»: si se le llama, la búsqueda muere."""

    def __init__(self) -> None:
        self.llamadas = 0

    async def complete(self, messages, tools=None):  # noqa: ANN001, ARG002
        self.llamadas += 1
        return SimpleNamespace(
            content='{"acto":"otro","hay_consulta":false,"termino":null,'
            '"motivo":"El cliente no pide eso","confianza":0.9}'
        )

    # `entender_intencion` puede pedir json/estructura; se acepta cualquier forma.
    async def acomplete(self, *a, **k):  # pragma: no cover
        return await self.complete(None)


def runtime(llm, en_receta: bool) -> ToolRuntime:
    rt = object.__new__(ToolRuntime)
    rt._ctx = SimpleNamespace(llm=llm, settings=SimpleNamespace())  # noqa: SLF001
    rt.texto_cliente = "Receta: Fergonio, Omega 3, Mionit, Acetaminofen, Polivitamínicos"
    rt.intent_terminos_autorizados = set()
    rt.intent_rechazos = {}
    rt.intent_fuente = ""
    rt.intent_termino = ""
    rt.intent_hay_consulta = None
    rt.intent_autorizado = False
    rt.intent_acto = ""
    rt.intent_motivo = ""
    rt.intent_confianza = 0.0
    rt.en_receta = en_receta
    rt.last_product = None
    return rt


def test_en_una_receta_se_autoriza_sin_consultar_al_modelo():
    llm = LlmQueVeta()
    rt = runtime(llm, en_receta=True)
    veredicto = asyncio.run(rt._autorizar_busqueda("acetaminofen"))
    assert veredicto is None, "en una receta el término se autoriza"
    assert llm.llamadas == 0, "no se gasta una llamada al modelo para autorizar la receta"
    assert rt.intent_fuente == "receta"


def test_el_plural_se_busca_en_singular():
    assert _singularizar("polivitaminicos") == "polivitaminico"
    assert _singularizar("vitaminas c") == "vitamina c"
    # Lo que no es plural no se toca.
    assert _singularizar("omega 3") == "omega 3"
    assert _singularizar("caps") == "caps"
    assert _singularizar("acetaminofen") == "acetaminofen"
