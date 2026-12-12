"""«pastilla osea» y «ser capsulas» no son medicamentos: son la frase del cliente.

Caso real (provider 36, 2026-12-11 18:26). El cliente aclaraba la FORMA del cefadroxilo que
acababa de ver:

    cliente: "Está pastilla amiga, Pero la necesito es en pastilla osea tabletas,
              (no puede ser capsulas)"
    agente : ⚠️ No disponibles en el catálogo: PASTILLA OSEA
             SER  ⚠️ No tengo SER en cápsulas. Lo tengo en: tabletas.
             💊 1. SERVILLETAS MIMLOT X160UND … 13 productos ajenos bajo el título SER

Y en el turno siguiente:

    cliente: "Puedes ver la caja aver si son cápsulas o pastillas por favor"
    agente : ⚠️ No tengo VER AVER PASTILLAS. No te ofrezco otro medicamento parecido…

Todo sale del mismo sitio: `_termino_es_medicamento_plausible` aceptaba «ser», «osea», «aver»,
«ver»… como si fueran nombres de fármaco, así que el troceo los proponía como medicamentos y
el guard de «otro fármaco» los usaba para negar el cefadroxilo que estaba bien cotizado.
"""

from app.tools import _termino_es_medicamento_plausible
from app.turn import _medicamentos_enumerados


def test_la_aclaracion_de_forma_no_produce_medicamentos():
    texto = (
        "Está pastilla amiga , Pero la necesito es en pastilla osea tabletas, "
        "( no puede ser capsulas )"
    )
    assert _medicamentos_enumerados(texto) == []


def test_pedir_ver_la_caja_no_produce_medicamentos():
    assert _medicamentos_enumerados(
        "Puedes ver la caja aver si son cápsulas o pastillas por favor"
    ) == []


def test_las_muletillas_no_son_terminos_de_medicamento():
    for termino in (
        "pastilla osea",
        "ser capsulas",
        "ser",
        "ver aver capsulas pastillas",
        "osea",
        "a ver si",
        "necesito",
        "cajas",
        "ver la caja aver si son capsulas o pastillas por favor",
    ):
        assert _termino_es_medicamento_plausible(termino) is False, termino


def test_los_medicamentos_de_verdad_siguen_pasando():
    for termino in (
        "cefadroxilo 500 mg",
        "seretide 25/250",
        "serum facial",
        "verapamilo 80 mg",
        "sertralina 50",
        "caja de jeringas 3cc",
        "levonorgestrel 1.5 mg",
        "amoxicilina acido clavulanico",
        "vitamina e",
        "omega 3",
    ):
        assert _termino_es_medicamento_plausible(termino) is True, termino


def test_el_dinero_y_el_pedido_no_son_medicamentos():
    """«Si pero los tres medicamentos cuánto es el MONTO TOTAL» recibió
    «⚠️ No tengo MONTO TOTAL. No te ofrezco otro medicamento parecido…» (provider 36,
    2026-12-12 09:08)."""
    for termino in (
        "monto total",
        "total",
        "monto",
        "subtotal",
        "resumen",
        "comprobante",
        "monto total de los tres medicamentos",
    ):
        assert _termino_es_medicamento_plausible(termino) is False, termino
    # los medicamentos de verdad no se tocan
    for termino in ("omega 3", "naproxeno 275", "prednisona 5mg", "vitamina c"):
        assert _termino_es_medicamento_plausible(termino) is True, termino


def test_la_dosis_suelta_refina_el_termino_anterior():
    """El agente preguntó «¿de cuántos mg lo necesitas?» y el cliente contestó «de 5mg»:
    se buscaba «5mg» y el guard de otro fármaco decía «⚠️ No tengo 5MG» justo después de
    mostrar la PREDNISONA (provider 36, 2026-12-12)."""
    from app.tools import _es_solo_dosis

    assert _es_solo_dosis("de 5mg") is True
    assert _es_solo_dosis("500 mg") is True
    assert _es_solo_dosis("de 10 mg") is True
    # sin cifra no hay dosis («una» era el caso peligroso: refinaría a «prednisona una»)
    assert _es_solo_dosis("una") is False
    assert _es_solo_dosis("prednisona 5mg") is False
    assert _es_solo_dosis("omega 3") is False


def test_la_dosis_no_se_cuelga_del_ultimo_si_hay_varios_medicamentos():
    """Con prednisona + omega + naproxeno en el hilo, «de 5mg» se colgó del OMEGA y respondió
    «⚠️ No tengo de 5 mg. Lo tengo en: 1000 mg» (provider 36, 2026-12-12 15:39)."""
    from app.tools import ToolRuntime

    rt = ToolRuntime.__new__(ToolRuntime)
    rt.last_options = [
        {"producto": "PREDNISONA 5MG X30 TAB VO CALOX"},
        {"producto": "OMEGA 3,6,9 1000  MG X 60CAPS HERBAPLANT"},
        {"producto": "NAPROXENO  275 MG X10TAB GENVEN"},
    ]
    assert rt._dosis_es_ambigua() is True          # hay que preguntar de cuál

    rt.last_options = [
        {"producto": "PREDNISONA DIACORT 3MG/ML 60 ML SUSP DISTRILAB"},
        {"producto": "PREDNISONA 5MG X30 TAB VO CALOX"},
        {"producto": "PREDNISONA 50MG X10 TAB VO CALOX"},
    ]
    assert rt._dosis_es_ambigua() is False         # un solo fármaco: se refina sin preguntar
