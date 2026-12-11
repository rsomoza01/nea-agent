"""«Tendrán Seretide 25/250» no es una dirección de entrega.

Caso real (provider 04, 2026-12-10):

    19:23 cliente: "Buenas noche. Tendrán Seretide 25/250"
          agente : "Anoté la entrega en esa dirección 👌 ¿Confirmas el pedido con un *SI*?"
    19:24 cliente: "Solo pregunté si tienen ese inhalador"
          agente : "…¿Cuál es el medicamento que buscas?"      (lo acababa de decir)
    19:27 cliente: "Seretide 25/250 inhalador"
    19:28 agente : "Anoté la entrega en esa dirección 👌"      (otra vez)

Tres fallos encadenados:

1. `_parece_direccion` aceptaba CUALQUIER número de 1-4 dígitos como señal de dirección, así
   que una dosis («25/250», «850 mg») convertía una consulta de medicamento en una entrega.
2. El catálogo SÍ tenía el producto — `q=salmeterol` devuelve
   «SALMETEROL-FLUTICASONA X 120 DOSIS (KMPLUS)» a $27,70 — pero buscar el nombre comercial
   con la dosis devolvía 0 y no había pasada sin la dosis.
3. Cuando la búsqueda no encuentra nada, el turno preguntaba «¿cuál es el medicamento que
   buscas?» en vez de decir que no está.
"""

from app import guards
from app.tools import _con_sinonimo_conocido, _sin_dosis_ni_unidades
from app.turn import _parece_direccion

PRODUCTO = "SALMETEROL-FLUTICASONA X 120 DOSIS (KMPLUS)"


# ── 1) dosis ≠ dirección ────────────────────────────────────────────────────────────
def test_una_dosis_no_es_una_direccion():
    for texto in (
        "Buenas noche. Tendrán Seretide 25/250",
        "Seretide 25/250 inhalador",
        "tienen metformina 850",
        "25/250",
        "quiero 2 cajas de la opcion 3",
        "No tenemos por los momentos amiga",
    ):
        assert _parece_direccion(texto) is False, texto


def test_una_direccion_de_verdad_sigue_siendo_direccion():
    for texto in (
        "Que estoy ubicada en la sambisente con 53",
        "calle 5 con avenida 3, casa 12",
        "Av. 17 de Diciembre C.C. Virgen del Valle",
        "vivo en el sector La Rosa, manzana 4",
        "entrega en mi casa",
    ):
        assert _parece_direccion(texto) is True, texto


# ── 2) rescate sin la dosis ────────────────────────────────────────────────────────
def test_el_termino_se_puede_buscar_sin_la_dosis():
    assert _sin_dosis_ni_unidades("salmeterol 25/250") == "salmeterol"
    assert _sin_dosis_ni_unidades("metformina 850 mg") == "metformina"
    assert _sin_dosis_ni_unidades("25/250") == ""          # sin letras no hay qué buscar
    assert _sin_dosis_ni_unidades("atorvastatina") == "atorvastatina"


def test_seretide_se_busca_por_su_principio():
    """SERETIDE = salmeterol + fluticasona; el catálogo lo tiene como combinación."""
    nuevo, aviso = _con_sinonimo_conocido("Seretide 25/250")
    assert nuevo.startswith("salmeterol")
    assert aviso
    assert "salmeterol" in _con_sinonimo_conocido("Seretide Diskus 50/250")[0]


def test_la_relevancia_acepta_el_producto_del_catalogo():
    from app.relevancia import es_relevante

    assert es_relevante("salmeterol 25/250", PRODUCTO) is True
    assert es_relevante("seretide 25/250", PRODUCTO) is False  # la marca sola no basta


# ── 3) búsqueda sin resultados: se dice, no se vuelve a preguntar ──────────────────
def test_la_plantilla_de_no_esta_nombra_el_termino():
    texto = guards.TPL_NO_ESTA_EN_CATALOGO.format(termino="seretide 25/250")
    assert "seretide 25/250" in texto
    assert "principio activo" in texto
    assert "¿Cuál es el medicamento que buscas?" not in texto


# ── 4) una FORMA no es un producto ─────────────────────────────────────────────────
def test_una_forma_sola_no_es_un_producto():
    """«Solo pregunté si tienen ese inhalador» no puede responderse «De inhalador no tengo»."""
    from app.turn import _es_solo_forma

    assert _es_solo_forma("inhalador") is True
    assert _es_solo_forma("ese inhalador") is True
    assert _es_solo_forma("Jarabe") is True
    assert _es_solo_forma("salmeterol") is False
    assert _es_solo_forma("seretide 25/250") is False
