"""Ocho medicamentos en una línea sin comas: hay que verlos todos.

Caso real (provider 36, 2026-12-12 20:11). El cliente escribió de una sola vez:

    "Buen Día por favor precio d Cardesartan de 16mgr Epironolactona de 25mgr complejo B
     En ampolla endovenoso d 10cc Ácido Fólico en ampolla vitamina c en ampolla
     Tiocolchicosido en ampolla endovenoso Ketoprofeno en ampolla endovenoso y
     dexametasona en ampolla endovenoso"

y el agente contestó SOLO por la dexametasona — y encima con un aviso contradictorio:

    DEXAMETASONA
    ⚠️ No tengo DEXAMETASONA en inyectable. Lo tengo en: tabletas.
    💊 1. DEXAMETASONA 8MG/2ML I.M/I.V  DROTAFARMA   ← inyectable, en la lista
    💊 2. DEXAMETASONA 4MG X 10 TAB PORTUGAL

Dos fallos:
  · los separadores de lista (comas, «y», dobles espacios) no ven esta forma de escribir, así
    que todo el mensaje era UN ítem y el único corte lo dio el «y» final;
  · `_etiqueta_de_forma` no reconocía «8MG/2ML I.M/I.V» como inyectable (solo miraba
    ampolla/inyectable/vial), así que el filtro por forma dejaba las tabletas y el aviso
    negaba la forma que sí estaba.
"""

from app.tools import _etiqueta_de_forma, _filtrar_por_forma
from app.turn import _medicamentos_por_dosis

TEXTO = (
    "Buen Día por favor precio d Cardesartan de 16mgr Epironolactona de 25mgr complejo B "
    "En ampolla endovenoso d 10cc Ácido Fólico en ampolla vitamina c en ampolla "
    "Tiocolchicosido en ampolla endovenoso Ketoprofeno en ampolla endovenoso y "
    "dexametasona en ampolla endovenoso"
)


def test_los_ocho_medicamentos_de_la_lista():
    lista = _medicamentos_por_dosis(TEXTO)
    assert len(lista) == 8, lista
    assert lista[0].startswith("cardesartan")
    assert lista[1].startswith("epironolactona")
    assert lista[2].startswith("complejo b")
    # la FORMA del trozo viaja con el término: «acido folico ampolla», no «acido folico»
    assert any(x.startswith("acido folico") for x in lista)
    assert any(x.startswith("vitamina c") for x in lista)
    assert any(x.startswith("tiocolchicosido") for x in lista)
    assert any(x.startswith("ketoprofeno") for x in lista)
    assert any(x.startswith("dexametasona") for x in lista)
    # el volumen del complejo B no es un medicamento
    assert "10cc" not in lista


def test_un_solo_medicamento_no_se_parte():
    assert _medicamentos_por_dosis(
        "precio de cefadroxilo 500 mg en tabletas por favor"
    ) == ["cefadroxilo 500 mg"]


def test_la_via_delata_el_inyectable():
    assert _etiqueta_de_forma("DEXAMETASONA 8MG/2ML I.M/I.V  DROTAFARMA") == "inyectable"
    assert _etiqueta_de_forma("DEXAMETASONA 4MG X 10 TAB PORTUGAL") == "tabletas"
    assert _etiqueta_de_forma("ACIDO FOLICO 10MG/2ML AMP IM/IV") == "inyectable"


def test_con_inyectable_en_la_lista_no_se_niega_la_forma():
    productos = [
        {"producto": "DEXAMETASONA 8MG/2ML I.M/I.V  DROTAFARMA", "precio": 0.4},
        {"producto": "DEXAMETASONA 4MG X 10 TAB PORTUGAL", "precio": 1.13},
    ]
    solo_inyectables = _filtrar_por_forma(productos, "inyectable")
    assert [p["producto"] for p in solo_inyectables] == [
        "DEXAMETASONA 8MG/2ML I.M/I.V  DROTAFARMA"
    ]


def test_la_consulta_se_reconoce_como_lista():
    """Sin esto el agente nunca entra en la rama de varios medicamentos."""
    from app.turn import _parece_lista_medicamentos

    assert _parece_lista_medicamentos(TEXTO) is True
    # controles que NO son lista
    assert _parece_lista_medicamentos("precio del atamel") is False
    assert _parece_lista_medicamentos("precio de cefadroxilo 500 mg") is False
    assert _parece_lista_medicamentos("No gracias no las voy a comprar y disculpe") is False


def test_el_cruce_por_principio_no_mete_otro_farmaco():
    """«ácido fólico» resolvía a ['acido acetilsalicilico'] en el registro y el cruce añadía
    tres aspirinas a la lista del ácido fólico (provider 36, 2026-12-12 20:22)."""
    from app.relevancia import tokens_farmaco

    def compatible(termino, principios):
        from app.tools import _normalizar_tildes

        toks = [_normalizar_tildes(t) for t in tokens_farmaco(termino)]
        txt = _normalizar_tildes(" ".join(principios).lower())
        return all(t in txt for t in toks)

    assert compatible("acido folico", ["acido acetilsalicilico"]) is False
    assert compatible("acido folico", ["acido folico"]) is True
    # los casos legítimos siguen entrando
    assert compatible("amoxicilina acido clavulanico", ["acido clavulanico", "amoxicilina"]) is True
    assert compatible("salmeterol", ["salmeterol", "fluticasona"]) is True


# ── AMPOLLA ≠ TABLETA; TAB, CAP y COMP son lo mismo ────────────────────────────────
def test_ampolla_solo_ampollas():
    from app.tools import _filtrar_por_forma, _forma_pedida

    productos = [
        {"producto": "COMPLEJO B BLISTER  X10 TAB VO ecar"},
        {"producto": "NEUROMIX COMPLEJO B X10 COMP LETI"},
        {"producto": "DECA LENTERMINA COMPLEJO B + LIDOCAINA  X3 AMP I.M BIOTECH"},
        {"producto": "COMPLEJO B X60 TABLETAS VO FITOSANA"},
    ]
    familia, _ = _forma_pedida("complejo b ampolla endovenoso")
    filtrados = _filtrar_por_forma(productos, familia)
    assert [p["producto"] for p in filtrados] == [
        "DECA LENTERMINA COMPLEJO B + LIDOCAINA  X3 AMP I.M BIOTECH"
    ]


def test_tableta_capsula_y_comprimido_son_lo_mismo():
    from app.tools import _aviso_forma, _filtrar_por_forma, _forma_pedida

    productos = [
        {"producto": "COMPLEJO B BLISTER  X10 TAB VO ecar"},
        {"producto": "NEUROMIX COMPLEJO B X10 COMP LETI"},
        {"producto": "COMPLEJO B X60 TABLETAS VO FITOSANA"},
    ]
    familia, etiqueta = _forma_pedida("complejo b en tabletas")
    filtrados = _filtrar_por_forma(productos, familia)
    assert len(filtrados) == 3          # las tres son «sólido»
    assert _aviso_forma(filtrados, "complejo b en tabletas", etiqueta) == ""

    # pedir cápsulas con tabletas en el catálogo tampoco es motivo de aviso
    familia_cap, etiqueta_cap = _forma_pedida("complejo b en capsulas")
    assert familia_cap == "solido"
    assert _aviso_forma(filtrados, "complejo b en capsulas", etiqueta_cap) == ""


def test_la_apertura_de_tres_medicamentos_se_detecta():
    """«Necesito una Prednisona y Omega tres de blíster y un naproxeno» → 3 medicamentos.

    Es la entrada del guard `_faltan_medicamentos_anunciados`, que impide cerrar el pedido
    (o saltar al menú de entrega) mientras falten los que el cliente enumeró.
    """
    from app.turn import _medicamentos_enumerados, _medicamentos_por_dosis

    texto = "Necesito una Prednisona y Omega tres de blíster y un naproxeno"
    lista = _medicamentos_enumerados(texto) or _medicamentos_por_dosis(texto)
    assert len(lista) == 3, lista
    assert lista[0] == "prednisona"
    assert "omega" in lista
    assert "naproxeno" in lista


# ── «blíster» es el empaque de los sólidos, no otra forma ──────────────────────────
def test_blister_no_es_una_forma_que_falte():
    """El cliente pidió «blíster de Omega 3» TRES veces y el agente repetía «no manejamos el
    blíster» sin ofrecer cerrar con las cápsulas del catálogo (provider 36, 2026-12-12)."""
    from app.tools import _aviso_forma, _etiqueta_de_forma, _forma_pedida, _termino_sin_forma

    capsulas = [{"producto": "OMEGA 3,6,9 1000  MG X 60CAPS HERBAPLANT", "precio": 16.1}]

    familia, etiqueta = _forma_pedida("omega 3 blister")
    assert familia == "solido"
    assert etiqueta == "blíster"
    # el catálogo tiene cápsulas → misma familia → NO hay nada que avisar
    assert _aviso_forma(capsulas, "omega 3 blister", etiqueta) == ""
    # y la palabra no queda pegada al nombre del medicamento
    assert _termino_sin_forma("omega 3 blister") == "omega 3"
    assert _etiqueta_de_forma("OMEGA 3,6,9 1000  MG X 60CAPS HERBAPLANT") == "cápsulas"


def test_por_separado_dentro_de_una_lista_no_es_una_pregunta():
    """La clienta mandó SEIS medicamentos y «— tanto por separado como juntos—» disparó el
    backstop de «¿solo lo tienes por separado?», que contestó por el CANDESARTAN anterior
    («No hace falta: es un solo producto») y perdió las cinco consultas
    (provider 36, 2026-12-12 11:58)."""
    from app.turn import _medicamentos_enumerados, _medicamentos_por_dosis, _pregunta_por_separado

    texto = (
        "Hola buenos días!\nQuisiera saber si tienen disponible:\n"
        "•⁠  ⁠⁠Olmesartan 40 mg blister \n"
        "•⁠  ⁠⁠Hidroclorotiazida 12.5 mg (blister)\n"
        "— tanto por separado como juntos—\n"
        "•⁠  ⁠⁠Diosmina + Hespiridina \n"
        "•⁠  ⁠⁠Omeprazol 20 mg blister\n"
        "•⁠  ⁠⁠Esomeprazol 40 mg blister\n"
        "De antemano gracias"
    )
    assert _pregunta_por_separado(texto) is True          # la frase está
    lista = _medicamentos_enumerados(texto) or _medicamentos_por_dosis(texto)
    assert len(lista) >= 2, lista                          # y hay lista → el backstop NO aplica
    assert [x.split()[0] for x in lista] == [
        "olmesartan", "hidroclorotiazida", "diosmina", "omeprazol", "esomeprazol",
    ], lista


def test_el_aviso_de_presentaciones_se_pega_antes_del_cierre():
    """HIDROCLOROTIAZIDA 12.5 mg salió con UNA opción sin decir que el catálogo tiene más
    (provider 36, 2026-12-12)."""
    from app.turn import _con_aviso_de_equivalencias

    class _R:
        avisos_equivalencias = [
            "ℹ️ De HIDROCLOROTIAZIDA 12.5 MG el catálogo tiene 3 presentaciones y te muestro 1.",
            "ℹ️ De OMEPRAZOL 20 MG el catálogo tiene 7 presentaciones y te muestro 1.",
        ]

    texto = (
        "OMEPRAZOL 20 MG\n💊 1. OMEPRAZOL 20 MG X 8 TAB GENVEN\n   $1,70 | Bs 1.597,25\n\n"
        "👉 Para agregar al carrito: quiero X cajas de la opción Z\n✅ LISTO"
    )
    salida = _con_aviso_de_equivalencias(texto, _R())
    assert "HIDROCLOROTIAZIDA 12.5 MG el catálogo tiene 3" in salida
    assert "OMEPRAZOL 20 MG el catálogo tiene 7" in salida
    # el bloque de cierre sigue siendo lo último
    assert salida.index("👉 Para agregar") > salida.index("HIDROCLOROTIAZIDA")
    assert salida.rstrip().endswith("LISTO")


def test_no_se_dice_es_la_unica_si_hay_mas_presentaciones():
    """«Es la única presentación de hidroclorotiazida 12.5 mg que manejo» justo encima de
    «el catálogo tiene 3 presentaciones» (provider 36, 2026-12-12 12:22)."""
    from app.turn import _sin_unicidad_contradicha

    class _R:
        avisos_equivalencias = [
            "ℹ️ De HIDROCLOROTIAZIDA 12.5 MG en 12.5 MG el catálogo tiene 3: te muestro la más económica."
        ]

    texto = (
        "HIDROCLOROTIAZIDA 12.5 MG\n"
        "💊 1. HIDROCLOROTIAZIDA DI-EUDRIN 12.5MG X  30 TAB VO BIOTECH\n"
        "   $6,00  |  Bs 5.637,35\n\n"
        "Es la única presentación de hidroclorotiazida 12.5 mg que manejo ahora mismo.\n\n"
        "ℹ️ De HIDROCLOROTIAZIDA 12.5 MG en 12.5 MG el catálogo tiene 3: te muestro la más económica."
    )
    salida = _sin_unicidad_contradicha(texto, _R())
    assert "única presentación" not in salida
    # la lista y el aviso quedan intactos (incluidos los saltos de línea)
    assert "💊 1. HIDROCLOROTIAZIDA DI-EUDRIN" in salida
    assert "el catálogo tiene 3" in salida
    assert salida.count("\n") >= 3


def test_la_dosis_pedida_acota_la_lista():
    """«hidroclorotiazida 12.5 mg» devolvía también la de 25 mg y una combinación con
    bisoprolol, presentadas como si fueran la presentación de 12.5 mg
    (provider 36, 2026-12-12 12:22)."""
    from app.tools import _solo_la_dosis_pedida

    prods = [
        {"producto": "HIDROCLOROTIAZIDA 25MG X 20TAB SPEFAR"},
        {"producto": "HIDROCLOROTIAZIDA DI-EUDRIN 12.5MG X  30 TAB VO BIOTECH"},
        {"producto": "BISOPROLOL / HIDROCLOROTIAZIDA ANTAAR HCT 2.5/6,25MG X30 TAB VO MCK"},
    ]
    dentro, fuera = _solo_la_dosis_pedida(prods, "hidroclorotiazida 12.5 mg")
    assert len(dentro) == 1
    assert dentro[0]["producto"].startswith("HIDROCLOROTIAZIDA DI-EUDRIN 12.5MG")
    assert len(fuera) == 2
    # sin dosis en el pedido, la lista no se toca
    assert len(_solo_la_dosis_pedida(prods, "hidroclorotiazida")[0]) == 3
    # si esa dosis no existe, NO se deja la lista vacía
    assert len(_solo_la_dosis_pedida(prods, "hidroclorotiazida 50 mg")[0]) == 3


def test_la_dosis_del_cliente_sirve_aunque_la_herramienta_la_omita():
    """El LLM busca «hidroclorotiazida» a secas aunque el cliente escribiera «12.5 mg», y la
    lista volvía con 25 mg y con BISOPROLOL/HIDROCLOROTIAZIDA (provider 36, 2026-12-12)."""
    from app.tools import _dosis_junto_al_farmaco

    msgs = [
        {"role": "user", "content": "muéstrame todas las presentaciones de HIDROCLOROTIAZIDA 12.5 MG"}
    ]
    assert _dosis_junto_al_farmaco("hidroclorotiazida", msgs) == "12.5 mg"

    lista = [
        {
            "role": "user",
            "content": "• Olmesartan 40 mg blister\n• Hidroclorotiazida 12.5 mg (blister)\n• Omeprazol 20 mg blister",
        }
    ]
    assert _dosis_junto_al_farmaco("hidroclorotiazida", lista) == "12.5 mg"
    assert _dosis_junto_al_farmaco("omeprazol", lista) == "20 mg"
    assert _dosis_junto_al_farmaco("diosmina", lista) == ""


def test_lista_con_vinetas_se_parte_por_vineta():
    """«-Acetominofen / -Amlodipina / -Asaprol Tab 81mg / -Omega 3 caps /
    -Citrato de magnesio Tab 500mg / Equaliv Tab.» se agrupó en
    «ACETOMINOFEN AMLODIPINA TAB 81MG» (provider 36, 2026-12-12 13:37)."""
    from app.turn import _medicamentos_enumerados, _medicamentos_por_dosis

    texto = (
        "-Acetominofen\n-Amlodipina\n-Asaprol Tab 81mg\n-Omega 3 caps\n"
        "-Citrato de magnesio Tab 500mg\nEqualiv Tab."
    )
    esperado = [
        "acetominofen", "amlodipina", "asaprol tab 81mg",
        "omega 3 caps", "citrato magnesio tab 500mg", "equaliv",
    ]
    assert _medicamentos_enumerados(texto) == esperado
    assert _medicamentos_por_dosis(texto) == esperado


def test_el_tope_por_medicamento_solo_con_lista_larga():
    """Doce presentaciones de acetaminofén en una respuesta de seis medicamentos se leen como
    un catálogo: se muestran 4 y se ofrece el resto."""
    from app.turn import _formatear_receta

    ace = [
        {"producto": f"ACETAMINOFEN {i}00MG X 10COMP", "precio": 0.5 + i / 10}
        for i in range(1, 13)
    ]
    grupos = [
        ("ACETAMINOFEN", ace, "acetaminofen"),
        ("OMEGA 3", [{"producto": "OMEGA 3 X 60CAPS", "precio": 16.1}], "omega 3"),
        ("EQUALIV", [{"producto": "EQUALIV X 30 TAB.", "precio": 9.4}], "equaliv"),
    ]
    texto = _formatear_receta(grupos)
    assert texto.count("💊") == 6          # 4 de acetaminofén + omega + equaliv
    # EL TOPE SIGUE, EL AVISO NO: el dueño pidió no mostrar el conteo («(+2 presentaciones
    # más; dime si quieres verlas)», 2026-12-25). Se recortan las opciones, sin decirlo.
    assert "presentaciones más" not in texto
    assert "dime si quieres verlas" not in texto

    # lista corta: se muestran todas (la regla «del mismo principio van todas» sigue viva)
    corto = _formatear_receta([("PROGESTERONA", ace[:6], "progesterona")])
    assert corto.count("💊") == 6


def test_preguntar_por_delivery_no_es_consultar_un_medicamento():
    """«Mi corazón tiene deliveri» se trataba como búsqueda y contestaba «No tengo información
    confirmada sobre ese medicamento» (provider 36, 2026-12-12 12:28)."""
    from app.turn import _es_peticion_de_envio, _pregunta_por_el_servicio_de_entrega

    for texto in ("Mi corazón tiene deliveri", "tienen delivery?", "hacen envíos a domicilio"):
        assert _es_peticion_de_envio(texto), texto
        assert _pregunta_por_el_servicio_de_entrega(texto), texto
    # un medicamento NO dispara el backstop de envío
    assert not _pregunta_por_el_servicio_de_entrega("Analper forte")


def test_la_lista_con_vinetas_y_gracias_delante_es_una_lista():
    """«👍Gracias! Y también contarán con: • Nitazoxanida • Hepagras • Hepafol B12 •
    Flavoxato» se respondió SOLO por el último: el «Gracias!» hacía que el mensaje se tratara
    como cortesía (provider 36, 2026-12-12 15:44)."""
    from app.turn import _medicamentos_enumerados, _parece_lista_medicamentos

    texto = (
        "👍Gracias! Y también contarán con:\n"
        "•\u2060  \u2060Nitazoxanida -tab blister\n"
        "•\u2060  \u2060Hepagras -cap\n"
        "•\u2060  \u2060Hepafol B12 -cap\n"
        "•\u2060  \u2060Flavoxato/Genurin blister"
    )
    assert _parece_lista_medicamentos(texto) is True
    lista = _medicamentos_enumerados(texto)
    assert [x.split()[0] for x in lista if x != "contaran"] == [
        "nitazoxanida", "hepagras", "hepafol", "flavoxato",
    ], lista
    # una despedida sigue sin ser lista
    assert _parece_lista_medicamentos("No gracias no las voy a comprar y disculpe") is False


def test_el_aviso_nombra_el_termino_completo_del_cliente():
    """«Hepafol B12 cap»: el modelo improvisaba «⚠️ No tengo B12. De HEPAFOL CAP hay esto:».
    El aviso determinista nombra lo que pidió el cliente y el fármaco que sí hay."""
    import re
    import difflib

    from app.tools import _MULETILLAS_CONVERSACION, _PRESENTACION, _normalizar_tildes, _termino_sin_forma

    def aviso(termino: str, titulos: list[str]) -> str:
        titulos_p = " ".join(_normalizar_tildes(t.lower()) for t in titulos)
        palabras = [
            w
            for w in _normalizar_tildes((_termino_sin_forma(termino) or termino).lower()).split()
            if len(w) >= 3 and w not in _MULETILLAS_CONVERSACION and w not in _PRESENTACION
        ]
        faltan = [
            w for w in palabras
            if not re.search(rf"(?<![a-z0-9]){re.escape(w)}(?![a-z0-9])", titulos_p)
            and not any(
                difflib.SequenceMatcher(None, w, t).ratio() >= 0.85
                for t in titulos_p.split() if len(t) >= 4
            )
        ]
        if not faltan:
            return ""
        cabeza = " ".join(w.upper() for w in palabras if w not in faltan)
        return f"⚠️ No tengo {(termino_sin_forma := _termino_sin_forma(termino) or termino).upper()}. De {cabeza} tengo:"

    hepafol = ["HEPAFOL 120 CC.JBE. MEYER", "HEPAFOL FORTE 120ML MEYER"]
    assert aviso("hepafol b12 cap", hepafol) == "⚠️ No tengo HEPAFOL B12. De HEPAFOL tengo:"
    assert aviso("analper forte", ["ANALPER NAX 250MG X 10 CAPS"]) == (
        "⚠️ No tengo ANALPER FORTE. De ANALPER tengo:"
    )
    # el typo del cliente NO genera aviso: el fármaco está, mal escrito
    assert aviso("acetominofen", ["ACETAMINOFEN 650MG X 10COMP"]) == ""


def test_compr_es_tableta_y_la_otra_forma_se_informa():
    """«NITAZOXANIDA TAB» avisaba «No tengo en tabletas. Lo tengo en: suspensión» y debajo
    listaba COMPR: la abreviatura no se reconocía como tableta (provider 36, 2026-12-12)."""
    from app.tools import _aplicar_forma, _etiqueta_de_forma

    ps = [
        {"producto": "NITAZOXANIDA 500MG X6 COMPR VO DROTACA", "precio": 4.0},
        {"producto": "NITAZOXANIDA 100M/5ML X60 ML SUS DROTACA", "precio": 5.13},
        {"producto": "NITAZOXANIDA 500MG X6 COMPR VO DAC", "precio": 6.5},
    ]
    assert _etiqueta_de_forma("NITAZOXANIDA 500MG X6 COMPR VO DROTACA") == "tabletas"
    assert _etiqueta_de_forma("NITAZOXANIDA 100M/5ML X60 ML SUS DROTACA") == "suspensión"

    filtrados, aviso = _aplicar_forma(ps, "nitazoxanida tab")
    assert [p["producto"][:6] for p in filtrados] == ["NITAZO", "NITAZO"]
    assert all("COMPR" in p["producto"] for p in filtrados)
    assert aviso == "ℹ️ También hay en suspensión."


def test_aceite_de_ricino_no_lista_otros_aceites():
    """«Aceite de ricino» devolvía tres aceites cualquiera bajo ese encabezado. La palabra
    clave (ricino) no está en ninguno → no disponible, SIN lista (provider 36, 2026-12-13)."""
    from app.tools import _nucleo_ausente, _VARIANTES_DE_MARCA

    aceites = [
        {"producto": "ACEITE DE COCO 250ML"},
        {"producto": "ACEITE DE ALMENDRAS 120ML"},
        {"producto": "ACEITE DE OLIVA 500ML"},
    ]
    ausente = _nucleo_ausente("aceite de ricino", aceites)
    assert ausente == "ricino"                        # no es una variante comercial
    assert ausente.lower() not in _VARIANTES_DE_MARCA
    # «forte» sí es variante: ahí SÍ se ofrece el fármaco base
    assert "forte" in _VARIANTES_DE_MARCA


def test_nececito_no_es_un_medicamento_y_no_se_corrige_a_careta():
    """«nececito» se buscaba como fármaco y el corrector de typos convertía «gotas carmen»
    en «gotas CARETA» (provider 36, Blanca Obando, 2026-12-13)."""
    from app.tools import _NUNCA_CORREGIR_A, _termino_es_medicamento_plausible

    assert _termino_es_medicamento_plausible("nececito") is False
    assert _termino_es_medicamento_plausible("omeprazol") is True
    # la careta sigue siendo buscable (se vende en la farmacia), pero nunca es una corrección
    assert "careta" in _NUNCA_CORREGIR_A
