"""Lista separada por PUNTOS: ocho ítems que se partían en dos.

Caso de origen (provider 36, 2026-12-17 12:14):

    «Buenos días. Xfa precios d la siguiente lista: Ampolla d ranitidina endovenosa.
     Ampolla de Clorofenamina. Ampolla de Dexametasona 8mg. Bureta de 50 o 100cc.
     Jelco 20 y 22. Jeringa 10cc. Macrogoteros. Cubrebotas»

`_RE_SEP_LISTA` no separa por punto, así que la lista se partió en DOS trozos
(«100cc jelco 20» y «jeringa»): el agente cotizó un jelco, negó «JERINGA» y dejó fuera los otros
seis. Además cada término mal formado disparó la cascada de rescates (104 s en el turno).

El control importa: una receta con posología («Tomar 1 tableta cada 8 horas. Volver en 7 días.»)
NO se parte por oraciones.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.turn import _medicamentos_por_oraciones  # noqa: E402

LISTA = (
    "Buenos días. Xfa precios d la siguiente lista: Ampolla d ranitidina endovenosa. "
    "Ampolla de Clorofenamina. Ampolla de Dexametasona 8mg. Bureta de 50 o 100cc. "
    "Jelco 20 y 22. Jeringa 10cc. Macrogoteros. Cubrebotas"
)


def test_los_ocho_items_se_detectan():
    items = _medicamentos_por_oraciones(LISTA)
    assert len(items) == 8, items
    assert items[0].lower().startswith("ampolla d ranitidina"), items
    assert any("clorofenamina" in i.lower() for i in items), items
    assert any("dexametasona" in i.lower() for i in items), items
    assert any("bureta" in i.lower() for i in items), items
    assert any("jelco" in i.lower() for i in items), items
    assert any("jeringa" in i.lower() for i in items), items
    assert any("macrogotero" in i.lower() for i in items), items
    assert any("cubrebota" in i.lower() for i in items), items


def test_el_preambulo_no_es_un_item():
    items = _medicamentos_por_oraciones(LISTA)
    assert not any(i.lower().strip().startswith("buenos días") for i in items), items


def test_una_posologia_no_se_parte():
    assert _medicamentos_por_oraciones(
        "Tomar 1 tableta cada 8 horas. Volver en 7 días. Control en 1 mes."
    ) == []


def test_un_mensaje_de_una_sola_frase_no_se_parte():
    assert _medicamentos_por_oraciones("Buenas, precio de la ranitidina.") == []
