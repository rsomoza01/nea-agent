"""La conversación pura no es un medicamento: «por casualidad tendrás…».

Caso real (provider 36, 2026-11-30 10:53). Tras mostrar una lista coherente de
NIFEDIPINA y SULTAMICILINA, el cliente escribió:

    "Hola buen día, amiga por casualidad tendrás estos medicamentos por fa"

y recibió:

    "⚠️ No tengo CASUALIDAD TENDRAS. No te ofrezco otro medicamento parecido para no
     confundirte: son cosas distintas. ¿Me confirmas el nombre tal como viene en la caja…?"

El mensaje no nombra NINGÚN medicamento —se refiere a los que ya le mostramos—, pero el
troceo dejó «casualidad tendras» y lo buscó en el catálogo.

Faltaban justo las formas que usó el cliente:
  · `tendras|tendrás` (en el vocabulario estaban `tendra|tendrá|tendran|tendrán`)
  · `casualidad`
  · `amig[oa]s?`, `señor/señora`
  · `por fa` con espacio (solo estaba `porfa`)
  · los demostrativos `estos/estas/esos/esas` cuando acompañan a «medicamentos»

Lo que NO debe cambiar: un fármaco con esas palabras alrededor sigue buscándose.
"""

from app.turn import _extraer_termino_medicamento, _sin_motivo


def _termino(texto: str):
    return _extraer_termino_medicamento(_sin_motivo(texto)) or None


def test_la_frase_reportada_no_deja_termino():
    texto = "Hola buen día, amiga por casualidad tendrás estos medicamentos por fa"
    assert _termino(texto) is None, _termino(texto)


def test_sin_farmaco_no_hay_nada_que_buscar():
    """«estos», «esos» + «medicamentos» describen la lista ya mostrada, no un producto."""
    for texto in (
        "esos medicamentos los tienes",
        "y estos otros también",
        "por casualidad tendrás estos medicamentos",
    ):
        assert _termino(texto) is None, (texto, _termino(texto))


def test_las_formas_del_cliente_no_son_farmaco():
    for texto in (
        "por casualidad tendrás ibuprofeno",
        "disculpe, tendrás losartan",
        "señora, tendrá ibuprofeno 400 mg",
        "amigo necesito losartan 50 mg",
        "si por favor nifedipina 30",
        "de pronto tienes atamel",
        "quizás tendrás sultamicilina",
        "tal vez manejas nifedipina",
        "por si acaso tienes ketoprofeno",
    ):
        termino = _termino(texto)
        assert termino, texto
        bajo = termino.lower()
        for prohibida in ("casualidad", "tendras", "tendrás", "amiga", "amigo", "senora",
                          "señora", "quizas", "quizás", "pronto", "estos", "esos"):
            assert prohibida not in bajo, (texto, termino)


def test_el_farmaco_sobrevive_a_la_conversacion():
    assert _termino("por casualidad tendrás nifedipina") == "nifedipina"
    assert _termino("señora, tendrá ibuprofeno 400 mg") == "ibuprofeno 400 mg"
    assert _termino("de pronto tienes atamel") == "atamel"


def test_controles_de_no_regresion_del_vocabulario():
    assert _termino("tienes atamel forte?") == "atamel forte"
    assert _termino("busco candesartan 16 mg") == "candesartan 16 mg"
    assert _termino("un empaque llamativo") == "empaque llamativo"
    # «vitamina e» no se parte por la conjunción
    assert _termino("tienes vitamina e") == "vitamina e"
