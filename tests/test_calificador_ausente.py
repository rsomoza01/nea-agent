"""Lo que falta del NOMBRE no se sustituye por otro producto que comparte una palabra.

Caso de origen (provider 36, 2026-12-14):

    «Buenas tardes tendrá aceite de romero para el crecimiento del cabello?»
    ⚠️ No tengo ACEITE DE ROMERO. De ACEITE tengo:
    💊 1. ACEITE CREMOSO CHICCO PARA BEBE
    💊 2. OZONEPIU ACEITE OZONIZADO
    💊 3. ACEITE DE COCO

El cliente busca romero (o algo para el cabello) y recibe tres aceites que no tienen nada que
ver. Y en el turno siguiente, «aceite para hacer crecer el cabello», el propósito se buscaba
como producto: el corrector convertía «cabello» en «caballero» y la respuesta decía
«⚠️ No disponibles en el catálogo: CRECER CABELLO».

Reglas:
  · si falta una palabra del NOMBRE, el medicamento no está y NO se lista nada;
  · el «para …» de un propósito no forma parte del término y tampoco es un medicamento;
  · «<base genérica> para <propósito>» sin producto que lo cubra → no se listan productos
    cualesquiera de esa base.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.tools import (  # noqa: E402
    ToolRuntime,
    _faltan_del_nombre,
    _nucleo_ausente,
    _sin_proposito,
)
from app.turn import _es_fragmento_de_proposito  # noqa: E402

ACEITES = [
    {"id": "1", "nombre": "ACEITE CREMOSO CHICCO PARA BEBE 100CM", "precio": 3.48},
    {"id": "2", "nombre": "OZONEPIU ACEITE OZONIZADO 60 CC USO TOPICO", "precio": 15.43},
    {"id": "3", "nombre": "ACEITE DE COCO X90SOF GEL", "precio": 30.0},
]


class CrmAceites:
    def __init__(self) -> None:
        self.buscados: list[str] = []

    async def get_products(self, provider_id: str, q: str = "", limit: int = 20) -> dict:
        self.buscados.append(q)
        return {"products": list(ACEITES), "provider": "farmacia de prueba"}

    async def get_equivalente(self, provider_id: str, termino: str, limit: int = 5) -> dict:
        return {"alternativas": [], "total": 0, "principioActivo": []}


def runtime() -> ToolRuntime:
    """Runtime REAL (no un doble): `_buscar_catalogo` toca mucho estado del turno."""
    class Store:
        async def cart_clear(self, *_a, **_k):
            return None

        async def log_med_query(self, *_a, **_k):
            return None

        async def cart_items(self, *_a, **_k):
            return []

    ctx = SimpleNamespace(
        crm=CrmAceites(), settings=SimpleNamespace(), llm=None, store=Store()
    )
    conv = SimpleNamespace(
        id="cv_test", cart_closed=False, cart_items=[], cart_summary_shown=False
    )
    rt = ToolRuntime(ctx, conv, "cv_test", None, "36")  # type: ignore[arg-type]
    rt.texto_cliente = "tendrá aceite de romero para el crecimiento del cabello"
    rt.mensajes_turno = []
    # En una receta/lista la capa no veta: aquí sirve para no depender de un modelo.
    rt.en_receta = True
    return rt


def test_la_palabra_que_falta_decide_si_es_otro_producto():
    """«romero» falta del NOMBRE → el medicamento no está, no se lista otro aceite."""
    assert _faltan_del_nombre(["romero"]) == ["romero"]
    # Una variante comercial o una forma sí se pueden ofrecer con el fármaco base.
    assert _faltan_del_nombre(["forte"]) == []
    assert _faltan_del_nombre(["b12"]) == []
    assert _faltan_del_nombre(["tabletas"]) == []
    # Una cifra no es una palabra del nombre.
    assert _faltan_del_nombre(["500"]) == []


def test_el_proposito_sobrevive_a_la_extraccion_del_termino():
    """El adaptador quita el propósito y el motor no lo borra al recibir el término ya limpio."""
    rt = runtime()
    rt.texto_cliente = "aceite para hacer crecer el cabello"
    asyncio.run(rt._buscar_catalogo({"nombre": "aceite para hacer crecer el cabello"}))
    assert rt.proposito_pedido == "para hacer crecer el cabello", rt.proposito_pedido


def test_el_proposito_no_entra_al_termino():
    assert _sin_proposito("aceite de romero para el crecimiento del cabello") == (
        "aceite de romero",
        "para el crecimiento del cabello",
    )
    assert _sin_proposito("aceite para hacer crecer el cabello") == (
        "aceite",
        "para hacer crecer el cabello",
    )
    # Un «para» que SÍ es parte del producto se respeta.
    assert _sin_proposito("crema para pezones") == ("crema para pezones", "")
    assert _sin_proposito("jeringa para insulina") == ("jeringa para insulina", "")


def test_el_proposito_no_es_un_medicamento():
    assert _es_fragmento_de_proposito("crecer cabello") is True
    assert _es_fragmento_de_proposito("cabello") is True
    assert _es_fragmento_de_proposito("aceite") is False
    assert _es_fragmento_de_proposito("omeprazol") is False


def test_el_nucleo_ausente_es_la_palabra_que_califica():
    assert _nucleo_ausente("aceite romero", ACEITES) == "romero"
    assert _nucleo_ausente("aceite coco", ACEITES) is None



