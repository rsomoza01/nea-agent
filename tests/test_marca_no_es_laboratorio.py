"""Una marca comercial NO es el laboratorio del final del título.

Caso de origen (provider 36, 2026-12-13): la clienta preguntó

    «Buenas tardes tendrán ácido fólico jarabe»

y el agente contestó

    ⚠️ No tengo ACIDO FOLICO en jarabe con ese nombre. En jarabe tengo:
       CETIRIZINA 1MG/ML 60CC JBE GENVEN.

La clienta: «Disculpe cetirizina no es un antialérgico… Q tiene q ver con el ácido fólico».

Qué pasó: `_marcas_comerciales_de('acido folico')` devolvió
['Folacina', 'Foliamin', 'Folvite', 'Calox', 'Genven'] — dos laboratorios colados como
«marcas» — y la búsqueda de 'Genven' en el catálogo trajo cualquier producto de ese
laboratorio. La comprobación de marca era un `in` sobre el título COMPLETO, así que «GENVEN»
(que va al final de «CETIRIZINA 1MG/ML 60CC JBE GENVEN») pasaba el filtro.

Reglas que se fijan aquí:
  · un laboratorio conocido no es una marca comercial del fármaco;
  · la marca tiene que aparecer en el NOMBRE del producto, no en el laboratorio del final.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.tools import ToolRuntime  # noqa: E402


class CrmMarcas:
    """Devuelve los productos del catálogo que contengan el texto buscado."""

    def __init__(self, catalogo: list[str]) -> None:
        self.catalogo = catalogo
        self.buscados: list[str] = []

    async def get_products(self, provider_id: str, q: str = "", limit: int = 10) -> dict:
        self.buscados.append(q)
        encontrados = [
            {"id": f"36_{i}", "nombre": t, "disponible": True}
            for i, t in enumerate(self.catalogo)
            if q.lower() in t.lower()
        ]
        return {"products": encontrados[:limit]}


class LlmMarcas:
    def __init__(self, respuesta: str) -> None:
        self.respuesta = respuesta

    async def complete(self, messages, tools=None):  # noqa: ANN001, ARG002
        return SimpleNamespace(content=self.respuesta)


def runtime(catalogo: list[str], marcas: str) -> ToolRuntime:
    # La caché de marcas es de CLASE (compartida entre turnos): se limpia para que cada
    # test vea su propio catálogo y su propio modelo, no el del test anterior.
    ToolRuntime._marcas_cache.clear()
    rt = object.__new__(ToolRuntime)
    rt._ctx = SimpleNamespace(crm=CrmMarcas(catalogo), llm=LlmMarcas(marcas))
    rt._provider_id_val = "36"
    return rt


def test_el_laboratorio_no_cuenta_como_marca_del_farmaco():
    """El caso exacto de la clienta: 'Genven' no puede meter cetirizina."""
    rt = runtime(
        ["CETIRIZINA 1MG/ML 60CC JBE GENVEN", "ACIDO FOLICO 5MG X30 TAB PLUSANDEX"],
        "Folacina\nGenven\nCalox",
    )
    dentro = asyncio.run(rt._marcas_en_la_forma("acido folico jarabe", ("liquida", "jarabe")))
    assert dentro == [], f"un antialérgico no es ácido fólico: {dentro}"


def test_una_marca_de_verdad_en_el_nombre_si_entra():
    """El caso que motivó la función: metronidazol óvulos bajo la marca OVUMET."""
    rt = runtime(["OVUMET 500MG X 10 OVU"], "Ovumet")
    dentro = asyncio.run(rt._marcas_en_la_forma("metronidazol ovulos", ("vaginal", "óvulos")))
    assert len(dentro) == 1
    assert "OVUMET" in dentro[0]["nombre"]


def test_no_se_refina_hacia_una_forma_ya_negada():
    """Si ya se dijo «no tengo ácido fólico en jarabe», no se insiste con «gotas jarabe».

    Caso de origen (provider 36, 2026-12-13): tras negar el jarabe, el turno siguiente forzó
    `buscar_medicamento('acido folico gotas jarabe')` y volvió a negar lo mismo.
    """
    from types import SimpleNamespace

    from app.turn import _pide_forma_ya_negada

    rt = SimpleNamespace(formas_negadas={"liquida"})
    assert _pide_forma_ya_negada("ácido fólico gotas jarabe", rt) is True
    assert _pide_forma_ya_negada("ácido fólico jarabe", rt) is True
    # La dosis y otra forma sí se refinan: solo se corta lo ya negado.
    assert _pide_forma_ya_negada("ácido fólico 10 mg", rt) is False
    assert _pide_forma_ya_negada("ácido fólico tabletas", rt) is False
    assert _pide_forma_ya_negada("ácido fólico jarabe", SimpleNamespace(formas_negadas=set())) is False


def test_el_titulo_no_anuncia_la_forma_que_el_aviso_niega():
    """«ACIDO FOLICO JARABE» sobre una lista de tabletas es contradictorio."""
    from app.turn import _titulo_sin_dosis_negada

    texto = (
        "ACIDO FOLICO JARABE\n"
        "⚠️ No tengo ACIDO FOLICO en jarabe. Lo tengo en: inyectable, tabletas.\n"
        "💊 1. ACIDO FOLICO 5MG X30 TAB PLUSANDEX\n"
        "   $1,60  |  Bs 1.503,29"
    )
    assert _titulo_sin_dosis_negada(texto).splitlines()[0] == "ACIDO FOLICO"
    # La prosa del modelo también nombra la forma: no se le quita la palabra.
    con_prosa = (
        "⚠️ No tengo ACIDO FOLICO en gotas. Lo tengo en: inyectable, tabletas.\n\n"
        "En gotas no lo manejo — lo más parecido que tengo es esto\n\n"
        "ACIDO FOLICO GOTAS\n"
        "💊 1. ACIDO FOLICO 5MG X30 TAB PLUSANDEX"
    )
    salida = _titulo_sin_dosis_negada(con_prosa)
    assert "En gotas no lo manejo" in salida, salida
    assert "\nACIDO FOLICO\n" in salida, salida
    # Si nada está negado, el título se queda como está.
    limpio = "OMEPRAZOL\n💊 1. OMEPRAZOL 20MG X 10CAP VO SAGA"
    assert _titulo_sin_dosis_negada(limpio).splitlines()[0] == "OMEPRAZOL"


def test_las_marcas_comerciales_descartan_laboratorios():
    rt = runtime([], "Folacina\nFoliamin\nFolvite\nCalox\nGenven")
    marcas = asyncio.run(rt._marcas_comerciales_de("acido folico"))
    assert "Calox" not in marcas
    assert "Genven" not in marcas
    assert marcas[:3] == ["Folacina", "Foliamin", "Folvite"]
