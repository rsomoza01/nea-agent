"""El SALUDO del negocio (menú Agente del CRM) se manda tal cual, no solo se sugiere.

Caso real (Farmacia VIP, provider 04): la farmacia escribió en Agente → Saludo

    😀⚕️Gracias por comunicarte con Farmacia VIP.
    Estamos Ubicados en Av. 17 de Diciembre C.C. Virgen del Valle

    Nos indica por favor su nombre para poder agregar a nuestros contactos 💚

    ¿Cómo podemos ayudarte?

y el cliente que abría el chat con un «hola» recibía «¡Hola! 👋 ¿Qué medicamento
necesitas?» — el saludo genérico. El del negocio viajaba solo al prompt como «saludo
sugerido para conversaciones nuevas», así que el modelo escribía el suyo (o lo parafraseaba)
y la farmacia configuraba algo que nadie leía.

Regla: en el PRIMER mensaje de la conversación manda el saludo del negocio, íntegro. A partir
del segundo «hola» se usa el corto, que repetir la dirección y el pedido de nombre cada vez
sería ruido.
"""

from app.turn import MENSAJE_SALUDO, _saludo_de_bienvenida


class _Perfil:
    def __init__(self, greeting):
        self.greeting = greeting


SALUDO_VIP = (
    "😀⚕️Gracias por comunicarte con Farmacia VIP.\n"
    "Estamos Ubicados en Av. 17 de Diciembre C.C. Virgen del Valle\n"
    "\n"
    "Nos indica por favor su nombre para poder agregar a nuestros contactos 💚\n"
    "\n"
    "¿Cómo podemos ayudarte?"
)

PRIMER_TURNO = [{"role": "system", "content": "..."}, {"role": "user", "content": "hola"}]
SEGUNDO_TURNO = [
    {"role": "user", "content": "hola"},
    {"role": "assistant", "content": "…"},
    {"role": "user", "content": "hola"},
]


def test_el_primer_saludo_es_el_del_negocio_y_completo():
    texto = _saludo_de_bienvenida(_Perfil(SALUDO_VIP), PRIMER_TURNO)
    assert texto == SALUDO_VIP
    assert "Av. 17 de Diciembre" in texto
    assert "su nombre para poder agregar a nuestros contactos" in texto
    assert texto.count("\n") == 5


def test_a_partir_del_segundo_saludo_va_el_corto():
    assert _saludo_de_bienvenida(_Perfil(SALUDO_VIP), SEGUNDO_TURNO) == MENSAJE_SALUDO


def test_sin_saludo_configurado_se_usa_el_generico():
    assert _saludo_de_bienvenida(_Perfil(None), PRIMER_TURNO) == MENSAJE_SALUDO
    assert _saludo_de_bienvenida(_Perfil("   "), PRIMER_TURNO) == MENSAJE_SALUDO
    # y sin perfil (tenant sin agent_profile)
    assert _saludo_de_bienvenida(object(), PRIMER_TURNO) == MENSAJE_SALUDO


def test_sin_historial_cuenta_como_primer_turno():
    """Sin historial no hay «segundo saludo»: es la apertura de la conversación."""
    assert _saludo_de_bienvenida(_Perfil(SALUDO_VIP), None) == SALUDO_VIP
    assert _saludo_de_bienvenida(_Perfil(SALUDO_VIP), []) == SALUDO_VIP


# ── el saludo del negocio aplica a la SESIÓN, no una vez en la vida del contacto ──────
def test_la_bienvenida_vuelve_en_una_sesion_nueva():
    """`_es_primer_turno` cuenta el historial entero: un cliente que escribió hace días
    no volvía a ver NUNCA el saludo que la farmacia configuró (dirección, pedido de nombre).
    La sesión es la ventana de 24 h del contexto de producto."""
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace

    from app.turn import SALUDO_SESION_HORAS, _es_primer_turno_de_la_sesion

    ahora = datetime.now(timezone.utc)
    assert SALUDO_SESION_HORAS == 24

    def msg(role, horas):
        return SimpleNamespace(role=role, created_at=ahora - timedelta(hours=horas))

    # sólo el mensaje de este turno → bienvenida
    assert _es_primer_turno_de_la_sesion([msg("user", 0)], indice_actual=0) is True
    # ya escribió hace 30 min / 3 h → saludo corto
    assert _es_primer_turno_de_la_sesion(
        [msg("user", 0.5), msg("user", 0)], indice_actual=1
    ) is False
    assert _es_primer_turno_de_la_sesion(
        [msg("user", 3), msg("user", 0)], indice_actual=1
    ) is False
    # escribió hace 30 h → sesión nueva, bienvenida otra vez
    assert _es_primer_turno_de_la_sesion(
        [msg("user", 30), msg("user", 0)], indice_actual=1
    ) is True


def test_el_saludo_de_la_sesion_manda_sobre_el_historial_viejo():
    """El veredicto de sesión que calcula run_turn es el que decide, no el conteo crudo."""
    from types import SimpleNamespace

    from app.turn import _saludo_de_bienvenida

    # `messages` dice «no es primer turno» (3 mensajes de usuario), pero la sesión sí lo es
    historial = [
        {"role": "user", "content": "hola"},
        {"role": "assistant", "content": "…"},
        {"role": "user", "content": "hola"},
    ]
    assert _saludo_de_bienvenida(_Perfil(SALUDO_VIP), historial) == "¡Hola! 👋 ¿Qué medicamento necesitas?\n\nEscríbeme el nombre y te digo precio y disponibilidad."
    assert _saludo_de_bienvenida(_Perfil(SALUDO_VIP), historial, True) == SALUDO_VIP
    assert (
        _saludo_de_bienvenida(_Perfil(SALUDO_VIP), historial, False)
        == "¡Hola! 👋 ¿Qué medicamento necesitas?\n\nEscríbeme el nombre y te digo precio y disponibilidad."
    )
