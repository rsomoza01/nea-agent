"""PRE-VUELO: la marca que no está pero cuyo principio activo sí, la responde el código.

Aunque el registro se inyecte en el prompt, el desenlace seguía dependiendo de por dónde buscara
el modelo: tres corridas idénticas de «tienen Neblum de 50 mg» dieron dos veces «no tengo, son
cosas distintas» y una lista correcta. El pre-vuelo compone la respuesta antes del bucle de
herramientas y el modelo ya no elige.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.turn import _aviso_de_la_sustitucion, _prevuelo_principio_activo  # noqa: E402

SACU = [
    {
        "producto": "SACUBITRILO/VALSARTAN 24,3MG/25.7MGx30 TAB DISTRILAB",
        "nombre": "SACUBITRILO/VALSARTAN 24,3MG/25.7MGx30 TAB DISTRILAB",
        "precio": 20.0,
        "precioBs": 18948.06,
        "disponible": True,
    }
]
DATOS = [
    {
        "term": "neblum 50 mg",
        "pas": ["valsartan", "sacubitrilo"],
        "dosis_ref": "50 mg",
        "por_dosis": {"24.3 mg": 3, "49 mg": 2},
        "pedida": "50 mg",
    }
]


class _Crm:
    def __init__(self, por_marca, por_pa):
        self.por_marca = por_marca
        self.por_pa = por_pa

    async def get_products(self, provider_id, q, limit=20):
        if q == "neblum 50 mg":
            return {"products": self.por_marca}
        return {"products": self.por_pa}


def test_marca_ausente_y_principio_activo_presente_compone_la_respuesta():
    crm = _Crm(por_marca=[], por_pa=SACU)
    texto, _prods = asyncio.run(
        _prevuelo_principio_activo(SimpleNamespace(crm=crm), "36", "tienen Neblum de 50 mg", DATOS)
    )
    assert texto.startswith("⚠️ No tengo NEBLUM 50 MG. Es VALSARTAN, SACUBITRILO")
    assert "de 50 mg no hay" in texto
    assert "💊" in texto and "👉" in texto


def test_si_la_marca_esta_manda_el_camino_normal():
    """Si el producto que pidió está en el catálogo, el pre-vuelo NO sustituye nada."""
    crm = _Crm(por_marca=SACU, por_pa=SACU)
    datos = [dict(DATOS[0], term="sacubitrilo valsartan")]
    texto, productos = asyncio.run(
        _prevuelo_principio_activo(
            SimpleNamespace(crm=crm), "36", "tienen sacubitrilo valsartan", datos
        )
    )
    assert texto == "" and productos == []


def test_varios_medicamentos_no_entran_al_pre_vuelo():
    crm = _Crm(por_marca=[], por_pa=SACU)
    dos = DATOS + [dict(DATOS[0], term="losartan 50 mg", pas=["losartan"])]
    texto, productos = asyncio.run(
        _prevuelo_principio_activo(SimpleNamespace(crm=crm), "36", "x", dos)
    )
    assert texto == "" and productos == []


def test_el_aviso_usa_coma_decimal():
    aviso = _aviso_de_la_sustitucion(DATOS[0])
    assert "24,3 mg" in aviso and "49 mg" in aviso


def test_el_aviso_menciona_solo_las_dosis_de_las_opciones_mostradas():
    """No las de todo el conjunto: si se muestran 24,3/25,7 y 49/51, no se habla de 97 mg."""
    from app.turn import _dosis_de_los_productos

    mostrados = [
        {"producto": "SACUBITRILO/VALSARTAN 24,3MG/25.7MGx30 TAB DISTRILAB"},
        {"producto": "SACUBITRILO/VALSARTAN 49MG/51MGX30 TAB ZORIAK"},
    ]
    assert _dosis_de_los_productos(mostrados) == ["24,3/25,7 mg", "49/51 mg"]
    datos = dict(DATOS[0], por_dosis={"24.3 mg": 3, "97 mg": 1})
    aviso = _aviso_de_la_sustitucion(datos, mostrados)
    assert "24,3/25,7 mg" in aviso and "49/51 mg" in aviso
    assert "97 mg" not in aviso


def test_el_pre_vuelo_no_se_dispara_con_varios_medicamentos():
    """Aunque el registro resuelva la marca de UNO, no puede contestar solo ese."""
    crm = _Crm(por_marca=[], por_pa=SACU)
    texto, _prods = asyncio.run(
        _prevuelo_principio_activo(
            SimpleNamespace(crm=crm), "36", "calcort 6mg metformina 500 mg", DATOS,
            total_medicamentos=2,
        )
    )
    assert texto == ""
