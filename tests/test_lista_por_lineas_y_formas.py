"""Lista escrita a mano (un artículo por línea) y formas farmacéuticas abreviadas.

Pedido real (provider 36, 2026-12-25 16:33):

    Jabones:            Medicina:                    Alcohol absoluto
    Isorgan             Notolac subligual 30mg       Gasas
    Decomed             Supositorio Evigax           Betadine
                                                     Adhesivo

La respuesta anunció «⚠️ No disponibles: JABONES, MEDICINA, NOTOLAC SUBLIGUAL 30MG» y se comió
Isorgan, Alcohol absoluto y Gasas. Notolac SL 30 mg SÍ está en el catálogo.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.tools import _abreviar_formas_farmaceuticas  # noqa: E402
from app.turn import _terminos_por_lineas  # noqa: E402

PEDIDO = """Buenas tarde tienen disponible porf precio 

Jabones:
Isorgan
Decomed

Medicina:
Notolac subligual 30mg
Supositorio Evigax

Alcohol absoluto
Gasas
Betadine
Adhesivo"""


def test_la_lista_por_lineas_trae_los_ocho_articulos():
    terminos = _terminos_por_lineas(PEDIDO)
    assert len(terminos) == 8, terminos
    for esperado in ("isorgan", "decomed", "alcohol absoluto", "gasas", "betadine", "adhesivo"):
        assert esperado in terminos, esperado


def test_los_encabezados_de_categoria_no_son_articulos():
    terminos = _terminos_por_lineas(PEDIDO)
    for etiqueta in ("jabones", "medicina"):
        assert etiqueta not in terminos, etiqueta


def test_una_frase_no_es_una_lista():
    assert _terminos_por_lineas("Buenas tardes, tienen omeprazol de 20 mg?") == []


def test_la_forma_escrita_entera_se_prueba_abreviada():
    """El catálogo titula «KETOROLAC NOTOLAC SL 30MG»: «sublingual» no aparece, «SL» sí."""
    assert _abreviar_formas_farmaceuticas("notolac subligual 30mg") == "notolac sl 30mg"
    assert _abreviar_formas_farmaceuticas("ketorolac sublingual 30 mg") == "ketorolac sl 30 mg"
    assert _abreviar_formas_farmaceuticas("losartan 50 mg") == "losartan 50 mg"


def test_el_encabezado_corrige_el_typo_de_la_forma():
    """«NOTOLAC SUBLIGUAL 30MG» se le ofrecía bien, pero el encabezado repetía el typo."""
    from app.tools import _corregir_forma_farmaceutica

    assert _corregir_forma_farmaceutica("notolac subligual 30mg") == "notolac sublingual 30mg"
    # el plural NO es un typo: no se le come la ese
    assert _corregir_forma_farmaceutica("omeprazol capsulas 20 mg") == "omeprazol capsulas 20 mg"
    # los nombres de fármaco no se tocan
    for nombre in ("losartan 50 mg", "metformina 850", "insulina glargina", "sertralina 50 mg"):
        assert _corregir_forma_farmaceutica(nombre) == nombre


def test_el_agua_y_la_jeringa_no_son_medicamentos():
    """«…la becentacir en ampolla de 250 MG con el agua la jeringa» cotizaba 6 jeringas y una
    semaglutida prellenada de $190 (provider 36, 2026-12-28 12:00)."""
    from app.turn import _es_solo_accesorio_de_aplicacion, _medicamentos_por_dosis

    terminos = _medicamentos_por_dosis(
        "Buenas día una pregunta va como tienen la becentacir en ampolla de 250 MG "
        "con el agua la jeringa"
    )
    assert "becentacir ampolla" in terminos
    assert not any("jeringa" in t or "agua" in t for t in terminos), terminos
    # los accesorios se reconocen…
    assert _es_solo_accesorio_de_aplicacion("agua jeringa")
    # …pero un producto de verdad no
    assert not _es_solo_accesorio_de_aplicacion("alcohol absoluto")
    assert not _es_solo_accesorio_de_aplicacion("gasa")


def test_el_accesorio_solo_se_descarta_si_hay_otro_medicamento():
    """«¿Tienen jeringas de 5 ml?» es una consulta válida; con otra cosa en el mensaje, no."""
    from app.turn import _mensaje_trae_otro_medicamento

    becentacir = (
        "Buenas día una pregunta va como tienen la becentacir en ampolla de 250 MG "
        "con el agua la jeringa"
    )
    assert _mensaje_trae_otro_medicamento(becentacir, "jeringa 250 mg")
    assert not _mensaje_trae_otro_medicamento("tienen jeringas de 5 ml?", "jeringa 5 ml")
    assert not _mensaje_trae_otro_medicamento("necesito jeringas", "jeringa")


def test_dos_medicamentos_en_la_misma_linea_se_separan():
    """«Atorvastina 40mg y Empaglofozina 25mg.» es UN término y la respuesta encabezaba
    «ATORVASTINA 40MG EMPAGLOFOZINA 25MG» con «No tengo de 40 mg. Lo tengo en: 25 mg»
    (provider 36, 2026-12-30 07:53)."""
    from app.turn import _terminos_por_lineas

    msg = (
        "Atorvastina 40mg y Empaglofozina 25mg.\nAtorvastina 40mg,\nSitaglis 50mg,\n"
        "Omeprazol 20mg\nNifedipina 30mg\nEmpaglofozina 25mg. Por favor económicas pero "
        "que no sean de la India"
    )
    terminos = _terminos_por_lineas(msg)
    assert terminos == [
        "atorvastina 40mg",
        "empaglofozina 25mg",
        "sitaglis 50mg",
        "omeprazol 20mg",
        "nifedipina 30mg",
    ], terminos


def test_el_encabezado_se_escribe_como_el_catalogo():
    """«EMPAGLOFOZINA 25MG» (grafía del cliente) encabezaba una lista de EMPAGLIFLOZINA."""
    from app.turn import _corregir_ortografia_con_los_titulos as f

    assert f("EMPAGLOFOZINA 25MG", [{"producto": "EMPAGLIFLOZINA 25MG X 30 TAB KMPLUS"}]) == (
        "EMPAGLIFLOZINA 25MG"
    )
    assert f("ATORVASTINA 40MG", [{"producto": "ATORVASTATINA 40MG X30 TAB. FERLINI"}]) == (
        "ATORVASTATINA 40MG"
    )
    # lo que ya está bien no se toca
    assert f("OMEPRAZOL 20MG", [{"producto": "OMEPRAZOL 20MG X 10CAP VO SAGA"}]) == (
        "OMEPRAZOL 20MG"
    )
    assert f("SITAGLIS 50MG", [
        {"producto": "SITAGLIPTINA+METF SITAGLIS MET 50 MG/ 500 MG X30 TAB LETI"}
    ]) == "SITAGLIS 50MG"


def test_gotas_para_nebulizar_no_es_un_medicamento():
    """«Precio de las gotas para nebulizar» → «⚠️ No disponibles: GOTAS» (provider 36,
    2026-12-30 08:42) cuando el catálogo tiene dos soluciones para inhalación."""
    from app.turn import _es_termino_de_nebulizar, _terminos_por_lineas

    assert _es_termino_de_nebulizar("gotas nebulizar") is True
    assert _es_termino_de_nebulizar("solucion para inhalacion") is True
    assert _es_termino_de_nebulizar("gotas oftalmicas") is False
    assert _es_termino_de_nebulizar("budesonida nebulizar") is False  # nombra un fármaco

    assert _terminos_por_lineas("gotas para nebulizar\nomeprazol 20mg") == [
        "inh",
        "omeprazol 20mg",
    ]


def test_gotas_oftalmicas_no_se_convierten_en_nebulizacion():
    """El control: solo cuando el mensaje habla de nebulizar/inhalar."""
    from app.turn import _medicamentos_enumerados, _medicamentos_por_dosis

    nebulizar = (
        "Buen día.\nPrecio de la pregabalina de 75 o de 150 MG.\n"
        "Precio de las gotas para nebulizar.\nGracias."
    )
    assert "inh" in _medicamentos_por_dosis(nebulizar)
    assert "inh" in _medicamentos_enumerados(nebulizar)

    oftalmicas = "precio de las gotas oftalmicas clarasol y omeprazol 20 mg"
    assert all("inh" not in t for t in _medicamentos_enumerados(oftalmicas))


def test_el_encabezado_inh_se_lee_para_nebulizar():
    from app.turn import _encabezado_de_nebulizacion

    assert _encabezado_de_nebulizacion("INH\n💊 1. BROMURO DE IPRATROPIO") == (
        "PARA NEBULIZAR\n💊 1. BROMURO DE IPRATROPIO"
    )
    assert _encabezado_de_nebulizacion("OMEPRAZOL\n💊 1. X") == "OMEPRAZOL\n💊 1. X"


def test_la_lista_de_nebulizar_se_titula_para_nebulizar():
    from app.tools import _formatear_lista_productos

    p = [{"producto": "DUOVENT X15ML SOL INH", "nombre": "DUOVENT X15ML SOL INH",
          "precio": 27.5, "precioBs": 26142.0}]
    assert _formatear_lista_productos(p, "inh").splitlines()[0] == "PARA NEBULIZAR"
    assert _formatear_lista_productos(p, "omeprazol").splitlines()[0] == "OMEPRAZOL"


def test_dos_dosis_alternativas_se_buscan_por_separado():
    """«pregabalina de 75 o de 150 MG» se fundía en «pregabalina 75 150 mg» y solo salían las
    de 150 («No tengo de 75 mg. Lo tengo en: 150 mg») teniendo las de 75 en existencia."""
    from app.turn import _medicamentos_por_dosis

    msg = (
        "Buen día.\nPrecio de la pregabalina de 75 o de 150 MG.\n"
        "Precio de las gotas para nebulizar.\nGracias."
    )
    assert _medicamentos_por_dosis(msg) == [
        "pregabalina 75 mg",
        "pregabalina 150 mg",
        "inh",
    ]
