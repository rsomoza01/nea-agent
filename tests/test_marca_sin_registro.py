"""Marcas que el INHRR no trae: se resuelven con la tabla `marcas_pa`.

En el registro el `nombre` es la marca en unos productos (NEBLUM, ASPIRINA, LOSEC) y el genérico
en otros (LEVOTIROXINA SODICA 100 mcg TABLETAS). Medido el 2026-12-21: de 15 marcas conocidas, 5 no
aparecen por ningún prefijo — Eutirox, Amoxidal, Tapsin, Dolocordralan, Glucophage.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.turn import _resolver_registro  # noqa: E402


class _Crm:
    async def get_equivalente(self, provider_id, termino):
        return {"principioActivo": []}      # el registro no lo conoce


class _Store:
    def __init__(self, filas):
        self.filas = filas

    async def list_marcas_pa(self):
        return self.filas


def _ctx(filas):
    return SimpleNamespace(crm=_Crm(), store=_Store(filas))


def test_la_marca_sale_de_la_tabla_cuando_el_registro_no_la_tiene():
    datos = asyncio.run(
        _resolver_registro(_ctx([{"marca": "eutirox", "principio_activo": "levotiroxina"}]),
                           "36", "tienen eutirox de 100")
    )
    assert datos and datos[0]["pas"] == ["levotiroxina"]


def test_sin_marca_en_la_tabla_no_se_inventa_nada():
    datos = asyncio.run(_resolver_registro(_ctx([]), "36", "tienen eutirox de 100"))
    assert datos == []
