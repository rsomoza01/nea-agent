"""Una lista de marcas no repite la misma lista cuatro veces.

Caso real (provider 04, 2026-12-01 10:20):

    "Hola buen día, podrían indicarme costo de las siguientes cápsulas porfa

    Progest
    Geslutin
    Utrogestan
    Progendo"

y el cliente recibió:

    ⚠️ No disponibles en el catálogo: INDICARME      ← el verbo de consulta

    PROGEST
    💊 1..5 …

    GAEDENIAFEM / PROGESTERONA
    💊 6..8 …        ← los MISMOS tres productos

    GAEDENIAFEM / PROGESTERONA
    💊 9..11 …

    GAEDENIAFEM / PROGESTERONA
    💊 12..14 …

Los cuatro nombres son progesterona (Progest además medroxiprogesterona), así que el
catálogo devolvió el mismo grupo para cada uno. Un humano escribe la lista UNA vez y dice
«de estos cuatro es lo mismo».

Dos arreglos:
  · «indicarme» y la forma «cápsulas» no son medicamentos (vocabulario).
  · `_formatear_receta` deduplica productos entre grupos y resume los nombres que no
    aportaron nada nuevo, sin afirmar que sean el mismo fármaco.
"""

from app.tools import _termino_es_medicamento_plausible
from app.turn import (
    _extraer_termino_medicamento,
    _formatear_receta,
    _medicamentos_enumerados,
    _sin_motivo,
)

CABECERA = "Hola buen día, podrían indicarme costo de las siguientes cápsulas porfa"


def _p(i: str, nombre: str, precio: float) -> dict:
    return {"id": i, "producto": nombre, "precio": precio, "precioBs": precio * 930}


PROGEST = [
    _p("a", "MEDROXIPROGESTERONA 5MG X 28TAB VO UNIPHARMA", 3.0),
    _p("b", "MEDROXIPROGESTERONA 10MG X 28TAB VO UNIPHARMA", 4.6),
]
PROGESTERONA = [
    _p("c", "GAEDENIAFEM PROGESTERONA 100MG X 10TAB V0 DROTACA", 7.0),
    _p("d", "PROGESTERONA JARIT 100MG X 30 CAP VO/VV VIVAX", 40.0),
    _p("e", "PROGESTERONA GESTAGENO 200MG X 30 CAPS VO", 45.8),
]


def test_el_verbo_y_la_forma_no_son_medicamento():
    termino = _extraer_termino_medicamento(_sin_motivo(CABECERA))
    assert not _termino_es_medicamento_plausible(termino or ""), termino
    assert not _termino_es_medicamento_plausible("capsulas")
    assert not _termino_es_medicamento_plausible("tabletas")


def test_la_cabecera_no_entra_como_medicamento():
    texto = CABECERA + "\n\nProgest\nGeslutin\nUtrogestan\nProgendo"
    assert _medicamentos_enumerados(texto) == [
        "progest", "geslutin", "utrogestan", "progendo"
    ]


def test_las_marcas_con_farmaco_siguen_siendo_medicamento():
    assert _termino_es_medicamento_plausible("fexofenadina capsulas")
    assert _termino_es_medicamento_plausible("atamel")
    assert _termino_es_medicamento_plausible("progesterona 100")


def test_no_repite_los_mismos_productos_en_cada_grupo():
    grupos = [
        ("PROGEST", PROGEST + PROGESTERONA, "progest"),
        ("GAEDENIAFEM / PROGESTERONA", PROGESTERONA, "geslutin"),
        ("GAEDENIAFEM / PROGESTERONA", PROGESTERONA, "utrogestan"),
        ("GAEDENIAFEM / PROGESTERONA", PROGESTERONA, "progendo"),
    ]
    texto = _formatear_receta(grupos)

    # cada producto aparece UNA vez
    for p in PROGEST + PROGESTERONA:
        assert texto.count(p["producto"]) == 1, p["producto"]
    # la numeración es corrida 1..5 y no llega a 6
    assert "💊 5." in texto
    assert "💊 6." not in texto
    # los tres grupos que no aportaban nada NO se imprimen: solo encabeza PROGEST
    assert texto.count("GAEDENIAFEM / PROGESTERONA") == 0
    # el único encabezado es el del primer grupo («PROGEST» es subcadena de
    # PROGESTERONA, así que se compara la línea, no un count)
    assert texto.split("\n")[0] == "PROGEST"
    # NO se añade la nota «De X los productos son los mismos que ya te mostré»: no aportaba
    # nada, se contradecía cuando la lista SÍ se mostraba y salía dos veces (DEXAMETASONA,
    # provider 36, 2026-12-17). El cliente ve su encabezado y la lista, y ya.
    assert "no te repito la lista" not in texto
    assert "los mismos que ya te mostré" not in texto
    # el cierre canónico sigue completo
    for cierre in ("👉 Para agregar al carrito", "🛒 ¿Otro medicamento?", "✅ Cuando termines"):
        assert cierre in texto


def test_grupos_sin_repetidos_se_imprimen_completos():
    """Si los grupos traen productos DISTINTOS, la deduplicación no toca nada."""
    grupos = [
        ("PROGEST", PROGEST, "progest"),
        ("PROGESTERONA", PROGESTERONA, "utrogestan"),
    ]
    texto = _formatear_receta(grupos)
    assert texto.count("MEDROXIPROGESTERONA 5MG") == 1
    assert texto.count("GAEDENIAFEM PROGESTERONA 100MG") == 1
    assert "💊 5." in texto
    assert "no te repito la lista" not in texto


def test_un_grupo_vacio_no_rompe():
    assert _formatear_receta([]) == ""
    texto = _formatear_receta([("PROGEST", [], "progest"), ("X", PROGESTERONA, "x")])
    assert "NO DISPONIBLE" not in texto.upper()
    assert "GAEDENIAFEM" in texto
