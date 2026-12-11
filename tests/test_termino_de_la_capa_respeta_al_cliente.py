"""La capa de comprensión no puede degradar un principio activo a una marca.

Caso real (provider 04, 2026-12-11 18:53). La clienta escribió un mensaje largo:

    "Buenas noches. Les habla Elys. Hoy a final de la tarde pasé por la farmacia.
     Compré el medicamento equivocado. (Cortynase)
     El que realmente necesito es Fexofenadina.
     Mañana por la mañana paso por la farmacia."

El log:

    capa de comprensión: acto=consulta_medicamento consulta=True termino='allegra'
                         confianza=0.85 (Allegra es marca de la fexofenadina que pide)
    principio activo: 'allegra' no está en la tabla de alias curada — no se adivina
    G6 con búsqueda sin resultados ('allegra'): se responde que no está

Y el cliente recibió «De allegra no tengo en el catálogo ahora mismo»: un producto que no
nombró, con la FEXOFENADINA en inventario.

La capa puede CORREGIR la escritura («omeprasol» → «omeprazol») y traducir un nombre coloquial
a su principio (`_SINONIMOS_PRODUCTO`: «pastillas del día después» → levonorgestrel), pero no
sustituir una palabra del cliente por otra que no aparece en su mensaje.
"""

from app.turn import _el_termino_de_la_capa_respeta_al_cliente

MENSAJE_LARGO = (
    "Buenas noches.\n"
    "Les habla Elys.\n"
    "Hoy a final de la tarde pasé por la farmacia.\n"
    "Compré el medicamento equivocado. (Cortynase)\n"
    "El que realmente necesito es Fexofenadina.\n"
    "Mañana por la mañana paso por la farmacia."
)


def test_la_marca_inventada_cede_ante_el_farmaco_que_nombro_el_cliente():
    assert _el_termino_de_la_capa_respeta_al_cliente(MENSAJE_LARGO, "allegra") == "fexofenadina"


def test_la_correccion_de_escritura_se_respeta():
    assert (
        _el_termino_de_la_capa_respeta_al_cliente("tienen omeprasol 20", "omeprazol")
        == "omeprazol"
    )


def test_el_nombre_coloquial_traducido_a_su_principio_se_respeta():
    assert (
        _el_termino_de_la_capa_respeta_al_cliente(
            "tienen pastillas del día después?", "levonorgestrel 1.5 mg"
        )
        == "levonorgestrel 1.5 mg"
    )


def test_sin_farmaco_en_el_mensaje_no_se_toca():
    assert _el_termino_de_la_capa_respeta_al_cliente("hola", "nifedipina") == "nifedipina"
    assert _el_termino_de_la_capa_respeta_al_cliente("", "nifedipina") == "nifedipina"


def test_si_el_cliente_ya_lo_dijo_se_queda_tal_cual():
    assert (
        _el_termino_de_la_capa_respeta_al_cliente(
            "precio de fexofenadina 120", "fexofenadina 120 mg"
        )
        == "fexofenadina 120 mg"
    )
