"""Preguntar por la DIRECCIÓN no es pedir medicamentos.

provider 36, 2026-12-19 09:36:

    «Disculpa dónde es eso» · «Esas farmacia» · «Eso es donde ???» · «En l antigua saas»
    «De ka esquina» · «De unare» · «Por el puentesito»

El agente buscó «ANTIGUA SAAS», «UNARE» y «PUENTESITO» en el catálogo, avisó de que no los tenía
y llegó a cotizar ocho FAJAS ABDOMINALES.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.turn import _es_pregunta_de_ubicacion  # noqa: E402


def test_las_preguntas_de_direccion_se_detectan():
    for texto in ("Disculpa dónde es eso", "Esas farmacia", "Eso es donde ???",
                  "Ajá Pero donde es", "De unare", "Por el puentesito"):
        assert _es_pregunta_de_ubicacion(texto), texto


def test_una_consulta_de_medicamento_no_se_confunde():
    for texto in ("precio del omeprazol 20", "quiero 2 cajas de la opción 3",
                  "tienen losartan de 100", "cuanto cuesta la amoxicilina"):
        assert not _es_pregunta_de_ubicacion(texto), texto


def test_la_respuesta_de_delivery_no_ofrece_retiro():
    """Preguntó por el delivery: se lo confirma y pide la dirección, sin la alternativa de retiro.

    Caso real (2026-12-28 09:48): «Gracias 🫂 tienen servicio de delivery?» →
    «¡Claro que sí! 🛵 Hacemos entregas a domicilio. ¿Me confirmas que quieres X y me pasas la
    dirección…? Si prefieres, también puedes retirarlo en la farmacia.»
    """
    from pathlib import Path

    fuente = (
        Path(__file__).resolve().parents[1] / "app" / "turn.py"
    ).read_text(encoding="utf-8")
    assert "también puedes retirarlo en la farmacia" not in fuente
