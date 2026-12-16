"""Un solo «no tengo» cuando varias capas niegan lo mismo.

Caso de origen (provider 36, 2026-12-15, foto de un suplemento de hierro):

    ⚠️ No tengo HIERRO BISGLICINATO 65 MG POR PORCIÓN.
    ⚠️ No tengo de 65 mg. Lo tengo en: 100 mg/5 ml.
    ⚠️ No tengo HIERRO BISGLICINATO 65 MG PORCION. De HIERRO BISGLICINATO 65 MG hay esto:
    HIERRO BISGLICINATO
    💊 1. HIERRO SACAROSA 100MG/5ML AMP …

Tres negativas de lo mismo, cada una de una capa distinta (nombre ausente, dosis agotada,
variante), y el cliente lee un mensaje repetitivo y confuso.

Reglas:
  · se queda el aviso MÁS informativo y los demás se van;
  · si otro aviso traía «Lo tengo en: …» y el elegido no, ese detalle se conserva;
  · «por porción» es texto de etiqueta, no parte del nombre del producto.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.turn import _titulo_de_lista, _un_solo_aviso_de_falta  # noqa: E402

TRES_AVISOS = """⚠️ No tengo HIERRO BISGLICINATO 65 MG POR PORCIÓN.

⚠️ No tengo de 65 mg. Lo tengo en: 100 mg/5 ml.

⚠️ No tengo HIERRO BISGLICINATO 65 MG PORCION. De HIERRO BISGLICINATO 65 MG hay esto:

HIERRO BISGLICINATO
💊 1. HIERRO SACAROSA 100MG/5ML AMP V.I VITALIS
   $8,00  |  Bs 7.518,04"""


def test_tres_avisos_se_reducen_a_uno():
    salida = _un_solo_aviso_de_falta(TRES_AVISOS)
    assert salida.upper().count("NO TENGO") == 1, salida
    # El que se queda es el más informativo, y conserva el «lo tengo en».
    assert "HIERRO BISGLICINATO 65 MG" in salida
    assert "Lo tengo en: 100 mg/5 ml." in salida
    # La lista sigue intacta.
    assert "HIERRO SACAROSA" in salida


def test_un_solo_aviso_no_se_toca():
    texto = "⚠️ No tengo OMEPRAZOL 40 MG.\n\nOMEPRAZOL\n💊 1. OMEPRAZOL 20MG X 10CAP"
    assert _un_solo_aviso_de_falta(texto) == texto


def test_por_porcion_no_es_parte_del_nombre():
    titulo = _titulo_de_lista("HIERRO BISGLICINATO 65 MG POR PORCIÓN", [])
    assert "PORCIÓN" not in titulo.upper(), titulo
    assert "HIERRO BISGLICINATO" in titulo.upper(), titulo
