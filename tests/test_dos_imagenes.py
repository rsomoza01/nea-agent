"""Dos imágenes en el mismo turno: la receta Y la foto de la caja.

Caso de origen (provider 36, 2026-12-16 13:27). La clienta mandó en dos mensajes seguidos una
receta (IBECAR 150 / GLUTAPTIN MET 50/500 / ROZETIM 20/10 / DIOSMINA-HESPERIDINA 450/50) y la foto
de una caja de IRBESARTÁN 150 mg SPEVAR. La respuesta cotizó los cuatro de la receta y **la
segunda imagen no se leyó**: `re.search` devolvía solo el primer marcador OCR.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.turn import _extraer_terminos_ocr, _palabras_de  # noqa: E402

DOS_IMAGENES = (
    'OCR de la imagen: "IBECAR 150MG ( IRBESARTAN 150MG ) GLUTAPTIN MET 50/500MG "'
    ' OCR de la imagen: "IRBESARTAN 150 mg 30 Tabletas Spefar"'
)


def test_lee_las_dos_imagenes():
    """La receta viene en UNA línea (se parte en sus fármacos) y la foto es otra imagen."""
    terminos = _extraer_terminos_ocr(DOS_IMAGENES)
    assert "ibecar 150mg" in terminos, terminos
    assert any("glutaptin" in t for t in terminos), terminos
    assert any("irbesartan 150 mg 30 tabletas spefar" == t for t in terminos), terminos


def test_una_sola_imagen_sigue_igual():
    assert _extraer_terminos_ocr(
        'OCR de la imagen: "ACIDO FOLICO 5 MG X 10 TABLETAS"'
    ) == ["acido folico 5 mg 10 tabletas"]


def test_sin_imagenes_no_hay_terminos():
    assert _extraer_terminos_ocr("hola, tienen omeprazol?") == []


def _solapan(a: str, b: str) -> set[str]:
    return {w for w in _palabras_de(a) if len(w) >= 5} & {
        w for w in _palabras_de(b) if len(w) >= 5
    }


def test_la_foto_del_mismo_farmaco_de_la_receta_no_duplica():
    """La receta dice IBECAR 150MG (IRBESARTAN); la caja, IRBESARTAN 150 SPEVAR."""
    assert _solapan("ibecar 150mg irbesartan", "irbesartan 150 mg 30 tabletas spefar")


def test_la_foto_de_otro_farmaco_si_entra():
    assert not _solapan("diosmina hesperidina 450", "irbesartan 150 mg 30 tabletas spefar")
