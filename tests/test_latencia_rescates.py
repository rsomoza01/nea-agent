"""Latencia: el término limpio y el presupuesto de rescates por turno.

Medido en producción (provider 36, 2026-12-16 18:24, nueve medicamentos):

    t=3.4s buscar_medicamento {'nombre': 'nececito clorotrimazol 1 crema'}
    t=4.3s buscar_medicamento {'nombre': 'valeriana'}
    t=3.4s buscar_medicamento {'nombre': 'nececito clorotrimazol 1 crema'}   ← la misma, otra vez
    t=4.2s buscar_medicamento {'nombre': 'valeriana'}                        ← la misma, otra vez

Cada repetición eran 3-5 s contra el CRM porque la muletilla del modelo cambiaba la clave del
cache. Y los rescates de catálogo sumaban 39 s en un turno.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.tools import ToolRuntime, _clave_busqueda, _sin_muletillas_iniciales  # noqa: E402


def test_la_muletilla_del_modelo_no_cambia_el_termino():
    assert _sin_muletillas_iniciales("nececito clorotrimazol 1 crema") == "clorotrimazol 1 crema"
    assert _sin_muletillas_iniciales("por favor valeriana") == "valeriana"
    assert _sin_muletillas_iniciales("busco omeprazol 20") == "omeprazol 20"


def test_no_se_toca_un_nombre_que_empieza_con_la_palabra_de_verdad():
    # «gotas del carmen» es el producto, no una muletilla inicial.
    assert _sin_muletillas_iniciales("gotas del carmen") == "gotas del carmen"
    assert _sin_muletillas_iniciales("omeprazol") == "omeprazol"


def test_las_dos_variantes_comparten_clave_de_cache():
    assert _clave_busqueda(_sin_muletillas_iniciales("nececito clorotrimazol 1 crema")) == (
        _clave_busqueda("clorotrimazol 1 crema")
    )


def _rt() -> ToolRuntime:
    return ToolRuntime.__new__(ToolRuntime)


def test_el_presupuesto_de_rescates_se_agota(monkeypatch):
    rt = _rt()
    rt.tiempo_rescates = 0.0
    rt.medicamentos_del_turno = 1
    rt.deadline_medicamento = None
    monkeypatch.setenv("NEA_PRESUPUESTO_RESCATES_S", "12")
    assert rt._presupuesto_rescates_agotado() is False
    rt.tiempo_rescates = 12.5
    assert rt._presupuesto_rescates_agotado() is True
    # …y con el presupuesto agotado no se gastan rescates caros.
    assert rt._rescates_caros_permitidos() is False
