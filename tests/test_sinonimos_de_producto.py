"""El cliente dice la palabra de su país y el catálogo guarda otra.

Caso real (provider 04 = Farmacia VIP, 2026-11-19 18:16). El cliente escribió
"Tapabocas" —lo que se dice en Venezuela— y el catálogo las tiene como MASCARILLA.
El agente respondió:

    "No tengo información confirmada sobre ese medicamento en este momento y no quiero
     darte datos incorrectos… ¿Cuál es el medicamento que buscas?"

Con cuatro mascarillas en el catálogo. El cliente no supo que sí había y la venta no se
cerró: el problema no era el catálogo, era el VOCABULARIO.

Esto no es el registro de alias de medicamentos (`app/aliases.py` + `med_aliases`, que
resuelve marca → principio activo con criterio clínico): aquí es el mismo objeto con otro
nombre según el país.
"""

from app.tools import _con_sinonimo_conocido


def test_tapabocas_es_mascarilla_y_se_avisa():
    termino, aviso = _con_sinonimo_conocido("Tapabocas")
    assert termino == "mascarilla"
    assert "MASCARILLA" in aviso
    # El aviso tiene que reconocer que se le entendió, no cambiar de tema en silencio.
    assert "a lo que te refieres" in aviso


def test_las_otras_formas_de_decirlo():
    for palabra in ("tapaboca", "Barbijo", "barbijos", "cubrebocas", "cubreboca", "nasobuco"):
        termino, aviso = _con_sinonimo_conocido(palabra)
        assert termino == "mascarilla", palabra
        assert aviso, palabra


def test_el_plural_no_rompe_la_busqueda():
    assert _con_sinonimo_conocido("mascarillas")[0] == "mascarilla"


def test_se_sustituye_solo_el_token_conocido():
    """'tapabocas quirurgico' no debe perder el calificativo."""
    termino, aviso = _con_sinonimo_conocido("tapabocas quirurgico")
    assert termino == "mascarilla quirurgico"
    assert aviso


def test_lo_que_no_es_sinonimo_no_se_toca():
    for palabra in ("Mascarilla", "Tensiometro", "atamel", "losartan potasico", ""):
        termino, aviso = _con_sinonimo_conocido(palabra)
        assert termino == palabra, palabra
        assert aviso == "", palabra


def test_la_pildora_del_dia_despues_es_levonorgestrel():
    """Provider 04, 2026-12-09 16:50: «Tienen pastillas del día después?» → «No tengo
    PASTILLAS DEL DESPUES», con LEVONORGESTREL 1.5 X 1 OVERNOL en el catálogo. Y buscar
    «dia despues» a secas devuelve antigripales (FIN-AL-GRIP DIA, TERAGRIP, NOXPIRIN)."""
    for forma in (
        "pastillas del día después",
        "pastilla del dia despues",
        "píldora del día después",
        "pildoras del dia despues",
        "pastillas de emergencia",
        "anticonceptivo de emergencia",
        "dia despues",
        "dia d",
        "Diad",
        # el troceo se come «dia» (palabra funcional): esta es la forma que llega de verdad
        "pastillas del despues",
        "pastilla del despues",
        "pildora del despues",
    ):
        termino, aviso = _con_sinonimo_conocido(forma)
        assert termino == "levonorgestrel", forma
        assert "LEVONORGESTREL" in aviso, forma


def test_la_pildora_no_se_lleva_por_delante_otros_productos_con_dia():
    """«DIA» a secas no es la píldora: es un montón de antigripales."""
    for palabra in ("dia", "fin-al-grip dia", "pastillas para la gripe", "teragrip dia"):
        termino, aviso = _con_sinonimo_conocido(palabra)
        assert termino == palabra, palabra
        assert aviso == "", palabra


def test_no_se_confunde_un_sinonimo_dentro_de_otra_palabra():
    """'tapabocas' no debe dispararse dentro de un nombre más largo."""
    termino, aviso = _con_sinonimo_conocido("tapabocasplus")
    assert termino == "tapabocasplus"
    assert aviso == ""


def test_el_guard_de_otro_farmaco_respeta_el_sinonimo():
    """Buscar 'tapabocas' y cotizar 'MASCARILLA' NO es cotizar otra cosa.

    Sin esto, justo después de encontrar el producto por su otro nombre, el guard
    contestaba "⚠️ No tengo TAPABOCAS" (medido en producción el 2026-11-20 tras
    desplegar la tabla de sinónimos: el producto aparecía y el aviso lo negaba).
    """
    from app.turn import _farmaco_distinto

    class _Rt:
        busqueda_por_principio = False
        busqueda_por_sinonimo = True
        last_term = "mascarilla"
        last_products = [{"nombre": "MASCARILLA KN95 P/NIÑAS ROSADA"}]

    assert _farmaco_distinto("Tapabocas", _Rt()) is None

    class _Rt2(_Rt):
        busqueda_por_sinonimo = False

    # Sin la marca de sinónimo el guard sigue opinando (no se desactiva por accidente).
    assert _farmaco_distinto("Tapabocas", _Rt2()) == "tapabocas"


def test_el_guard_de_otro_farmaco_sobrevive_a_una_segunda_busqueda():
    """El flag `busqueda_por_sinonimo` se apaga con la búsqueda siguiente; el mapa no.

    Provider 04, 2026-12-10: «pastillas del día después» se traducía a levonorgestrel, el
    turno hacía una segunda búsqueda y `_farmaco_distinto` negaba el producto:
    «No tengo PASTILLAS DEL DESPUES» con LEVONORGESTREL cotizado delante.
    """
    from types import SimpleNamespace

    from app.turn import _vino_de_un_sinonimo

    runtime = SimpleNamespace(
        sinonimos_usados={
            "pastilla del dia despues": "levonorgestrel",
            "diad": "levonorgestrel",
        }
    )
    assert _vino_de_un_sinonimo("pastillas del despues", runtime) is True
    assert _vino_de_un_sinonimo("pastilla del día después", runtime) is True
    assert _vino_de_un_sinonimo("Diad", runtime) is True
    # lo que NO vino de una traducción sigue su curso normal
    assert _vino_de_un_sinonimo("atamel", runtime) is False
    assert _vino_de_un_sinonimo("", runtime) is False
    # y sin traducciones en el turno, tampoco
    assert _vino_de_un_sinonimo("pastillas del despues", SimpleNamespace()) is False


def test_el_vocabulario_se_reconoce_en_lo_que_escribe_el_cliente():
    """No solo en el término que pasa el LLM: la traducción puede hacerla él.

    Provider 04, 2026-12-10: la capa de comprensión traducía «pastillas del día después» a
    `levonorgestrel 1.5 mg` antes de llamar a la tool, así que `buscar_medicamento` nunca veía
    el nombre coloquial y el guard de «otro fármaco» negaba el producto. `_sinonimo_en_texto`
    mira el mensaje del cliente.
    """
    from app.tools import _sinonimo_en_texto

    assert _sinonimo_en_texto("Tienen pastillas del día después?") == (
        "pastillas del dia despues",
        "levonorgestrel",
    )
    assert _sinonimo_en_texto("y la píldora del día después?") == (
        "pildora del dia despues",
        "levonorgestrel",
    )
    assert _sinonimo_en_texto("Diad") == ("diad", "levonorgestrel")
    # lo que no es sinónimo no se toca
    assert _sinonimo_en_texto("tienes atamel forte") is None
    assert _sinonimo_en_texto("") is None
