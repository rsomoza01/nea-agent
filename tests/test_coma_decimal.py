"""La coma decimal es un PUNTO, no un separador de lista.

Caso real (provider 36, 2026-12-01 12:17):

    cliente: "bisoprolor 2,5 mg"
    agente : "⚠️ No tengo de 2 mg. Lo tengo en: 1.25 mg, 2.5 mg, 5 mg, 6.25 mg, 10 mg."

La coma se leía como separador de lista al trocear (`re.split(r"[,;]+")`), así que el
término quedaba «bisoprolor 2» y la dosis «2». El aviso de concentración agotada comparaba
«2» contra las que hay, no la encontraba y avisaba — negando justo la que el cliente había
pedido (2,5 mg existe y es la que quería).

Regla: se convierte en punto SOLO la coma entre dígitos y sin espacios. «500, 850» (dos
concentraciones) y «2, 3 cajas» siguen siendo listas.
"""

from app.tools import _quitar_saludos
from app.turn import (
    _aviso_dosis_agotada,
    _coma_decimal,
    _filtrar_por_dosis,
    _medicamentos_con_dosis,
    _medicamentos_enumerados,
)

BISOPROLOL = [
    {"producto": f"BISOPROLOL {d} MG X 30 TAB"} for d in ("1.25", "2.5", "5", "6.25", "10")
]


def test_la_coma_entre_digitos_es_decimal():
    assert _coma_decimal("bisoprolor 2,5 mg") == "bisoprolor 2.5 mg"
    assert _coma_decimal("bisoprolol 12,5 mg") == "bisoprolol 12.5 mg"
    assert _coma_decimal("6,25") == "6.25"


def test_la_coma_de_lista_no_se_toca():
    assert _coma_decimal("esoz, leprit") == "esoz, leprit"
    assert _coma_decimal("atamel 500, 850 mg") == "atamel 500, 850 mg"
    assert _coma_decimal("quiero 2, 3 cajas") == "quiero 2, 3 cajas"


def test_la_dosis_se_lee_completa():
    assert _medicamentos_con_dosis("bisoprolor 2,5 mg") == [("bisoprolor 2.5 mg", "2.5 mg")]
    assert _medicamentos_con_dosis("bisoprolol 12,5 mg") == [("bisoprolol 12.5 mg", "12.5 mg")]
    # con punto ya funcionaba y tiene que seguir igual
    assert _medicamentos_con_dosis("bisoprolol 2.5 mg") == [("bisoprolol 2.5 mg", "2.5 mg")]


def test_no_avisa_de_una_concentracion_que_si_tiene():
    assert _aviso_dosis_agotada(BISOPROLOL, "2.5") == ""
    # y el filtro deja solo la que pidió
    filtrados = _filtrar_por_dosis(BISOPROLOL, "2.5")
    assert [p["producto"] for p in filtrados] == ["BISOPROLOL 2.5 MG X 30 TAB"]


def test_sigue_avisando_cuando_la_concentracion_no_existe():
    aviso = _aviso_dosis_agotada(BISOPROLOL, "2")
    assert aviso.startswith("⚠️ No tengo de 2 mg")
    assert "2.5 mg" in aviso


def test_quitar_saludos_no_rompe_los_decimales():
    """`_quitar_saludos` re-unía los tokens y 'bisoprolol 2.5 mg' salía '2 5 mg'.

    Medido en producción (2026-12-01 16:28): el log decía
        término 'bisoprolol 2,5 mg' → limpio 'bisoprolol 2 5 mg' (quité saludos)
    y el buscador devolvía solo la familia de 5 mg.
    """
    assert _quitar_saludos("bisoprolol 2.5 mg") == "bisoprolol 2.5 mg"
    assert _quitar_saludos("bisoprolol 1.25 mg") == "bisoprolol 1.25 mg"
    assert _quitar_saludos("atorvastatina 12.5 mg") == "atorvastatina 12.5 mg"
    # y sigue quitando el saludo del inicio
    assert _quitar_saludos("epa panadol") == "panadol"
    assert _quitar_saludos("buenos dias, quiero daflon") == "daflon"
    assert _quitar_saludos("hola losartan 50 mg") == "losartan 50 mg"
    assert _quitar_saludos("hola") == ""


def test_las_listas_de_verdad_siguen_partiendo():
    assert _medicamentos_enumerados("esoz, leprit y evigax") == ["esoz", "leprit", "evigax"]
    assert _medicamentos_enumerados("progest, geslutin, utrogestan") == [
        "progest", "geslutin", "utrogestan"
    ]
