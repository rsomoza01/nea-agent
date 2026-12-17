"""Una receta de cinco medicamentos no puede perder cuatro en silencio.

provider 36, 2026-12-17 17:44: la clienta mandó «Amikacina, Biglin EV 500 MG / *Macrodantina
100 MG / *Analper Fem plus 10 MG /200 MG / *Tamsulom 0,4 MG / *Genurin 200 MG» y la respuesta
trajo UN producto, el cierre en medio y «Lo tengo en: 50 mg.» pegado al ✅.

Cuatro fallos encadenados:
  1. la primera línea sin viñeta se descartaba como «encabezado» → un solo término gigante;
  2. `_solo_lo_del_turno` comparaba el TÍTULO del producto: la marca devuelve el genérico
     (Macrodantina → NITROFURANTOINA) y borraba la opción;
  3. `_grupos_con_el_encabezado_correcto` vaciaba el grupo de una marca sin dejarla listada;
  4. `_un_solo_aviso_de_falta` fusionaba avisos de medicamentos distintos.
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.turn import (  # noqa: E402
    _cierre_al_final,
    _medicamentos_enumerados,
    _solo_los_grupos_pedidos,
    _termino_nombrado_en_productos,
    _un_solo_aviso_de_falta,
)

CLIENTE = (
    "Amikacina, Biglin EV  500 MG \n*Macrodantina 100 MG \n"
    "*Analper Fem plus 10 MG /200 MG \n*Tamsulom 0,4 MG \n*Genurin 200 MG"
)


def test_los_cinco_medicamentos_se_detectan():
    assert len(_medicamentos_enumerados(CLIENTE)) == 5


def test_la_marca_cuenta_aunque_el_titulo_diga_el_generico():
    assert _termino_nombrado_en_productos(
        "macrodantina 100 mg",
        [{"producto": "NITROFURANTOINA MACRODANTINA 50MG X 30CAPS VO FARMA"}],
    )
    # «plus» es marketing, no la marca: ANALPER no está en estos productos.
    assert not _termino_nombrado_en_productos(
        "analper fem plus",
        [{"producto": "ACETAMINOFEN PLUS 800MG X10 TAB"}],
    )


def test_el_grupo_con_aviso_de_principio_activo_se_queda():
    texto = """ANALPER FEM PLUS
ℹ️ No tengo ANALPER FEM PLUS; por principio activo tengo:

💊 1. ACETAMINOFEN PLUS 800MG X10 TAB
   $0,90  |  Bs 845,92"""
    rt = SimpleNamespace(
        texto_cliente=CLIENTE,
        medicamentos_receta=["analper fem plus"],
        terminos_receta=[],
    )
    salida = _solo_los_grupos_pedidos(texto, rt)
    assert "ACETAMINOFEN PLUS" in salida, salida


def test_avisos_de_dos_medicamentos_no_se_fusionan():
    texto = """MACRODANTINA
⚠️ No tengo de 100 mg. Lo tengo en: 50 mg.

TAMSULOM
⚠️ No tengo de 0.4 mg. Lo tengo en: 0.5 mg."""
    salida = _un_solo_aviso_de_falta(texto)
    assert "de 100 mg" in salida and "de 0.4 mg" in salida, salida
    assert "MACRODANTINA" in salida and "TAMSULOM" in salida, salida


def test_dos_avisos_seguidos_si_se_reducen():
    texto = """⚠️ No tengo HIERRO BISGLICINATO 65 MG POR PORCIÓN.
⚠️ No tengo de 65 mg. Lo tengo en: 100 mg/5 ml."""
    salida = _un_solo_aviso_de_falta(texto)
    assert salida.count("⚠️") == 1, salida
    assert "100 mg/5 ml" in salida, salida
