"""La marca que abre la caja se busca sola; el aviso de faltantes se lee.

Dos fotos (provider 36, 2026-12-29 09:19): ALIVET PLUS (acetaminofén 650 / dextrometorfano 20 /
fenilefrina 10 / clorfeniramina 4) y LAFARCAINA (cetilpiridinio + lidocaína).
El agente contestó «⚠️ No disponibles: CLORURO CETILPIRIDINIO CLORHIDRATO LIDOCAINA» + 2 jarabes
de dextrometorfano, y perdió el ALIVET PLUS GRANULADO, que SÍ está en el catálogo.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.turn import (  # noqa: E402
    _extraer_terminos_ocr,
    _marca_al_frente_de_la_linea,
    _nombre_legible_de_falta,
)

ALIVET = (
    'OCR de la imagen: "Alivet PLUS  \nAcetaminofén 650 mg, Dextrometorfano Bromhidrato 20 mg, '
    'Fenilefrina Clorhidrato 10 mg, Clorfenamina Maleato 4 mg\n10 Comprimidos recubiertos"'
)


def test_la_marca_de_la_caja_se_busca_sola():
    terminos = _extraer_terminos_ocr(ALIVET)
    assert "alivet plus" in terminos, terminos


def test_una_linea_corta_no_gana_un_termino_extra():
    """«ACIDO FOLICO 5 MG X 10 TABLETAS» ya lleva su nombre al frente."""
    assert _extraer_terminos_ocr('OCR de la imagen: "ACIDO FOLICO 5 MG X 10 TABLETAS"') == [
        "acido folico 5 mg 10 tabletas"
    ]


def test_la_marca_son_una_o_dos_palabras():
    assert _marca_al_frente_de_la_linea(
        "Alivet PLUS Acetaminofen 650 mg Dextrometorfano Bromhidrato 20 mg"
    ) == "Alivet PLUS"
    # una línea que ya empieza por la dosis no tiene marca
    assert _marca_al_frente_de_la_linea("DEXTROMETORFANO 15MG/5ML") == ""


def test_el_aviso_de_faltantes_no_pega_la_composicion_entera():
    assert _nombre_legible_de_falta(
        "cloruro cetilpiridinio clorhidrato lidocaina 16 pastillas"
    ) == "CLORURO CETILPIRIDINIO CLORHIDRATO"
    assert _nombre_legible_de_falta("isorgan") == "ISORGAN"
    assert _nombre_legible_de_falta("notolac subligual 30mg") == "NOTOLAC SUBLIGUAL 30MG"


def test_la_marca_se_corta_antes_de_la_sal_de_la_composicion():
    """«Lafarcaina Cloruro de Cetilpiridinio…» → la marca es «Lafarcaina», no «Lafarcaina Cloruro»."""
    assert _marca_al_frente_de_la_linea(
        "lafarcaina cloruro cetilpiridinio clorhidrato lidocaina alivio 16 pastillas"
    ) == "lafarcaina"


def test_las_dos_fotos_traen_las_dos_marcas():
    alivet = (
        'Alivet PLUS  \nAcetaminofén 650 mg, Dextrometorfano Bromhidrato 20 mg, '
        'Fenilefrina Clorhidrato 10 mg, Clorfenamina Maleato 4 mg\n10 Comprimidos recubiertos'
    )
    lafar = (
        'Lafarcaina\nCloruro de Cetilpiridinio 2 mg - Clorhidrato de Lidocaína 1,5 mg\n'
        'ALIVIO PARA LA GARGANTA IRRITADA\n16 pastillas'
    )
    texto = (
        '[El lead mandó una imagen. OCR de la imagen: "' + alivet + '"]\n'
        '[El lead mandó una imagen. OCR de la imagen: "' + lafar + '"]\n'
        'precio'
    )
    terminos = _extraer_terminos_ocr(texto)
    assert "alivet plus" in terminos and "lafarcaina" in terminos, terminos
    # «recubiertos» no puede quedar como término suelto (salía como «No disponibles: RECUBIERTOS»)
    assert "recubiertos" not in terminos
    assert not any(t.strip() == "recubiertos" for t in terminos), terminos
