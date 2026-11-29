"""Equivalente por principio activo desde el registro oficial (INHRR).

Caso de origen: la clienta pide «Fenitoína 100 mg, 50 tabletas». El catálogo del provider no
la tiene por ese nombre, pero sí puede tener la misma molécula, dosis y presentación con otra
marca. Antes el agente decía «no está» y perdía la venta (o peor: ofrecía una dosis distinta).

El CRM resuelve el principio activo en `medicamentos_inhrr` y cruza contra el catálogo
enriquecido. Reglas que NO se relajan:
  · dosis distinta → no es equivalente (diosmina 600 no sustituye a 500);
  · set de principios activos distinto → no es equivalente (FLEBOSMIN lleva diosmina +
    hesperidina; DIOSMINA sola no lo sustituye).
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.tools import ToolRuntime  # noqa: E402


class CrmEquivalente:
    def __init__(self, respuesta: dict | None = None, falla: bool = False) -> None:
        self.respuesta = respuesta or {}
        self.falla = falla
        self.llamadas: list[tuple[str, str]] = []

    async def get_equivalente(self, provider_id: str, termino: str, limit: int = 5) -> dict:
        self.llamadas.append((provider_id, termino))
        if self.falla:
            raise RuntimeError("crm caído")
        return self.respuesta


def runtime(crm) -> ToolRuntime:
    """Instancia mínima: solo lo que usa `_buscar_por_principio_activo`."""
    rt = object.__new__(ToolRuntime)
    rt._ctx = SimpleNamespace(crm=crm)          # noqa: SLF001 — doble mínimo del contexto
    rt._provider_id_val = "36"
    rt.equivalente_match = None
    rt.principio_activo_resuelto = []
    return rt


def test_normaliza_la_alternativa_al_contrato_interno():
    crm = CrmEquivalente(
        {
            "principioActivo": ["fenitoina"],
            "alternativas": [
                {
                    "id": "36_999",
                    "nombre": "EPAMIN 100MG X 50 TAB",
                    "precio": 12.5,
                    "precioBs": 11575.0,
                    "principiosActivos": ["fenitoina"],
                    "dosis": "100 mg",
                    "forma": "tableta",
                    "match": "exacto",
                }
            ],
        }
    )
    rt = runtime(crm)
    salida = asyncio.run(rt._buscar_por_principio_activo("fentioina 100 mg tabletas"))

    assert len(salida) == 1
    p = salida[0]
    assert p["producto"] == "EPAMIN 100MG X 50 TAB"
    assert p["productId"] == "36_999"
    assert p["precio"] == 12.5
    assert p["match"] == "exacto"
    assert rt.equivalente_match == "exacto"
    assert rt.principio_activo_resuelto == ["fenitoina"]


def test_sin_alternativas_no_inventa():
    rt = runtime(CrmEquivalente({"principioActivo": [], "alternativas": []}))
    assert asyncio.run(rt._buscar_por_principio_activo("paquetito verde")) == []


def test_crm_caido_no_rompe_el_turno():
    rt = runtime(CrmEquivalente(falla=True))
    assert asyncio.run(rt._buscar_por_principio_activo("fenitoina")) == []


def test_propaga_la_forma_distinta():
    crm = CrmEquivalente(
        {
            "principioActivo": ["carboximetilcisteina"],
            "alternativas": [
                {
                    "id": "36_1",
                    "nombre": "GULAPER 250 MG X 120 ML JBE",
                    "precio": 7.0,
                    "precioBs": 6481.0,
                    "principiosActivos": ["carboximetilcisteina"],
                    "dosis": "250 mg",
                    "forma": "jarabe",
                    "match": "forma_distinta",
                }
            ],
        }
    )
    rt = runtime(crm)
    salida = asyncio.run(rt._buscar_por_principio_activo("loganil 250 tabletas"))
    assert salida[0]["match"] == "forma_distinta"
    assert salida[0]["forma"] == "jarabe"


def test_consulta_al_provider_del_tenant():
    crm = CrmEquivalente({"alternativas": []})
    rt = runtime(crm)
    asyncio.run(rt._buscar_por_principio_activo("diosmina 500"))
    assert crm.llamadas == [("36", "diosmina 500")]
