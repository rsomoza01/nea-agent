"""El horario es un dato del negocio, y un saludo repetido no se repite igual.

provider 36, 2026-12-21 08:41-08:42:

    «Buenos días.» → «¡Hola de nuevo! 👋 Sigo con lo que te mostré…»
    «Buenos días.» → exactamente lo mismo
    «Que horario tienen hoy?» → «⚠️ No tengo HORARIO HOY. No te ofrezco otro medicamento parecido…»
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.turn import (  # noqa: E402
    MENSAJE_SALUDO_CON_OPCIONES,
    MENSAJE_SALUDO_OTRA_VEZ,
    _pregunta_por_horario,
    _respuesta_horario,
    _respuesta_horario_corto,
)


def test_el_horario_se_reconoce():
    for texto in ("Que horario tienen hoy?", "a que hora abren",
                  "hasta que hora estan abiertos hoy", "estan abiertos ahora?"):
        assert _pregunta_por_horario(texto), texto


def test_una_consulta_de_medicamento_no_es_horario():
    for texto in ("tienen omeprazol 20 mg", "precio del losartan", "buenos dias",
                  "el envase no abre facil", "precio de la metformina hasta 850 mg",
                  "hasta las 6 pastillas me llevo", "necesito 2 cajas de omeprazol"):
        assert not _pregunta_por_horario(texto), texto


def test_la_repregunta_por_la_hora_es_horario():
    # El cliente ya oyó el horario y confirma: «Pero hoy estarán hasta las 6?» buscó
    # PERO HOY ESTARÁN HASTA 6? en el catálogo y escaló a una persona (2026-12-31 08:59).
    for texto in ("Pero hoy estarán hasta las 6?", "cierran a las 6?",
                  "hasta las 7 trabajan?", "están abiertos hoy?", "abren hoy?",
                  "trabajan hoy?"):
        assert _pregunta_por_horario(texto), texto


def test_la_repregunta_del_horario_contesta_corto():
    # Ya se dio el horario y el cliente vuelve a preguntar: se confirma sin repetir
    # dirección ni «¿Te ayudo con algo más?».
    corto = _respuesta_horario_corto("Lunes a sábado: 8:00 am - 6:00 pm. Domingos: cerrado")
    assert "Lunes a sábado: 8:00 am - 6:00 pm" in corto
    assert "Te ayudo con algo" not in corto
    assert corto != _respuesta_horario(
        "Lunes a sábado: 8:00 am - 6:00 pm. Domingos: cerrado", "Av las américas"
    )


def test_la_respuesta_lleva_el_horario_del_tenant():
    texto = _respuesta_horario("Lunes a sábado: 8:00 am - 6:00 pm. Domingos: cerrado",
                               "Av las américas cruce con calle padre palacios")
    assert "Lunes a sábado: 8:00 am - 6:00 pm" in texto
    assert "Av las américas" in texto


def test_el_segundo_saludo_no_repite_el_mismo_texto():
    assert MENSAJE_SALUDO_OTRA_VEZ != MENSAJE_SALUDO_CON_OPCIONES
    assert not MENSAJE_SALUDO_OTRA_VEZ.startswith("¡Hola de nuevo!")
