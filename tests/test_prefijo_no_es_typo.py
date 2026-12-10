"""Un prefijo no es un typo: «plata» no valida «PLATANO».

Caso real (provider 04, 2026-12-09 17:19):

    cliente: "Buenas tardes, que precio tiene el citrato de plata"
    agente : SALSERITOS
             💊 1. SALSERITOS PLATANO AJITO 80GR   $2,00

«citrato de plata» es un suplemento de plata coloidal; SALSERITOS PLATANO es una bolsa de
snacks. El catálogo no tenía el producto (0 resultados), pero la cascada de búsqueda se quedó
con el token «plata» y lo validó contra «PLATANO» por DOS caminos:

  1. el truncamiento del catálogo (`t.startswith(w)`) — pensado para «atorvastatina» →
     «ATORVASTATIN», que se diferencia en UNA letra, no en media palabra;
  2. la tolerancia a typo con distancia 2 — donde un simple ALARGAMIENTO por prefijo no es
     un error de tecleo, es otra palabra.

Ambos quedan cerrados. El truncamiento real sigue funcionando (la diferencia es ≤ 1 letra) y
«PLATA COLOIDAL» sigue encontrándose cuando el producto existe.
"""

from app.relevancia import es_relevante


def test_el_snack_no_es_el_suplemento():
    assert es_relevante("citrato de plata", "SALSERITOS PLATANO AJITO 80GR") is False
    assert es_relevante("plata", "SALSERITOS PLATANO AJITO 80GR") is False


def test_cuando_el_producto_existe_si_lo_encuentra():
    assert es_relevante("plata", "PLATA COLOIDAL 20 PPM") is True
    assert es_relevante("citrato de plata", "CITRATO DE PLATA 500ML") is True


def test_el_citrato_de_magnesio_no_es_citrato_de_plata():
    assert es_relevante(
        "citrato de plata", "MAGNEVIT ( CITRATO DE MAGNESIO ) 500MG X 30 CAP"
    ) is False


def test_el_truncamiento_real_del_catalogo_sigue_valiendo():
    """Una letra de diferencia: eso es el catálogo truncado, no otra palabra."""
    assert es_relevante("atorvastatina", "ATORVASTATIN 20 MG") is True
    assert es_relevante("ibuprofeno", "IBUPROFEN 400 MG") is True
    assert es_relevante("diclofenaco", "DICLOFENAC 75 MG") is True
    assert es_relevante("omeprazol", "OMEPRAZOL 20 MG CAP") is True


def test_el_typo_de_verdad_sigue_pasando():
    assert es_relevante("metmorfina", "METFORMINA 850 MG") is True
    assert es_relevante("omeprazol", "OMEPRAZOL 20 MG") is True
