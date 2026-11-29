"""El cliente describe el EQUIVALENTE («mismos componentes», «preferiblemente 100 ml»)
y el «gracias» no repite la lista.

Caso real (2026-11-28, providerId 36):
  09:54  "ASI LOGANIL PERO, MISMOS COMPONENTES PREFERIBLEMENTE 100ML"
         → «⚠️ No disponibles en el catálogo: ASI LOGANIL PERO, MISMOS COMPONENTES
            PREFERIBLEMENTE 100ML»   (la frase entera como si fuera un fármaco)
  09:56  "Gracias 🙌🏻"
         → repitió la lista de GULAPER completa
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import turn as T  # noqa: E402

CONSULTA = "ASI LOGANIL PERO, MISMOS COMPONENTES PREFERIBLEMENTE 100ML"


def test_la_frase_de_equivalencia_no_es_un_medicamento():
    enum = T._medicamentos_enumerados(CONSULTA)
    assert enum == ["loganil"], enum
    term = T._extraer_termino_medicamento(T._sin_motivo(CONSULTA)) or ""
    assert "loganil" in term
    assert "mismos" not in term and "componentes" not in term and "preferiblemente" not in term


def test_no_se_come_los_nombres_reales():
    for texto, esperado in (
        ("busco loganil 100 ml", "loganil"),
        ("tienes gulaper?", "gulaper"),
        ("asi esta en la caja loganil", "loganil"),
        ("precio del acomet 100 mg", "acomet"),
    ):
        term = T._extraer_termino_medicamento(T._sin_motivo(texto)) or ""
        assert esperado in term, (texto, term)


def test_el_cierre_del_lead_se_reconoce():
    for texto in ("Gracias 🙌🏻", "muchas gracias", "ok gracias", "Listo, gracias!"):
        assert T._lead_esta_cerrando(texto), texto


def test_una_pregunta_con_gracias_no_es_cierre():
    assert not T._lead_esta_cerrando("gracias, y tienes atamel?")
