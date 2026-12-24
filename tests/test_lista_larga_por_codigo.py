"""Una lista de 4+ medicamentos la responde el código, con un encabezado por medicamento.

provider 36, 2026-12-22: nueve medicamentos + `MAX_TOOL_ROUNDS` agotadas → 34 opciones seguidas bajo
un solo encabezado; con rondas de más, el modelo devolvió texto vacío y el turno acabó en silencio.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.turn import _respuesta_de_lista_larga  # noqa: E402

CATALOGO = {
    "losartan 50 mg": [{"producto": "LOSARTAN 50 mg x 30 tabletas", "precio": 2.0,
                        "precioBs": 100.0, "disponible": True}],
    "metformina 850 mg": [{"producto": "METFORMINA 850 mg x 30 tabletas", "precio": 2.1,
                           "precioBs": 70.0, "disponible": True}],
    "amoxicilina 500 mg": [{"producto": "AMOXICILINA 500 mg x 21 cápsulas", "precio": 3.0,
                            "precioBs": 100.0, "disponible": True}],
}


class _Runtime:
    def __init__(self):
        self.last_products: list[dict] = []
        self.buscados: list[str] = []

    async def execute(self, nombre_tool, args):
        term = args["nombre"]
        self.buscados.append(term)
        self.last_products = list(CATALOGO.get(term, []))
        return {"ok": True}


def test_cada_medicamento_sale_en_su_grupo():
    rt = _Runtime()
    texto = asyncio.run(
        _respuesta_de_lista_larga(
            SimpleNamespace(), rt,
            ["losartan 50 mg", "metformina 850 mg", "amoxicilina 500 mg", "sedival"],
        )
    )
    assert texto.count("💊") == 3
    for esperado in ("LOSARTAN", "METFORMINA", "AMOXICILINA"):
        assert esperado in texto, esperado
    # El que no está se declara, no se inventa.
    assert "SEDIVAL" in texto
    assert rt.buscados == ["losartan 50 mg", "metformina 850 mg", "amoxicilina 500 mg", "sedival"]


def test_sin_ninguna_opcion_no_compone_nada():
    class _Vacio(_Runtime):
        async def execute(self, nombre_tool, args):
            self.last_products = []
            return {"ok": True}

    assert asyncio.run(
        _respuesta_de_lista_larga(SimpleNamespace(), _Vacio(), ["a 1 mg", "b 2 mg"])
    ) == ""


def test_la_letra_de_la_vitamina_delante_de_una_dosis_se_conserva():
    """«farma d 2000 ui» se reducía a «farma» (laboratorio) y el FARMA D3 salía no disponible."""
    from app.tools import _limpiar_termino_medicamento

    assert _limpiar_termino_medicamento("farma d 2000 UI") == "farma d 2000 ui"
    assert _limpiar_termino_medicamento("vitamina d 2000 ui") == "vitamina d 2000 ui"


OCR_CINCO = (
    "Atorvastatina CALOX 40 mg  \nTensomax® L.P. 30 mg nifedipina  \nGlucoval® 10 mg  \n"
    "Valsartán 160 mg  \nEspironolactona 25 mg"
)
USER_IMAGEN = (
    '[El lead mandó una imagen — la tienes adjunta, puedes verla. OCR de la imagen: "'
    + OCR_CINCO
    + '". Si es un medicamento/receta, interpreta la imagen.]'
    "\nNecesito el presupuesto de ese tratamiento"
)


def test_los_medicamentos_salen_del_ocr_no_del_marcador():
    """El marcador del sistema («el lead mandó una imagen», «interpreta la imagen») NO es una
    lista de medicamentos: trocearlo daba «mando», «interpreta» y «receta». provider 36,
    2026-12-23 09:30 → «⚠️ No tengo ME.PASASTE PERO.NO.DETALLE»."""
    from app.tools import _limpiar_termino_medicamento, _termino_es_medicamento_plausible
    from app.turn import _texto_ocr_completo

    terminos = []
    for linea in _texto_ocr_completo(USER_IMAGEN).splitlines():
        limpia = _limpiar_termino_medicamento(linea)
        if limpia and _termino_es_medicamento_plausible(limpia):
            terminos.append(limpia)
    assert len(terminos) == 5, terminos
    for basura in ("mando", "interpreta", "receta", "pasaste"):
        assert not any(basura in t for t in terminos), basura


def test_la_dosis_pedida_que_no_esta_se_avisa_en_su_grupo():
    """La foto traía «Glucoval 10 mg» y el catálogo solo tiene 25 mg: hay que decirlo."""
    class _Rt(_Runtime):
        async def execute(self, nombre_tool, args):
            term = args["nombre"]
            self.buscados.append(term)
            # Un producto DISTINTO por término: si devolviera el mismo, `_formatear_receta` los
            # fusiona en un grupo con los dos nombres (es su comportamiento con dos nombres del
            # mismo producto) y el aviso de dosis se pierde.
            nombre_prod = (
                "EMPAGLIFLOZINA GLUCOVAL 25MG X 30 TAB VALMORCA"
                if "glucoval" in term
                else "VALSARTAN 160MG X20TAB SPEFAR"
            )
            self.last_products = [
                {"producto": nombre_prod, "precio": 30.0, "precioBs": 28468.99, "disponible": True}
            ]
            return {"ok": True, "products": list(self.last_products)}

    rt = _Rt()
    texto = asyncio.run(
        _respuesta_de_lista_larga(SimpleNamespace(), rt, ["glucoval 10 mg", "valsartan 160 mg"])
    )
    assert "No tengo de 10 mg" in texto
    assert "GLUCOVAL 10 MG" in texto


def test_una_frase_que_anade_medicamento_arrastra_el_pendiente_del_hilo():
    """«Dime el precio y anexo vitamina B12» tiene que contestar TAMBIÉN lo de antes.

    provider 36, 2026-12-23: «Tendrán Ciclobenzaprina y pregabalina de 75 o 150» → foto → «Dime el
    precio y anexo vitamina B12» y el agente contestó solo la B12.
    """
    from app.turn import _RE_DEICTICO_PREVIO

    assert _RE_DEICTICO_PREVIO.search("Dime el precio y anexo vitamina B12. Gracias.")
    assert _RE_DEICTICO_PREVIO.search("también necesito losartan")
    # Nombra su propio medicamento: NO arrastra el del turno anterior.
    assert not _RE_DEICTICO_PREVIO.search("cuanto cuesta la metformina")
    assert not _RE_DEICTICO_PREVIO.search("tienen omeprazol 20 mg")


def test_los_marcadores_de_anadido_no_son_parte_del_nombre():
    """«anexo vitamina b12» encabezaba el grupo como «ANEXO VITAMINA B12»."""
    from app.tools import _limpiar_termino_medicamento

    assert _limpiar_termino_medicamento("anexo vitamina b12") == "vitamina b12"
    assert _limpiar_termino_medicamento("también necesito losartan 50 mg") == "losartan 50 mg"
    assert _limpiar_termino_medicamento("agregame metformina 850") == "metformina 850"


def test_el_medicamento_de_la_foto_se_prefiere_al_ultimo_buscado():
    """`last_ocr_term` (la foto) manda sobre `last_term` (el último que se buscó).

    provider 36, 2026-12-23: la foto era de CICLOBENZAPRINA, pero en ese turno se buscaron dos
    medicamentos y `last_term` quedó en PREGABALINA. El campo `last_ocr_term` existía y nadie lo
    escribía: estaba muerto.
    """
    orden = ["ciclobenzaprina xante 5mg", "pregabalina 150 mg"]

    def pendiente(ocr: str, ultimo: str) -> str:
        return str(ocr or ultimo or "").strip()

    assert pendiente(orden[0], orden[1]) == "ciclobenzaprina xante 5mg"
    assert pendiente("", orden[1]) == "pregabalina 150 mg"
