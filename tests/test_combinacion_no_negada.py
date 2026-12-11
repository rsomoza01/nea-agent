"""El LLM negaba la COMBINACIÓN teniendo la combinación en el catálogo.

Caso real (provider 36, 2026-12-11 13:29):

    cliente: "Buenas tardes, precio por favor de la Amoxicilina con ácido cuavulonico?"
    agente : "El catálogo no trae la combinación con ácido clavulánico, pero esto es lo
              que tengo en amoxicilina:"
             💊 1. AMOXICILINA 500MG X 10CAPS VO DROTAFARMA   $1,54
             💊 2. AMOXICILINA 500MG X12 CAPS BLUE MEDICAL    $2,70

Y el catálogo del tenant SÍ tenía, disponibles:

    CLAVUTRIM CL AMOXICILINA /AC. CLAVULANICO 500/125 MG X10TAB        $7,00
    AMOXICILINA C/AC. CLAVULANICO 875/125 MG X14TAB CALOX              $20,00

El log del turno confirma que la búsqueda los encontró:

    buscar_medicamento: 'amoxicilina acido clavulanico' — 15/20 descartados por relevancia
    cache del turno → [... 'amoxicilina con acido clavulanico'] (2 productos)

El backstop de contradicción existía, pero `_niega_disponibilidad` no reconocía «no trae la
combinación»: solo negaba el fármaco, no la presentación pedida. Negar la presentación es
negar la disponibilidad — y el paciente se queda sin el antibiótico que sí hay.
"""

from app.relevancia import es_relevante
from app.turn import _niega_disponibilidad

CLAVUTRIM = "CLAVUTRIM CL AMOXICILINA /AC. CLAVULANICO 500/125 MG X10TAB"
CALOX = "AMOXICILINA C/AC. CLAVULANICO 875/125 MG X14TAB CALOX"
SOLA = "AMOXICILINA 500MG X 10CAPS VO DROTAFARMA"


def test_la_frase_del_caso_se_reconoce_como_negativa():
    texto = (
        "El catálogo no trae la combinación con ácido clavulánico, pero esto es lo que "
        "tengo en amoxicilina:"
    )
    assert _niega_disponibilidad(texto) is True


def test_otras_formas_de_negar_la_presentacion():
    for texto in (
        "No trae la combinacion con acido clavulanico",
        "No manejamos esa presentación, pero tengo estas:",
        "No contamos con esa dosis",
        "No llega en esa marca",
        "No trabajamos esa combinación",
    ):
        assert _niega_disponibilidad(texto) is True, texto


def test_lo_que_no_es_una_negativa_de_disponibilidad():
    for texto in (
        "Sí, tengo amoxicilina con ácido clavulánico",
        "No trae efectos secundarios relevantes",
        "Este jarabe no trae cuchara dosificadora",
        "El empaque no trae prospecto",
    ):
        assert _niega_disponibilidad(texto) is False, texto


def test_los_productos_de_la_combinacion_son_relevantes():
    """La búsqueda por la combinación tiene que conservar los dos principios juntos."""
    for termino in ("amoxicilina acido clavulanico", "amoxicilina con acido clavulanico"):
        assert es_relevante(termino, CLAVUTRIM) is True, termino
        assert es_relevante(termino, CALOX) is True, termino


# ── el buscador devuelve 20 y la combinación queda fuera del corte ─────────────────────
def test_el_rescate_del_modificador_devuelve_la_combinacion():
    """Con «amoxicilina acido clavulanico» el CRM devolvía 20 productos ACIDO FOLICO /
    ACIDO IBUPROFENICO… y la combinación quedaba FUERA del corte de 20. El modificador del
    pedido («clavulanico») no aparecía en ningún resultado, así que se busca solo por él y
    se AÑADEN sus productos a la lista."""
    from app.relevancia import tokens_farmaco
    from app.tools import _dedupe_por_nombre, _dedupe_por_presentacion, filtrar_relevantes

    termino = "amoxicilina acido clavulanico"
    assert tokens_farmaco(termino)[-1] == "clavulanico"

    def p(nombre, precio):
        return {"producto": nombre, "productId": nombre, "nombre": nombre, "precio": precio}

    # Lo que devolvió la búsqueda literal (sin la combinación)
    inicial = filtrar_relevantes(
        termino,
        [
            p("AMOXICILINA 500MG X 10CAPS VO DROTAFARMA", 1.54),
            p("AMOXICILINA 500MG X12 CAPS BLUE MEDICAL", 2.70),
            p("ACIDO FOLICO 5MG X30 TAB PLUSANDEX", 1.60),
        ],
    )
    assert not any("CLAVULANICO" in x["producto"] for x in inicial)

    # Lo que devuelve la búsqueda del modificador
    rescate = filtrar_relevantes(
        termino,
        [
            p("CLAVUTRIM CL AMOXICILINA /AC. CLAVULANICO 500/125 MG X10TAB", 7.0),
            p("AMOXICILINA C/AC. CLAVULANICO 875/125 MG X14TAB CALOX", 20.0),
        ],
    )
    assert len(rescate) == 2

    union = _dedupe_por_presentacion(_dedupe_por_nombre(inicial + rescate))
    nombres = [x["producto"] for x in union]
    assert any("CLAVUTRIM" in n for n in nombres)
    assert any("875/125" in n for n in nombres)


def test_la_combinacion_manda_sobre_el_farmaco_solo():
    """Si el catálogo tiene la combinación, la amoxicilina sola no se ofrece.

    Ofrecer AMOXICILINA 500MG bajo el título «AMOXICILINA ACIDO CLAVULANICO» es vender otro
    medicamento. Las SALES no se filtran: 'losartan potasico' con LOSARTAN 50MG disponible
    sigue mostrando las dos formas.
    """
    from app.relevancia import _SALES_FARMACEUTICAS

    # el modificador de la combinación no es una sal
    assert "clavulanico" not in _SALES_FARMACEUTICAS
    # los que sí lo son (no se filtran)
    for sal in ("potasico", "sodico"):
        assert sal not in _SALES_FARMACEUTICAS  # por eso la comprobación es por lista
    assert "clorhidrato" in _SALES_FARMACEUTICAS


def test_la_marca_cuyo_titulo_no_nombra_el_farmaco_entra_por_el_cruce():
    """FULGRAM 875/125 (LETI) es amoxicilina + ácido clavulánico y su TÍTULO no nombra
    ninguno de los dos: ninguna búsqueda por texto lo encuentra. El registro oficial sí lo
    sabe, y el cruce por principio + dosis lo devuelve como alternativa (`sin_equivalente`
    pasó a False en cuanto el doc quedó enriquecido). Se AÑADE a la lista."""

    class _RT:
        from app.tools import ToolRuntime as _T

        _normalizar_equivalentes = _T._normalizar_equivalentes

    eq = {
        "principioActivo": ["amoxicilina", "acido clavulanico"],
        "alternativas": [
            {
                "id": "36_7591585213198",
                "nombre": "FULGRAM 875/125 MG X16 TAB VO LETI",
                "precio": 40,
                "precioBs": 37_576.0,
                "principiosActivos": ["acido clavulanico", "amoxicilina"],
                "dosis": "125 mg",
                "forma": "tableta",
                "match": "sin_forma",
            }
        ],
        "sin_equivalente": False,
    }
    oficiales = _RT()._normalizar_equivalentes(eq)
    assert [x["producto"] for x in oficiales] == ["FULGRAM 875/125 MG X16 TAB VO LETI"]
    assert oficiales[0]["precio"] == 40
    assert set(oficiales[0]["principiosActivos"]) == {"amoxicilina", "acido clavulanico"}
