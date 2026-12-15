"""El permiso de receta vale SOLO para los medicamentos de la receta.

Caso de origen (provider 36, 2026-12-15). Al cliente que pidió cinco medicamentos con viñetas
le llegó, encabezando la respuesta:

    ⚠️ No tengo ELECTRICO.
    ¿Escribías *ELECTRODO*? Tengo:
    💊 1. ELECTRODO ADULTO VENSALUD

El modelo había hecho una búsqueda suelta dentro del mismo turno. La causa: al marcar el turno
como receta (`runtime.en_receta`) la puerta de autorización aprobaba CUALQUIER término, así que
la ocurrencia del modelo buscaba en el catálogo y su resultado entraba en la respuesta.

Regla: en una receta se autorizan los medicamentos extraídos de ella (y lo que aparezca en el
mensaje del cliente), no cualquier término.
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.tools import _termino_es_de_la_receta  # noqa: E402

RECETA = """Buenos días. Precio de
●Crisomet 50/500
●Glimepiride 4mg
●Empaglifozina 25mg"""


def rt():
    return SimpleNamespace(
        medicamentos_receta=["crisomet 50/500", "glimepiride 4mg", "empaglifozina 25mg"],
        texto_cliente=RECETA,
    )


def test_los_medicamentos_de_la_receta_se_autorizan():
    r = rt()
    assert _termino_es_de_la_receta(r, "crisomet 50/500") is True
    # El modelo suele buscar el fármaco sin la dosis: sigue siendo de la receta.
    assert _termino_es_de_la_receta(r, "glimepiride") is True
    assert _termino_es_de_la_receta(r, "empaglifozina") is True


def test_las_ocurrencias_del_modelo_no_se_autorizan():
    r = rt()
    for basura in ("electrico", "electrodo", "omeprazol", "venda", "sirvieron"):
        assert _termino_es_de_la_receta(r, basura) is False, basura


def test_una_receta_sin_lista_no_autoriza_nada_fuera_del_texto():
    r = SimpleNamespace(medicamentos_receta=[], texto_cliente="receta de acetaminofen 500")
    assert _termino_es_de_la_receta(r, "acetaminofen 500") is True
    assert _termino_es_de_la_receta(r, "electrodo") is False
