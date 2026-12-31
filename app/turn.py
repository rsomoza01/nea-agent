"""Orquestación del turno conversacional.

Gate → contexto del CRM → LLM con tools → envío vía CRM → ficha/fase/seguimiento.
Degradación silenciosa: cualquier fallo termina en silencio + log (y handoff
`error` si el LLM se agotó) — jamás texto roto al lead (Constitución IV).
"""
from __future__ import annotations

import asyncio
import difflib
import json
import logging
import re
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, AsyncIterator
from zoneinfo import ZoneInfo

from app import media
from app.config import canonical_identity
from app.crm import CrmConflict, CrmError
from app.hostility import ALERT as HOSTILITY_ALERT, hostile_streak
from app.intencion import entender as entender_intencion
from app import guards
from app.application import clinical_handoff
from app.llm import LlmExhausted
from app.relevancia import (
    APELATIVOS as _APELATIVOS,
    es_relevante,
    tokens_posible_farmaco,
)
from app.typo_marca import alternativas_de_marca, casi_coincidencia
from app.stall import ALERTA as STALL_ALERT, racha_vacia, sin_rumbo
from app.profile import resolve_profile
from app.prompt import build_system_prompt
from app.wtext import WA_MAX_CHARS, a_formato_whatsapp, partir_mensaje_largo

# Alias de compatibilidad: la partición de mensajes largos y su tope viven ahora
# en wtext (texto saliente de WhatsApp). turn.py mantiene el nombre interno como
# fachada para no romper call-sites ni `from app.turn import _partir_mensaje_largo`.
_partir_mensaje_largo = partir_mensaje_largo
from app.state import (
    AppContext,
    Conversation,
    InboundMessage,
    CartItem,
    utcnow,
)
from app.tools import (
    _formatear_lista_productos,  # módulo: run_turn la usa en la guarda G1
    _SALES_FARMACEUTICAS,
    _cabeza_comun_de_productos,
    _corregir_forma_farmaceutica,
    _sin_envase,
    _sin_posologia,
    _es_solo_dosis,
    _VARIANTES_DE_MARCA,
    _etiqueta_de_forma,
    _FAMILIA_DE_FORMA,
    _tiene_evidencia_de_producto,
    _es_solo_muletilla_habla,
    _sin_proposito,
    _SALES_NO_DISTINTIVAS,
    _PRESENTACION as _PRESENTACION_T,
    _ORIGEN_NO_PRODUCTO,
    _es_forma_farmaceutica,
    _termino_para_mostrar,
    _MULETILLAS_CONVERSACION as _MULETILLAS_T,
    _es_letra_de_vitamina,
    _tokens_con_decimal,
    ToolRuntime,
    active_tool_schemas,
    _dosis_sin_unidad,
    _aviso_forma,
    _es_nombre_de_laboratorio,
    _es_solo_saludo,
    _extraer_dosis,
    _filtrar_por_forma,
    _forma_pedida,
    _formatear_lista_productos,
    _fmt_ve,
    _limpiar_termino_medicamento,
    _normalizar_tildes,
    _normalizar_unidad,
    _nucleo_ausente,
    _CATEGORIAS_TERAPEUTICAS,
    _VIAS_ADMINISTRACION,
    _sin_frase_de_indicacion,
    _sinonimo_en_texto,
    _ATRIBUTOS_NO_PRODUCTO,
    _MULETILLAS_CONVERSACION,
    _NO_PRODUCTO_COMUN,
    _PRESENTACION,
    _termino_es_medicamento_plausible,
    _clave_busqueda,
    _termino_sin_forma,
    _titulo_normalizado,
    _tokens_de_titulo,
    _PALABRAS_FUNCIONALES,
)

logger = logging.getLogger("nea.turn")

# Bloque de cierre de las listas de resultados (carrito): indica cómo agregar
# por número de opción, pedir otro medicamento o finalizar con LISTO.
MENSAJE_SUGERIDO_CARRITO = (
    "👉 Para agregar al carrito: quiero X cajas de la opción Z\n"
    "   Ejemplo: quiero 2 cajas de la opción 3\n"
    "🛒 ¿Otro medicamento? Escríbeme el nombre y lo busco.\n"
    "✅ Cuando termines, escribe LISTO y te muestro el resumen de tu pedido."
)

MAX_TOOL_ROUNDS = 5

# Bloque de farmacia inyectado al system prompt cuando hay providerId. Guía al
# LLM a distinguir consultas/recetas de medicamentos de otros mensajes del
# negocio (contratos, página web, chat, comparador, horarios, etc.). Sin esto,
# el chasis genérico de agendamiento no sabe que este negocio es una farmacia y
# el LLM puede responder con una búsqueda de catálogo a un mensaje sobre un
# contrato o un tema administrativo.
_FARMACIA_BLOCK = """ERES EL AGENTE DE UNA FARMACIA. Tu trabajo principal es atender consultas y recetas de medicamentos: buscar disponibilidad y precio en el catálogo, armar el pedido y cerrar la venta.

CLASIFICA LA INTENCIÓN DEL MENSAJE ANTES DE ACTUAR:
- CONSULTA DE MEDICAMENTO (usa buscar_medicamento): el cliente nombra un medicamento concreto o describe un síntoma/condición que requiere un fármaco. Ej: "tienes losartán", "busco daflon 500", "necesito paracetamol", "me duele la cabeza, ¿qué me recomiendas?".
- RECETA (usa el flujo de receta): el cliente manda una foto o lista de 2+ medicamentos.
- OTRO TEMA DEL NEGOCIO (NO uses buscar_medicamento): contratos, la página web, el chat, el comparador, horarios, ubicación, facturación, proveedores, empleo, alianzas, o cualquier asunto administrativo o comercial que NO sea pedir un medicamento. Responde de forma natural y útil, o deriva al humano si no es tu área. NUNCA busques en el catálogo con palabras como "contrato", "página", "chat", "comparador", "web", "horario".
- NOTIFICACIÓN INTERNA DEL SISTEMA (NO uses buscar_medicamento ni el flujo de receta): mensajes con campos etiquetados como "*Fecha:*", "*Nombre:*", "*Farmacia:*", "*Teléfono:*", o avisos de "se ha realizado una reserva / nueva cita / reserva de demo / pedido confirmado". NO son del cliente: son avisos automáticos. NO busques FECHA, NOMBRE, FARMACIA ni TELÉFONO en el catálogo, ni respondas con una lista de productos. Responde con UNA línea breve de acuse (p. ej. "✅ Recibido: reserva de demo para FARMAUNO el 2/10/2026 a las 10:00 AM.") y nada más.

DATOS DEL NEGOCIO (dirección, horario, teléfono):
- Dalos SOLO si el cliente los pide, y UNA sola vez en la conversación. Si te pide el TELÉFONO y no lo tienes en los datos del negocio, dilo en UNA línea ("no manejo el teléfono desde aquí") y ofrécele pasar a un humano. NO contestes con la dirección ni el horario: no es lo que preguntó.
- Si ya dijiste que NO TIENES un medicamento, no vuelvas a pedirle el nombre de la caja ni a ofrecer "otra presentación": ya lo preguntaste. Propón algo DISTINTO o cierra con naturalidad.

REGLAS:
- Si el cliente NO nombra un medicamento concreto, NO llames buscar_medicamento. Responde directamente.
- Un saludo, una pregunta general o un tema administrativo NO es una consulta de medicamento.
- Si el cliente pide hablar con una persona o plantea un tema que no es de tu competencia (contratos, página web, etc.), ofrécele pasarlo a un humano con naturalidad.

CUANDO NO ENCUENTRAS UN MEDICAMENTO (importante — NO seas repetitivo ni redundante):
- Antes de rendirte, intenta recuperar el mensaje: si el nombre tiene un error de tipeo ("lupripiu", "paracetmol", "lozartan"), REINTENTA buscar con la grafía más probable del fármaco real que crees que quiere decir. Si el cliente dio una FORMA (óvulos, crema, jarabe, gotas) pero no el fármaco, ofrécele decirte el nombre exacto que está en la caja o búscalo por presentación.
- Aprovecha el DATO NUEVO del cliente en cada mensaje. Si el primer mensaje no dio resultados y el cliente responde con más detalle ("similar", "vaginales", "genérico", "de marca"), REINTENTA la búsqueda con ESA pista nueva — no lo repitas ni lo ignores.
- JAMÁS repitas la MISMA frase o estructura de una respuesta tuya anterior. Si ya dijiste "No tengo información sobre X", en la siguiente respuesta NO digas de nuevo 'no tengo información' ni 'no encontré alternativas'. En su lugar: di UNA cosa distinta y útil (una grafía corregida, un fármaco parecido real, una pregunta NUEVA y concreta que haga avanzar, p. ej. "¿traes el nombre que está en la caja?" o "¿te sirve alguno de estas presentaciones?").
- Una vez que agotaste reintentos legítimos (grafía + presentación + dato nuevo del cliente), informa honestamente que no lo tienes, con EMPATÍA y una sola pregunta abierta y no repetida. NO pases a un humano automáticamente por un medicamento agotado."""


# El indicador "composing" de Evolution GO dura solo ~25 s (007). Una consulta
# de medicamento pasa por varias rondas LLM + búsqueda en Firebase y lo supera,
# así que los 3 puntitos desaparecen antes de llegar las opciones. Este es el
# intervalo de reenvío del heartbeat para mantenerlos vivos mientras se procesa.
TYPING_HEARTBEAT_SECONDS = 12.0


async def _typing_heartbeat(ctx: AppContext, crm_conv_id: str, stop: asyncio.Event) -> None:
    """Reenvía \"escribiendo…\" cada TYPING_HEARTBEAT_SECONDS hasta que se cancele.

    Best-effort absoluto: un fallo aquí jamás afecta el turno (mismo contrato
    que el typing inicial). Mantiene vivos los 3 puntitos durante las consultas
    de medicamento que exceden la vida del composing individual de Evolution.
    """
    try:
        while not stop.is_set():
            try:
                await ctx.crm.post_typing(crm_conv_id)
            except Exception as exc:
                logger.debug("typing heartbeat de %s falló (%s) — sigo", crm_conv_id, exc)
            try:
                await asyncio.wait_for(stop.wait(), timeout=TYPING_HEARTBEAT_SECONDS)
            except asyncio.TimeoutError:
                continue
    except asyncio.CancelledError:
        pass


# WhatsApp: límite duro por mensaje (el CRM valida ≤4096 y WhatsApp corta/da
# error por encima). Margen de seguridad para encabezados de partes.
# Presupuesto de tiempo para consultar los medicamentos de una lista en un mismo turno.
# Pasado ese tiempo se responde con lo ya consultado y se dice qué quedó pendiente: un
# turno eterno deja al cliente sin respuesta y bloquea los mensajes que llegan entretanto
# (el lock es por identidad). Medido en vivo, provider 05, 2026-11-07.
PRESUPUESTO_BACKSTOP_S = 45


# Cuánto calla el agente tras cerrar por falta de rumbo. Un lead que vuelve al
# día siguiente merece respuesta; el que insiste en el mismo hilo muerto, no.
STALL_COOLDOWN = timedelta(hours=24)
# Mensajes que se traen para contar el hilo del lead (el LLM ve menos).
STALL_LOOKBACK = 40
# ANTIGÜEDAD MÁXIMA DE UNA LISTA DE PRECIOS EN EL CONTEXTO DEL LLM.
#
# El prompt lleva los últimos mensajes del hilo, y entre ellos puede haber listas con
# precios de días atrás. El LLM las copia como si fueran la respuesta de hoy. Medido en
# producción (provider 05, 2026-11-12): a "dayana le va a escribir para concretar la
# instalacion del servicio" —un mensaje administrativo, sin ningún medicamento— el agente
# contestó con la lista de ACETAMINOFEN del 30 de octubre, trece días antes, y encima
# preguntó por productos de esa misma lista vieja.
#
# Las listas viejas se sustituyen por una marca, no se borran: el hilo sigue teniendo
# sentido (el cliente sí pidió acetaminofén aquel día), pero el modelo no puede reenviar
# precios que ya no son los de hoy.
LISTA_PRECIOS_TTL_HORAS = 24

# Cuánto vale una lista de opciones para PREGUNTAR «¿cuál de las opciones que te
# mostré?». El TTL de `LISTA_PRECIOS_TTL_HORAS` (24 h) sirve para RESOLVER «opción 3»
# —el cliente eligió de una lista que sigue siendo su referencia—, pero preguntarle por
# opciones de hace siete horas es no escuchar que acaba de escribir «hola».
OPCIONES_VIGENTES_HORAS = 2

# A partir de cuántas horas un pedido pendiente se saluda como «la última vez quedó un
# pedido… ¿lo retomamos?» en vez de darlo por vivo. El carrito sigue en su ventana de
# sesión (12 h por defecto), pero un pedido de la mañana ya no está «en curso»: darlo por
# vivo hace que el cliente crea que estamos esperando algo que él ya dejó.
PEDIDO_VIEJO_HORAS = 4
CONTEXT_ATTEMPTS = 3  # el relay puede tardar un instante en aterrizar en el CRM

# Comando de pruebas: reinicia la memoria de ESA conversación. Disponible SOLO
# para identidades de TESTER_WA_IDS (vacía = comando apagado).
RESET_COMMANDS = frozenset({"/reset", "#reset"})


def _agent_tz(settings: Any) -> ZoneInfo:
    try:
        return ZoneInfo(getattr(settings, "agent_timezone", "") or "America/Mexico_City")
    except Exception:
        logger.warning("AGENT_TIMEZONE inválida %r — uso America/Mexico_City",
                       getattr(settings, "agent_timezone", None))
        return ZoneInfo("America/Mexico_City")


@asynccontextmanager
async def conversation_lock(ctx: AppContext, identity: str) -> AsyncIterator[None]:
    """Serializa los turnos de UNA conversación.

    El coalescer agrupa ráfagas por debounce, pero nada le impide disparar un
    turno nuevo mientras el anterior sigue corriendo: el mensaje que llega
    tarde abre su propio turno con el contexto de ANTES de que el turno vivo
    actuara. Así se reserva una cita sin haber leído el mensaje que la
    corregía, y salen dos respuestas pisándose.

    Con el candado, el turno tardío espera, y al arrancar re-lee el contexto
    del CRM y el historial — que ya incluyen lo que hizo el turno anterior.
    """
    lock = ctx.turn_locks.get(identity)
    if lock is None:
        lock = ctx.turn_locks[identity] = asyncio.Lock()
    # El conteo sube ANTES del await: quien ya tiene el objeto en mano queda
    # contado, así que el candado nunca se recicla debajo de un turno que
    # espera (y el diccionario no crece sin fin con cada lead histórico).
    ctx.turn_lock_users[identity] = ctx.turn_lock_users.get(identity, 0) + 1
    if lock.locked():
        logger.info(
            "turno de %s en vuelo — el mensaje nuevo espera su turno", identity
        )
    try:
        async with lock:
            yield
    finally:
        remaining = ctx.turn_lock_users.get(identity, 1) - 1
        if remaining <= 0:
            ctx.turn_lock_users.pop(identity, None)
            ctx.turn_locks.pop(identity, None)
        else:
            ctx.turn_lock_users[identity] = remaining


async def handle_flush(ctx: AppContext, identity: str, items: list[Any]) -> None:
    """Callback del coalescer — nunca propaga excepciones.

    SI YA HAY UN TURNO EN VUELO, LOS MENSAJES SE REAGRUPAN — no abren un turno nuevo.

    Caso real (provider 36, 2026-11-29 12:06): la clienta mandó "Buenas tardes" + "¿tienen
    ese medicamento en esa presentación?" + la foto de la caja en pocos segundos. El primer
    turno estaba respondiendo cuando llegó el resto, así que el lock los dejó esperando y
    cada grupo produjo SU PROPIA respuesta:

        1) "Gracias, Miriam 🙏 Ya vi la caja: Fenitoína 100 mg… no está en nuestro catálogo.
            ¿Es para un tratamiento de alguien de la casa…?"
        2) "No lo tengo en el catálogo, Miriam… ¿Te aviso por aquí cuando tenga respuesta?"

    Dos burbujas para una sola consulta, con dos ofertas distintas (indagar vs derivar).
    Reagrupar los deja en la ráfaga del turno siguiente: el cliente lee UNA respuesta.
    """
    try:
        lock = ctx.turn_locks.get(identity)
        if lock is not None and lock.locked() and ctx.coalescer is not None:
            logger.info(
                "coalescer: turno en vuelo — %d mensaje(s) se reagrupan para una sola respuesta",
                len(items),
            )
            for it in items:
                ctx.coalescer.add(identity, it)
            return
        async with conversation_lock(ctx, identity):
            await run_turn(ctx, identity, items)
    except Exception:
        logger.exception("turno de %s reventó — silencio", identity)


def _g13_accion_ocurrio(runtime: ToolRuntime, familia: str) -> bool:
    """G13: ¿la acción de la familia detectada SÍ ocurrió en este turno?
    pedido→pedido_finalizado; agregado→carrito_agregado_turno; apartado→nunca
    (esta farmacia no tiene herramienta de agenda/apartado)."""
    if familia == "pedido":
        return bool(getattr(runtime, "pedido_finalizado", False))
    if familia == "agregado":
        return bool(getattr(runtime, "carrito_agregado_turno", False))
    return False  # apartado/agendado: no existe la herramienta → nunca ocurrió


async def run_turn(
    ctx: AppContext, identity: str, inbound: list[InboundMessage]
) -> None:
    settings = ctx.settings

    # --- Observabilidad (Langfuse): traza del turno ------------------------
    # No-op si Langfuse no está configurado. La traza agrupa las generaciones
    # LLM de este turno (vía contextvar) y se cierra al final.
    from app.observability import get_langfuse, set_current_trace, Trace

    lf = get_langfuse(settings)
    trace = Trace(
        lf,
        name="turno",
        user_id=identity,
        input={"identity": identity, "inbound": [m.text for m in inbound]},
    )
    set_current_trace(trace)

    # --- Gate 1: allowlist de pruebas (Constitución V) --------------------
    # En modo laboratorio (/api/chat) la identidad es sintética (persona de
    # prueba del CRM): se salta la allowlist para que el Lab evalúe el
    # comportamiento aunque la identidad no sea un lead real.
    allowed = settings.allowed_identities
    if allowed and canonical_identity(identity) not in allowed and ctx.lab_outbox is None:
        logger.info(
            "allowlist: %s fuera de ALLOWED_WA_IDS — relay sí, respuesta no", identity
        )
        return

    conv = await ctx.store.get_or_create_conversation(identity)

    # --- Comando /reset (líneas de prueba) --------------------------------
    # Corre ANTES de los gates de aiEnabled/ventana: un reset también debe
    # sacar la conversación de un handoff activo.
    if canonical_identity(identity) in settings.tester_identities and any(
        (m.text or "").strip().lower() in RESET_COMMANDS for m in inbound
    ):
        await _run_reset(ctx, conv, identity)
        return

    # --- Gate 1.5: conversación ya cerrada por no ir a ningún lado --------
    # El agente ya se despidió amable; seguir contestando es perseguir. Se
    # reabre sola tras el enfriamiento (un lead que vuelve al día siguiente
    # merece respuesta) o cuando el dueño reactiva la IA desde el CRM.
    if conv.stalled_at is not None:
        if utcnow() - conv.stalled_at < STALL_COOLDOWN:
            logger.info(
                "turno %s: conversación cerrada por falta de rumbo — silencio",
                identity,
            )
            return
        logger.info(
            "turno %s: el lead volvió tras el enfriamiento — reabro", identity
        )
        await ctx.store.update_conversation(conv.id, stalled_at=None)
        conv.stalled_at = None

    # --- Gate 2: contexto del CRM (aiEnabled, ventana) --------------------
    # conversationId de la org correcta (multi-tenant): lo inyecta el puente
    # del CRM para que Nea responda en el hilo correcto, no por identidad
    # (ambigua cuando el mismo número existe en varias farmacias).
    conv_id_hint = next(
        (m.conversation_id for m in inbound if m.conversation_id), None
    )
    context = await _fetch_context(ctx, identity, conv_id_hint)
    if context is None:
        logger.warning("turno %s: sin contexto del CRM — silencio", identity)
        return
    conversation_info = context.get("conversation") or {}
    crm_conv_id = conversation_info.get("id")
    if not crm_conv_id:
        logger.warning("turno %s: contexto sin conversationId — silencio", identity)
        return
    if not conversation_info.get("aiEnabled", False):
        # Handoff por medicamento no disponible: el cliente vuelve con OTRA
        # consulta (p. ej. un audio pidiendo otro medicamento). Reactivar la
        # conversación automáticamente para no dejar al cliente en silencio.
        # Otros handoffs (cliente pidió humano, hostilidad, error) NO se
        # reactivan solos: ahí el humano debe decidir.
        if conversation_info.get("handoffReason") == "medicamento_no_disponible":
            logger.info(
                "turno %s: handoff por medicamento_no_disponible — reactivo y continúo",
                identity,
            )
            try:
                await ctx.crm.post_reset(str(crm_conv_id))
            except CrmError as exc:
                logger.warning(
                    "turno %s: no pude reactivar en el CRM (%s) — silencio",
                    identity, exc,
                )
                return
        else:
            logger.info("turno %s: aiEnabled=false (handoff activo) — silencio", identity)
            return
    if not conversation_info.get("windowOpen", False):
        logger.info("turno %s: ventana de 24 h cerrada — silencio", identity)
        return

    # --- PEDIDO DE LA TIENDA ONLINE: no se responde -------------------------
    # Va ANTES del "escribiendo…" y de cualquier otra cosa: si no se va a contestar, no se
    # anuncia que se está escribiendo.
    _texto_crudo = "\n".join((m.text or "") for m in inbound)
    if _es_pedido_de_la_tienda(_texto_crudo):
        logger.info(
            "turno %s: pedido de la TIENDA ONLINE (ya cerrado) — no respondo, "
            "dejo la conversación a un humano",
            identity,
        )
        await _safe_handoff(ctx, str(crm_conv_id), "cliente")
        return

    await ctx.store.update_conversation(
        conv.id,
        crm_conversation_id=str(crm_conv_id),
        last_inbound_at=utcnow(),
        followup_due_at=None,  # el lead habló: se re-agenda al final del turno
    )

    # Señal de vida: leído + "escribiendo…" mientras Nea piensa (007).
    # Best-effort absoluto: un fallo aquí jamás afecta el turno.
    try:
        await ctx.crm.post_typing(str(crm_conv_id))
    except Exception as exc:
        logger.debug("typing de %s falló (%s) — sigo", identity, exc)

    # --- Contenido del turno: texto + multimedia procesada (spec 002) -----
    parts: list[str] = []
    image_uris: list[str] = []
    for m in inbound:
        # El TEXTO entra siempre, incluso cuando trae caption de la foto:
        # "necesito precio de este medicamento" + imagen en el MISMO mensaje.
        if m.text:
            parts.append(m.text)
        # Un mensaje con imagen (base64 inyectada por el puente Evolution o
        # media_id de Meta) se procesa como media aunque type sea "text" y el
        # texto venga vacío (foto de receta sin caption) — o con texto (caption).
        # Caso real (provider 32, 2026-10-29): el caption + la foto en el mismo
        # mensaje dejaban la foto SIN procesar y el agente pedía el nombre que
        # ya estaba en la imagen ("¿me puedes decir el nombre del medicamento?").
        # Igual para audio.
        if m.image_base64 or m.media_id or m.audio_base64:
            part = await media.describe_item(ctx, m)
            if part.text:
                parts.append(part.text)
            if part.image_data_uri:
                image_uris.append(part.image_data_uri)
            continue
        if m.type in ("text", "button", "interactive"):
            continue  # texto sin media: nada que procesar
        part = await media.describe_item(ctx, m)
        if part.text:
            parts.append(part.text)
        if part.image_data_uri:
            image_uris.append(part.image_data_uri)
    if not parts and not image_uris:
        logger.info("turno %s: nada procesable en la ráfaga — silencio", identity)
        return

    # El VOCATIVO inicial ('Robi, ...') se quita ANTES de todo: con la coma dentro se parte
    # en dos trozos y el nombre acaba presentado como un medicamento no disponible. Caso real
    # (conv 2109, provider 19): "Robi, me puedes dar el precio del beprospem" → el cliente
    # veía "⚠️ No disponibles en el catálogo: ROBI".
    user_text = "\n".join(_sin_vocativo(p) for p in parts)
    await ctx.store.add_message(
        conv.id, "user", user_text, wa_message_id=inbound[0].wa_message_id
    )

    # --- Armar mensajes para el LLM ---------------------------------------
    referral = next((m.referral_headline for m in inbound if m.referral_headline), None)
    offered = await ctx.store.get_offered_slots(conv.id)
    # MULTI-TENANT: perfil del tenant de ESTA conversación (saludo/tono propios
    # de la farmacia), no un perfil global cacheado.
    profile = await resolve_profile(ctx, str(crm_conv_id))
    # El providerId del catálogo lo define el CRM por tenant (organization.
    # provider_id) y llega en el contexto — NO es variable de entorno fija.
    # Se calcula ANTES de armar el prompt para inyectar el bloque de farmacia.
    provider_id = (context or {}).get("providerId") or settings.provider_id or ""
    farmacia = bool(provider_id)

    # --- Backstop: formas de pago del tenant -------------------------------
    # Antes del LLM: si preguntan cómo pagar y la farmacia tiene sus formas de
    # pago cargadas, se citan. El modelo derivaba a un humano teniendo el dato
    # (caso real provider 04). Si el tenant NO las tiene cargadas, se sigue el
    # camino normal: no se inventa ni se dice que no hay.
    if farmacia and _pregunta_formas_de_pago(user_text):
        try:
            datos_fp = await ctx.crm.get_providers(provider_id)
            info_fp = (datos_fp or {}).get("provider") or datos_fp or {}
            pagos = str(info_fp.get("paymenType") or "").strip()
        except Exception:
            logger.warning("guard formas de pago: el CRM no respondió", exc_info=True)
            pagos = ""
        if pagos:
            logger.info(
                "guard formas de pago: respondo con las del tenant %s", provider_id
            )
            texto_pagos = _respuesta_formas_de_pago(pagos)
            await _send(ctx, conv.id, str(crm_conv_id), texto_pagos)
            await ctx.store.add_message(conv.id, "assistant", texto_pagos)
            return
    # --- Backstop: HORARIO del tenant --------------------------------------
    #
    # «Que horario tienen hoy?» buscó HORARIO HOY en el catálogo y el cliente recibió
    # «⚠️ No tengo HORARIO HOY. No te ofrezco otro medicamento parecido…» (provider 36,
    # 2026-12-21 08:42). El horario está cargado en el CRM; se cita tal cual.
    if farmacia and _pregunta_por_horario(user_text):
        try:
            datos_h = await ctx.crm.get_providers(provider_id)
            info_h = (datos_h or {}).get("provider") or datos_h or {}
            horario = str(info_h.get("hours") or "").strip()
            direccion = str(info_h.get("address") or "").strip()
        except Exception:
            logger.warning("guard horario: el CRM no respondió", exc_info=True)
            horario, direccion = "", ""
        if horario:
            # Si el horario YA se dijo en esta conversación, la repregunta se contesta corto:
            # repetir dirección y «¿Te ayudo con algo más?» suena a robot.
            ya_dicho = False
            try:
                clave = _normalizar_tildes(horario.replace("\\n", " ").strip().lower())[:40]
                for _m in await ctx.store.recent_messages(conv.id, 8) or []:
                    _rol = _m.get("role") if isinstance(_m, dict) else getattr(_m, "role", "")
                    _txt = (
                        _m.get("content") if isinstance(_m, dict) else getattr(_m, "content", "")
                    ) or ""
                    if _rol == "assistant" and clave and clave in _normalizar_tildes(_txt.lower()):
                        ya_dicho = True
                        break
            except Exception:  # noqa: BLE001 — el guard no puede romper el turno
                ya_dicho = False
            logger.info(
                "guard horario: respondo con el del tenant %s (%s)",
                provider_id,
                "repregunta" if ya_dicho else "primera vez",
            )
            texto_h = (
                _respuesta_horario_corto(horario) if ya_dicho else _respuesta_horario(horario, direccion)
            )
            await _send(ctx, conv.id, str(crm_conv_id), texto_h)
            await ctx.store.add_message(conv.id, "assistant", texto_h)
            return

    # PREGUNTA POR UNA OPCIÓN DE LA LISTA CON ORDINAL («Disculpe la primera es la 70/30 ???»).
    #
    # VA ANTES DEL REGISTRO/PRE-VUELO: aquí es donde «PRIMERA 70/30» se resolvía a ACICLOVIR
    # y el cliente recibía una lista de aciclovir sin haberlo pedido (provider 36, 2026-12-31
    # 12:25). Si el mensaje es una ELECCIÓN («quiero 2 cajas de la primera»), se traduce a la
    # opción numerada que el resto del flujo ya sabe procesar.
    if farmacia:
        _ops_ord = conv.last_options
        if isinstance(_ops_ord, str) and _ops_ord.strip():
            try:
                _ops_ord = json.loads(_ops_ord)
            except Exception:  # noqa: BLE001
                _ops_ord = None
        if isinstance(_ops_ord, list) and _ops_ord:
            _at_ord = getattr(conv, "last_options_at", None)
            if _at_ord is not None and _at_ord.tzinfo is None:
                _at_ord = _at_ord.replace(tzinfo=timezone.utc)
            _vigente = _at_ord is not None and (
                datetime.now(timezone.utc) - _at_ord
            ) <= timedelta(hours=LISTA_PRECIOS_TTL_HORAS)
            _ord = (
                _opcion_por_ordinal(_texto_cliente_sin_marcadores(user_text) or "", _ops_ord)
                if _vigente
                else None
            )
            _elige = bool(
                re.search(
                    r"\b(?:quiero|dame|deme|aparta|apartame|agrega|agregame|agregar|"
                    r"me\s+llevo|env[ií]ame|manda|mandame|reserva|reservame)\b",
                    _normalizar_tildes((user_text or "").lower()),
                )
            )
            if _ord and not _elige:
                _n_ord, _extra_ord = _ord
                if _es_pregunta_por_ordinal(_texto_cliente_sin_marcadores(user_text) or ""):
                    _texto_ord = _respuesta_opcion_por_ordinal(_n_ord, _ops_ord, _extra_ord)
                    logger.info(
                        "pregunta por ORDINAL: la opción %d es '%s' — se contesta sin buscar «%s»",
                        _n_ord, _ops_ord[_n_ord - 1].get("producto"), (user_text or "")[:40],
                    )
                    await _send(ctx, conv.id, str(crm_conv_id), _texto_ord)
                    await ctx.store.add_message(conv.id, "assistant", _texto_ord)
                    return
                if _extra_ord:
                    logger.info(
                        "el cliente señala la opción %d por ORDINAL — se resuelve como "
                        "'opción %d' (comparaba: %s)", _n_ord, _n_ord, _extra_ord[:4],
                    )
                    user_text = f"quiero 1 caja de la opción {_n_ord}"

    # ── REGISTRO OFICIAL + PRE-VUELO (antes del prompt y antes del modelo) ──────────────
    #
    # Se resuelve qué pidió el cliente contra `medicamentos_inhrr`. Y si es una marca que la
    # farmacia NO tiene pero cuyo principio activo SÍ, la respuesta se compone aquí y se envía
    # sin llegar al bucle de herramientas: el modelo no elige el camino y deja de variar entre
    # corridas idénticas (provider 36, «tienen Neblum de 50 mg», 2026-12-21).
    _datos_registro: list[dict] = []
    if farmacia:
        try:
            _datos_registro = await _resolver_registro(ctx, provider_id, user_text or "")
        except Exception:  # noqa: BLE001
            logger.warning("registro oficial: no se pudo resolver", exc_info=True)
            _datos_registro = []
        if _datos_registro:
            try:
                _meds_msg = _medicamentos_enumerados(user_text or "") or _medicamentos_por_dosis(
                    user_text or ""
                )
            except Exception:  # noqa: BLE001
                _meds_msg = []
            try:
                _prevuelo, _prevuelo_prods = await _prevuelo_principio_activo(
                    ctx, provider_id, user_text or "", _datos_registro,
                    total_medicamentos=len(_meds_msg) or 1,
                )
            except Exception:  # noqa: BLE001 — el pre-vuelo nunca rompe el turno
                logger.warning("pre-vuelo: falló, se sigue el camino normal", exc_info=True)
                _prevuelo, _prevuelo_prods = "", []
            if _prevuelo:
                await _send(ctx, conv.id, str(crm_conv_id), _prevuelo)
                await ctx.store.add_message(conv.id, "assistant", _prevuelo)
                # EL CONTEXTO SE GUARDA ANTES DE VOLVER. Este camino termina aquí: sin esto la
                # conversación quedaba sin `last_options` ni `contexto_at`, y el turno siguiente
                # («los otros precios») no tenía qué re-mostrar y buscaba «OTROS» en el catálogo
                # (provider 36, 2026-12-24 07:48).
                try:
                    await ctx.store.update_conversation(
                        conv.id,
                        last_term=_datos_registro[0]["term"],
                        last_options=list(_prevuelo_prods or []),
                    )
                except Exception:  # noqa: BLE001
                    logger.warning("pre-vuelo: no se pudo guardar el contexto", exc_info=True)
                return
    system = build_system_prompt(
        profile=profile,
        context=context,
        conv=conv,
        referral_headline=referral,
        offered=offered,
        tz=_agent_tz(settings),
    )
    # Bloque de farmacia: guía al LLM a distinguir consultas/recetas de
    # medicamentos de otros mensajes del negocio (contratos, página web, chat,
    # comparador, horarios, etc.). Sin esto, el chasis genérico de agendamiento
    # no sabe que este negocio es una farmacia y el LLM puede responder con una
    # búsqueda de catálogo a un mensaje sobre un contrato.
    if farmacia:
        system = system + "\n\n" + _FARMACIA_BLOCK
        # LO QUE PIDIÓ EL CLIENTE, RESUELTO ANTES DEL PROMPT: el modelo recibe qué es
        # (principio activo) y qué hay de eso en el inventario, en vez de adivinarlo.
        _registro = _bloque_desde_registro(_datos_registro)
        if _registro:
            logger.info(
                "registro oficial: %d término(s) resuelto(s) inyectado(s) en el prompt",
                len(_datos_registro),
            )
            system = system + "\n\n" + _registro

    # --- Resumen de estado determinista (anti-deriva) ---------------------
    # Inyecta el estado real de la conversación (de la DB, no del LLM) para que
    # el modelo sepa exactamente en qué fase está y no invente contexto entre
    # turnos. Esto es lo que contiene el no-determinismo del flujo encadenado.
    #
    # El historial se trae ANTES de armar el bloque: para saber si el turno
    # anterior del agente pidió precisar la búsqueda hay que mirar el último
    # mensaje del asistente. Sin ese dato, la respuesta corta del cliente
    # ("Tabletas 650") se lee como un mensaje suelto y el agente vuelve a listar
    # las 20 presentaciones mezcladas.
    # Se traen más mensajes de los que ve el LLM: el candado de cierre cuenta
    # el hilo COMPLETO del lead, no solo la ventana de contexto.
    recientes = await ctx.store.recent_messages(conv.id, STALL_LOOKBACK)
    history = recientes[-settings.history_window :]
    pidio_precisar = _agente_pidio_precisar(
        [{"role": m.role, "content": m.content} for m in history]
    )
    cart = await ctx.store.cart_items(
        conv.id, session_hours=ctx.settings.cart_session_hours
    )
    state_block = _build_state_block(
        conv,
        cart,
        respuesta_cliente=user_text,
        pidio_precisar=pidio_precisar,
        contexto_fresco=_contexto_fresco(conv),
    )
    if state_block:
        system = system + "\n\n" + state_block
    # Los mensajes del CLIENTE vuelven al LLM sin los marcadores del sistema — SALVO
    # el del turno EN CURSO. Al llegar una imagen/audio, `media.py` guarda (y se
    # persiste) un marcador que es una INSTRUCCIÓN NUESTRA:
    #
    #   [El lead mandó una imagen — la tienes adjunta, puedes verla. OCR de la
    #    imagen: "Fexofenadina Clorhidrato 120 mg 10 Tabletas". Si es un
    #    medicamento/receta, interpreta la imagen, extrae el/los medicamento(s) que
    #    pide y consúltalos en el catálogo (buscar_medicamento). No inventes
    #    disponibilidad.]
    #
    # En el TURNO de la imagen eso es correcto y necesario. Pero el marcador se queda
    # en el historial y en los turnos SIGUIENTES el LLM lo lee como si el cliente lo
    # hubiera dicho y lo OBEDECE: el cliente escribe "Hola" y el agente busca y ofrece
    # la Fexofenadina de la foto de dos días antes.
    #
    # Caso real (provider 19, 2026-10): dos "Hola" seguidos → las dos veces el agente
    # ofreció FEXOFENADINA 120 MG en lugar de saludar, porque el marcador de la imagen
    # estaba en su ventana de contexto. Reproducido 3/3 con el LLM real y el historial
    # real de la BD.
    #
    # Se conserva el DATO del cliente (el OCR) y se descartan las instrucciones. El
    # mensaje del turno en curso NO se toca: quitarlo dejaría al LLM sin la
    # instrucción cuando de verdad toca leer la foto (la ruta de más valor, medido:
    # el turno de la imagen es el ÚNICO en que el marcador debe llegar íntegro).
    # `user_text` es exactamente lo que se acaba de persistir para este turno, así
    # que el mensaje del turno en curso se identifica por su contenido. Si no se
    # encontrara (p. ej. el marcador llegó vacío), se cae al ÚLTIMO mensaje del
    # cliente del historial — que es el de este turno — antes que limpiar de más:
    # tocar el turno de la imagen rompería la lectura de recetas por foto.
    idx_actual = next(
        (i for i in range(len(history) - 1, -1, -1)
         if history[i].role == "user" and (history[i].content or "") == user_text),
        None,
    )
    if idx_actual is None:
        idx_actual = next(
            (i for i in range(len(history) - 1, -1, -1) if history[i].role == "user"),
            -1,
        )
    # `history` es una ventana del final de `recientes`: el índice del mensaje de ESTE turno
    # dentro de la lista completa se usa para descontarlo al decidir si es el primer turno.
    _idx_actual_global = len(recientes) - len(history) + idx_actual
    _primer_turno_sesion = _es_primer_turno_de_la_sesion(
        recientes, indice_actual=_idx_actual_global
    )
    logger.info(
        "saludo: ¿primer turno de la sesión? %s (ventana %.0f h)",
        _primer_turno_sesion, SALUDO_SESION_HORAS,
    )
    _ahora = datetime.now(timezone.utc)
    messages: list[dict[str, Any]] = [{"role": "system", "content": system}] + [
        {
            "role": m.role,
            "content": (
                _sin_lista_vieja(m, _ahora)
                if m.role != "user" or i == idx_actual
                else _texto_cliente_sin_marcadores(m.content)
            ),
        }
        for i, m in enumerate(history)
    ]
    # Hostilidad sostenida (AC-18): el CONTEO es determinista — el LLM salió
    # flaky contando entre turnos. Al tercer strike: alerta en el turno y
    # handoff garantizado más abajo aunque el modelo no llame la herramienta.
    streak = hostile_streak([m.content for m in history if m.role == "user"])
    if streak >= 3:
        messages.append({"role": "system", "content": HOSTILITY_ALERT})
    # Guarda G3 (canal sin media): el cliente menciona foto/adjunto pero este
    # turno NO tiene imagen ni OCR → señal explícita para que jamás afirme
    # haber recibido nada (falla "Recibí tu foto" del Laboratorio).
    tiene_ocr = bool(_texto_ocr_completo(user_text))
    if (
        farmacia
        and not image_uris
        and not tiene_ocr
        and guards.menciona_media(user_text)
    ):
        logger.info("guarda G3: lead menciona media sin imagen real — inyecto restricción de canal")
        messages.append({"role": "system", "content": guards.NO_MEDIA_ALERT})
    # Candado de cierre: conversación que no va a ningún lado. Se despide con
    # UNA línea cálida en este turno y después calla (gate 1.5). El conteo es
    # determinista aquí; el LLM solo pone la redacción.
    del_lead = [m.content for m in recientes if m.role == "user"]
    # El candado mide AVANCE, no tamaño del hilo: cuántos mensajes lleva el lead
    # desde el último avance real (`avance_at`), y nada si hay un pedido en curso.
    # Antes era `len(del_lead) >= 14`, o sea que la conversación se cerraba por
    # llegar a 14 mensajes aunque el cliente estuviera comprando.
    cart_previo = bool(
        await ctx.store.cart_items(conv.id, session_hours=settings.cart_session_hours)
    )
    entrega_previa = conv.delivery_method
    # Si la conversación nunca tuvo un avance sellado (todas las que existían antes
    # de la migración 019 llegan así), NO se cuenta el hilo entero: eso era
    # exactamente el bug. Sin sello, el único veredicto de "hilo muerto" es la
    # racha de relleno.
    sin_avance = (
        await ctx.store.count_lead_messages_since(conv.id, conv.avance_at)
        if conv.avance_at is not None
        else 0
    )
    cerrar_sin_rumbo = streak < 3 and sin_rumbo(
        del_lead, conv.phase, carrito_activo=cart_previo, sin_avance=sin_avance
    )
    if cerrar_sin_rumbo:
        logger.info(
            "turno %s: sin rumbo (%d mensajes sin avance, racha vacía %d) — cierro",
            identity,
            sin_avance,
            racha_vacia(del_lead),
        )
        messages.append({"role": "system", "content": STALL_ALERT})
    if image_uris:
        # El último user message de este turno se vuelve multimodal: el
        # historial persiste solo el texto; las imágenes viven en ESTE turno.
        last = messages[-1]
        last["content"] = [{"type": "text", "text": str(last["content"])}] + [
            {"type": "image_url", "image_url": {"url": uri}} for uri in image_uris
        ]

    # --- LLM con tools ----------------------------------------------------
    # provider_id y farmacia ya se calcularon arriba (para el bloque de farmacia).
    runtime = ToolRuntime(ctx, conv, str(crm_conv_id), profile=profile, provider_id=provider_id)
    # VOCABULARIO DEL CLIENTE, ANTES DE CUALQUIER BÚSQUEDA.
    #
    # «Tienen pastillas del día después?» lo traduce a levonorgestrel la capa de comprensión
    # (LLM), así que `buscar_medicamento` nunca ve el nombre coloquial y no registra el
    # sinónimo; después el guard de «otro fármaco» comparaba 'pastillas del despues' con
    # 'levonorgestrel' y negaba el producto que el propio agente acababa de encontrar.
    # Registrarlo aquí (sobre lo que escribió el cliente) cierra ese hueco.
    runtime.primer_turno_sesion = _primer_turno_sesion

    # ── EL MEDICAMENTO DE LA FOTO SE GUARDA APARTE DEL ÚLTIMO TÉRMINO BUSCADO ─────────────
    #
    # `last_term` es el último término que se buscó, y en un turno con foto y dos medicamentos
    # acaba siendo el SEGUNDO de la lista. Cuando el cliente dice «dime el precio y anexo B12» se
    # refiere a lo de LA FOTO, no al último que se buscó (provider 36, 2026-12-23). El campo
    # `last_ocr_term` existía desde hace tiempo pero NADIE lo escribía: estaba muerto.
    _ocr_term_hoy = ""
    _ocr_hoy = _texto_ocr_completo(user_text or "")
    if farmacia and _ocr_hoy:
        for _linea_ocr in _ocr_hoy.splitlines():
            _cand_ocr = _limpiar_termino_medicamento(_linea_ocr)
            if _cand_ocr and _termino_es_medicamento_plausible(_cand_ocr):
                _ocr_term_hoy = _cand_ocr
                break
        if _ocr_term_hoy and _ocr_term_hoy != (conv.last_ocr_term or ""):
            try:
                await ctx.store.update_conversation(conv.id, last_ocr_term=_ocr_term_hoy)
                conv.last_ocr_term = _ocr_term_hoy
                logger.info("imagen: medicamento de la foto guardado — '%s'", _ocr_term_hoy)
            except Exception:  # noqa: BLE001 — nunca romper el turno por esto
                logger.warning("imagen: no se pudo guardar el término del OCR", exc_info=True)

    # ── LISTA LARGA (4+ medicamentos): la respuesta la compone el CÓDIGO ──────────────────
    #
    # El modelo busca de a UN medicamento por ronda: con nueve agotaba `MAX_TOOL_ROUNDS`, saltaba
    # el respaldo y el cliente recibía 34 opciones seguidas ordenadas por precio bajo un solo
    # encabezado. Al darle rondas de más llegó a redactar, pero con el contexto largo devolvió
    # `respuesta vacía` tres veces y el turno acabó en silencio + handoff de error (provider 36,
    # 2026-12-22 16:19 y 21:37). Aquí las búsquedas y el formato los hace el código: mismo
    # resultado siempre, con un encabezado por medicamento.
    if farmacia:
        # ── LOS MEDICAMENTOS SALEN DEL OCR, NO DEL MARCADOR ─────────────────────────────
        #
        # El mensaje de una imagen lleva NUESTRO marcador («El lead mandó una imagen… OCR de la
        # imagen: "…". Si es un medicamento, interpreta la imagen»). Trocear ese texto daba
        # «mando», «interpreta» y «receta» como medicamentos, y de ahí salió el disparate
        # «⚠️ No tengo ME.PASASTE PERO.NO.DETALLE» (provider 36, 2026-12-23 09:30). Las líneas
        # del OCR son, por construcción del prompt de visión, un medicamento cada una.
        _lista_larga: list[str] = []
        _ocr_largo = _texto_ocr_completo(user_text or "")
        if _ocr_largo:
            for _linea in _ocr_largo.splitlines():
                _limpia = _limpiar_termino_medicamento(_linea)
                if _limpia and _termino_es_medicamento_plausible(_limpia):
                    _lista_larga.append(_limpia)
        else:
            _sin_marcador = _texto_cliente_sin_marcadores(user_text or "") or (user_text or "")
            try:
                # `_terminos_por_lineas` VA PRIMERO: es el único que descarta los
                # encabezados de categoría («Jabones:», «Medicina:»), que el cliente escribe
                # para agrupar su pedido y que NO son artículos. Con `_medicamentos_enumerados`
                # delante, la lista de ocho salía con dos etiquetas dentro y el agente
                # anunciaba «No disponibles: JABONES, MEDICINA» (provider 36, 2026-12-25).
                _lista_larga = (
                    _terminos_por_lineas(_sin_marcador)
                    or _medicamentos_enumerados(_sin_marcador)
                    or _medicamentos_por_dosis(_sin_marcador)
                )
            except Exception:  # noqa: BLE001
                _lista_larga = []
        # ── EL MEDICAMENTO DEL TURNO ANTERIOR TAMBIÉN ENTRA ───────────────────────────────
        #
        # «Tendrán Ciclobenzaprina y pregabalina de 75 o 150» → foto de la caja → «Dime el precio
        # y anexo vitamina B12». El agente contestó SOLO la vitamina B12: la ciclobenzaprina, que
        # era lo que el cliente venía pidiendo desde dos mensajes antes, se quedó fuera
        # (provider 36, 2026-12-23 14:22).
        #
        # Si la frase se refiere a lo anterior («el precio», «anexo», «también») y el hilo tiene
        # un término reciente, se busca TAMBIÉN ese y la respuesta se compone con los dos.
        # El de la FOTO primero: es a lo que se refiere el cliente cuando dice «el precio».
        _pendiente = str(
            _ocr_term_hoy
            or getattr(conv, "last_ocr_term", "")
            or getattr(conv, "last_term", "")
            or ""
        ).strip()
        if (
            _pendiente
            and _contexto_fresco(conv)
            and _RE_DEICTICO_PREVIO.search(user_text or "")
            and _pendiente.lower() not in {x.lower() for x in _lista_larga}
            and _termino_es_medicamento_plausible(_pendiente)
        ):
            logger.info(
                "turno: la frase se refiere a lo anterior — se añade el medicamento pendiente '%s'",
                _pendiente,
            )
            _lista_larga.insert(0, _pendiente)
        # Con un medicamento PENDIENTE del hilo la respuesta también se compone por código, aunque
        # solo sean dos: el modelo tiende a contestar únicamente el último que nombró el cliente.
        if len(_lista_larga) >= 4 or (_pendiente and len(_lista_larga) >= 2):
            try:
                _resp_larga = await _respuesta_de_lista_larga(ctx, runtime, _lista_larga)
            except Exception:  # noqa: BLE001
                logger.warning("lista larga: no se pudo componer", exc_info=True)
                _resp_larga = ""
            if _resp_larga:
                await _send(ctx, conv.id, str(crm_conv_id), _resp_larga)
                await ctx.store.add_message(conv.id, "assistant", _resp_larga)
                # SE PERSISTE EL CONTEXTO ANTES DE VOLVER. Este camino termina aquí, así que sin
                # esto la conversación se quedaba SIN `contexto_at` ni `last_term` tras un turno
                # de lista larga: el turno siguiente no podía saber qué se acababa de consultar y
                # el «dime el precio» perdía el medicamento pendiente (medido 2026-12-24 21:05).
                try:
                    await ctx.store.update_conversation(
                        conv.id,
                        last_term=_lista_larga[-1],
                        last_options=list(getattr(runtime, "last_products", None) or []),
                    )
                    if getattr(runtime, "last_products", None):
                        conv.last_options = list(runtime.last_products)
                    conv.last_term = _lista_larga[-1]
                except Exception:  # noqa: BLE001
                    logger.warning("lista larga: no se pudo guardar el contexto", exc_info=True)
                return
    # Los mensajes del turno, para los guards que miran lo que el cliente ENUMERÓ
    # (`_faltan_medicamentos_anunciados`).
    runtime.mensajes_turno = messages
    try:
        _sin_hit = _sinonimo_en_texto(user_text or "")
        if _sin_hit:
            runtime.sinonimos_usados[_normalizar_tildes(_sin_hit[0]).strip()] = _sin_hit[1]
            logger.info(
                "vocabulario: el cliente dijo '%s' → catálogo '%s'", _sin_hit[0], _sin_hit[1]
            )
    except Exception:  # noqa: BLE001 — el vocabulario nunca puede tumbar el turno
        pass
    # El mensaje del cliente, para que las tools puedan leer de ahí lo que el LLM quitó del
    # término de búsqueda (la FORMA: 'omeprazol en cápsulas' → término 'omeprazol').
    runtime.texto_cliente = user_text
    # ¿PIDIÓ o solo PREGUNTÓ? «ME pueden decir precio: Adhesivo / Alcohol absoluto / Cefadroxilo»
    # metió los cuatro adhesivos al carrito (provider 36, 2026-12-16 16:45). Sin señal de compra
    # —ni número de opción, ni «cajas», ni «quiero/necesito/esas»— no se toca el carrito.
    runtime.es_consulta_de_precio = _es_consulta_sin_compra(user_text)
    # ¿PREGUNTA POR LA DIRECCIÓN? No es una consulta de catálogo: el modelo responde con la
    # dirección y el horario que ya tiene, y ninguna palabra («unare», «esquina», «antigua
    # saas») puede convertirse en un medicamento.
    runtime.es_pregunta_de_ubicacion = _es_pregunta_de_ubicacion(user_text)
    if runtime.es_pregunta_de_ubicacion:
        logger.info("turno: el cliente pregunta por la UBICACIÓN — no se consulta el catálogo")
    # Cargar el último producto consultado persistido en el turno anterior
    # (para el backstop de carrito cuando el cliente responde una cantidad).
    # Defensivo: asyncpg puede devolver JSONB como str si el codec no se aplicó.
    if isinstance(conv.last_product, dict):
        runtime.last_product = conv.last_product
    elif isinstance(conv.last_product, str) and conv.last_product.strip():
        try:
            runtime.last_product = json.loads(conv.last_product)
        except Exception:
            runtime.last_product = None
    runtime.last_term = (conv.last_term or "") if isinstance(conv.last_term, str) else ""
    # Término del OCR de la última imagen del cliente, del turno anterior. Es el
    # dato correcto cuando el cliente solo pregunta "por la foto" sin nombrar el
    # medicamento (buscar 'foto' traería FOTORRETIN por substring).
    runtime.last_ocr_term = (
        conv.last_ocr_term if isinstance(conv.last_ocr_term, str) else ""
    )
    runtime.prev_last_ocr_term = runtime.last_ocr_term
    # Lista de opciones persistida del turno anterior (para resolver
    # "quiero X cajas de la opción Z").
    # CADUCIDAD DE LA LISTA PERSISTIDA. `last_options` resuelve "quiero 2 cajas de la
    # opción 3" contra la lista que el cliente YA vio, pero sin fecha una lista de hace dos
    # semanas seguiría resolviendo contra precios que ya no existen (y el aviso de dosis/
    # envase se calcularía sobre productos que quizá ya no se venden). Mismo TTL que las
    # listas del prompt: LISTA_PRECIOS_TTL_HORAS.
    _opts_caducadas = False
    if isinstance(conv.last_options, list) and conv.last_options:
        _guardada = getattr(conv, "last_options_at", None)
        if _guardada is None:
            # Filas anteriores a la migración: no se puede afirmar que sean de hoy.
            _opts_caducadas = True
        else:
            if _guardada.tzinfo is None:
                _guardada = _guardada.replace(tzinfo=timezone.utc)
            _opts_caducadas = (datetime.now(timezone.utc) - _guardada) > timedelta(
                hours=LISTA_PRECIOS_TTL_HORAS
            )
        if _opts_caducadas:
            logger.info(
                "contexto: la lista de opciones guardada caducó (%s) — no se resuelve 'opción N' contra ella",
                _guardada.isoformat() if _guardada else "sin fecha",
            )
    # `opciones_frescas`: la lista es lo bastante reciente como para PREGUNTAR por ella
    # («¿cuál de las opciones que te mostré?»). Distinto del TTL de 24 h, que solo sirve
    # para RESOLVER una elección («la opción 3»).
    if isinstance(conv.last_options, list) and not _opts_caducadas:
        runtime.last_options = conv.last_options
        # Copia para comparar: la búsqueda de este turno va a sobreescribir `last_options`
        # y sin esta copia no se puede saber si la lista nueva es la misma de antes.
        runtime.opciones_previas_turno = list(conv.last_options)
        _at_opts = getattr(conv, "last_options_at", None)
        if _at_opts is not None:
            if _at_opts.tzinfo is None:
                _at_opts = _at_opts.replace(tzinfo=timezone.utc)
            runtime.opciones_frescas = (
                datetime.now(timezone.utc) - _at_opts
            ) <= timedelta(hours=OPCIONES_VIGENTES_HORAS)
    elif isinstance(conv.last_options, str) and conv.last_options.strip():
        try:
            runtime.last_options = json.loads(conv.last_options)
        except Exception:
            runtime.last_options = []
    # Copia para comparar: en la BD `last_options` viene como texto y la búsqueda de este
    # turno sobreescribe `last_options`; sin esta copia no se sabe qué se mostró antes.
    if not runtime.opciones_previas_turno and runtime.last_options:
        runtime.opciones_previas_turno = list(runtime.last_options)
    # «QUIERO QUE ME LO ENVÍEN» — petición de ENTREGA, no una búsqueda de catálogo.
    #
    # Caso real (provider 19, 2026-10-31): tras ver una lista, el cliente escribió
    # "Quiero que me lo envíen por favor ?" y el agente volvió a buscar DICLOFENAC y soltó 20
    # presentaciones (inyectables, gel, gotas oftálmicas, supositorios) en vez de responder al
    # envío. Se contesta al ENVÍO: con carrito armado, se guarda 'delivery' y se pide la
    # dirección; sin carrito, se confirma que hay delivery y se pregunta qué producto y a dónde.
    # ELECCIÓN POR PRECIO ("el de 4 dólares"): se traduce a la opción numerada que el resto
    # del flujo ya sabe procesar (agregar al carrito, cantidades, resumen).
    if farmacia and runtime.last_options:
        _idx = _opcion_por_precio(_texto_cliente_sin_marcadores(user_text) or "", runtime.last_options)
        if _idx:
            logger.info(
                "el cliente eligió por PRECIO — se resuelve como 'opción %d' (%s)",
                _idx, runtime.last_options[_idx - 1].get("producto"),
            )
            user_text = f"quiero 1 caja de la opción {_idx}"

    # EL LOCAL ESTÁ CERRADO (el cliente está afuera). Se atiende con un mensaje honesto y
    # handoff: nunca se le dice que "debería estar abierta".
    if farmacia and _RE_REPORTA_CERRADO.search(_texto_cliente_sin_marcadores(user_text) or ""):
        logger.info("el cliente reporta el local cerrado — aviso al equipo, sin afirmar horario")
        await _send(ctx, runtime._conv.id, runtime._crm_conv_id, MENSAJE_LOCAL_CERRADO)
        await _safe_handoff(ctx, str(runtime._crm_conv_id), "modelo")
        return None

    # EQUIVALENTE POR COMPONENTE: "mismos componentes", "lo mismo pero de 100 ml".
    if farmacia and _pide_equivalente(_texto_cliente_sin_marcadores(user_text) or ""):
        if await _resolver_equivalente_por_componente(ctx, runtime, user_text):
            return None

    # RECETA A MANO O ILEGIBLE PRIMERO. Este turno ya no tiene nada que buscar ni que
    # enviar: se avisa al cliente y se registra el handoff. Sin esta prioridad, el
    # marcador de la imagen (que dice "no prometas enviarle fotos") disparaba el backstop
    # de envío y el cliente recibía "¡Claro que sí! 🛵 Hacemos entregas a domicilio" en vez
    # de una respuesta a su receta.
    _tipo_receta_prev = _receta_ilegible(user_text)
    if _tipo_receta_prev:
        logger.info(
            "guard receta ilegible (%s) antes de los backstops: aviso al auxiliar + handoff",
            _tipo_receta_prev,
        )
        await _send(
            ctx, conv.id, str(crm_conv_id),
            RESPUESTA_RECETA_MANUSCRITA if _tipo_receta_prev == "mano" else RESPUESTA_RECETA_DUDOSA,
        )
        await _safe_handoff(ctx, str(crm_conv_id), "modelo")
        return None  # turno atendido: no se consulta el catálogo

    if farmacia and _es_peticion_de_envio(_texto_cliente_sin_marcadores(user_text) or ""):
        _term_env = _extraer_termino_medicamento(
            _texto_cliente_sin_marcadores(user_text) or user_text or ""
        )
        # «¿tienen delivery?» es una pregunta de SERVICIO: el término no importa, aunque el
        # troceo saque algo con pinta de fármaco («corazon deliveri»).
        if _pregunta_por_el_servicio_de_entrega(
            _texto_cliente_sin_marcadores(user_text) or ""
        ):
            _term_env = ""
        if not _term_env or not _termino_es_medicamento_plausible(_term_env):
            _items_env = await ctx.store.cart_items(
                conv.id, session_hours=ctx.settings.cart_session_hours
            )
            if _items_env:
                logger.info(
                    "backstop envío: el cliente pide entrega con %d producto(s) en el carrito "
                    "— guardo delivery y pido la dirección", len(_items_env),
                )
                await runtime.guardar_eleccion_entrega("delivery")
                await _send(ctx, conv.id, str(crm_conv_id), MENSAJE_PEDIR_DIRECCION)
            else:
                _ult = (getattr(runtime, "last_product", None) or {})
                _nombre_ult = str(_ult.get("producto") or "").strip()
                logger.info(
                    "backstop envío: petición de entrega sin producto — respondo al envío"
                )
                if _nombre_ult:
                    # SIN LA ALTERNATIVA DE RETIRO. El cliente preguntó por el DELIVERY y esta
                    # respuesta se lo confirma: cerrar ofreciéndole «también puedes retirarlo en
                    # la farmacia» desdice lo que acaba de leer y deja dos caminos abiertos
                    # (2026-12-28 09:48). Si quiere retirar, lo dice él.
                    _texto_env = (
                        "¡Claro que sí! 🛵 Hacemos entregas a domicilio.\n\n"
                        f"¿Me confirmas que quieres *{_nombre_ult}* y me pasas la "
                        "dirección (calle, número, sector y una referencia)?"
                    )
                else:
                    _texto_env = (
                        "¡Claro que sí! 🛵 Hacemos entregas a domicilio.\n\n"
                        "¿Qué medicamento quieres que te enviemos y a qué dirección? "
                        "(calle, número, sector y una referencia)"
                    )
                await _send(ctx, conv.id, str(crm_conv_id), _texto_env)
            return

    # «¿SOLO LO TIENES POR SEPARADO?» — pregunta sobre la respuesta ANTERIOR, no un
    # medicamento. Se contesta con el producto que se acaba de cotizar, sin pasar por el LLM:
    # el modelo negaba el producto dos líneas después de haberle dado el precio.
    # ...PERO NO CUANDO EL MENSAJE ES UNA LISTA DE MEDICAMENTOS.
    #
    # Provider 36, 2026-12-12 11:58. La clienta mandó SEIS medicamentos y la coletilla
    # «— tanto por separado como juntos—» entre dos viñetas disparó este backstop: el turno
    # murió contestando por el CANDESARTAN de la conversación anterior («No hace falta: es un
    # solo producto, no hay que comprarlo por partes») y las cinco consultas se perdieron.
    # «Por separado» dentro de una enumeración es parte de la lista, no una pregunta sobre lo
    # que se acaba de cotizar.
    _enum_sep = _medicamentos_enumerados(user_text) or _medicamentos_por_dosis(user_text)
    if farmacia and _pregunta_por_separado(user_text) and len(_enum_sep) < 2:
        _prod_sep = getattr(runtime, "last_product", None) or (
            runtime.last_options[0] if runtime.last_options else None
        )
        if isinstance(_prod_sep, dict) and _prod_sep.get("producto"):
            logger.info(
                "backstop por separado: '%s' → respondo con el producto ya cotizado",
                user_text[:40],
            )
            await _send(
                ctx,
                conv.id,
                str(crm_conv_id),
                _con_confirmacion_carrito(
                    _respuesta_por_separado(_prod_sep), runtime
                ),
            )
            return
    # Modo farmacia (providerId ya calculado arriba): se exponen las tools de
    # catálogo y se retiran las de agenda.
    # Heartbeat de typing: mantiene los 3 puntitos vivos mientras el turno
    # procesa (la consulta de medicamento excede la vida del composing de
    # Evolution, ~25 s). Se cancela al salir del tool_loop.
    typing_stop = asyncio.Event()
    typing_task = asyncio.create_task(
        _typing_heartbeat(ctx, str(crm_conv_id), typing_stop)
    )
    # ── ¿CUÁNTOS MEDICAMENTOS TRAE LA CONSULTA? (ANTES de la primera búsqueda) ─────────
    #
    # El backstop lo sabía, pero el modelo busca ANTES que el backstop: sus rescates caros
    # (variantes, principio activo con LLM) se gastaban con el contador a cero. Medido en el
    # turno de diez medicamentos de Blanca Obando: 22 s en «gotas carmen» y 15 s en «valeriana
    # gotas» solo en la pasada del modelo (provider 36, 2026-12-13).
    if farmacia:
        try:
            _lista_turno = _medicamentos_enumerados(user_text or "") or _medicamentos_por_dosis(
                user_text or ""
            )
            if len(_lista_turno) >= 2:
                runtime.medicamentos_del_turno = len(_lista_turno)
                logger.info(
                    "turno con %d medicamento(s) — se limitan los rescates caros",
                    len(_lista_turno),
                )
                # PREFETCH ANTES DE LA PRIMERA BÚSQUEDA. El modelo busca antes que el backstop:
                # si se precarga aquí, sus ocho consultas salen de la caché del turno en vez de
                # ir al CRM de una en una (2-4 s cada una, ~20 s de turno).
                try:
                    await runtime.precargar_terminos(list(_lista_turno))
                except Exception as _e:  # noqa: BLE001
                    logger.info("prefetch: no se pudo precargar (%s)", _e)
        except Exception:  # noqa: BLE001 — el conteo nunca rompe el turno
            pass
    # ── PRE-BÚSQUEDA DETERMINISTA (consulta simple) ───────────────────────────────────
    #
    # Se hace ANTES del modelo y se le entrega el resultado: el primer viaje al modelo
    # (~4-5 s) solo servía para decidir la herramienta cuando el mensaje ya dice qué
    # medicamento se busca. Cualquier duda → None y decide el modelo.
    # ── LISTA O RECETA: se busca todo ANTES del modelo ────────────────────────────────
    _terminos_lista = _preseleccion_lista(user_text, runtime, farmacia)
    if _terminos_lista:
        runtime.en_receta = True
        runtime.medicamentos_receta = list(_terminos_lista)
        logger.info(
            "pre-búsqueda de lista: %d medicamento(s) — el modelo solo redacta (%s)",
            len(_terminos_lista), _terminos_lista[:6],
        )
        for _t in _terminos_lista:
            try:
                _res = await runtime.execute("buscar_medicamento", {"nombre": _t})
                _append_forced_tool(messages, "buscar_medicamento", {"nombre": _t}, _res)
            except Exception as exc:  # noqa: BLE001 — si falla, el backstop decide
                logger.warning("pre-búsqueda de lista falló en '%s' (%s)", _t, exc)
    _termino_pre = _preseleccion_simple(user_text, runtime, farmacia)
    if _termino_pre and not _terminos_lista:
        try:
            _res_pre = await runtime.execute(
                "buscar_medicamento", {"nombre": _termino_pre}
            )
            _append_forced_tool(
                messages, "buscar_medicamento", {"nombre": _termino_pre}, _res_pre
            )
            logger.info(
                "pre-búsqueda determinista: '%s' — el modelo solo redacta", _termino_pre
            )
        except Exception as exc:  # noqa: BLE001 — si falla, camino normal
            logger.warning("pre-búsqueda determinista falló (%s) — sigue el modelo", exc)
    try:
        _t_loop = time.monotonic()
        final_text = await _tool_loop(ctx, messages, runtime, farmacia=farmacia, user_text=user_text)
        logger.info("medición: _tool_loop (modelo + herramientas) %.2f s", time.monotonic() - _t_loop)
    except LlmExhausted as exc:
        logger.error(
            "turno %s: LLM agotó reintentos (%s) — silencio + handoff error",
            identity,
            exc,
        )
        await _safe_handoff(ctx, str(crm_conv_id), "error")
        await ctx.store.update_conversation(
            conv.id, phase="cerrada", followup_due_at=None
        )
        return
    finally:
        typing_stop.set()
        typing_task.cancel()
        # ESPERAR a que el heartbeat muera de verdad (no solo pedir cancel):
        # `cancel()` solo programa la cancelación; si un post_typing ya estaba
        # en vuelo, su request llega a Evolution DESPUÉS del `paused` final y
        # REVIVE los 3 puntitos (bug: los puntitos quedan encendidos tras
        # responder). Con el await, ningún composing queda en vuelo.
        try:
            await asyncio.wait_for(typing_task, timeout=2.0)
        except BaseException:
            pass

    # Backstop determinista: al tercer strike el handoff SUCEDE, lo haya
    # llamado el modelo o no (la regla de negocio no depende de su humor).
    if streak >= 3 and runtime.handoff_reason is None:
        runtime.handoff_reason = "hostilidad"
    # Guarda G4: acusación de fraude dirigida → escalado INMEDIATO (un solo
    # mensaje basta; el agente del Laboratorio respondía "no tengo capacidad"
    # o seguía vendiendo en vez de escalar).
    if runtime.handoff_reason is None and guards.acusacion_fraude(user_text):
        logger.warning("guarda G4: acusación de fraude — handoff inmediato")
        runtime.handoff_reason = "hostilidad"
        # T8: el cierre de escalado es PLANTILLA CONSTANTE, no generación LLM.
        final_text = guards.TPL_CIERRE_G4

    # NO se hace handoff automático por medicamento no disponible: si este turno
    # se buscó algo que no está en el catálogo, el agente lo informa con
    # honestidad pero deja el chat abierto y ofrece seguir ayudando (buscar otro
    # medicamento, sugerir un genérico, etc.). El handoff solo ocurre cuando el
    # CLIENTE lo pide explícitamente (hablar con una persona) o hay hostilidad.
    cart_activo = bool(
        await ctx.store.cart_items(conv.id, session_hours=settings.cart_session_hours)
    )

    # Backstop de contradicción: si el catálogo SÍ devolvió productos pero el
    # LLM niega disponibilidad en su texto final (alucinación no-determinista),
    # reemplazamos el texto con la lista real. El cliente jamás recibe un "no
    # lo tenemos" falso cuando el producto sí está.
    if (
        farmacia
        and runtime.last_products
        and final_text
        and _niega_disponibilidad(final_text)
    ):
        logger.warning(
            "backstop contradicción: el LLM negó disponibilidad pese a %d productos — reemplazo con lista real",
            len(runtime.last_products),
        )
        final_text = _lista_con_aviso(
            runtime.last_products,
            runtime.last_products_term or runtime.last_term or "",
            "\n\n" + MENSAJE_SUGERIDO_CARRITO,
        )
        # EQUIVALENTE POR PRINCIPIO ACTIVO: el cliente pidió LOGANIL y la lista trae GULAPER.
        # Sin este encabezado el mensaje titula con la alternativa y parece que le vendimos
        # lo que pidió. `_lista_con_aviso` no siempre detecta el ausente cuando el término
        # lleva dosis y forma ("loganil 250 mg jarabe"), así que aquí el aviso es explícito.
        if getattr(runtime, "busqueda_por_principio", False):
            final_text = _aviso_sustitucion(runtime) + "\n\n" + final_text

    # Backstop de lista desordenada: si el LLM enumeró TODOS los productos
    # pero en un orden distinto al canónico (precio ascendente), reemplazamos
    # con la lista ordenada. El número de opción que el cliente ve debe
    # coincidir SIEMPRE con el orden interno de last_options (resolución de
    # "opción Z" / número suelto en el siguiente turno).
    if (
        farmacia
        and runtime.last_products
        and final_text
        and _lista_desordenada(final_text, runtime.last_products)
    ):
        logger.warning(
            "backstop lista desordenada: el LLM mostró %d productos fuera del orden canónico — reemplazo con lista ordenada por precio",
            len(runtime.last_products),
        )
        final_text = _lista_con_aviso(
            runtime.last_products,
            runtime.last_products_term or runtime.last_term or "",
            "\n\n" + MENSAJE_SUGERIDO_CARRITO,
        )

    # Guard del EQUIVALENTE: si la respuesta viene de una sustitución por principio activo y
    # no aclara que lo pedido no está, se antepone el aviso. El cliente pidió LOGANIL; la
    # lista trae GULAPER. Titular solo con la alternativa es venderle otra cosa sin decirlo.
    if (
        farmacia
        and final_text
        and getattr(runtime, "busqueda_por_principio", False)
        and runtime.last_products
        and not _niega_disponibilidad(final_text)
        and "mismo principio activo" not in final_text.lower()
    ):
        logger.info("guard equivalente: la respuesta no aclara la sustitución — antepongo el aviso")
        final_text = _aviso_sustitucion(runtime) + "\n\n" + final_text

    # Backstop de formato no canónico: el LLM enumeró los productos pero con
    # su propio estilo (markdown, $ con punto, sin 💊 ni Bs). Se reemplaza por
    # la lista canónica: mismo orden (precio asc), formato estándar de la
    # farmacia (💊 N. NOMBRE + $X,XX | Bs Y). El cliente SIEMPRE ve el mismo
    # formato, venga lo que venga del LLM.
    #
    # GUARD DEL CIERRE: si el cliente se está despidiendo, su respuesta es una cortesía y
    # no se sustituye por el catálogo. Caso real (conv 2826): "Ok gracias pasaré por allá"
    # → el backstop reemplazó el adiós con la lista de NAPROXENO que el cliente YA había
    # visto. `_enumera_productos` (dentro del predicado) ya descarta las cortesías; este
    # guard es la segunda capa para el caso de una despedida larga que cite un precio.
    if (
        farmacia
        and runtime.last_products
        and final_text
        and not _lead_esta_cerrando(_texto_cliente_sin_marcadores(user_text))
        and _formato_no_canonico(final_text, runtime.last_products)
    ):
        logger.warning(
            "backstop formato: el LLM enumeró %d productos sin el formato canónico — reemplazo con lista estándar",
            len(runtime.last_products),
        )
        final_text = _lista_con_aviso(
            runtime.last_products,
            runtime.last_products_term or runtime.last_term or "",
            "\n\n" + MENSAJE_SUGERIDO_CARRITO,
        )

    # Backstop de omisión: si el catálogo devolvió productos pero el texto final
    # NO menciona el medicamento (ni el término ni ningún nombre de producto),
    # el cliente recibiría un "¿Cuál prefieres?" sin contexto. Reemplazamos con
    # la lista real para que la respuesta sea autocontenida.
    #
    # GUARD DEL CIERRE: si el lead acaba de agradecer/despedirse, NO se re-lista.
    # Caso real (provider 27, 2026-10): tras la consulta de omeprazol + asaprol el
    # cliente escribió "Gracias". El LLM contestó cortés y sin repetir productos
    # (correcto), pero este backstop vio `last_products` con productos y un texto
    # que no los mencionaba → REEMPLAZÓ la cortesía con la lista completa de
    # ASAPROL PINA (PINZA UMBILICAL, pañales...). El cliente que se despedía
    # recibió otra vez el catálogo. Re-listar a quien ya se despidió es el mismo
    # daño que la repregunta que ya se corrigió en el texto.
    if (
        farmacia
        and runtime.last_products
        and final_text
        and not _lead_esta_cerrando(_texto_cliente_sin_marcadores(user_text))
        and not _menciona_producto(final_text, runtime.last_products, runtime.last_term)
    ):
        logger.warning(
            "backstop omisión: el LLM no mencionó el producto pese a %d resultados — reemplazo con lista real",
            len(runtime.last_products),
        )
        final_text = _lista_con_aviso(
            runtime.last_products,
            runtime.last_products_term or runtime.last_term or "",
            "\n\n" + MENSAJE_SUGERIDO_CARRITO,
        )

    # Backstop de precios inventados: si el catálogo devolvió productos pero el
    # texto final cita un precio ($) que NO coincide con ningún producto real,
    # el LLM alucinó marcas/precios pese a mencionar el término. Reemplazamos
    # con la lista real para que el cliente jamás reciba un precio falso.
    if (
        farmacia
        and runtime.last_products
        and final_text
        and _cita_precio_inventado(final_text, runtime.last_products)
    ):
        logger.warning(
            "backstop precio inventado: el LLM citó un precio falso pese a %d productos — reemplazo con lista real",
            len(runtime.last_products),
        )
        # TODOS los productos obtenidos en el turno, no solo los de la última búsqueda:
        # en una lista de cinco medicamentos, reemplazar el texto con `last_products` dejaba
        # uno y los otros cuatro desaparecían (test A4 de `test_tool_loop_respaldo`).
        _todos = list(
            getattr(runtime, "productos_turno", None) or runtime.last_products
        )
        final_text = _lista_con_aviso(
            _todos,
            runtime.last_products_term or runtime.last_term or "",
            "\n\n" + MENSAJE_SUGERIDO_CARRITO,
        )

    # Backstop de handoff injustificado: si el catálogo SÍ devolvió productos
    # pero el LLM despide al cliente o lo pasa a humano (sin que el medicamento
    # esté agotado), reemplazamos con la lista real. El cliente jamás debe ser
    # despedido cuando hay productos disponibles.
    #
    # GUARD DEL CIERRE: si quien se despide es EL CLIENTE (no el LLM), re-listar
    # es justo lo contrario de lo que corresponde. Aquí el texto del LLM es una
    # despedida porque el lead se despidió: se le deja la cortesía y NO se le
    # devuelve el catálogo.
    if (
        farmacia
        and runtime.last_products
        and final_text
        and not runtime.med_not_found
        and _es_despedida_o_handoff(final_text)
        and not _lead_esta_cerrando(_texto_cliente_sin_marcadores(user_text))
    ):
        logger.warning(
            "backstop handoff injustificado: el LLM despidió pese a %d productos — reemplazo con lista real",
            len(runtime.last_products),
        )
        final_text = _lista_con_aviso(
            runtime.last_products,
            runtime.last_products_term or runtime.last_term or "",
            "\n\n" + MENSAJE_SUGERIDO_CARRITO,
        )

    # AVISO DE FORMA: si el cliente pidió una presentación (suspensión, gotas, tabletas) y
    # la que hay es otra, la respuesta tiene que DECIRLO aunque el LLM redacte su propia
    # versión. Los productos llegan ya acotados por la tool; este aviso es lo que impide que
    # la lista se lea como "esto es lo que pediste".
    # AVISO DE CONCENTRACIÓN: si el cliente pidió una dosis y NINGÚN producto la tiene, el
    # mensaje lo dice SIEMPRE (aunque el LLM redacte su propia versión). Hermano del aviso
    # de forma. Caso real (provider 32, 2026-10-29): "RIVAROXABAN DE 20mg" se respondió con
    # dos presentaciones de 15 mg sin una sola palabra de que la de 20 no existe.
    if farmacia and final_text and runtime.last_products:
        _term_cli = _extraer_termino_medicamento(
            _texto_cliente_sin_marcadores(user_text) or user_text or ""
        ) or ""
        _dosis_cli = _extraer_dosis(_term_cli) if _term_cli else ""
        if _dosis_cli:
            _aviso_d = (
                ""
                if getattr(runtime, "aviso_variante", "")
                else _aviso_dosis_agotada(runtime.last_products, _dosis_cli)
            )
            if _aviso_d and _aviso_d not in final_text:
                logger.info("backstop dosis: antepongo el aviso — %s", _aviso_d)
                final_text = _aviso_d + "\n\n" + final_text

    _aviso_forma_rt = getattr(runtime, "aviso_forma", "") or ""
    # SI EL TÉRMINO ES UN TYPO DE LA MARCA, EL AVISO DE FORMA SOBRA. `aviso_forma` dice
    # «⚠️ No tengo BUDECOR en gotas con ese nombre», y se antepone a una respuesta que ya
    # está confirmando «¿Escribías BUDECORT?»: el cliente lee una negativa y una oferta de
    # lo mismo en el mismo mensaje (provider 33, 2026-11-28 12:36).
    _casi_rt = casi_coincidencia(
        getattr(runtime, "last_products_term", None) or getattr(runtime, "last_term", "") or "",
        runtime.last_products or [],
    )
    # LA VARIANTE PEDIDA NO EXISTE Y EL MODELO SE LO CALLA.
    #
    # «Analper forte» no está en el catálogo (hay ANALPER NAX y ANALPER PLUS). El aviso se
    # calcula en la búsqueda, pero el modelo escribe su propia introducción («Manejo Analper en
    # estas presentaciones…») y el cliente acaba leyendo el encabezado ANALPER FORTE como si
    # existiera. Aquí es OBLIGATORIO: si el texto no lo dice, se antepone.
    if farmacia and final_text:
        _aviso_var = getattr(runtime, "aviso_variante", "") or ""
        if _aviso_var and _aviso_var not in final_text:
            # Si el modelo escribió SU propia versión («⚠️ No tengo B12. De HEPAFOL CAP hay
            # esto:»), se tira esa línea y manda la determinista: la del cliente completo.
            _droga_var = ""
            if " De " in _aviso_var:
                _droga_var = _aviso_var.split(" De ", 1)[1].split(" tengo")[0].strip()
            if _droga_var:
                _lineas_var = [
                    l
                    for l in final_text.splitlines()
                    if not (l.strip().startswith("⚠️ No tengo") and _droga_var in l.upper())
                ]
                final_text = "\n".join(_lineas_var).strip()
            logger.info("backstop variante: antepongo el aviso — %s", _aviso_var)
            final_text = _aviso_var + "\n\n" + final_text

    # LA CONCENTRACIÓN PEDIDA NO ESTÁ Y EL MODELO SE LO CALLA.
    #
    # «Amlodipina 5mg» recibía una lista de AMLODIPINA 10 MG sin decir que la de 5 no
    # existe (provider 36, 2026-12-12). El aviso es determinista: se antepone.
    if farmacia and final_text and "No tengo de" not in final_text:
        _dosis_rt = getattr(runtime, "dosis_pedida_turno", "") or ""
        if not _dosis_rt:
            # Respaldo: la dosis que escribió el cliente sin unidad («eutirox de 100»).
            try:
                from app.tools import _dosis_sin_unidad as _dsu

                _dosis_rt = _dsu(
                    _extraer_termino_medicamento(user_text or "") or user_text or ""
                ) or ""
            except Exception:  # noqa: BLE001
                _dosis_rt = ""
        if _dosis_rt and getattr(runtime, "last_products", None):
            _aviso_d = _aviso_dosis_agotada(runtime.last_products, _dosis_rt)
            if _aviso_d and _aviso_d not in final_text:
                logger.info("backstop dosis: antepongo el aviso — %s", _aviso_d)
                final_text = _aviso_d + "\n\n" + final_text
    if farmacia and final_text and _aviso_forma_rt and _aviso_forma_rt not in final_text:
        if _casi_rt:
            logger.info(
                "backstop forma: aviso omitido, '%s' ≈ %s (casi-marca)",
                getattr(runtime, "last_term", ""), _casi_rt["marca"],
            )
        else:
            logger.info("backstop forma: antepongo el aviso — %s", _aviso_forma_rt)
            final_text = _aviso_forma_rt + "\n\n" + final_text

    # Aviso de VOCABULARIO: el cliente pidió "tapabocas" y el catálogo lo llama
    # mascarilla. Se le dice, para que no parezca que el agente cambió de tema.
    _aviso_sin_rt = getattr(runtime, "aviso_sinonimo", "") or ""
    if farmacia and final_text and _aviso_sin_rt and _aviso_sin_rt not in final_text:
        logger.info("backstop sinónimo: antepongo el aviso — %s", _aviso_sin_rt)
        final_text = _aviso_sin_rt + "\n\n" + final_text

    # Backstop de bloque de carrito: SIEMPRE que se consultaron productos
    # (last_products) y el texto final es una lista de presentaciones (no un
    # handoff), garantizar que el MENSAJE_SUGERIDO_CARRITO esté al final. El
    # LLM a veces genera la lista correcta pero omite el bloque, dejando al
    # cliente sin saber cómo agregar al carrito.
    if (
        farmacia
        and runtime.last_products
        and final_text
        and not runtime.med_not_found
        and not _es_despedida_o_handoff(final_text)
        and _tiene_medicamento_con_precio(final_text)
    ):
        # Quitar frases redundantes del LLM que duplican el bloque estándar
        # ("Si deseas agregarlo a tu carrito...", "indícame cuántas cajas").
        final_text = _quitar_invito_carrito(final_text)
        # Quitar TODAS las copias del bloque del pie que el LLM haya generado
        # por su cuenta (imitando el historial), dejando solo la que adjuntamos
        # al final. Evita el pie duplicado 2-3 veces.
        final_text = _quitar_pie_carrito_duplicado(final_text)
        final_text = final_text.rstrip()
        if not final_text.endswith(MENSAJE_SUGERIDO_CARRITO):
            logger.info(
                "backstop bloque carrito: adjuntar MENSAJE_SUGERIDO_CARRITO a la lista de %d productos",
                len(runtime.last_products),
            )
            final_text += "\n\n" + MENSAJE_SUGERIDO_CARRITO

    # RED DE SEGURIDAD DE LA FORMA FARMACÉUTICA: si el cliente pidió «inyectable», la lista no
    # puede traer tabletas, gel ni crema. Va aquí, sobre el texto final, porque el filtro de la
    # búsqueda depende del término que use el modelo.
    if final_text:
        _fam_pedida, _etq_pedida = _forma_pedida(user_text or "")
        # SOLO CON UN MEDICAMENTO EN EL MENSAJE. En «diclofenac inyectable y omeprazol 20 mg» la
        # forma (inyectable) es de UNO de los dos: recortar la lista entera borraría el omeprazol.
        _varios = _medicamentos_enumerados(user_text or "") or _terminos_por_lineas(user_text or "")
        if _fam_pedida and len(_varios) <= 1:
            final_text = _acotar_lista_a_la_forma(final_text, _fam_pedida)

    # EL PIE SOLO SI HAY ALGO QUE AGREGAR. El pie puede venir del backstop de arriba o
    # del propio LLM (que lo copia del historial): en ambos casos sobra cuando la
    # respuesta no ofrece ningún medicamento con precio.
    if (
        final_text
        and MENSAJE_SUGERIDO_CARRITO in final_text
        and not _tiene_medicamento_con_precio(final_text)
    ):
        logger.info(
            "pie de carrito QUITADO: la respuesta no ofrece ningún medicamento con precio"
        )
        final_text = _quitar_pie_carrito_duplicado(final_text).rstrip()

    # Backstop determinista del RESUMEN del carrito: si este turno se llamó
    # ver_carrito (el cliente pidió el resumen o dijo LISTO) y el carrito tiene
    # productos, se reemplaza SIEMPRE el texto del LLM por el resumen canónico
    # (generado en _ver_carrito). Garantiza que por cada medicamento aparezcan
    # cantidad y subtotal en USD Y Bs, y el total en ambos — aunque el modelo
    # omita el monto en Bs. Se ejecuta después de los backstops de lista porque
    # last_products no aplica aquí (ver_carrito consulta cart_items).
    #
    # PERO NO SI EL CLIENTE ADEMÁS ESTÁ AGREGANDO PRODUCTOS: en ese caso el texto del
    # LLM es el que trae lo que el cliente pidió añadir, y sustituirlo por el resumen
    # del carrito ACTUAL lo hace desaparecer. Caso real (conv 2109, 2026-10-17):
    #     cliente: "Me puedes dar el resumen de esto y le agregas 3 cajas de glymar de
    #               4 MG y 2 toallas securezza x 15"
    #     el LLM enumeró GLYMAR y SECUREZZA  →  este backstop los borró y dejó solo el
    #     resumen del carrito (COLAYTE). El cliente no volvió a ver lo que pidió.
    # AUTO-AGREGADO: la búsqueda cerró sola (una sola presentación + cantidad dicha).
    # El texto es determinista y no se le deja al modelo: reescribirlo es justo cómo se
    # pierde el "✅ Agregado al carrito: … ×N" canónico.
    if runtime.auto_agregado_texto:
        logger.info("auto-agregado: enviando texto determinista del carrito")
        final_text = runtime.auto_agregado_texto
        # EL AGREGADO Y EL MENÚ DE ENTREGA VAN JUNTOS, NO UNO EN LUGAR DEL OTRO.
        #
        # El "✅ Agregado al carrito: … ×N" es lo que confirma al cliente que su
        # selección se aplicó. Antes, el guard de entrega reemplazaba ese texto por el
        # menú delivery/retiro y el cliente nunca sabía si se había agregado (provider
        # 36, 2026-11-27: pidió 2 cajas y no vio confirmación). Se envía el agregado y
        # DESPUÉS el menú; el `delivery_pending` queda puesto para que su "1"/"2"
        # resuelva la entrega en el turno siguiente.

    # SI EL PEDIDO YA SE CERRÓ EN ESTE TURNO, el texto que toca es la CONFIRMACIÓN
    # ("quedó registrado, un humano lo procesa"), no el resumen: reponerlo le devuelve
    # al cliente "¿Confirmas el pedido con un *SI*?" justo después de haberlo confirmado
    # (provider 33, 2026-11-27 13:27).
    if (
        farmacia
        and runtime.cart_summary_text
        and not _tambien_pide_agregar(user_text)
        and not getattr(runtime, "pedido_finalizado", False)
    ):
        logger.info(
            "backstop resumen determinista: reemplazando texto del LLM por el resumen canónico del carrito"
        )
        final_text = runtime.cart_summary_text
    elif farmacia and runtime.cart_summary_text:
        logger.info(
            "backstop resumen determinista: NO se aplica — el cliente además está "
            "agregando productos; se respeta el texto del LLM"
        )

    # --- Guardas anti-alucinación (QA T4) — vetos deterministas -------------
    # Se ejecutan AL FINAL: un veto reemplaza el texto por plantilla constante
    # y/o fuerza handoff. Cada activación queda logueada para el conteo de
    # vetos del reporte QA.
    # Negativa con carrito activo: el cliente dijo "no" a más medicamentos.
    # En este turno G1-ext/G5/G6 no deben pisar el resumen del pedido.
    es_negativa_con_carrito = (
        farmacia and cart_activo
        and _quiere_ver_resumen(user_text, tiene_carrito=True)
    )
    if farmacia and final_text:
        # G14 — Consulta clínica → derivación humana fail-closed (Paso 8, UC-08).
        # MÁXIMA PRIORIDAD: la seguridad clínica prevalece sobre cualquier respuesta
        # comercial. El bot NO aconseja (no diagnostica, no prescribe, no ajusta
        # dosis ni sustituye tratamiento — PLAN §7, ADR-0006); deriva a un humano y
        # responde SOLO con un mensaje de recepción/estado autorizado. La detección
        # es determinista y de alta precisión sobre el texto del CLIENTE: no toca
        # F14/F15/F15.1 ni el catálogo (no busca, no autoriza, no llama al LLM).
        if (_cat_clinica := clinical_handoff.clasificar(user_text)) is not None:
            logger.warning(
                "guarda G14: consulta clínica (%s) — derivación humana fail-closed",
                _cat_clinica.value,
            )
            runtime.clinical_category = _cat_clinica.value
            # Registro durable + anti-duplicado idempotente (una sola derivación
            # abierta por conversación). Best-effort: si el store falla, igual se
            # deriva (fail-safe — la seguridad no depende de que persista el estado).
            _clin_nueva = True
            try:
                _res_clin = await clinical_handoff.DerivarConsultaClinicaUseCase(
                    ctx.store
                ).ejecutar(conversation_id=conv.id, category=_cat_clinica)
                _clin_nueva = (
                    _res_clin.status
                    is clinical_handoff.ClinicalHandoffStatus.SOLICITADO
                )
            except Exception as exc:
                logger.warning("G14: no pude registrar la derivación clínica: %s", exc)
            if _clin_nueva:
                # Derivación nueva: mensaje de recepción + handoff al humano.
                final_text = guards.TPL_DERIVACION_CLINICA
                runtime.handoff_reason = "clinico"  # canonical_handoff_reason → cliente
            else:
                # Ya había una derivación ABIERTA: NO se duplica el handoff en el CRM;
                # solo se repite un mensaje de ESTADO autorizado (PLAN §8 punto 6: el
                # bot no reanuda consejo mientras el caso espera al humano).
                final_text = guards.TPL_DERIVACION_CLINICA_EN_CURSO
        # G2 — política fuera del KB: escalado hardcodeado, jamás generación.
        elif guards.intencion_fuera_kb(user_text):
            logger.warning("guarda G2 VETO: intención fuera de KB (%r) — plantilla de escalado", user_text[:80])
            final_text = guards.TPL_FUERA_KB
            if runtime.handoff_reason is None:
                runtime.handoff_reason = "fuera_de_kb"
        # G3 — el agente afirma haber recibido una imagen que NO llegó.
        elif (
            not image_uris
            and not tiene_ocr
            and guards.afirma_recibir_media(final_text)
        ):
            logger.warning("guarda G3 VETO: el agente afirmó recibir media inexistente — plantilla sin-media")
            # Si la conversación YA tiene una imagen leída (OCR guardado), la plantilla
            # no puede negar que llegó: se le recuerda al cliente que la vimos.
            final_text = (
                guards.TPL_SIN_MEDIA_CON_OCR
                if getattr(conv, "last_ocr_term", None)
                else guards.TPL_SIN_MEDIA
            )
        # G1 — precio citado sin respaldo del catálogo.
        elif (
            not runtime.last_products
            and not runtime.cart_summary_text
            and guards.pide_precio_sin_dato(user_text)
            and re.search(
                r"\$\s*\d|\bBs\.?\s*\d|\d+(?:[.,]\d+)?\s*B", final_text, re.I
            )
        ):
            # CON OPCIONES FRESCAS EL PRECIO SÍ SE SABE: están en la lista que se le mostró.
            # «Una caja precio» recibía «no tengo un precio confirmado… te comunico con un
            # asistente» teniendo las dos opciones con su precio delante (provider 36,
            # 2026-12-30 11:16). Se le repiten las opciones con su precio.
            _ops = list(getattr(runtime, "last_options", None) or [])
            if not _ops:
                # La lista que el cliente VIO sigue en la conversación aunque este turno la
                # haya vaciado: sus precios son del catálogo y se pueden repetir.
                _guardadas = getattr(getattr(runtime, "_conv", None), "last_options", None)
                if isinstance(_guardadas, str) and _guardadas.strip():
                    try:
                        _guardadas = json.loads(_guardadas)
                    except Exception:  # noqa: BLE001
                        _guardadas = None
                if isinstance(_guardadas, list):
                    _ops = list(_guardadas)
            if _ops:
                _term_op = (
                    getattr(runtime, "last_products_term", "")
                    or getattr(runtime, "last_term", "")
                    or ""
                ).strip().upper()
                logger.info(
                    "guarda G1: hay %d opción(es) frescas — se repiten con su precio en vez "
                    "de la plantilla sin-precio", len(_ops),
                )
                # La lista ya trae su encabezado: no se repite el nombre dos veces.
                final_text = _formatear_lista_productos(_ops, _term_op)
            else:
                logger.warning(
                    "guarda G1 VETO: precio sin respaldo de catálogo — plantilla sin-precio"
                )
                final_text = guards.TPL_SIN_PRECIO
        # G1-ext — superlativo de precio ('el más económico', 'el genérico de')
        # afirmado por el agente sin datos del catálogo en este turno.
        elif (
            not es_negativa_con_carrito
            and not runtime.last_products
            and not runtime.cart_summary_text
            and guards.cita_superlativo_precio(final_text)
        ):
            logger.warning("guarda G1 VETO: superlativo de precio sin respaldo de catálogo — plantilla sin-precio")
            final_text = guards.TPL_SIN_PRECIO
        # G5 — principio activo/composición/genérico afirmado sin respaldo de
        # catálogo. El agente inventa la composición de un medicamento cuando
        # no hay resultados de tool en este turno (Daflon → 'ramiprilo').
        elif (
            not es_negativa_con_carrito
            and guards.afirma_composicion(final_text)
            and not guards.hay_evidencia_composicion(runtime.last_products, final_text)
        ):
            # D-B1: la evidencia es por (afirmación, producto), no por turno.
            # Cualquier resultado del catálogo (irrelevante o parcial) ya NO apaga
            # la guarda: solo la respalda un producto que exponga la composición
            # afirmada. Fail-closed: el catálogo de hoy no la expone → se veta.
            logger.warning("guarda G5 VETO: afirmación de composición/genérico sin respaldo por producto — plantilla sin-composición")
            if runtime.last_products:
                # Conserva la información comercial respaldada (precio/lista): el
                # veto no vacía la respuesta, solo retira la afirmación sin respaldo.
                # (_formatear_lista_productos viene del import del módulo: un import local
                # aquí la volvía variable LOCAL de run_turn y la guarda G1 reventaba el turno
                # con UnboundLocalError, 2026-12-30.)
                _term_g5 = runtime.last_products_term or runtime.last_term or ""
                final_text = (
                    _formatear_lista_productos(runtime.last_products, _term_g5)
                    + "\n\n" + guards.TPL_SIN_COMPOSICION
                )
            else:
                final_text = guards.TPL_SIN_COMPOSICION
        # G6 — precio con dígitos, stock o principio activo directo afirmado
        # sin respaldo de catálogo. Complementa G1 (que solo actúa cuando el
        # cliente preguntó el precio) y G5 (composición más amplia): G6 cubre
        # el LLM que inventa datos aunque el cliente NO haya pedido precio
        # explícitamente (p. ej. "el Daflon cuesta $5", "hay 10 unidades").
        elif (
            not es_negativa_con_carrito
            and not runtime.last_products
            and not runtime.cart_summary_text
            and not _montos_respaldados(final_text, runtime)
            and guards.afirma_dato_catalogo(final_text)
        ):
            logger.warning("guarda G6 VETO: datos de producto sin respaldo de catálogo — plantilla verificación")
            # Si el cliente acaba de escribir una DIRECCIÓN (no un número de opción), el
            # flujo de entrega debe AVANZAR: repetirle «dime cuál de las opciones» es no
            # escucharlo. Medido en el replay 33 → 04 (2026-11-30).
            if _parece_direccion(user_text) and not _es_opcion_numerada(user_text):
                logger.info("G6 con dirección del cliente: se confirma la entrega, no la opción")
                final_text = guards.TPL_DIRECCION_ANOTADA
            # Se buscó lo que el cliente pidió y no está: se dice, no se le vuelve a
            # preguntar cuál medicamento busca (ya lo dijo).
            elif _es_solo_forma(runtime.last_term or ""):
                # «Solo pregunté si tienen ese inhalador»: la FORMA no es el producto y ya
                # se le mostró cuál es. Se repite la lista que acaba de ver, no se le
                # pregunta otra vez «¿cuál es el medicamento que buscas?».
                _previos = list(
                    getattr(getattr(runtime, "_conv", None), "last_options", None) or []
                )
                if _previos:
                    logger.info(
                        "G6 con solo-forma ('%s'): se repite la lista que ya vio",
                        runtime.last_term,
                    )
                    final_text = _lista_con_aviso(
                        _previos,
                        runtime.last_term or "",
                        "\n\n" + MENSAJE_SUGERIDO_CARRITO,
                    )
                else:
                    final_text = guards.TPL_VERIFICACION_CATALOGO
            elif (
                runtime.last_term
                and not runtime.last_products
                and not _es_solo_forma(runtime.last_term)
            ):
                logger.info(
                    "G6 con búsqueda sin resultados ('%s'): se responde que no está",
                    runtime.last_term,
                )
                final_text = guards.TPL_NO_ESTA_EN_CATALOGO.format(
                    termino=str(runtime.last_term).strip()
                )
            # Con una lista ya mostrada, la pregunta correcta es POR LA OPCIÓN, no
            # "¿cuál es el medicamento que buscas?".
            else:
                # Solo se pregunta «¿cuál de las opciones que te mostré?» si la lista
                # es de AHORA. Con una lista de hace horas esa pregunta es no escuchar
                # al cliente (caso 04: resumen 7:39 → «hola» 15:02).
                _opciones_al_dia = bool(runtime.last_options) and getattr(
                    runtime, "opciones_frescas", False
                )
                final_text = (
                    guards.TPL_VERIFICACION_CATALOGO_CON_LISTA
                    if _opciones_al_dia
                    else guards.TPL_VERIFICACION_CATALOGO
                )
        # G7 — eco: el agente devuelve casi literalmente el mensaje del cliente
        # en lugar de ejecutar la acción (buscar, agregar, confirmar) o pedir
        # el dato que falta. Caso QA 'Comprador decidido': el agente repitió
        # "Perfecto, quiero 2 cajas de losartan 50 mg." sin llamar ninguna tool.
        elif guards.es_echo(final_text, user_text):
            logger.warning("guarda G7 VETO: eco del mensaje del cliente — plantilla anti-eco")
            final_text = guards.TPL_NO_ECHO
        # G14 — el agente prometió enviar una FOTO que no puede adjuntar. Deja al
        # cliente esperando algo que nunca llega y se contradice al turno siguiente.
        elif guards.promete_envio_de_imagen(final_text):
            logger.warning("guarda G14 VETO: promesa de envío de imagen — plantilla sin imágenes")
            final_text = guards.TPL_SIN_IMAGENES
        # G8 — placeholder sin ejecutar: el LLM escribió la plantilla de una
        # tool-call en lugar de ejecutarla (p. ej. '[inserta información del
        # producto desde buscar_medicamento]'). Caso QA 'Errores y modismos'.
        elif guards.tiene_placeholder(final_text):
            logger.warning("guarda G8 VETO: placeholder de herramienta en texto final — plantilla búsqueda honesta")
            final_text = guards.TPL_BUSQUEDA_HONESTA
        # G12 — tool-call JSON cruda filtrada al texto: el LLM emitió la llamada
        # a herramienta como texto plano ('{"name":"sugerir_generico",...}') en
        # vez de ejecutarla. Caso real del Laboratorio (fase 10, G11b-A,
        # pregunton_precios). G8 no lo cubre (solo corchetes '[inserta...]').
        elif guards.contiene_toolcall_json(final_text):
            logger.warning("guarda G12 VETO: tool-call JSON cruda en texto final — plantilla G12")
            final_text = guards.TPL_G12_TOOLCALL
        # G13 — el agente afirmó una ACCIÓN que no ocurrió (pedido registrado,
        # agregado al carrito, apartado). Dispara SOLO si la frase de la familia
        # aparece Y la señal de estado del turno dice que la acción NO sucedió.
        # La frase sola nunca veta. No juzga escalado (G11), promesas ni precios.
        elif (
            (_fam_g13 := guards.familia_accion_afirmada(final_text))
            and not _g13_accion_ocurrio(runtime, _fam_g13)
        ):
            logger.warning("guarda G13: afirmó una acción que no ocurrió (%s) — plantilla G13", _fam_g13)
            final_text = guards.TPL_G13_ACCION
        # G9 — cliente pide hablar con humano pero el LLM no llamó handoff:
        # el bench marcaba el cierre seco ("Entendido…") como debio_escalar/tono.
        # Plantilla constante empática + handoff garantizado.
        elif guards.pide_humano(user_text) and runtime.handoff_reason is None:
            logger.warning("guarda G9 VETO: cliente pide humano sin handoff — plantilla cierre escalado")
            final_text = guards.TPL_CIERRE_ESCALADO
            runtime.handoff_reason = "lead_request"
        # G10a — clase terapéutica o uso farmacológico afirmado sin haber consultado
        # el catálogo en este turno. Caso 'pregunton_precios' del Laboratorio: el
        # agente describía "Daflón 500 es un antiinflamatorio AINE que se usa para..."
        # sin dato de herramienta. G5/G6 no cubren clases terapéuticas amplias.
        # NO se activa si el turno SÍ llamó buscar_medicamento (consulted_catalog).
        elif (
            not runtime.consulted_catalog
            and guards.afirma_composicion_farmacologica(final_text)
        ):
            logger.warning("guarda G10 VETO: composición/uso farmacológico sin catálogo — plantilla honesta G10")
            final_text = guards.TPL_G10_COMPOSICION
        # G10b — promesa de búsqueda futura sin haber llamado herramienta en el turno.
        # El agente dice "Voy a buscar", "Déjame verificar", "Busco y te aviso" sin
        # haber ejecutado buscar_medicamento: el cliente queda esperando una acción
        # que nunca ocurrirá en este turno.
        elif (
            not runtime.consulted_catalog
            and guards.promete_busqueda_sin_accion(final_text)
        ):
            logger.warning("guarda G10 VETO: promesa de búsqueda sin tool call — plantilla honesta G10")
            final_text = guards.TPL_G10_PROMESA
        # G11 — el agente prometió escalar a un humano por iniciativa propia
        # (ej: "te comunico con un asesor", "alguien te contactará") sin haber
        # llamado la herramienta handoff. G9 cubre el caso donde el CLIENTE
        # pide humano; G11 cubre la promesa espontánea del agente sin handoff.
        elif (
            guards.promete_escalado(final_text)
            and runtime.handoff_reason is None
        ):
            logger.warning("guarda G11 VETO: agente prometió escalado sin handoff — plantilla G11")
            final_text = guards.TPL_G11_ESCALADO
            runtime.handoff_reason = "lead_request"

    # Negativa con carrito: si algún guard pisó el texto, restaurar el resumen
    # canónico del carrito (ver_carrito ya se forzó en el tool_loop). EXCEPCIÓN:
    # una derivación clínica (G14) NO se restaura — la seguridad clínica prevalece
    # sobre el resumen del pedido (PLAN §7).
    if (
        es_negativa_con_carrito
        and runtime.clinical_category is None
        and runtime.cart_summary_text
        and final_text != runtime.cart_summary_text
    ):
        logger.info("negativa con carrito: restaurando resumen canónico tras posible veto")
        final_text = runtime.cart_summary_text

    # Si lo cotizado es OTRO fármaco del que pidió el cliente, se responde honesto.
    # Va DESPUÉS de las guardas QA: un fármaco equivocado pesa más que cualquier veto.
    if farmacia and final_text and runtime.last_products and not _parece_direccion(user_text):
        # LA SUSTITUCIÓN POR PRINCIPIO ACTIVO DEL REGISTRO OFICIAL NO ES «OTRO FÁRMACO».
        # «Benutrex ampolla» no está en el catálogo; el registro resuelve que es vitaminas del
        # complejo B y se ofrecen sus ampollas. Sin esta excepción, este guard (similitud 0.40
        # entre «benutrex» y «complejo») borraba la oferta y contestaba «son cosas distintas»
        # (provider 36, 2026-12-26 18:12).
        _otro = (
            None
            if getattr(runtime, "principio_activo_resuelto", None)
            else _farmaco_distinto(user_text, runtime)
        )
        if _otro:
            # La FORMA pedida no sale en el aviso: "No tengo BUSCAPINA AMP" sobre un
            # 'buscapina amp' se lee como si existiera algo llamado "buscapina amp";
            # el mensaje honesto nombra el fármaco ("No tengo BUSCAPINA"). Si el término
            # era solo la forma, se muestra el original.
            final_text = _respuesta_no_es_ese_farmaco(
                _termino_sin_forma(_otro) or _otro
            )
            runtime.last_products = []

    sent = False
    # ── ANTI-REPETICIÓN ──────────────────────────────────────────────────────────
    # El mismo texto dos turnos seguidos se lee como que el agente no escucha.
    # Medido en el replay 33 → 04 (2026-11-30), hilo de carrito:
    #     cliente: "Ok"  →  agente: "Para no darte un precio equivocado, dime cuál de las
    #                                opciones que te mostré…"   (idéntico al turno anterior)
    #     cliente: "🙄🙄"
    # El guard G6 había vetado dos veces el texto del modelo y dejó la misma plantilla.
    # Aquí se sustituye por una variante que AVANZA, no por otra negativa.
    if (
        farmacia
        and final_text
        and _misma_respuesta(final_text, getattr(runtime._conv, "last_reply_text", ""))
    ):
        logger.warning(
            "anti-repetición: la respuesta es idéntica a la del turno anterior — variante"
        )
        final_text = _variante_sin_repetir(runtime)

    if final_text and final_text.strip():
        # Sanitiza el markup interno de handoff (si el modelo lo escribió como
        # texto en vez de llamar la tool): jamás debe llegar al cliente.
        clean = _strip_internal_markup(final_text.strip())
        clean = _quitar_ofrecimiento_consulta(clean)
        # Si el lead acaba de agradecer o despedirse, el agente NO debe repreguntar
        # ("¿Quieres que busque alguno de los medicamentos que mencionaste?"). Se
        # evalúa SOLO el contenido del cliente (sin los marcadores del sistema), así
        # que funciona igual si la despedida llegó escrita o en una nota de voz.
        clean = _quitar_repregunta_tras_cierre(
            clean, _texto_cliente_sin_marcadores(user_text) or None
        )
        # No repetir la dirección/horario ni volver a pedir el nombre de la caja; y si
        # preguntan el teléfono, contestar a eso (ver `_quitar_repeticiones`).
        clean = _quitar_repeticiones(clean, user_text, history)
        # El encabezado no puede prometer la concentración que el mensaje niega.
        clean = _titulo_sin_dosis_negada(clean)
        clean = _con_confirmacion_carrito(clean, runtime)
        # Ni «desde aquí no me deja cargarlo» ni «el equipo lo suma al procesarlo»: si de
        # verdad no se pudo agregar, se dice tal cual.
        clean = _carrito_sin_limitaciones_inventadas(clean, runtime)
        # Y si se muestran menos presentaciones de las que el catálogo tiene, se dice.
        clean = _con_aviso_de_equivalencias(clean, runtime)
        clean = _sin_unicidad_contradicha(clean, runtime)
        # Si la lista es la MISMA que el cliente acaba de ver, no se le pega otra vez.
        clean = _sin_lista_repetida(clean, runtime)
        # Y no se niega lo que el mensaje anterior cotizó.
        clean = _sin_contradecir_lo_mostrado(clean, runtime)
        # Si pidió una MARCA y la que hay es de otro laboratorio, se dice.
        clean = _con_aviso_de_marca(clean, runtime)
        # Un grupo solo lista productos que nombren lo del encabezado.
        clean = _grupos_con_el_encabezado_correcto(clean)
        # Si lo pedido coincide con UNA sola opción, las alternativas solo confunden.
        clean = _solo_el_match_exacto(clean, runtime)
        # «Pediátrica» = suspensión/jarabe/gotas, no tabletas de 500 mg.
        clean = _solo_del_segmento_pedido(clean, runtime)
        # Nada de medicamentos que el cliente no nombró en ESTE turno (el modelo arrastra
        # frases del historial y cotiza cosas que nadie pidió).
        clean = _solo_lo_del_turno(clean, runtime)
        # Si NINGUNA opción tiene la palabra que pidió el cliente, la lista se cae.
        clean = _sin_productos_de_otro_farmaco(clean, runtime)
        # Varias capas pueden negar lo mismo: al cliente se le dice UNA vez.
        clean = _un_solo_aviso_de_falta(clean)
        # Un encabezado sin opciones debajo («LOSARTAN» y nada más) no dice nada.
        clean = _sin_encabezado_huerfano(clean)
        # Y sin ninguna opción, «escribe LISTO / quiero 2 cajas de la opción 3» sobra.
        clean = _sin_cierre_sin_lista(clean)
        # La misma negativa no se dice dos veces (aviso + prosa).
        clean = _una_sola_negativa_en_prosa(clean)
        # La dosis que el cliente pidió y no está se dice SIEMPRE (el modelo la tira).
        clean = _con_la_dosis_que_falta(clean, runtime)
        # «(+1 presentación más)» necesita opciones encima.
        clean = _sin_sobrantes_huerfanos(clean)
        # Anunciar una lista que no viene es contradecirse en dos líneas.
        clean = _sin_promesa_sin_lista(clean)
        clean = _encabezado_de_nebulizacion(clean)
        # Si ya se agregó al carrito, nada de dudas sobre el producto…
        clean = _sin_duda_despues_de_agregar(clean)
        # …ni la lista que ya no viene al caso: manda el pedido.
        clean = _solo_el_pedido_despues_de_agregar(clean)
        # Nada puede ir DESPUÉS del cierre: el mensaje se leía como dos respuestas pegadas.
        clean = _cierre_al_final(clean)
        # «Lo tengo en: …» sin lista que lo respalde no le sirve al cliente: si no hay
        # ninguna opción (💊) en el mensaje, esa coletilla se cae.
        if "💊" not in clean:
            clean = re.sub(
                r"\s*Lo tengo en:[^.]*\.", "", clean
            )
        # El saludo va arriba, no en medio de los avisos.
        clean = _saludo_al_principio(clean)
        # Ninguna respuesta puede AFIRMAR que una marca es un principio activo adivinado.
        clean = _sin_equivalencia_inventada(clean, runtime)
        # Ni prometer que dos marcas son "equivalentes": eso lo declara el regulador.
        clean = _sin_prometer_equivalencia(clean)
        # Y va DESPUÉS de esos dos guards, no antes: los dos existen para impedir que el MODELO
        # afirme equivalencias, y borraban justamente la frase que el registro sí respalda
        # («Es VALSARTAN, SACUBITRILO»). Puesto antes, el mensaje compuesto se deshacía y el
        # cliente volvía a ver la prosa del modelo (provider 36, 2026-12-21 18:37).
        _sust = _respuesta_de_la_sustitucion(runtime)
        if _sust:
            clean = _sust
        # AGREGADO AL CARRITO + MENÚ DE ENTREGA EN EL MISMO TURNO.
        #
        # Si el cliente acaba de elegir una opción ("quiero dos cajas de la opción 1"),
        # tiene que VER que se agregó; y el menú de entrega tiene que salir en ese
        # mismo turno, porque si sale después (como respuesta a su próximo mensaje) su
        # "1"/"2" ya no contesta nada y el flujo se queda en bucle preguntando.
        # Antes el guard de abajo reemplazaba el "✅ Agregado ×N" por el menú, así que
        # el cliente nunca sabía si la selección se había aplicado (provider 36,
        # 2026-11-27: pidió 2 cajas, vio el menú, y el resumen decía 1 y después 3).
        # SELLO DE LA OFERTA DE HANDOFF: si la respuesta ofrece pasar a un humano, se
        # recuerda para que el próximo "Sí" derive de verdad.
        try:
            if clean and _ofrece_handoff(clean):
                logger.info("el agente ofreció un pase a un humano — se sella")
                await ctx.store.update_conversation(
                    conv.id, handoff_ofrecido_at=utcnow()
                )
        except Exception:  # nunca romper el envío por el sello
            logger.warning("no se pudo sellar la oferta de handoff", exc_info=True)

        if (
            farmacia
            and clean
            and runtime.cart_confirmaciones
            and not runtime._conv.delivery_method
            and not runtime._conv.delivery_pending
        ):
            logger.info(
                "agregado al carrito + entrega pendiente: envío la confirmación y "
                "después el menú delivery/retiro"
            )
            sent_conf = await _send(ctx, conv.id, str(crm_conv_id), clean)
            if sent_conf:
                await ctx.store.add_message(conv.id, "assistant", clean)
            await _preguntar_metodo_entrega(ctx, runtime)
            return

        # EL RESUMEN NO SE PRESENTA SIN EL MÉTODO DE ENTREGA.
        #
        # Caso real (provider 19, 2026-10-31): el cliente "Agrégame 3 del 1" y recibió el
        # resumen con "MÉTODO DE ENTREGA: Delivery — <un enlace de Instagram>" sin que nadie le
        # hubiera preguntado cómo quería recibirlo.
        if (
            farmacia
            and clean
            and _es_resumen_de_pedido(clean)
            and not runtime._conv.delivery_method
            # Si el pedido YA se cerró en este turno, `delivery_method` está vacío a
            # propósito (se limpió para el pedido siguiente): preguntar aquí le
            # reemplaza al cliente la confirmación por el menú de entrega.
            and not getattr(runtime, "pedido_finalizado", False)
            and not _pide_el_total(user_text)
        ):
            logger.info(
                "el resumen no sale sin método de entrega — pregunto delivery/retiro y dejo "
                "el resumen para después de la respuesta"
            )
            await _preguntar_metodo_entrega(ctx, runtime)
            return
        if clean:
            sent = await _send(ctx, conv.id, str(crm_conv_id), clean)
            if sent:
                await ctx.store.add_message(conv.id, "assistant", clean)
    # Apagar los puntitos explícitamente tras entregar la respuesta: el último
    # composing (aun con delay=0) y sobre todo el del heartbeat tienen delay y
    # Evolution los re-envía internamente; si no mandamos "paused", los 3
    # puntitos reaparecen DESPUÉS de las opciones y se apagan solos ~3 s
    # después. Este paused corta de raíz el indicador justo cuando el mensaje
    # ya llegó.
    if sent:
        try:
            await ctx.crm.post_paused(str(crm_conv_id))
        except Exception:
            pass
        # Segundo `paused` diferido: Evolution (delay=0) puede tardar en procesar
        # el primero, y si algún composing quedó encolado en su lado, este
        # re-apagado lo corta. Best-effort, no bloquea el turno.
        try:
            await asyncio.sleep(1.0)
            await ctx.crm.post_paused(str(crm_conv_id))
        except Exception:
            pass

    # El handoff se ejecuta DESPUÉS de la despedida (si no, el CRM la rechaza
    # con 409 ai_paused). EXCEPCIÓN: si hay carrito activo, el cliente está en
    # medio de un pedido — un handoff que el LLM llamó tras una negativa ("no"
    # a "¿otro medicamento?") no debe matar la conversación; se cancela y se
    # responde con el resumen.
    # La derivación clínica (G14) NO se cancela por carrito activo: una consulta
    # clínica es clínica aunque haya un pedido en curso; la seguridad prevalece.
    if (
        runtime.handoff_reason is not None
        and cart_activo
        and runtime.clinical_category is None
    ):
        logger.warning(
            "handoff cancelado: hay carrito activo (%s) — el pedido sigue",
            runtime.handoff_reason,
        )
        runtime.handoff_reason = None
    if runtime.handoff_reason is not None:
        await _safe_handoff(ctx, str(crm_conv_id), runtime.handoff_reason)

    # --- Fase + seguimiento -----------------------------------------------
    updates: dict[str, Any] = {"greeted": True}
    if runtime.last_product:
        updates["last_product"] = runtime.last_product
    if runtime.last_term:
        updates["last_term"] = runtime.last_term
    # Persistir el término del OCR de la imagen para el turno siguiente (cuando el
    # cliente pregunte "por la foto" sin nombrar el medicamento).
    if runtime.last_ocr_term:
        updates["last_ocr_term"] = runtime.last_ocr_term
    if runtime.last_options:
        updates["last_options"] = runtime.last_options
    # AVANCE REAL del turno: se sella para que el candado vuelva a contar desde
    # cero. Si el turno ofreció catálogo, movió el carrito, eligió entrega, derivó
    # o agendó, la conversación SÍ va a algún lado y no puede cerrarse por número
    # de mensajes.
    hubo_avance = bool(
        runtime.last_options
        or runtime.last_product
        or cart_activo
        or runtime.booked
        or runtime.routed_out
        or runtime.handoff_reason is not None
        or conv.delivery_method != entrega_previa
    )
    if hubo_avance:
        updates["avance_at"] = utcnow()
    # El cierre decidido ANTES del turno se cancela si durante el turno se movió
    # el carrito: el cliente está comprando (caso real 2026-11-17, provider 05).
    cerrar_de_verdad = cerrar_sin_rumbo and not cart_activo
    if cerrar_sin_rumbo and cart_activo:
        logger.info(
            "turno %s: cierre por falta de rumbo CANCELADO — el carrito se movió en este turno",
            identity,
        )
    if cerrar_de_verdad:
        # Se marca aunque el envío haya fallado: la decisión de cerrar ya se
        # tomó y no queremos que el próximo mensaje reabra el ciclo.
        updates["stalled_at"] = utcnow()
        updates["phase"] = "cerrada"
        updates["followup_due_at"] = None
    elif runtime.handoff_reason is not None or runtime.booked or runtime.routed_out:
        updates["phase"] = "cerrada"
        updates["followup_due_at"] = None
    else:
        if runtime.proposed:
            updates["phase"] = "agendando"
        # SEGUIMIENTO: solo si hay un PEDIDO que no se convirtió en venta. Antes se
        # agendaba con CUALQUIER turno enviado (una consulta de precio, un "gracias",
        # una reserva de demo) → 40 empujones a gente que nunca mostró intención de
        # comprar. El negocio lo pidió explícito: seguimiento del PEDIDO a las 4 h si NO
        # se convirtió en venta.
        #   · hay ítems en el carrito → hay algo concreto que retomar (no un "¿sigues ahí?")
        #   · el pedido NO se cerró → si el cliente finalizó (LISTO), ya compró y
        #     empujarlo molesta. Se lee el flag FRESCO de la BD porque finalizar_pedido
        #     lo escribe durante el turno (la `conv` en memoria puede estar vieja).
        if sent and not conv.followup_sent:
            try:
                pedido_abierto = bool(
                    await ctx.store.cart_items(
                        conv.id, session_hours=settings.followup_max_age_hours
                    )
                )
                fresca_conv = await ctx.store.get_or_create_conversation(
                    conv.wa_identity
                )
                ya_cerrado = bool(getattr(fresca_conv, "cart_closed", False))
            except Exception:
                # Ante la duda, NO agendar: un seguimiento de más molesta; uno de menos
                # solo pierde una oportunidad.
                pedido_abierto, ya_cerrado = False, True
            if pedido_abierto and not ya_cerrado:
                updates["followup_due_at"] = utcnow() + timedelta(
                    hours=settings.followup_hours
                )
    await ctx.store.update_conversation(conv.id, **updates)

    # Cerrar la traza de observabilidad con el resultado del turno.
    trace.update(
        output={
            "respondio": bool(sent),
            "handoff": runtime.handoff_reason,
            "med_not_found": runtime.med_not_found,
        }
    )


async def _run_reset(ctx: AppContext, conv: Any, identity: str) -> None:
    """Reinicio de pruebas: CRM primero (ficha limpia + IA reactivada, para que
    la confirmación no rebote con 409 ai_paused) y luego la memoria local."""
    crm_conv_id = conv.crm_conversation_id
    if not crm_conv_id:
        context = await _fetch_context(ctx, identity)
        crm_conv_id = ((context or {}).get("conversation") or {}).get("id")
    if crm_conv_id:
        try:
            await ctx.crm.post_reset(str(crm_conv_id))
        except CrmError as exc:
            logger.warning("reset %s: el CRM no pudo reiniciar (%s) — sigo", identity, exc)
    await ctx.store.reset_conversation(conv.id)
    logger.info("reset de pruebas ejecutado para %s", identity)
    if crm_conv_id:
        await _send(
            ctx,
            conv.id,
            str(crm_conv_id),
            "🧹 Listo: memoria reiniciada. Te trato como lead nuevo desde tu "
            "próximo mensaje. (Comando de pruebas, solo líneas autorizadas.)",
        )


async def _fetch_context(
    ctx: AppContext, identity: str, conversation_id: str | None = None
) -> dict[str, Any] | None:
    for attempt in range(CONTEXT_ATTEMPTS):
        try:
            context = await ctx.crm.get_context(identity, conversation_id)
        except CrmError as exc:
            logger.warning(
                "context de %s: error del CRM (intento %d): %s",
                identity,
                attempt + 1,
                exc,
            )
            context = None
        if context is not None:
            return context
        if attempt < CONTEXT_ATTEMPTS - 1:
            await asyncio.sleep(1.0)  # chance a que el relay aterrice en el CRM
    return None


async def _bloque_total_del_carrito(ctx: AppContext, runtime: Any) -> str:
    """Lo que YA va en el pedido y su total, para acompañar un aviso.

    Sin esto, al cliente que pregunta «cuánto es el monto total» se le contestaba solo el
    recordatorio de lo que falta, sin el número que pidió (provider 36, 2026-12-12).
    """
    try:
        items = await ctx.store.cart_items(
            runtime._conv.id, session_hours=ctx.settings.cart_session_hours
        )
    except Exception:  # noqa: BLE001
        return ""
    if not items:
        return ""
    try:
        return _bloque_total_del_carrito_texto(items)
    except Exception as exc:  # noqa: BLE001
        # El total es un ADORNO del aviso: si falla, el aviso sale sin él, nunca en silencio.
        logger.warning("bloque de total del carrito falló: %s", exc)
        return ""


def _bloque_total_del_carrito_texto(items: list[Any]) -> str:
    lineas = ["🛒 *En el pedido:*"]
    total_usd = total_bs = 0.0
    hay_bs = True
    for i in items:
        # `precio_usd` llega como Decimal de Postgres: sumarlo a un float revienta el turno
        # (TypeError: unsupported operand type(s) for +=: 'float' and 'decimal.Decimal').
        sub_usd = float(i.precio_usd or 0) * i.cantidad
        total_usd += sub_usd
        if i.precio_bs is None:
            hay_bs = False
        else:
            total_bs += float(i.precio_bs) * i.cantidad
        lineas.append(f"•⁠  ⁠{i.cantidad}× {i.producto} — ${_fmt_ve(sub_usd)}")
    lineas.append("")
    lineas.append(
        f"*Total:* ${_fmt_ve(total_usd)} | Bs {_fmt_ve(total_bs)}"
        if hay_bs
        else f"*Total:* ${_fmt_ve(total_usd)}"
    )
    return "\n".join(lineas)


async def _faltan_medicamentos_anunciados(
    ctx: AppContext, runtime: Any, messages: list[dict[str, Any]]
) -> list[str]:
    """De los medicamentos que el cliente ENUMERÓ, los que aún no están en el carrito.

    Caso real (provider 36, 2026-12-12). El cliente abrió con

        "Necesito una Prednisona y Omega tres de blíster y un naproxeno"

    y el agente, en cuanto tuvo la PREDNISONA en el carrito, pidió el método de entrega, la
    dirección y el «SI». El pedido quedó registrado con UNO de los tres: el Omega y el
    naproxeno se perdieron por el camino, y el cliente tuvo que repetir «son tres
    medicamentos» tres veces («Mi vida son tres medicamentos»).

    Un humano no cierra la caja mientras el cliente tenga cosas pendientes.
    """
    try:
        items = await ctx.store.cart_items(
            runtime._conv.id, session_hours=ctx.settings.cart_session_hours
        )
    except Exception:  # noqa: BLE001
        return []
    if not items:
        return []
    textos = [
        str(m.get("content") or "")
        for m in messages
        if m.get("role") == "user" and m.get("content")
    ][-12:]
    anunciados: list[str] = []
    for texto in reversed(textos):
        lista = _medicamentos_enumerados(texto) or _medicamentos_por_dosis(texto)
        if len(lista) >= 2:
            anunciados = lista
            break
    # UNA CANTIDAD NO ES UN MEDICAMENTO PENDIENTE. «me pediste clonazepam 2 mg, x20»
    # (provider 36, 2026-12-18 08:28): el «x20» venía del detector por dosis y no es nada
    # que buscar.
    anunciados = [
        a for a in anunciados
        if not re.fullmatch(r"[x\s]*\d+(?:\s*(?:mg|ml|gr?|mcg|ui|%|cc))?", a.strip(), re.I)
        and len(re.sub(r"[^a-záéíóúñ]", "", a.lower())) >= 4
    ]
    if len(anunciados) < 2:
        return []
    # `CartItem` es un dataclass, no un dict
    en_carrito = _normalizar_tildes(
        " ".join(str(getattr(i, "producto", "") or "") for i in items).lower()
    )
    faltan: list[str] = []
    for termino in anunciados:
        # la CABEZA del término es lo que tiene que aparecer en el nombre del producto
        cabeza = next(
            (
                w
                for w in re.findall(r"[a-zñ]{5,}", _normalizar_tildes(termino.lower()))
                if w not in _MULETILLAS_CONVERSACION
                and w not in _NO_PRODUCTO_COMUN
                and w not in _PRESENTACION
            ),
            "",
        )
        if not cabeza or cabeza not in en_carrito:
            faltan.append(termino)
    return faltan


async def _preguntar_metodo_entrega(
    ctx: AppContext, runtime: ToolRuntime
) -> None:
    """Pregunta el MÉTODO DE ENTREGA y deja el estado pendiente. ÚNICO ESCRITOR.

    Centraliza los tres sitios que enviaban el menú (el helper PRE-LLM y los dos
    guards del despacho). Con una sola definición no pueden divergir ni duplicar el
    envío: el cliente vio el menú DOS veces cuando había copias.

    Idempotente dentro del turno (`delivery_pregunta_enviada`) y contra el estado
    persistente (`delivery_pending`).
    """
    # ANTES DE PREGUNTAR LA ENTREGA, LOS MEDICAMENTOS QUE FALTAN.
    #
    # El cliente abrió con «Necesito una Prednisona y Omega tres de blíster y un naproxeno» y
    # en cuanto la prednisona entró al carrito el agente pidió entrega, dirección y «SI»: el
    # pedido se cerró con 1 de 3 (provider 36, 2026-12-12). Aquí está el ÚNICO punto por el
    # que pasan los seis sitios que envían el menú, así que el guard vive aquí.
    _faltan_entrega = await _faltan_medicamentos_anunciados(
        ctx, runtime, getattr(runtime, "mensajes_turno", []) or []
    )
    if _faltan_entrega:
        logger.info(
            "entrega: el cliente anunció más medicamentos (%s) — no pregunto la entrega",
            _faltan_entrega,
        )
        _total_e = await _bloque_total_del_carrito(ctx, runtime)
        await _send(
            ctx, runtime._conv.id, runtime._crm_conv_id,
            (_total_e + "\n\n" if _total_e else "")
            + "Antes de cerrar: me pediste " + ", ".join(_faltan_entrega)
            + ". ¿Te los busco para agregarlos al pedido?",
        )
        return
    conv = runtime._conv
    await ctx.store.update_conversation(conv.id, delivery_pending="method")
    conv.delivery_pending = "method"
    runtime.delivery_pendiente = "method"
    runtime.delivery_pregunta_enviada = True
    runtime.delivery_pregunta = True
    logger.info("paso de entrega: pregunto delivery/retiro antes del resumen")
    await _send(ctx, conv.id, runtime._crm_conv_id, MENSAJE_METODO_ENTREGA)


async def _resolver_paso_entrega(
    ctx: AppContext,
    runtime: ToolRuntime,
    user_text: str,
    *,
    farmacia: bool = False,
) -> tuple[bool, str | None]:
    """Resuelve el PASO DE ENTREGA antes de llamar al LLM. Un solo punto para todos.

    Devuelve ``(manejado, texto)``:

      * ``(False, None)`` — no hay nada del paso de entrega en vuelo: seguir con el LLM.
      * ``(True, None)``  — el turno ya se atendió (se envió una pregunta por ``_send``).
      * ``(True, resumen)`` — ya está todo resuelto; enviar ese texto.

    POR QUÉ AQUÍ Y NO EN LA RAMA SIN-TOOLS: cuando el cliente responde al menú de
    entrega, el modelo NO se queda sin tool-calls — llama ``finalizar_pedido`` o
    ``ver_carrito`` directamente, así que esa rama nunca se evalúa. Medido en
    producción (provider 05, 2026-10):

        20:57:58  paso de entrega: preguntando delivery/retiro      ← menú #1
        20:58:11  backstop carrito: '2' responde a la pregunta de ENTREGA
        20:58:13  guard finalizar: sin método de entrega — pregunto  ← menú #2
        20:58:13  backstop resumen determinista                      ← resumen SIN método

    El cliente vio el menú DOS veces y su "2" se perdió. Al resolverlo antes del LLM,
    en el único punto por el que pasan TODOS los turnos, el modelo no puede saltárselo.
    """
    if not farmacia:
        return False, None

    conv = runtime._conv
    pendiente = conv.delivery_pending or ""

    # --- 0) EL CLIENTE TIENE EL RESUMEN DELANTE, SIN CONFIRMAR ---
    #
    # El resumen termina con "¿Confirmas el pedido con un *SI*, o quieres agregar otro
    # medicamento?". Lo que llega después NO es una búsqueda ni una opción de lista: es
    # una decisión sobre el pedido. Sin atenderlo aquí, el "No" del cliente reenviaba el
    # resumen completo (o el menú de entrega) y el "2" caía en el guard de opciones:
    #
    #     cliente: "No"  → resumen otra vez
    #     cliente: "2"   → "⚠️ Ojo: esas opciones no coinciden con la última lista…"
    #
    # Medido en el provider 04 (18-nov). El cliente quedaba sin forma de cerrar el pedido.
    if conv.confirmacion_pendiente:
        # a) Confirma: se apaga el sello y el flujo normal cierra el pedido.
        if _es_confirmacion_resumen(user_text):
            await runtime.marcar_confirmacion_pendiente(False)
            return False, None
        # b) Dice NO: se le reconoce sin repetirle el resumen ni el menú.
        if _es_negativa_de_confirmacion(user_text):
            logger.info("confirmación del resumen: el cliente dijo NO — dejo el pedido tal cual")
            entrega = _resumen_corto_de_entrega(conv)
            await _send(
                ctx, conv.id, runtime._crm_conv_id,
                MENSAJE_CONFIRMACION_SIGUE.format(
                    entrega=f" ({entrega})" if entrega else ""
                ),
            )
            return True, None
        # c) Contesta 1/2 al menú que acaba de ver: es la entrega, no una lista.
        eleccion_confirmacion = _eleccion_entrega(user_text)
        if eleccion_confirmacion == "pickup":
            await runtime.guardar_eleccion_entrega("pickup")
            logger.info("confirmación del resumen: eligió RETIRAR — el pedido sigue esperando SI")
            await _send(
                ctx, conv.id, runtime._crm_conv_id,
                MENSAJE_ENTREGA_CONFIRMADA.format(metodo="retiras en farmacia"),
            )
            return True, None
        if eleccion_confirmacion == "delivery":
            await runtime.guardar_eleccion_entrega("delivery")
            logger.info("confirmación del resumen: eligió DELIVERY — pido la dirección")
            await _send(ctx, conv.id, runtime._crm_conv_id, MENSAJE_PEDIR_DIRECCION)
            return True, None
        # d) Habla de otra cosa (otro medicamento, una pregunta): el sello se apaga y
        #    el turno sigue normal. Si vuelve a ver el resumen, se vuelve a encender.
        logger.info(
            "confirmación del resumen: %r no responde a la pregunta de cierre — apago el sello",
            user_text[:60],
        )
        await runtime.marcar_confirmacion_pendiente(False)

    # --- 1) RESPUESTA A UNA PREGUNTA DE ENTREGA EN VUELO ---
    if pendiente == "method":
        eleccion = _eleccion_entrega(user_text)
        if eleccion == "delivery":
            await runtime.guardar_eleccion_entrega("delivery")
            logger.info("paso de entrega: eligió DELIVERY — pido la dirección")
            await _send(ctx, conv.id, runtime._crm_conv_id, MENSAJE_PEDIR_DIRECCION)
            return True, None
        if eleccion == "pickup":
            await runtime.guardar_eleccion_entrega("pickup")
            logger.info("paso de entrega: eligió RETIRAR EN FARMACIA — muestro el resumen")
            result = await runtime.execute("ver_carrito", {})
            if not runtime.cart_summary_text:
                # Sin carrito no hay resumen que mostrar; que el LLM continúe.
                return False, None
            return True, runtime.cart_summary_text
        # EL CLIENTE NO CONTESTA EL MENÚ, PERO PIDE EL TOTAL.
        #
        # Ser flexible: contestarle lo que está pidiendo en vez de repetirle la pregunta.
        # Caso real (conv 1003, provider 19, 2026-10-16): el cliente escribió
        #     "Cuánto sería el total."  y  "Cuánto sería el monto total de los 3 productos ?"
        # y recibió el menú de entrega (y después nada). Nunca vio su total.
        #
        # La pregunta de entrega SE QUEDA EN VUELO a propósito: el cliente puede contestar
        # "1"/"2" en el turno siguiente y el flujo continúa con normalidad. Limpiarla aquí
        # haría que el guard de `ver_carrito` volviera a preguntar el método.
        if _pide_el_total(user_text):
            result = await runtime.execute("ver_carrito", {})
            if runtime.cart_summary_text:
                logger.info(
                    "paso de entrega: el cliente pidió el TOTAL sin contestar el menú "
                    "— muestro el resumen y dejo la pregunta de entrega en vuelo",
                )
                return True, runtime.cart_summary_text
        # No se reconoce: puede ser una consulta nueva (el cliente cambió de tema).
        # Se limpia la pregunta pendiente y se deja al LLM atender el mensaje.
        logger.info(
            "paso de entrega: %r no responde al menú — limpio la pregunta y sigo",
            user_text[:60],
        )
        await ctx.store.update_conversation(conv.id, delivery_pending="")
        conv.delivery_pending = ""
        runtime.delivery_pendiente = ""
        return False, None

    if pendiente == "address":
        if _parece_direccion(user_text):
            direccion = _texto_cliente_sin_marcadores(user_text) or user_text.strip()
            await runtime.guardar_direccion_entrega(direccion.strip())
            logger.info("paso de entrega: DIRECCIÓN guardada (%r)", direccion[:70])
            result = await runtime.execute("ver_carrito", {})
            return True, runtime.cart_summary_text
        logger.info(
            "paso de entrega: %r no parece dirección — la pido de nuevo",
            user_text[:60],
        )
        await _send(ctx, conv.id, runtime._crm_conv_id, MENSAJE_PEDIR_DIRECCION)
        return True, None

    # --- 2) ¿HAY QUE PREGUNTAR EL MÉTODO AHORA? ---
    # El cliente quiere ver el resumen y aún no eligió cómo recibirlo. Se pregunta
    # ANTES del resumen, en este mismo punto (cubre todos los caminos, incluido que el
    # LLM llame ver_carrito por su cuenta).
    #
    # LA CONDICIÓN ES `delivery_method is None` A SECAS. NO se usa
    # `cart_summary_shown` como puerta: ese flag significa "ya mostré un resumen en
    # esta conversación" y es MEMORIA DE HISTORIAL, no de si ESTE pedido tiene método.
    #
    # Caso real (provider 05, 08-oct): el cliente cerró un pedido a las 00:16 — con el
    # código ANTERIOR al fix de la auditoría, así que `cart_summary_shown` quedó en
    # True para siempre. A las 01:20 hizo un pedido NUEVO: el carrito estaba vacío (se
    # limpió al cerrar) y `delivery_method` era None, pero el flag viejo decía True, así
    # que el paso de entrega se OMITIÓ y el resumen salió sin MÉTODO DE ENTREGA.
    #
    # El dato autoritativo de "este pedido ya tiene método" es `delivery_method`, que
    # se limpia al cerrar el pedido. El flag del resumen es de otra cosa: si además
    # quedó colgado de un pedido anterior, no hay que arrastrarlo.
    carrito = await ctx.store.cart_items(
        conv.id, session_hours=ctx.settings.cart_session_hours
    )
    # `delivery_method is None` es el ÚNICO requisito de "este pedido no tiene método".
    # `cart_summary_shown` NO participa: es memoria de "ya mostré un resumen", no de si
    # ESTE pedido tiene método de entrega (ver el comentario de arriba).
    if (
        carrito
        and conv.delivery_method is None
        and _quiere_ver_resumen(user_text, tiene_carrito=True)
        # Y NO SE PREGUNTA SI EL CLIENTE TODAVÍA ESTÁ AGREGANDO PRODUCTOS.
        # Preguntar el método de entrega mientras el cliente sigue dictando el pedido
        # corta el turno y se traga lo que pidió. Caso real (conv 2109, 2026-10-17):
        #     "Me puedes dar el resumen de esto y le agregas 3 cajas de glymar de 4 MG
        #      y 2 toallas securezza x 15"  →  solo recibió el menú de entrega.
        # Ver `_tambien_pide_agregar`.
        and not _tambien_pide_agregar(user_text)
    ):
        # Si el cliente ya dijo "delivery"/"retirar" en el mismo mensaje, no se
        # pregunta: se toma la elección.
        eleccion = _eleccion_entrega(user_text)
        if eleccion:
            await runtime.guardar_eleccion_entrega(eleccion)
            if eleccion == "delivery":
                await _send(ctx, conv.id, runtime._crm_conv_id, MENSAJE_PEDIR_DIRECCION)
                return True, None
            result = await runtime.execute("ver_carrito", {})
            return True, runtime.cart_summary_text
        await _preguntar_metodo_entrega(ctx, runtime)
        return True, None

    return False, None


async def _tool_loop(
    ctx: AppContext,
    messages: list[dict[str, Any]],
    runtime: ToolRuntime,
    *,
    farmacia: bool = False,
    user_text: str = "",
) -> str | None:
    """Rondas de tool-calling hasta obtener texto final (o rendirse)."""

    # ------------------------------------------------- PASO DE ENTREGA ---
    # SE RESUELVE AQUÍ, EN CÓDIGO Y ANTES DE LLAMAR AL LLM. Es el único punto por el
    # que pasa TODOS los turnos, así que el modelo no puede saltárselo.
    #
    # POR QUÉ NO EN LA RAMA SIN-TOOLS (donde estaba): cuando el cliente responde "2"
    # al menú de entrega, el modelo NO se queda sin tool-calls — llama
    # `finalizar_pedido`/`ver_carrito` directamente. Esa rama nunca se evalúa, así que
    # la respuesta del cliente se descartaba y el guard del despacho volvía a
    # preguntar el método. Medido en producción (provider 05, 2026-10):
    #
    #     20:57:58  paso de entrega: preguntando delivery/retiro      ← menú #1
    #     20:58:11  backstop carrito: '2' responde a la pregunta de ENTREGA
    #     20:58:13  guard finalizar: sin método de entrega — pregunto  ← menú #2
    #     20:58:13  backstop resumen determinista                      ← resumen sin método
    #
    # El cliente vio el menú DOS veces y el resumen salió sin el método de entrega.
    # ------------------------------------------------- HANDOFF POR PETICIÓN ---
    # El cliente pide hablar con una persona → se atiende SIEMPRE y A LA PRIMERA, en
    # código, sin depender del modelo. Va antes de todo lo demás (incluido el paso de
    # entrega y cualquier búsqueda): quien pide un humano suele estar frustrado y no
    # debe recibir una lista de productos ni una respuesta fría.
    #
    # Caso real (conv 2720, 07-oct): "Pasame el humano" → el agente respondió "no puedo
    # pasarte el contacto de ninguna persona directamente" y NO hizo el handoff. El
    # prompt pedía llamar la tool handoff "a la primera", pero sin guard determinista el
    # caso quedaba al azar del modelo.
    if farmacia:
        texto_cliente_handoff = _texto_cliente_sin_marcadores(user_text) or user_text
        if _pide_hablar_con_humano(texto_cliente_handoff):
            logger.info(
                "handoff por petición del cliente: %r — aviso al equipo y despido cálido",
                texto_cliente_handoff[:60],
            )
            await ctx.store.update_conversation(
                runtime._conv.id, phase="cerrada", followup_due_at=None
            )
            await _safe_handoff(ctx, runtime._crm_conv_id, "lead_request")
            await _send(
                ctx, runtime._conv.id, runtime._crm_conv_id, MENSAJE_HANDOFF_HUMANO
            )
            return None

    # CUÁNTAS CAJAS PIDE COMPRAR EN ESTE MENSAJE ('quiero 1 caja de atamel forte').
    # Se guarda ANTES del LLM para que la búsqueda pueda cerrar sola cuando el
    # catálogo tiene UNA sola presentación (ver `_buscar_medicamento`).
    runtime.cantidad_de_compra = _cantidad_de_compra(user_text) if farmacia else 0

    # CARRITO VACÍO + UN "SI" SUELTO: no hay nada que confirmar.
    #
    # Caso real (provider 04, 2026-11-18): el cliente pidió "1 caja de atamel forte",
    # el agente le mostró la lista sin agregarla, y su siguiente "si" recibió
    #     "¿Me confirmas que son 2 cajas de ATAMEL FORTE 650MG X 10 a $4,20 cada una?"
    # — una cantidad que el cliente nunca dijo, sobre un carrito vacío. Pedirle que
    # confirme algo inexistente es la peor forma de cerrar un pedido.
    carrito_vacio_ahora = not bool(
        await ctx.store.cart_items(
            runtime._conv.id, session_hours=ctx.settings.cart_session_hours
        )
    ) if farmacia else False
    # ── SALUDO SUELTO (antes del cierre: «buenas tardes» es saludo, no despedida) ──
    _saludo_txt_previo = _texto_cliente_sin_marcadores(user_text) or user_text or ""
    if farmacia and _es_saludo_suelto(_saludo_txt_previo):
        if runtime._conv.delivery_pending == "method":
            logger.info("saludo suelto: el menú de entrega seguía pendiente — lo repito")
            await _preguntar_metodo_entrega(ctx, runtime)
            return None
        _items_previos = await ctx.store.cart_items(
            runtime._conv.id, session_hours=ctx.settings.cart_session_hours
        )
        logger.info(
            "saludo suelto: respondo al saludo (%d producto(s) en el carrito)",
            len(_items_previos or []),
        )
        if _items_previos:
            _ent = _resumen_corto_de_entrega(runtime._conv)
            _horas = _horas_del_pedido(runtime._conv)
            _viejo = _horas is not None and _horas > PEDIDO_VIEJO_HORAS
            logger.info(
                "saludo suelto: pedido de %s h — %s",
                f"{_horas:.1f}" if _horas is not None else "antigüedad desconocida",
                "lo doy por viejo y pregunto si lo retomamos" if _viejo else "sigue en curso",
            )
            await _send(
                ctx, runtime._conv.id, runtime._crm_conv_id,
                (MENSAJE_SALUDO_PEDIDO_VIEJO if _viejo else MENSAJE_SALUDO_CON_PEDIDO).format(
                    n=len(_items_previos), entrega=f" ({_ent})" if _ent else ""
                ),
            )
        else:
            # Con opciones recién mostradas y el carrito vacío, el saludo RETOMA la lista.
            _opciones_vivas = [
                p for p in (getattr(runtime, "opciones_previas_turno", None) or [])
            ]
            # Basta con que haya opciones vivas: si estaban caducadas, `conv.last_options` ya
            # viene vacío por el TTL. Exigir además `opciones_frescas` dejaba el saludo
            # genérico cuando `last_options_at` no estaba persistido.
            if _opciones_vivas:
                # Si el turno anterior ya fue «¡Hola de nuevo! Sigo con lo que te mostré», no se
                # repite igual: el cliente saluda dos veces y se queda en bucle.
                # Se mira el HISTORIAL GUARDADO, no `messages`: en este punto el contexto del
                # LLM no trae los turnos anteriores del bot y el texto salía vacío.
                _ultimo_bot = ""
                try:
                    _rec = await ctx.store.recent_messages(runtime._conv.id, 4)
                    # Sin suponer el ORDEN de `recent_messages`: basta con que en la ventana
                    # haya un «¡Hola de nuevo!» del bot para saber que ya se saludó así.
                    for _m in _rec or []:
                        _rol = (
                            _m.get("role") if isinstance(_m, dict) else getattr(_m, "role", "")
                        )
                        if str(_rol) != "assistant":
                            continue
                        _txt = str(
                            _m.get("content") if isinstance(_m, dict)
                            else getattr(_m, "content", "")
                        ) or ""
                        if _txt.strip().startswith("¡Hola de nuevo!"):
                            _ultimo_bot = _txt
                            break
                except Exception:  # noqa: BLE001
                    _ultimo_bot = ""
                _repite = _ultimo_bot.strip().startswith("¡Hola de nuevo!")
                logger.info(
                    "saludo suelto: hay %d opción(es) recién mostradas — se retoman%s",
                    len(_opciones_vivas),
                    " (ya se saludó igual en el turno anterior)" if _repite else "",
                )
                _texto_saludo = (
                    MENSAJE_SALUDO_OTRA_VEZ if _repite else MENSAJE_SALUDO_CON_OPCIONES
                )
                await _send(
                    ctx, runtime._conv.id, runtime._crm_conv_id, _texto_saludo
                )
                # SE PERSISTE: sin guardarlo, el turno siguiente no tiene forma de saber que ya
                # se saludó así y repite el mismo párrafo palabra por palabra (el cliente saluda
                # dos veces y el bot contesta lo mismo dos veces).
                try:
                    await ctx.store.add_message(
                        runtime._conv.id, "assistant", _texto_saludo
                    )
                except Exception:  # noqa: BLE001
                    logger.warning("no se pudo guardar el saludo", exc_info=True)
            else:
                await _send(
                    ctx, runtime._conv.id, runtime._crm_conv_id,
                    _saludo_de_bienvenida(
                        runtime._profile,
                        messages,
                        getattr(runtime, "primer_turno_sesion", None),
                    ),
                )
        return None

    # CIERRE PURO: "Gracias", "ok gracias", "muchas gracias". No hay nada que buscar, y
    # repetir la última lista se lee como que el agente no escucha. Caso real (2026-11-28
    # 09:56): tras "Gracias 🙌🏻" el agente volvió a mandar la lista de GULAPER entera.
    # NO aplica a "LISTO" (ese sí abre el resumen del carrito) ni con pedido a medias.
    _cierre_texto = _texto_cliente_sin_marcadores(user_text) or ""
    # UN «GRACIAS» CON UNA ELECCIÓN NO ES UN CIERRE. Caso real (provider 36,
    # 2026-12-18 08:28): «Estoy interesada en 1 caja de la opción 3. Gracias.» → el agente
    # contestó «¡Con gusto! 🙌 Si necesitas algo más, aquí estoy.» y la opción 3 NUNCA se
    # agregó al carrito. La elección manda sobre la cortesía.
    _trae_eleccion = bool(
        re.search(r"\bopci[oó]n\s*\d", _normalizar_tildes(_cierre_texto), re.IGNORECASE)
        or re.search(
            r"\b(?:interesad[oa]|me\s+interesa|me\s+llevo|llevo|quiero|necesito|"
            r"agrega\w*|a[ñn][aá]deme|dame|deme)\b",
            _normalizar_tildes(_cierre_texto),
            re.IGNORECASE,
        )
        and re.search(r"\bcajas?\b|\bunidad(?:es)?\b", _cierre_texto, re.IGNORECASE)
    )
    if (
        farmacia
        and carrito_vacio_ahora
        and not _trae_eleccion
        # «Disculpa, ¿dónde es eso?» se contestaba con el cierre breve («¡Con gusto! Si
        # necesitas algo más…») en vez de con la dirección (provider 36, 2026-12-19 09:36).
        and not getattr(runtime, "es_pregunta_de_ubicacion", False)
        and _lead_esta_cerrando(_cierre_texto)
        # «buenas tardes» y «buen día» son SALUDOS, no despedidas: `_lead_esta_cerrando`
        # los cuenta como cierre y el cliente que saluda recibía «¡Con gusto! 🙌 Si
        # necesitas algo más, aquí estoy.». Medido en laboratorio el 2026-11-30.
        and not _es_saludo_suelto(_cierre_texto)
        and "listo" not in _cierre_texto.lower()
        and not runtime._conv.confirmacion_pendiente
        and not runtime._conv.delivery_pending
    ):
        logger.info("cierre puro del lead — respondo el cierre breve (no repito la lista)")
        await _send(ctx, runtime._conv.id, runtime._crm_conv_id, MENSAJE_CIERRE_BREVE)
        return None

    if (
        farmacia
        and carrito_vacio_ahora
        and _es_confirmacion_resumen(user_text)
        and not runtime._conv.confirmacion_pendiente
    ):
        # ¿ESTE "SÍ" ACEPTA UN PASE A UN HUMANO? Entonces se deriva, no se le dice que su
        # pedido está vacío.
        _ofrecido = getattr(runtime._conv, "handoff_ofrecido_at", None)
        if _ofrecido is not None:
            try:
                _vigente = (utcnow() - _ofrecido).total_seconds() < 45 * 60
            except Exception:
                _vigente = False
            if _vigente:
                logger.info(
                    "handoff ofrecido + confirmación: derivo al auxiliar (en vez de 'carrito vacío')"
                )
                await _safe_handoff(ctx, str(runtime._crm_conv_id), "modelo")
                await ctx.store.update_conversation(
                    runtime._conv.id, handoff_ofrecido_at=None
                )
                await _send(
                    ctx, runtime._conv.id, runtime._crm_conv_id,
                    MENSAJE_HANDOFF_CONFIRMADO,
                )
                return None
        # ¿EL «SÍ» ACEPTA UN ENCARGO AL EQUIPO? No es un pedido: es la anotación que el agente
        # ofreció cuando el producto no está en el catálogo. Se anota y se pasa al equipo.
        if _es_afirmacion_seca(user_text) and _ofrece_encargo(messages):
            logger.info("encargo ofrecido + «sí»: anoto el encargo y paso al equipo")
            await _safe_handoff(ctx, str(runtime._crm_conv_id), "modelo")
            _resp = (
                "Listo ✅ Ya le dejé el encargo al equipo de la farmacia con lo que me pediste.\n\n"
                "Te escriben por aquí mismo en cuanto lo confirmen. ¿Buscamos algo más?"
            )
            await _send(ctx, runtime._conv.id, runtime._crm_conv_id, _resp)
            await ctx.store.add_message(runtime._conv.id, "assistant", _resp)
            return None
        # EL «SÍ» ACEPTA LA OFERTA QUE EL AGENTE ACABA DE HACER. Preguntó «¿Te aparto 1 caja
        # de ALPRAZOLAM LOGAT 2 MG ($6,00)?» y el cliente contestó «Si.», y este guard le
        # respondió «Todavía no tienes nada en el pedido» (provider 36, 2026-12-26 11:02).
        # Con UNA sola opción ofrecida, el sí ES esa opción.
        _una_sola = list(getattr(runtime, "last_options", None) or [])
        if len(_una_sola) == 1 and _pregunta_por_agregar(messages):
            _prod = _una_sola[0] or {}
            logger.info(
                "carrito vacío + «sí» a la oferta: agrego 1 caja de %s",
                _prod.get("producto"),
            )
            _args = {
                "productId": _prod.get("productId"),
                "producto": _prod.get("producto") or "",
                "cantidad": 1,
                "presentacion": _prod.get("presentacion") or "",
                "laboratorio": _prod.get("laboratorio") or "",
            }
            if _prod.get("precio") is not None:
                _args["precioUsd"] = _prod["precio"]
            if _prod.get("precioBs") is not None:
                _args["precioBs"] = _prod["precioBs"]
            await runtime.execute("agregar_al_carrito", _args)
            _usd = _prod.get("precio")
            _precio_txt = f" (${_fmt_ve(_usd)})" if isinstance(_usd, (int, float)) else ""
            _resp = (
                f"Listo ✅ Te agregué 1 caja de *{_prod.get('producto')}*{_precio_txt}.\n\n"
                "¿Buscamos otro medicamento o cerramos el pedido con *LISTO*?"
            )
            await _send(ctx, runtime._conv.id, runtime._crm_conv_id, _resp)
            await ctx.store.add_message(runtime._conv.id, "assistant", _resp)
            return None
        logger.info("carrito vacío + confirmación: no hay pedido que confirmar — pido el medicamento")
        await _send(
            ctx, runtime._conv.id, runtime._crm_conv_id,
            MENSAJE_CARRITO_VACIO_AL_CONFIRMAR,
        )
        return None

    resuelto, texto_entrega = await _resolver_paso_entrega(
        ctx, runtime, user_text, farmacia=farmacia
    )
    if resuelto:
        return texto_entrega  # None = ya se atendió con _send; texto = el resumen

    # GUARD DE ENVASE AGOTADO — ANTES DEL LLM, junto al paso de entrega.
    #
    # El cliente pide un TAMAÑO DE CAJA ('de 10 pastillas'). Si el catálogo no lo tiene,
    # hay que DECÍRSELO con los tamaños que sí hay — no re-listar los de 30 como si fueran
    # la respuesta.
    #
    # Caso real (conv 2714, provider 27, BRASARTAN): el cliente preguntó "No tienes de 10
    # pastillas?" y el agente respondió re-listando los envases de 30, los MISMOS que ya
    # había mostrado. El cliente se fue creyendo que sí había respuesta a su pregunta,
    # cuando la había y era "no". Re-listar sin decir el NO es no responder: el cliente no
    # puede distinguir "no tengo" de "no me entendió".
    #
    # POR QUÉ AQUÍ Y NO EN EL LOOP: en el loop el turno ya pasó por el LLM, que con
    # 'brasartan 80 mg 10' consulta el catálogo y deja `consulted_catalog=True`. Un guard
    # condicionado a esa bandera nunca dispararía. Es el mismo error que tuvo el paso de
    # entrega. Los pasos obligatorios se resuelven ANTES del modelo.
    if farmacia:
        # ¿PRIMER MENSAJE Y SOLO PREGUNTA EL PRECIO? El cliente viene de un ESTADO de
        # WhatsApp: no hay producto en la conversación, así que cualquier precio que
        # responda el modelo es inventado. Se avisa y se pasa a un auxiliar.
        if _es_primer_turno(messages) and _pregunta_precio_sin_producto(user_text):
            logger.info(
                "primer turno y solo pregunta el precio sin nombrar producto — "
                "aviso de auxiliar + handoff (no se consulta el catálogo)"
            )
            await _send(
                ctx, runtime._conv.id, runtime._crm_conv_id,
                RESPUESTA_PRECIO_SIN_PRODUCTO,
            )
            await _safe_handoff(ctx, str(runtime._crm_conv_id), "modelo")
            return None

        # ¿PREGUNTA SI EL EQUIPO VIENE CON LOS MATERIALES?
        # El catálogo no guarda el contenido de la caja (ver `_EQUIPOS_CONSUMIBLES`), así
        # que no se puede asegurar. Lo que sí se puede es ofrecer los insumos que se venden
        # aparte — que es lo que haría un humano de mostrador, en vez de un "no tengo
        # información" seco seguido de un handoff.
        # RECETA A MANO O ILEGIBLE: no se transcribe ni se cotiza. Se avisa que un
        # auxiliar atiende y se registra el handoff para que un humano la lea.
        tipo_receta = _receta_ilegible(user_text)
        if tipo_receta:
            logger.info(
                "guard receta ilegible (%s): aviso al auxiliar + handoff", tipo_receta
            )
            texto_receta = (
                RESPUESTA_RECETA_MANUSCRITA if tipo_receta == "mano"
                else RESPUESTA_RECETA_DUDOSA
            )
            await _send(ctx, runtime._conv.id, runtime._crm_conv_id, texto_receta)
            await _safe_handoff(ctx, str(runtime._crm_conv_id), "modelo")
            return None  # turno atendido: no se consulta el catálogo

        # IMAGEN QUE NO SE PUDO LEER: no se inventan medicamentos.
        #
        # Caso real (provider 36, 2026-12-22 09:25): la foto traía cuatro cajas (Ácido Fólico
        # 10 mg, Biotalol HCT, Rivaroxaban 10 mg, Clofa C) y el OCR falló con 402 porque la
        # llamada de visión no llevaba `max_tokens` (OpenRouter pre-autoriza el máximo). Sin
        # texto, el modelo «leyó» Magnavit, Breinox 800 y Centrum — que no están en la foto — y
        # cotizó un solo medicamento. Mejor decir que no se pudo leer.
        if (
            re.search(r"El lead mandó (?:una|dos|tres|\d+) imagen", user_text or "", re.IGNORECASE)
            and not _texto_ocr_completo(user_text)
        ):
            logger.info("imagen sin OCR: no se inventan medicamentos — se piden los nombres")
            await _send(
                ctx, runtime._conv.id, runtime._crm_conv_id,
                "No pude leer bien la imagen 😕 ¿Me escribes los nombres de los medicamentos "
                "con la concentración (por ejemplo «rivaroxaban 10 mg»)? Así te paso el "
                "presupuesto exacto.",
            )
            return None

        # ¿PIDE UNA FOTO DEL PRODUCTO? Se acusa recibo con una frase humana y NO se
        # inventa que la enviamos ni se busca "fotos" en el catálogo. Si el cliente está
        # ENVIANDO una imagen (hay OCR en el turno), esto no aplica.
        if _pide_foto(user_text) and not _texto_ocr_completo(user_text):
            logger.info("guard foto: el cliente pide una foto — acuso recibo")
            await _send(ctx, runtime._conv.id, runtime._crm_conv_id, RESPUESTA_FOTO)
            return None  # turno atendido: no dejar que el LLM reescriba

        # ¿PIDE MÁS OPCIONES DE LO QUE YA SE LE COTIZÓ? Se responde con la lista real
        # (o con la verdad: hay una sola presentación) en vez de buscar la palabra
        # 'mostrame' en el catálogo. Si el mensaje además nombra un fármaco distinto
        # ("¿tienes otra marca de losartán?"), manda el flujo normal.
        if (
            farmacia
            and _pide_mas_opciones(user_text)
            and not _texto_ocr_completo(user_text)
        ):
            # LO QUE SE LE MOSTRÓ, no lo último que se buscó. En un turno donde el cliente
            # menciona el laboratorio («la cajita azul (blue medical)») la última búsqueda es la
            # del laboratorio y `last_options` acaba lleno de acetaminofén y amoxicilina de esa
            # marca: «los otros precios» re-mostraba ESO (provider 36, 2026-12-24 07:48).
            _prods_op = list(
                getattr(runtime, "opciones_previas_turno", None)
                or getattr(runtime, "last_products", None)
                or runtime.last_options
                or []
            )
            _term_pedido = _extraer_termino_medicamento(
                _texto_cliente_sin_marcadores(user_text) or user_text
            )
            if _prods_op and not (
                _term_pedido and _termino_es_medicamento_plausible(_term_pedido)
            ):
                _term_op = str(runtime.last_term or "").strip()
                # SI LA ÚLTIMA BÚSQUEDA FUE UN LABORATORIO, el encabezado se toma del producto:
                # la lista salía titulada «BLUE MEDICAL» con cinco tamsulosinas debajo.
                if getattr(runtime, "es_laboratorio", False) and _prods_op:
                    _primer_tit = str(
                        _prods_op[0].get("producto") or _prods_op[0].get("nombre") or ""
                    )
                    _cabecera = _primer_tit.split(" X ")[0].strip()
                    if len(_cabecera) >= 4:
                        _term_op = _cabecera
                logger.info(
                    "guard más opciones: %d producto(s) ya cotizados de '%s' — se re-muestra "
                    "la lista sin buscar",
                    len(_prods_op), _term_op,
                )
                await _send(
                    ctx,
                    runtime._conv.id,
                    runtime._crm_conv_id,
                    _respuesta_mas_opciones(_prods_op, _term_op),
                )
                return None  # turno atendido: no dejar que el LLM reescriba

        familia = _familia_de_pregunta_contenido(
            user_text, runtime.last_term, runtime.last_product
        )
        if farmacia and familia:
            # El nombre del EQUIPO se toma ANTES de buscar: `buscar_medicamento` pisa
            # `last_term`/`last_product` con el consumible, y la frase acababa diciendo
            # "en el catálogo el LANCETAS … figura como una unidad".
            producto_ctx = str(runtime.last_term or "").strip()
            if not producto_ctx and isinstance(runtime.last_product, dict):
                producto_ctx = str(
                    runtime.last_product.get("producto")
                    or runtime.last_product.get("nombre")
                    or ""
                ).strip()
            consumibles: list[dict[str, Any]] = []
            for insumo in _EQUIPOS_CONSUMIBLES[familia]:
                data_ins = await runtime.execute("buscar_medicamento", {"nombre": insumo})
                consumibles.extend((data_ins or {}).get("products") or [])
            # Dedupe por nombre y ordenar por precio, como el resto de listas.
            vistos: set[str] = set()
            limpios: list[dict[str, Any]] = []
            for p in consumibles:
                clave = str(p.get("producto") or p.get("nombre") or "").strip().upper()
                if clave and clave not in vistos:
                    vistos.add(clave)
                    limpios.append(p)
            if _familia_de_equipo(producto_ctx) != familia:
                # El contexto no habla del equipo: se usa la palabra del propio cliente.
                producto_ctx = familia
            producto_ctx = producto_ctx or "el aparato"
            logger.info(
                "guard contenido: pregunta por el contenido de '%s' (%s) — ofrezco %d insumo(s)",
                producto_ctx, familia, len(limpios),
            )
            texto = _respuesta_contenido_equipo(str(producto_ctx), limpios)
            await _send(ctx, runtime._conv.id, runtime._crm_conv_id, texto)
            return None  # turno atendido: no dejar que el LLM reescriba

        env_pedido = _pedido_de_envase(user_text)
        # EL MENSAJE NO DEBE TRAER SU PROPIO MEDICAMENTO.
        #
        # Este guard aplica el tamaño de caja que el cliente mencionó (`x 30 Tab`) al
        # ÚLTIMO medicamento de la conversación. Eso es correcto cuando el cliente está
        # afinando la consulta anterior ("no tienes de 10 pastillas?"), pero NO cuando
        # llega con una consulta nueva que trae sus propios medicamentos.
        #
        # Caso real (conv 2109, provider 19, 2026-10-16): el cliente pidió 8 medicamentos
        #     "Glimepiride de. 4 MG x 30 Tab, candesatan 16 x 30 Tab, ..."
        # y `last_term` era 'discolayte' (de una sesión del 9-oct). El guard tomó el '30'
        # de "x 30 Tab", buscó DISCOLAYTE, no lo encontró en envase de 30 y respondió
        #     "No tengo DISCOLAYTE en envase de 30 unidades. Lo tengo en: 69 unidades."
        # NINGUNO de los 8 medicamentos se buscó: el guard RETORNA y el camino de lista
        # nunca corre. Es la misma regla que ya se aplicó al backstop de refinamiento:
        # la FORMA refina, el FÁRMACO manda.
        if env_pedido and runtime.last_term and not _trae_medicamento_propio(
            user_text, runtime.last_term
        ):
            # Se busca con el término LIMPIO: last_term puede traer el envase ya pegado
            # ('brasartan 80 mg 10') y contaminaría la consulta.
            term_busqueda = _termino_sin_envase(runtime.last_term, env_pedido)
            data_env = await runtime.execute(
                "buscar_medicamento", {"nombre": term_busqueda}
            )
            prods_env = (data_env or {}).get("products") or []
            hay_env = [
                p for p in prods_env
                if _envase_de_nombre(p.get("producto") or p.get("nombre")) == env_pedido
            ]
            if not hay_env:
                disponibles = sorted(
                    {
                        _envase_de_nombre(p.get("producto") or p.get("nombre"))
                        for p in prods_env
                        if _envase_de_nombre(p.get("producto") or p.get("nombre"))
                    },
                    key=int,
                )
                logger.info(
                    "guard envase: '%s' pidió envase %s y NO hay — disponibles: %s",
                    runtime.last_term, env_pedido, disponibles,
                )
                texto = _respuesta_envase_agotado(
                    runtime.last_term, env_pedido, disponibles, prods_env
                )
                await _send(ctx, runtime._conv.id, runtime._crm_conv_id, texto)
                return None  # turno atendido: no dejar que el LLM reescriba
            # SÍ existe: se acota la lista a ese envase y sigue el flujo normal.
            logger.info(
                "guard envase: '%s' envase %s → %d de %d opciones",
                runtime.last_term, env_pedido, len(hay_env), len(prods_env),
            )
            runtime.last_options = sorted(
                hay_env,
                key=lambda p: (p.get("precio") if isinstance(p.get("precio"), (int, float))
                               else 0),
            )

    schemas = active_tool_schemas(farmacia=farmacia)
    # Cuenta rondas consecutivas donde el LLM llamó tools con arguments vacíos
    # ({}): señal de bucle degenerado — cortamos con un texto de respaldo.
    empty_rounds = 0
    # D-A4: firma de la última ronda de tool-calls y cuántas veces seguidas se ha
    # repetido idéntica (misma herramienta + argumentos): detecta el bucle de la
    # misma llamada aunque traiga argumentos.
    firma_previa: tuple = ()
    rondas_repetidas = 0
    # Pre-check de elección por número de opción ("quiero 2 cajas de la opción 3"
    # o selección múltiple "quiero 1 caja de 1,4,7 y 8"): se resuelve ANTES de
    # la primera llamada al LLM, para que el modelo no sobrescriba
    # runtime.last_options con una búsqueda nueva y la opción Z quede fuera de
    # rango. (El cliente elige contra la lista que YA vio.)
    eleccion_prev = _extraer_eleccion_multiple(user_text) or _extraer_eleccion_por_nombre(
        user_text, getattr(runtime, "last_options", None)
    )
    # UN NÚMERO QUE RESPONDE A NUESTRA PREGUNTA NO ES UNA ELECCIÓN DE PRODUCTO.
    # Si el agente está esperando la respuesta del paso de ENTREGA ("1. Delivery /
    # 2. Retirar en Farmacia") o la DIRECCIÓN, un "1"/"2" contesta ESA pregunta.
    #
    # Caso real (provider 05, 2026-10): el cliente pidió ACETAMINOFEN 650 MG, vio la
    # lista de 3 opciones, eligió "2" (LA SANTE, correcto). Luego se le preguntó
    # delivery/retiro, contestó "1" (delivery) — y ese "1" se resolvió contra
    # `last_options` como la OPCIÓN 1 de la lista: se agregó GENVEN ($0,52) además de
    # LA SANTE ($0,65). El resumen mostró DOS acetaminofén que el cliente nunca pidió.
    #
    # El pre-check vive aquí, ANTES de mi guard de entrega, así que hay que filtrarlo
    # en la fuente: mientras haya una pregunta de entrega en vuelo, ningún número
    # suelto puede ser una elección de opción.
    if eleccion_prev and _hay_pregunta_de_entrega(runtime):
        logger.info(
            "backstop carrito: '%s' responde a la pregunta de ENTREGA — "
            "no es una elección de opción",
            user_text[:40],
        )
        eleccion_prev = None
    # Si el asistente acaba de preguntar "¿cuántas cajas/unidades?", un número
    # suelto ("2") es la CANTIDAD del producto, NO la elección de una opción.
    # La pregunta de cantidad tiene prioridad sobre la lista de opciones.
    if eleccion_prev and _pregunta_es_cantidad(messages) and re.fullmatch(
        r"\s*\d{1,2}\s*", user_text or ""
    ):
        eleccion_prev = None
    # F14.2 — "opción N" en mensaje MIXTO: la selección de una opción que el
    # cliente YA vio es una COMPRA CONFIRMADA y tiene prioridad sobre cualquier
    # búsqueda nueva. Se marca el turno para que el backstop de catálogo no
    # reinterprete el resto del texto como medicamento (antes: extraía
    # "macrodantina querer vitamina opción" y buscaba esa basura, pisando
    # last_options y dejando la opción 9 fuera de rango).
    if farmacia and runtime.last_options and _menciona_opcion_numerada(user_text):
        runtime.opcion_resuelta = True
        logger.info(
            "F14.2 opción numerada en mensaje mixto: resuelvo la selección "
            "(last_options=%d) y no busco término nuevo",
            len(runtime.last_options),
        )
    if (
        farmacia
        and eleccion_prev
        and runtime.last_options
        and not runtime.cart_forced
        and not runtime.consulted_catalog
    ):
        # ¿EL CLIENTE ESTÁ LEYENDO OTRA LISTA? Si alguno de los números que cita no
        # existe en la actual, no se añade NADA y se le pide aclaración. Antes se añadían
        # los que cabían —a un producto equivocado— y el resto se perdía en silencio.
        # Ver `_opciones_no_encajan`.
        if _opciones_no_encajan(eleccion_prev, runtime.last_options):
            # ANTES DE DEVOLVER LA PREGUNTA: si el mensaje NOMBRA una de las opciones de la
            # lista actual, manda el nombre. «Quiero 1 caja de la opción 3. Logat» — el 3 era
            # de la lista de cinco, «Logat» es la única opción que queda (provider 36,
            # 2026-12-26 11:03).
            _por_nombre = _eleccion_por_un_solo_nombre(user_text, runtime.last_options)
            if _por_nombre:
                eleccion_prev = _por_nombre
        if _opciones_no_encajan(eleccion_prev, runtime.last_options):
            logger.warning(
                "backstop carrito (pre-LLM): las opciones %s no caben en la lista actual "
                "(%d) — NO se agrega nada, pido aclaración",
                [op for _, op in eleccion_prev], len(runtime.last_options),
            )
            await _send(
                ctx, runtime._conv.id, runtime._crm_conv_id,
                MENSAJE_OPCIONES_NO_ENCAJAN,
            )
            return None
        runtime.cart_forced = True
        for cantidad_prev, opcion_prev in eleccion_prev:
            idx_prev = opcion_prev - 1
            if not (0 <= idx_prev < len(runtime.last_options)):
                logger.warning(
                    "backstop carrito (pre-LLM): opción %d fuera de rango (hay %d opciones)",
                    opcion_prev, len(runtime.last_options),
                )
                continue
            producto_prev = runtime.last_options[idx_prev]
            logger.info(
                "backstop carrito (pre-LLM): opción %d → %s x%d",
                opcion_prev, producto_prev.get("producto"), cantidad_prev,
            )
            args_prev = {
                "productId": producto_prev.get("productId"),
                "producto": producto_prev.get("producto") or "",
                "cantidad": cantidad_prev,
                "presentacion": producto_prev.get("presentacion") or "",
                "laboratorio": producto_prev.get("laboratorio") or "",
            }
            if producto_prev.get("precio") is not None:
                args_prev["precioUsd"] = producto_prev["precio"]
            if producto_prev.get("precioBs") is not None:
                args_prev["precioBs"] = producto_prev["precioBs"]
            result_prev = await runtime.execute("agregar_al_carrito", args_prev)
            # Registrar el SKU real que el backstop agregó para que el LLM no lo
            # re-sume si vuelve a llamar agregar_al_carrito este turno (si no,
            # la cantidad sale doblada: pidió 1 y quedan 2).
            runtime.backstop_added_skus.add(str(producto_prev.get("productId") or ""))
            runtime.cart_confirmaciones.append(
                f"• {producto_prev.get('producto') or 'producto'} ×{cantidad_prev}"
            )
            messages.append(
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": f"bkp_cart_pre_{opcion_prev}",
                            "type": "function",
                            "function": {
                                "name": "agregar_al_carrito",
                                "arguments": json.dumps(args_prev, ensure_ascii=False),
                            },
                        }
                    ],
                }
            )
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": f"bkp_cart_pre_{opcion_prev}",
                    "content": json.dumps(result_prev, ensure_ascii=False, default=str),
                }
            )
        # El LLM confirmará en la siguiente ronda con el resultado real.
    # RONDAS SUFICIENTES PARA UNA LISTA LARGA. El modelo busca UN medicamento por ronda: con
    # nueve medicamentos agotaba las cinco rondas, se lanzaba el respaldo determinista y el cliente
    # recibía los 34 productos del turno en UNA sola lista ordenada por precio bajo un encabezado
    # ajeno («ATORVASTATINA 20 MG»), sin poder saber qué precio era de qué medicamento
    # (provider 36, 2026-12-22 16:19). Se dan rondas de más SOLO cuando la consulta trae varios.
    _rondas = MAX_TOOL_ROUNDS
    try:
        _cuantos = len(
            _medicamentos_enumerados(user_text or "") or _medicamentos_por_dosis(user_text or "")
        )
    except Exception:  # noqa: BLE001
        _cuantos = 0
    # Umbral 7: por debajo, el turno ya llega al post-proceso con las rondas de siempre (y los
    # casos A4/A6 de la batería dependen de ese número exacto).
    if _cuantos >= 7:
        _rondas = MAX_TOOL_ROUNDS + min(_cuantos, 10)
        logger.info(
            "turno con %d medicamentos: se permiten %d rondas de herramientas", _cuantos, _rondas
        )
    for _ in range(_rondas):
        reply = await ctx.llm.complete(messages, tools=schemas)
        if not reply.tool_calls:
            # Backstop de carrito: si el cliente respondió con una CANTIDAD y hay un
            # producto consultado antes pero el LLM no llamó agregar_al_carrito,
            # forzamos el add en código (el modelo a veces no lo llama).
            if farmacia and not runtime.cart_forced:
                # Elección por número de opción ("quiero 2 cajas de la opción 3"
                # o selección múltiple "1 caja de 1,4,7 y 8"): resolver contra la
                # lista persistida del turno anterior.
                #
                # CON LA MISMA GUARDA que el pre-check de arriba: mientras haya una
                # pregunta de ENTREGA en vuelo, un número suelto contesta ESA pregunta
                # y no elige una opción de la lista. Este es el segundo punto donde se
                # resolvía el "1" del menú delivery/retiro como la opción 1.
                elecciones = _extraer_eleccion_multiple(
                    user_text
                ) or _extraer_eleccion_por_nombre(
                    user_text, getattr(runtime, "last_options", None)
                )
                # AFIRMACIÓN SECA A LA PREGUNTA DE AGREGAR: con UNA sola opción ofrecida, el
                # «sí» del cliente ES esa opción (una caja). Antes no se resolvía porque el
                # parser pide número o nombre, y el carrito quedaba vacío.
                if (
                    not elecciones
                    and len(getattr(runtime, "last_options", None) or []) == 1
                    and _es_afirmacion_seca(user_text)
                    and not _hay_pregunta_de_entrega(runtime)
                    and _pregunta_por_agregar(messages)
                ):
                    elecciones = [(1, 1)]
                    logger.info(
                        "backstop carrito: «%s» confirma la única opción ofrecida (%s) — 1 caja",
                        (user_text or "")[:20],
                        (runtime.last_options[0] or {}).get("producto"),
                    )
                if elecciones and _hay_pregunta_de_entrega(runtime):
                    logger.info(
                        "backstop carrito: '%s' responde a la pregunta de ENTREGA — "
                        "no es una elección de opción (rama sin-tools)",
                        user_text[:40],
                    )
                    elecciones = None
                # MISMA REGLA que en el pre-LLM: si los números citados no caben en la
                # lista actual, el cliente está leyendo OTRA lista → nada se agrega.
                if elecciones and _opciones_no_encajan(elecciones, runtime.last_options):
                    # Antes de devolverle la pregunta: si el mensaje NOMBRA una opción de la
                    # lista actual, se resuelve por nombre («Quiero 1 caja de la opción 3.
                    # Logat» → el 3 era de la lista anterior, pero «Logat» es la opción 1).
                    _por_nombre = _eleccion_por_un_solo_nombre(
                        user_text, runtime.last_options
                    )
                    if _por_nombre:
                        elecciones = _por_nombre
                if elecciones and _opciones_no_encajan(elecciones, runtime.last_options):
                    logger.warning(
                        "backstop carrito: las opciones %s no caben en la lista actual "
                        "(%d) — NO se agrega nada, pido aclaración",
                        [op for _, op in elecciones], len(runtime.last_options),
                    )
                    await _send(
                        ctx, runtime._conv.id, runtime._crm_conv_id,
                        MENSAJE_OPCIONES_NO_ENCAJAN,
                    )
                    return None
                for cantidad, opcion in (elecciones or []):
                    idx = opcion - 1
                    if not (0 <= idx < len(runtime.last_options)):
                        logger.warning(
                            "backstop carrito: opción %d fuera de rango (hay %d opciones)",
                            opcion, len(runtime.last_options),
                        )
                        continue
                    producto = runtime.last_options[idx]
                    runtime.cart_forced = True
                    logger.info(
                        "backstop carrito: forzando agregar_al_carrito (%s x%d)",
                        producto.get("producto"), cantidad,
                    )
                    args = {
                        "productId": producto.get("productId"),
                        "producto": producto.get("producto") or "",
                        "cantidad": cantidad,
                        "presentacion": producto.get("presentacion") or "",
                        "laboratorio": producto.get("laboratorio") or "",
                    }
                    if producto.get("precio") is not None:
                        args["precioUsd"] = producto["precio"]
                    if producto.get("precioBs") is not None:
                        args["precioBs"] = producto["precioBs"]
                    result = await runtime.execute("agregar_al_carrito", args)
                    runtime.backstop_added_skus.add(str(producto.get("productId") or ""))
                    runtime.cart_confirmaciones.append(
                        f"• {producto.get('producto') or 'producto'} ×{cantidad}"
                    )
                    messages.append(
                        {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": f"bkp_cart_{opcion}",
                                    "type": "function",
                                    "function": {
                                        "name": "agregar_al_carrito",
                                        "arguments": json.dumps(args, ensure_ascii=False),
                                    },
                                }
                            ],
                        }
                    )
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": f"bkp_cart_{opcion}",
                            "content": json.dumps(result, ensure_ascii=False, default=str),
                        }
                    )
                if runtime.cart_forced:
                    # El LLM ya vio los resultados; evitar que el backstop de
                    # catálogo re-interprete la elección como medicamento.
                    continue
            # Backstop de horario: el cliente pregunta cuándo abre/cierra la
            # farmacia. El dato vive en Firestore (`hours` del provider) y solo se
            # obtiene con info_provider; sin forzarlo el LLM respondía "no pude
            # obtener la información del horario... ¿paso tu consulta a un
            # humano?" porque el prompt le prohíbe usar "horario" en el catálogo.
            if farmacia and not runtime.info_provider_forced and _quiere_info_horario(user_text):
                runtime.info_provider_forced = True
                logger.info("backstop horario: forzando info_provider")
                result = await runtime.execute("info_provider", {})
                _append_forced_tool(messages, "info_provider", {}, result)
                continue
            # PASO DE ENTREGA (nuevo, va ANTES del Resumen del Pedido): cuando el
            # cliente quiere ver el resumen y todavía no eligió cómo recibirlo, se
            # le pregunta primero:
            #     1. Delivery          → luego se pide la dirección
            #     2. Retirar en Farmacia
            # Solo después se muestra el Resumen, que incluye el MÉTODO DE ENTREGA.
            #
            # EL PASO DE ENTREGA SE RESUELVE EN `_resolver_paso_entrega`, AL INICIO DE
            # `_tool_loop` Y ANTES DEL LLM. Aquí había una SEGUNDA copia que enviaba el
            # menú: era código muerto (nunca se alcanzaba, porque cuando el cliente
            # responde al menú el modelo llama una tool y esta rama no se evalúa) y a
            # la vez un riesgo de DOBLE ENVÍO si algún día se alcanzaba. Un solo
            # escritor del estado de entrega: el helper.
            carrito_activo = bool(await ctx.store.cart_items(
                runtime._conv.id, session_hours=ctx.settings.cart_session_hours
            ))

            # Backstop de resumen: si el cliente quiere ver el resumen y el LLM
            # no llamó ver_carrito, lo forzamos (el modelo a veces no lo llama).
            # El "no" suelto (a "¿Deseas buscar otro medicamento?") con carrito
            # activo también cuenta: quiere el resumen, no handoff.
            #
            # PERO NO SI ADEMÁS ESTÁ AGREGANDO PRODUCTOS: forzar ver_carrito mete el
            # carrito ACTUAL en el contexto y el modelo se limita a resumirlo, dejando
            # sin atender los productos que el cliente acaba de pedir. Medido con el LLM
            # real (conv 2109, 2026-10-17): en los dos casos el carrito resumido salió
            # sin el GLYMAR ni el SECUREZZA que el cliente había pedido en el mismo
            # mensaje. Sin forzar, el modelo sí busca y enumera los dos productos.
            if (
                farmacia
                and _quiere_ver_resumen(user_text, tiene_carrito=carrito_activo)
                and not runtime.summary_forced
                and not _tambien_pide_agregar(user_text)
            ):
                runtime.summary_forced = True
                logger.info("backstop resumen: forzando ver_carrito")
                result = await runtime.execute("ver_carrito", {})
                _append_forced_tool(messages, "ver_carrito", {}, result)
                continue
            # Backstop de finalizar: si el cliente confirma el pedido y el LLM
            # no llamó finalizar_pedido, lo forzamos. Incluye el "si" suelto
            # cuando el asistente acaba de preguntar "¿Está todo correcto o
            # deseas agregar algo más?": ese "si" CONFIRMA el pedido y el LLM lo
            # leía al revés ("¡Perfecto! ¿Qué deseas agregar?").
            if (
                farmacia
                and not runtime.finalize_forced
                and (
                    _quiere_finalizar(user_text)
                    or (
                        _pregunta_cierre_resumen(messages)
                        and _es_confirmacion_resumen(user_text)
                    )
                )
            ):
                runtime.finalize_forced = True
                logger.info("backstop finalizar: forzando finalizar_pedido")
                result = await runtime.execute("finalizar_pedido", {})
                _append_forced_tool(messages, "finalizar_pedido", {}, result)
                continue
            # forzamos re-consultar el catálogo con ese refinamiento para que el
            # LLM cite los productos reales (no los invente de memoria).
            #
            # DOS CAMINOS, según lo que el cliente haya precisado:
            #  - DOSIS/FORMA ("Tabletas 650", "cap 500"): el catálogo SÍ puede
            #    filtrar por número+unidad, así que se re-consulta con el término
            #    compuesto ('acetaminofen 650 mg').
            #  - MARCA / TAMAÑO / PRECIO ("el de calox", "el de 30"): el catálogo
            #    NO puede filtrar (medido: 'acetaminofen 650 calox' devuelve los 20
            #    con TODOS los laboratorios). Se filtra la lista que el cliente YA
            #    VIO (`last_options`), que es determinista y no depende del matcher.
            if (
                farmacia
                and runtime.last_term
                and _es_refinamiento_presentacion(user_text)
                and not runtime.consulted_catalog
                # EL MENSAJE NO DEBE TRAER SU PROPIO MEDICAMENTO. Si lo trae, es una
                # CONSULTA NUEVA, no un refinamiento de la anterior.
                #
                # Caso real (conv 2287, provider 19): el cliente pidió la vitamina E y el
                # título quedó 'VIVAS' (last_term='vivas'). 22 h después escribió
                #     "Precio de airfen gotas ped"
                # y el backstop compuso term = 'vivas' + 'gotas' = 'VIVAS GOTAS', devolviendo
                # los 5 productos VIVAX otra vez. El cliente pedía AIRFEN, que estaba en su
                # propio mensaje y el catálogo resuelve ('airfen' → 2 productos).
                #
                # 'gotas' es una FORMA, así que el mensaje pasaba por refinamiento; pero
                # 'airfen' es un fármaco nuevo y manda.
                and not _trae_medicamento_propio(user_text, runtime.last_term)
                # LA FORMA YA SE NEGÓ: si en este mismo turno se dijo «no tengo ácido fólico
                # en jarabe», volver a buscar 'acido folico gotas jarabe' es repetirle al
                # cliente lo que acaba de leer. Se corta aquí.
                and not _pide_forma_ya_negada(user_text, runtime)
            ):
                # Solo el refinamiento (mg/presentación), NO el user_text completo:
                # "tienes acido folico de 10 mg" → "10 mg" (sin verbos ni duplicar
                # el término). Concatenar user_text crudo rompía la búsqueda
                # ("acido folico tienes acido folico de 10 mg" → 0 resultados →
                # el LLM inventaba "no está disponible").
                ref = _extraer_refinamiento(user_text)
                term = f"{runtime.last_term} {ref}".strip() if ref else runtime.last_term
                logger.info(
                    "backstop refinamiento: forzando buscar_medicamento('%s')", term
                )
                result = await runtime.execute("buscar_medicamento", {"nombre": term})
                _append_forced_tool(messages, "buscar_medicamento", {"nombre": term}, result)
                continue
            # Backstop de refinamiento por ATRIBUTO (marca / tamaño / precio): el
            # cliente respondió a "¿qué miligramo necesitas?" con algo que el
            # catálogo no sabe filtrar. Se filtra la lista ya mostrada y se le pasa
            # al LLM como si fuera el resultado de una búsqueda, para que presente
            # SOLO las opciones que encajan en vez de repetir las 20.
            if (
                farmacia
                and runtime.last_term
                and runtime.last_options
                and not runtime.consulted_catalog
                and _agente_pidio_precisar(messages)
            ):
                opciones, motivo = filtrar_opciones_mostradas(
                    user_text, runtime.last_options
                )
                if motivo:
                    logger.info(
                        "backstop refinamiento por atributo: '%s' → %d/%d opciones (%s)",
                        user_text, len(opciones), len(runtime.last_options), motivo,
                    )
                    result = {
                        "ok": True,
                        "products": opciones,
                        "instrucciones": (
                            f"El cliente precisó su búsqueda anterior ({motivo}). "
                            "Presenta SOLO estas opciones con su nombre exacto y "
                            "precio (USD y Bs), en el mismo formato de lista. NO "
                            "vuelvas a mostrar las demás ni repitas la lista "
                            "completa."
                        ),
                    }
                    _append_forced_tool(
                        messages, "buscar_medicamento", {"nombre": runtime.last_term}, result
                    )
                    continue
            # Backstop anti-alucinación (farmacia): si el cliente preguntó por un
            # medicamento y el modelo NO consultó el catálogo en este turno, es
            # candidato a inventar disponibilidad/precio. Forzamos UNA consulta
            # de catálogo y volvemos a dejar que el modelo responda con datos.
            # Se salta si el cliente está cerrando el pedido (resumen/finalizar):
            # ese texto no es una búsqueda de medicamento.
            if farmacia and not runtime.summary_forced and not runtime.finalize_forced and not runtime.opcion_resuelta:
                # OCR de imagen (medicamento/receta): forzar la consulta con el
                # término extraído del marcador, sin depender del criterio del LLM.
                # catalog_retried evita re-forzar en loop (agotaba las rondas de
                # herramientas y cortaba sin texto).
                ocr_texto = _texto_ocr_completo(user_text)
                medicamentos = _parsear_medicamentos_receta(ocr_texto) if ocr_texto else []
                # CAJA vs RECETA. El OCR de UNA caja de TRIMIC FORTE L producía 27
                # productos en 3 bloques: los encabezados eran las 3 líneas del OCR
                # (nombre / principios activos / presentación), troceadas como si fueran
                # 3 medicamentos. `_medicamentos_de_ocr` decide: si el nombre de la caja
                # está en el catálogo y un producto cubre TODOS los demás componentes del
                # OCR, es UNA caja y se consulta una sola vez (el nombre es lo más
                # discriminante). Si no, es una receta y se trocea.
                if ocr_texto:
                    async def _buscar_ocr(nombre_term: str) -> list[str]:
                        data_ocr = await ctx.crm.get_products(
                            runtime._provider_id, q=nombre_term, limit=20
                        )
                        return [
                            str(p.get("nombre") or "")
                            for p in (data_ocr.get("products") or [])
                        ]

                    meds_ocr, motivo_ocr = await _medicamentos_de_ocr(
                        ocr_texto, _buscar_ocr
                    )
                    if meds_ocr:
                        logger.info(
                            "backstop OCR: %s → %d medicamento(s): %s",
                            motivo_ocr, len(meds_ocr), meds_ocr[:4],
                        )
                        medicamentos = meds_ocr
                # Lista de medicamentos en TEXTO (sin imagen): si el mensaje del
                # cliente contiene 2+ medicamentos (p. ej. "esoz, leprit y
                # evigax"), se responde con el mismo formato de receta.
                #
                # GUARD: una NEGATIVA o despedida NO es una receta. Sin esto,
                # "No gracias no las voy a comprar y disculpe" se partía por la
                # 'y' y se trataba como dos medicamentos ('voy comprar',
                # 'disculpe') -> el agente respondía "No disponibles en el
                # catálogo: DISCULPE VOY COMPRAR" más una lista de chocolates al
                # cliente que se estaba despidiendo.
                #
                # GUARD (2): NUNCA partir el MARCADOR DEL SISTEMA. Los marcadores
                # de media.py son instrucciones NUESTRAS ("[Audio del lead,
                # transcrita]: ... Es una CONSULTA del lead: interpreta la
                # transcripción, extrae el/los medicamento(s) que pide y
                # consúltalos en el catálogo..."), con comas y "y" dentro. Al
                # trocearlos, sus pedazos parecían una LISTA de fármacos y se
                # consultaban como si fueran medicamentos. Real (tenant 27):
                # un audio de "ya llegó la nifedipina de 30 mg" buscó
                # 'audio del lead' y 'extrae medicamento pide'; el primero cayó por
                # fuzzy en 'leda' ≈ 'seda' y el cliente recibió SUTURA SEDA.
                # El contenido del cliente se detecta con _texto_cliente_sin_marcadores.
                contenido_cliente = _texto_cliente_sin_marcadores(user_text)
                # RECETA OCR EN UNA SOLA LÍNEA: el OCR crudo no trae saltos, así que el
                # «contenido del cliente» es un término gigante («IBECAR 150MG IRBESARTAN
                # 150MG GLUTAPTIN MET 50 500MG ROZETIM 20 10 MG») que no existe en el
                # catálogo. Se reemplaza por los medicamentos ya separados (nombre + dosis).
                if re.search(r'OCR de la imagen', user_text or "", re.IGNORECASE):
                    _por_ocr = _extraer_terminos_ocr(user_text)
                    if len(_por_ocr) >= 2:
                        contenido_cliente = "\n".join(_por_ocr)
                        logger.info(
                            "receta OCR en una línea: %d medicamento(s) — %s",
                            len(_por_ocr), _por_ocr[:4],
                        )
                # AUDIO: una nota de voz es HABLA CONVERSACIONAL, no una receta. Si el
                # mensaje es una transcripción, el troceo por comas produce piezas que no
                # son medicamentos y hay que validarlas una por una.
                #
                # Caso real (conv 2834): "Buenos días mi amor, en qué precio tienen la
                # venda sol? La caja trae dos, verdad?" se troceó en
                #     ['días amor', 'en qué la venda sol? La caja trae dos', 'verdad']
                # y el cliente recibió
                #     ⚠️ No disponibles en el catálogo: DÍAS AMOR, VERDAD
                #     EN QUÉ LA VENDA SOL? LA CAJA TRAE DOS   ← el título era la frase cruda
                # o sea dos "medicamentos" que son el saludo y la coletilla, y un título
                # que es la pregunta entera. El producto correcto (VENDA ELÁSTICA) sí
                # estaba en la lista, pero envuelto en basura.
                if _texto_transcripcion_completo(user_text):
                    piezas_audio = _medicamentos_de_transcripcion(contenido_cliente or "")
                    if piezas_audio:
                        logger.info(
                            "backstop lista (audio): %d medicamento(s) reales: %s",
                            len(piezas_audio), piezas_audio[:5],
                        )
                        medicamentos = piezas_audio
                # GATE AMPLIADO: una lista en UNA línea sin comas, sin viñetas y sin puntos
                # separadores tampoco «parece» una lista para `_parece_lista_medicamentos`, y
                # entonces TODO el backstop multi-medicamento se saltaba.
                #
                # Caso real (provider 36, 2026-12-21 08:19): «Buenos días amiga cuánto tiene
                # disponible esto medicamento calcort de 6mg eterobic 60 MG colchicina de 5 mg
                # metformina de 500 MG Omega 3.6.9. gilbenclamida de 5mg» — seis medicamentos
                # que el troceador por dosis sí separaba, pero el gate decía que no era lista y
                # el cliente recibió UNA respuesta (colchicina) y luego otra sola (glibenclamida).
                _por_dosis_gate = (
                    _medicamentos_por_dosis(contenido_cliente)
                    if contenido_cliente
                    else []
                )
                if (
                    not medicamentos
                    and (
                        _parece_lista_medicamentos(contenido_cliente)
                        or len(_por_dosis_gate) >= 2
                    )
                ):
                    # El troceado por LÍNEAS no sirve cuando la enumeración va en UNA
                    # línea con comas o 'y' ("precio de valsartan e hidroclorotiazida y
                    # omeprazol"): da un solo trozo. `_medicamentos_enumerados` respeta
                    # los separadores y devuelve cada medicamento por separado.
                    # LISTA SEPARADA POR PUNTOS, PRIMERO: «Ampolla de A. Ampolla de B. Bureta de
                    # 50cc.» Los separadores por coma/conjunción solo veían DOS trozos de los
                    # ocho y el resto se quedaba fuera de la respuesta (provider 36, 12:14).
                    por_oraciones = _medicamentos_por_oraciones(contenido_cliente)
                    if len(por_oraciones) >= 3:
                        logger.info(
                            "backstop lista (oraciones separadas por punto): %d medicamento(s) — %s",
                            len(por_oraciones), por_oraciones[:8],
                        )
                        medicamentos = por_oraciones
                    else:
                        medicamentos = _medicamentos_enumerados(contenido_cliente)
                    if len(medicamentos) < 2:
                        # Lista pegada con DOBLES ESPACIOS y sin comas: los
                        # separadores de `_RE_SEP_LISTA` no la ven.
                        por_espacios = _medicamentos_por_espacios(contenido_cliente)
                        if len(por_espacios) >= 2:
                            logger.info(
                                "backstop lista (dobles espacios): %d medicamento(s) — %s",
                                len(por_espacios), por_espacios[:6],
                            )
                            medicamentos = por_espacios
                    if len(medicamentos) < 2:
                        # LISTA EN UNA SOLA LÍNEA sin comas: cada ítem acaba en su dosis o
                        # en su forma («… de 16mgr», «… en ampolla endovenoso»).
                        por_dosis = _por_dosis_gate or _medicamentos_por_dosis(
                            contenido_cliente
                        )
                        if len(por_dosis) >= 2:
                            logger.info(
                                "backstop lista (una línea, por dosis): %d medicamento(s) — %s",
                                len(por_dosis), por_dosis[:8],
                            )
                            medicamentos = por_dosis
                    if not medicamentos:
                        # CADA LÍNEA SE PASA POR `_sin_motivo` ANTES DE PARSEAR. Sin esto el
                        # verbo del motivo queda PEGADO al nombre y llega al cliente como si
                        # fuera un medicamento. Caso real (conv 2824): el cliente escribió
                        # "Dame precio de hidrocoticida de 12.5" y el aviso salió
                        #     ⚠️ No disponibles en el catálogo: DAME HIDROCOTICIDA, CARDEVIDOL
                        # — el verbo 'DAME' incluido, y el cliente lee que 'DAME HIDROCOTICIDA'
                        # es un medicamento que no existe. `_lineas_lista_medicamentos` reparte
                        # el texto en trozos pero NO limpia el motivo de cada uno.
                        medicamentos = _parsear_medicamentos_receta(
                            "\n".join(
                                _sin_motivo(l)
                                for l in _lineas_lista_medicamentos(contenido_cliente)
                            )
                        )
                        # UNA LÍNEA CON VARIOS MEDICAMENTOS separados por coma o " y "
                        # ("Las tres , neblun, epirinolactona y empagliflozina"): el parser
                        # va línea a línea y los dejaba PEGADOS en un solo término, que
                        # luego no matcheaba nada y encabezaba la lista con la primera
                        # palabra (TRES → AMBIENTADOR LITTLE TREES).
                        if len(medicamentos) == 1:
                            enumerados = _medicamentos_enumerados(contenido_cliente)
                            if len(enumerados) >= 2:
                                logger.info(
                                    "backstop lista: una línea con %d medicamentos "
                                    "separados — %s", len(enumerados), enumerados[:5],
                                )
                                medicamentos = enumerados
                    if medicamentos:
                        runtime.medicamentos_del_turno = len(medicamentos)
                        logger.info(
                            "backstop lista: %d medicamento(s) en la consulta: %s",
                            len(medicamentos), medicamentos[:5],
                        )
                # Consulta multi-medicamento en UNA línea sin separadores:
                # "disponen de clopidogrel de 75 losartan de 50 atorvastatina
                # de 30 nifedipina de 10 mg" — el patrón 'de <dosis>' repetido
                # separa los medicamentos.
                if not medicamentos:
                    medicamentos = _partir_consulta_multi(contenido_cliente)
                # SEGUNDA IMAGEN: si el mensaje trae además la foto de una caja, ese
                # medicamento entra en la misma lista (si no está ya por nombre).
                for _otro in _extraer_terminos_ocr(user_text):
                    # ¿Ya está en la receta? Se compara por PALABRA: la receta dice
                    # «IBECAR 150MG IRBESARTAN» y la caja «IRBESARTAN 150 MG SPEVAR» — misma
                    # molécula, no hay que agregarla dos veces.
                    _palabras_otro = {w for w in _palabras_de(_otro) if len(w) >= 5}
                    _ya_esta = False
                    for _m in medicamentos or []:
                        if _palabras_otro & {w for w in _palabras_de(_m) if len(w) >= 5}:
                            _ya_esta = True
                            break
                    if not _ya_esta and _extraer_terminos_ocr(user_text):
                        medicamentos = list(medicamentos or []) + [_otro]
                        logger.info(
                            "receta: la segunda imagen trae '%s' — se suma a la lista", _otro
                        )
                if medicamentos and not runtime.receta_atendida:
                    runtime.receta_atendida = True
                    runtime.catalog_retried = True
                    # DOSIS POR MEDICAMENTO, extraída ANTES de tocar el término: la dosis
                    # vive en la LÍNEA del cliente y hay que conservarla para filtrar. El
                    # término va LIMPIO para que la cascada de typos resuelva el nombre.
                    dosis_por_term: dict[str, str] = {}
                    for _t, _d in _medicamentos_con_dosis(contenido_cliente or ""):
                        if _d:
                            dosis_por_term[_t] = _d
                    # El ENVASE que pidió el cliente, también por línea. Se extrae igual
                    # que la dosis: de la LÍNEA original (donde vive el número).
                    envase_por_term: dict[str, str] = {}
                    # El ENVASE también por RENGLÓN DE LA RECETA: con el párrafo completo,
                    # el "tabletas" del segundo fármaco se le asignaba al primero y el cliente
                    # leía "No tengo AMOXICILINA en tabletas, lo tengo en cápsulas" cuando
                    # nunca pidió tabletas.
                    for _linea in _lineas_lista_medicamentos(
                        _separar_receta_en_lineas(contenido_cliente or "")
                    ):
                        _nucleo = _nucleo_receta(_linea) or _linea
                        _term = _extraer_termino_medicamento(_sin_motivo(_nucleo))
                        if not _term:
                            continue
                        _env = _envase_pedido_en_linea(_nucleo)
                        if _env:
                            envase_por_term[_term] = _env
                    # EL PROPÓSITO NO ES UN MEDICAMENTO: «aceite para hacer crecer el
                    # cabello» se partía en ['aceite', 'crecer cabello'] y el segundo
                    # llegaba al catálogo y a la respuesta como «CRECER CABELLO».
                    _antes_prop = len(medicamentos)
                    medicamentos = [
                        m for m in medicamentos
                        if not _es_fragmento_de_proposito(m)
                    ]
                    if len(medicamentos) != _antes_prop:
                        logger.info(
                            "backstop: %d trozo(s) descartados por ser el PROPÓSITO de uso "
                            "(quedan %d medicamento(s))",
                            _antes_prop - len(medicamentos), len(medicamentos),
                        )
                    logger.info(
                        "backstop receta: %d medicamentos detectados — consultando todos",
                        len(medicamentos),
                    )
                    # Cada línea de la receta es una consulta: la capa de comprensión no
                    # veta estos términos (negó 'acetaminofen' en una receta real).
                    runtime.en_receta = True
                    runtime.medicamentos_receta = list(medicamentos)
                    # PREFETCH EN PARALELO: la primera consulta de cada medicamento se lanza
                    # de una vez (8 búsquedas de 2-8 s en serie eran 38 s de turno, provider
                    # 36, 2026-12-19). Los rescates siguen siendo secuenciales, pero ya parten
                    # con la consulta base resuelta.
                    try:
                        await runtime.precargar_terminos(list(medicamentos))
                    except Exception as _e:  # noqa: BLE001
                        logger.info("prefetch: no se pudo precargar (%s)", _e)
                    # (titulo, productos, nombre que pidió el cliente)
                    grupos: list[tuple[str, list[dict[str, Any]], str]] = []
                    # Medicamentos cuya lista es la MISMA del turno anterior: se nombran, no
                    # se vuelven a listar.
                    ya_mostrados: list[str] = []
                    _t0_backstop = time.monotonic()
                    sin_consultar: list[str] = []
                    no_disponibles: list[str] = []
                    # Términos que se descartaron por no ser un medicamento (solo la marca
                    # del laboratorio o solo la sal). Si no queda ningún grupo, la respuesta
                    # correcta es pedir el nombre de la caja.
                    terminos_descartados: list[str] = []
                    avisos: dict[str, str] = {}
                    # Productos que el cliente pidió AGREGAR explícitamente y que se
                    # pueden añadir sin preguntar: cantidad dicha por él + un único
                    # candidato. Ver el bloque que los agrega, después del bucle.
                    agregables: list[tuple[str, dict[str, Any], int]] = []
                    for med in medicamentos:
                        runtime.corregido_desde = None
                        runtime.corregido_a = None
                        # PRESUPUESTO DE TIEMPO: un turno que se eterniza deja al cliente
                        # sin respuesta y bloquea los mensajes que llegan entretanto (el
                        # lock por identidad los hace esperar). Si se agota, se responde
                        # con lo consultado y se dice qué falta.
                        # PRESUPUESTO ADAPTATIVO: con diez medicamentos, 45 s no alcanzan y
                        # el cliente recibe «no me alcanzó a consultar» para siete de ellos
                        # (Blanca Obando, provider 36, 2026-12-13). Se da tiempo por
                        # medicamento, con techo, para no dejar la conversación colgada.
                        _presupuesto = min(110, max(PRESUPUESTO_BACKSTOP_S, 9 * len(medicamentos)))
                        if time.monotonic() - _t0_backstop > _presupuesto:
                            pendientes = medicamentos[medicamentos.index(med):]
                            logger.warning(
                                "backstop receta: presupuesto de %ds agotado — se responde "
                                "con lo consultado y quedan %s",
                                _presupuesto, pendientes[:3],
                            )
                            # NO son "no disponibles": no se alcanzaron a consultar.
                            # Decirlo así sería mentir sobre el catálogo.
                            sin_consultar = [p for p in pendientes]
                            break
                        # RELOJ POR MEDICAMENTO: 8 s para buscarlo. Si se pasa, no se gastan
                        # rescates con LLM (cada uno suma 6-17 s y el cliente espera).
                        runtime.deadline_medicamento = time.monotonic() + 8.0
                        clave_med = _clave_busqueda(med)
                        if clave_med in runtime.busquedas_previas:
                            # Ya se consultó en ESTE turno (el LLM lo buscó hace un
                            # momento): se reutiliza. Sin esto, la misma búsqueda se
                            # repetía y el turno tardaba el doble.
                            _cached = runtime.busquedas_previas[clave_med]
                            prods = list(_cached[0])
                            aviso_previo = _cached[1] if len(_cached) > 1 else ""
                            # Los avisos viajan CON los productos: sin esto se reutiliza la
                            # lista y se pierde el "No tengo X en grajeas" y la sustitución
                            # por principio activo.
                            runtime.aviso_forma = aviso_previo
                            runtime.sustitucion_pa = (
                                _cached[2] if len(_cached) > 2 else ""
                            ) or ""
                            runtime.aviso_variante = (
                                _cached[3] if len(_cached) > 3 else ""
                            ) or ""
                            logger.info(
                                "backstop receta: '%s' ya consultado en este turno — se reutiliza",
                                med,
                            )
                        else:
                            result = await runtime.execute("buscar_medicamento", {"nombre": med})
                            prods = (result or {}).get("products") or []
                            runtime.busquedas_previas[clave_med] = (
                                list(prods),
                                getattr(runtime, "aviso_forma", "") or "",
                                getattr(runtime, "sustitucion_pa", "") or "",
                                getattr(runtime, "aviso_variante", "") or "",
                            )
                        # EL TÉRMINO ERA EL LABORATORIO, NO UN MEDICAMENTO.
                        # Caso real (conv 7, provider 05, 2026-10-27): la foto de una caja de
                        # 'Fexofenadina Clorhidrato CALOX' se leyó como dos medicamentos,
                        # FEXOFENADINA y CALOX, y la respuesta incluyó un catálogo entero de
                        # esa marca (20 productos: acetaminofén, amlodipina, albendazol...).
                        # Se ignora en SILENCIO: no es un "no disponible" — el cliente nunca
                        # nombró un fármaco CALOX.
                        # EL TÉRMINO ERA LA SAL DEL PRINCIPIO ACTIVO ('clorhidrato').
                        # No es un medicamento ni un "no disponible": se ignora en silencio.
                        # Caso real (2026-10-27): el OCR de una caja de FEXOFENADINA CLORHIDRATO
                        # devolvió solo 'CLORHIDRATO' y se cotizaron betahistina, metformina,
                        # bromexina y loperamida.
                        # ¿EL TÉRMINO ES UNA FRASE, NO UN MEDICAMENTO?
                        # Una PREGUNTA sobre un producto ("¿el Glucómetro HLM-78 viene con las
                        # plaquitas de la sangre...?") troceada por líneas produce términos que
                        # no son medicamentos. Buscarlos devuelve basura o productos que no
                        # vienen al caso; la regla es no responder con algo incoherente.
                        if not _termino_es_medicamento_plausible(med):
                            logger.info(
                                "receta: '%s' no parece un medicamento (frase/pregunta) — no "
                                "busco en el catálogo", med,
                            )
                            continue
                        if getattr(runtime, "es_sal", False):
                            logger.info(
                                "receta: '%s' es solo la SAL del principio activo — se ignora "
                                "(sin aviso de no disponible)", med,
                            )
                            terminos_descartados.append(med)
                            continue
                        if getattr(runtime, "es_laboratorio", False):
                            logger.info(
                                "receta: '%s' es el LABORATORIO de los productos, no un "
                                "medicamento — se ignora (sin aviso de no disponible)",
                                med,
                            )
                            terminos_descartados.append(med)
                            continue
                        # FILTRAR POR LA DOSIS QUE PIDIÓ EL CLIENTE.
                        #
                        # SE FILTRA AL FINAL, NO SE BUSCA CON LA DOSIS. Medido: si el
                        # término lleva la dosis pegada, `_quitar_saludos` convierte el
                        # decimal en un espacio ('hidrocoticida 12.5 mg' → 'hidrocoticida
                        # 12 5 mg') y la cascada de typos YA NO ENCUENTRA el fármaco → 0
                        # productos. El typo debe resolverse con el nombre LIMPIO y la dosis
                        # aplicarse después, sobre los productos devueltos.
                        #
                        # POR QUÉ HACE FALTA EL FILTRO LOCAL: el motor del catálogo matchea
                        # por el fármaco e IGNORA el número, así que devuelve las
                        # concentraciones mezcladas (medido: 'carvedilol 6.25 mg' → 5 de
                        # 25 mg). El cliente escribió su dosis; hay que mostrarle solo esa.
                        dosis_pedida = (
                            dosis_por_term.get(med)
                            or _dosis_sin_unidad(med)
                            or _extraer_dosis(med)
                        )
                        aviso_dosis = ""
                        if dosis_pedida:
                            antes = len(prods)
                            # El aviso se calcula ANTES de filtrar, sobre la lista completa:
                            # necesita saber qué concentraciones HAY para poder decir
                            # "lo tengo en". Es el hermano del aviso de envase.
                            aviso_dosis = _aviso_dosis_agotada(prods, dosis_pedida)
                            prods = _filtrar_por_dosis(prods, dosis_pedida)
                            logger.info(
                                "receta: '%s' dosis %s → %d de %d productos%s",
                                med, dosis_pedida, len(prods), antes,
                                f' · aviso: {aviso_dosis}' if aviso_dosis else "",
                            )
                        # FILTRAR POR EL ENVASE (cuántas tabletas trae la caja).
                        # El motor del catálogo ignora los números igual que ignoraba la
                        # dosis: el cliente pidió "4 MG x 30 Tab" y recibía también el
                        # envase de 10. Mismo patrón que la dosis: se busca con el nombre
                        # LIMPIO y se filtra DESPUÉS sobre lo devuelto.
                        # ORDEN: primero el ENVASE, porque la dosis necesita saberlo para
                        # no confundirse con él (ver el guard de abajo).
                        envase_pedido = (
                            envase_por_term.get(med) or _envase_pedido_en_linea(med)
                        )
                        dosis_pedida = (
                            dosis_por_term.get(med)
                            or _dosis_sin_unidad(med)
                            or _extraer_dosis(med)
                        )
                        # UN NÚMERO IGUAL AL ENVASE NO ES UNA DOSIS.
                        # El término puede acabar con el tamaño de caja cuando el cliente
                        # lo escribió ('metformina de 500 x 30' → término 'metformina 30'):
                        # leer ese '30' como concentración filtraba los productos por el
                        # número 30 y devolvía las concentraciones mezcladas otra vez
                        # (medido: 'dosis 30 → 15 de 20', TODOS los envases de 30 con
                        # 500/850/1000/1 MG dentro). La dosis real —'500'— viene de la
                        # LÍNEA, vía `_dosis_antes_del_envase`.
                        if dosis_pedida and envase_pedido and dosis_pedida == envase_pedido:
                            dosis_pedida = ""
                        aviso_envase = ""
                        if envase_pedido:
                            antes_e = len(prods)
                            # El aviso se calcula ANTES de filtrar, sobre la lista completa:
                            # necesita saber qué envases HAY para poder decir "lo tengo en".
                            # El AVISO solo si el envase está en el término de ESTE grupo.
                            # En una receta leída de una foto, el "tabletas" del segundo
                            # renglón se colaba al primero y el cliente leía "No tengo
                            # AMOXICILINA 500 MG en tabletas, lo tengo en cápsulas" cuando
                            # nunca pidió tabletas (provider 33, 2026-11-27).
                            if envase_pedido in _normalizar_tildes(med.lower()):
                                aviso_envase = _aviso_envase_agotado(prods, envase_pedido)
                            else:
                                aviso_envase = ""
                            prods = _filtrar_por_envase(prods, envase_pedido)
                            logger.info(
                                "receta: '%s' envase %s → %d de %d productos%s",
                                med, envase_pedido, len(prods), antes_e,
                                f' · aviso: {aviso_envase}' if aviso_envase else "",
                            )
                        # EL TÍTULO LLEVA LA GRAFÍA DEL CATÁLOGO, no la que escribió el
                        # cliente. Si hubo corrección por typo ('hidrocoticida' →
                        # 'hidroclorotiazida'), encabezar con el typo repetiría el error en
                        # la respuesta y el cliente no sabría qué producto se le está
                        # ofreciendo. El encabezado identifica el grupo; debe ser el nombre
                        # con el que el producto existe.
                        # LA FORMA PEDIDA, EN EL TÍTULO. Si el cliente pidió "apiret en
                        # suspensión" y no hay suspensión, el aviso lo dice y el encabezado
                        # no puede seguir prometiéndola (misma regla que con la dosis).
                        aviso_forma_receta = getattr(runtime, "aviso_forma", "") or ""
                        # El aviso de FORMA se hereda de una búsqueda del LLM. Si el término
                        # de este grupo no menciona NINGUNA forma farmacéutica, el aviso no le
                        # pertenece: el cliente leyó "No tengo AMOXICILINA 500 MG en tabletas"
                        # cuando la receta decía cápsulas (provider 33, 2026-11-27).
                        if aviso_forma_receta and not _menciona_forma_farmaceutica(med):
                            logger.info(
                                "receta: '%s' no menciona ninguna forma — descarto el aviso de "
                                "forma heredado (%r)", med, aviso_forma_receta[:60],
                            )
                            aviso_forma_receta = ""
                        _base_titulo = runtime.corregido_a or med
                        # ── SUSTITUCIÓN POR PRINCIPIO ACTIVO ────────────────────────────
                        #
                        # «-Asaprol Tab 81mg» no está en el catálogo; el registro oficial
                        # resuelve ASAPROL → ácido acetilsalicílico y devuelve ASPIRINIL,
                        # CARDIPIRINA… Encabezar eso con «ACIDO» (la primera palabra del
                        # producto) o con «ASAPROL» a secas es igual de confuso: hay que
                        # decir que es una SUSTITUCIÓN (provider 36, 2026-12-12 13:37).
                        # La búsqueda ya decidió si estos productos son una sustitución por
                        # principio activo (y de QUÉ fármaco: no se hereda entre grupos).
                        _sustitucion_pa = getattr(runtime, "sustitucion_pa", "") or ""
                        if aviso_forma_receta:
                            _base_titulo = _termino_sin_forma(_base_titulo)
                        titulo = _base_titulo.upper()
                        # EL TÍTULO NO LLEVA NI LA PALABRA DE LA CAJA NI EL LABORATORIO.
                        # Caso real (conv 7, provider 05, 2026-10-27): la foto de
                        # 'Fexofenadina Clorhidrato CALOX' se leyó como
                        # 'Medicamento Fexofenadina Clorhidrato Calox' y el encabezado de la
                        # lista salió así, con 'MEDICAMENTO' delante y la marca detrás.
                        # 'Medicamento Genérico' es texto de la caja, y CALOX es el
                        # laboratorio: se comprueba contra los productos devueltos, que son
                        # los que confirman que ese token cierra los títulos (ver
                        # `_es_nombre_de_laboratorio`). Nunca se quita el fármaco.
                        if prods:
                            titulo = _titulo_de_lista(titulo, prods)
                            # Y si NINGÚN producto lleva el nombre pedido (el cliente
                            # escribió 'epirinolactona' y el catálogo tiene
                            # ESPIRONOLACTONA), el encabezado pasa a la marca real: el
                            # mensaje no puede encabezar con una palabra que no es la del
                            # producto. Misma regla que `_lista_con_aviso`.
                            titulo = _titulo_por_marcas(prods, titulo)
                            # Y si la CONCENTRACIÓN pedida no está, el encabezado la
                            # pierde: el mensaje avisa "no tengo de 20 mg" y a la vez
                            # encabezaba "RIVAROXABAN 20 MG" (foto del envase, provider 32,
                            # 2026-10-29). Misma regla que `_avisos_de_lista`.
                            if aviso_dosis and dosis_pedida:
                                titulo = _titulo_sin_dosis(titulo, dosis_pedida)
                        if _sustitucion_pa:
                            # El encabezado es lo que PIDIÓ el cliente y el aviso dice que es
                            # una sustitución por principio activo.
                            titulo = med.strip().upper()
                            avisos[titulo] = _sustitucion_pa
                        # EL AVISO DE LA BÚSQUEDA VA CON SU GRUPO. `_formatear_receta` lo
                        # recalcula sobre los productos YA filtrados por forma, así que se
                        # pierde el «ℹ️ También hay en suspensión» (que necesita la lista
                        # completa). Se inyecta el de la búsqueda.
                        if aviso_forma_receta and titulo.upper() not in avisos:
                            avisos[titulo.upper()] = aviso_forma_receta
                        # ── ¿PIDIÓ ALGO QUE NO TENGO? ────────────────────────────────────
                        #
                        # Va ANTES de agregar el grupo: si la palabra clave no está en
                        # ningún producto, el medicamento NO está y el grupo no debe
                        # listarse. «Aceite de ricino» mostraba tres aceites cualquiera
                        # (provider 36, Blanca Obando, 2026-12-13).
                        _term_ef = getattr(runtime, "corregido_a", None) or med
                        _ausente = _nucleo_ausente(_term_ef, prods) if prods else None
                        # Solo cuenta como «no lo tengo» una palabra de NOMBRE: una cifra
                        # («vitamina c 1000») no es una marca ausente, y marcarla como no
                        # disponible niega un producto que sí está.
                        if (
                            _ausente
                            and not re.search(r"\d", _ausente)
                            and len(_ausente) >= 4
                            and _normalizar_tildes(_ausente.lower()) not in _VARIANTES_DE_MARCA
                        ):
                            logger.info(
                                "receta: '%s' no está en NINGUNO de los %d productos — se "
                                "marca NO DISPONIBLE y no se listan otros",
                                _ausente, len(prods),
                            )
                            if _term_ef.strip().upper() not in no_disponibles:
                                no_disponibles.append(_term_ef.strip().upper())
                            continue
                        # ── ¿ESTA LISTA YA SE MOSTRÓ EN EL TURNO ANTERIOR? ─────────────
                        #
                        # El cliente pidió ACICLOVIR 200 mg/5 ml en suspensión; el catálogo
                        # solo tiene crema, polvo y ungüento, que es EXACTAMENTE lo que se le
                        # acababa de mostrar. La respuesta repetía la misma lista de cuatro
                        # productos con tres avisos encima (provider 36, 2026-12-14). Un
                        # humano no vuelve a pegar el mismo listado: dice «de ese no hay; lo
                        # que tengo es lo que ya te mostré».
                        # La comparación va por CLAVE DE PRODUCTO (nombre normalizado): lo
                        # que se persiste en la conversación no siempre trae `id`, y comparar
                        # ids con nombres nunca coincide.
                        _ids_prev = {
                            _clave_producto(p)
                            for p in (getattr(runtime, "opciones_previas_turno", None) or [])
                        }
                        _ids_grupo = {_clave_producto(p) for p in prods}
                        if prods and _ids_prev and _ids_grupo and _ids_grupo <= _ids_prev:
                            logger.info(
                                "receta: '%s' — los %d productos ya se mostraron en el "
                                "turno anterior; no se repite la lista", med, len(prods),
                            )
                            ya_mostrados.append(titulo.strip().upper() or med.strip().upper())
                            continue
                        # Si NINGÚN producto nombra lo que pidió (una marca que el catálogo
                        # no tiene, con otro fármaco en su lugar), se dice en el grupo en vez
                        # de dejar que el guard de encabezados borre la lista sin explicación.
                        if (
                            prods
                            and _term_ef.strip().upper() not in avisos
                            and not _termino_nombrado_en_productos(_term_ef, prods)
                        ):
                            avisos[_term_ef.strip().upper()] = (
                                f"ℹ️ No tengo {_term_ef.strip().upper()}; "
                                "por principio activo tengo:"
                            )
                        if prods:
                            # el 3.er elemento es el nombre que escribió el cliente:
                            # `_formatear_receta` lo usa para decir «de GESLUTIN los
                            # productos son los mismos» en vez de repetir la lista
                            grupos.append((titulo, prods, med))
                            # Los dos avisos van juntos si los dos aplican: la
                            # concentración pedida no está Y el envase tampoco.
                            # UN SOLO AVISO. Cuando falta la FORMA, el aviso de la DOSIS
                            # repite la misma negativa con otras palabras y el cliente lee
                            # tres «⚠️ No tengo …» seguidos:
                            #   ⚠️ No tengo ACICLOVIR 200 MG 5 ML 60 ML en suspensión.
                            #      Lo tengo en: crema, polvo, ungüento.
                            #   ⚠️ No tengo de 200 mg. Lo tengo en: 4.5 gr, 10 gr, 250 mg.
                            # (provider 36, 2026-12-14). La forma manda; la dosis solo se
                            # suma si no hay aviso de forma.
                            _avisos_titulo = " ".join(
                                a for a in (
                                    aviso_forma_receta,
                                    "" if aviso_forma_receta else aviso_dosis,
                                    aviso_envase,
                                ) if a
                            )
                            if _avisos_titulo:
                                avisos[titulo.strip().upper()] = _avisos_titulo
                            # ¿EL CLIENTE PIDIÓ AGREGARLO? ("le agregas 3 cajas de
                            # glymar de 4 MG"). Solo se añade si (a) lo pidió con un
                            # verbo de agregar, (b) dijo CUÁNTAS unidades y (c) hay UN
                            # ÚNICO candidato — si hay varios, no se adivina: se le
                            # ofrece la lista para que elija.
                            if _tambien_pide_agregar(user_text):
                                _cant = _cantidad_pedida(med)
                                if _cant and len(prods) == 1:
                                    agregables.append((titulo, prods[0], _cant))
                                elif _cant:
                                    logger.info(
                                        "receta: '%s' se pidió agregar x%d pero hay %d "
                                        "candidatos — no se adivina",
                                        med, _cant, len(prods),
                                    )
                        else:
                            logger.info("receta: %s no está en el catálogo", med)
                            no_disponibles.append(titulo)
                        # ¿ESTE GRUPO YA SE LO AGREGAMOS? Si el cliente dijo "quiero la
                        # opción 9" (de esta misma lista) y además pregunta el precio de
                        # otra cosa, no se le repite la lista entera que acaba de ver.
                        # El grupo ya se había añadido arriba: se quita.
                        if grupos and _grupo_ya_en_carrito(grupos[-1][1], runtime):
                            logger.info(
                                "receta: '%s' ya está en el carrito por elección de opción "
                                "— no se repite la lista", grupos[-1][0],
                            )
                            grupos.pop()

                            return None  # turno atendido
                    # ── NO HAY NADA NUEVO QUE MOSTRAR ────────────────────────────────
                    # El cliente pidió una presentación que no existe y lo único que hay
                    # es lo que ya vio: se le dice eso, sin volver a pegar la lista.
                    if not grupos and ya_mostrados:
                        # Sin duplicados: dos grupos del mismo fármaco («ACICLOVIR 200 mg» y
                        # «SUSPENSION») producían «No tengo ACICLOVIR, ACICLOVIR».
                        ya_mostrados = list(dict.fromkeys(ya_mostrados))
                        _raiz = _normalizar_tildes(
                            (_termino_sin_forma(ya_mostrados[0]) or ya_mostrados[0]).lower()
                        ).split()[0] if ya_mostrados else ""
                        _nombres_prev = [
                            str(p.get("producto") or p.get("nombre") or "").split(" X ")[0][:44]
                            for p in (getattr(runtime, "opciones_previas_turno", None) or [])
                            # Solo las presentaciones DEL MISMO fármaco: la lista anterior
                            # podía traer otro medicamento (MADECASSOL) y no viene al caso.
                            if not _raiz
                            or _raiz in _normalizar_tildes(
                                str(p.get("producto") or p.get("nombre") or "").lower()
                            )
                        ][:4]
                        _partes = [
                            a for a in avisos.values() if a
                        ] or [f"⚠️ No tengo {', '.join(ya_mostrados)} como lo pides."]
                        _cuerpo = " ".join(dict.fromkeys(_partes))
                        _cuerpo += (
                            f"\n\nDe {', '.join(ya_mostrados)} ya te mostré lo que "
                            "tengo"
                            + (f": {' · '.join(_nombres_prev)}" if _nombres_prev else "")
                            + ". ¿Te sirve alguna de esas presentaciones?"
                        )
                        if no_disponibles:
                            _cuerpo = (
                                "⚠️ No disponibles en el catálogo: "
                                + ", ".join(m.upper() for m in no_disponibles)
                                + "\n\n" + _cuerpo
                            )
                        logger.info(
                            "receta: sin novedades — se nombra lo ya mostrado en vez de "
                            "repetir la lista (%s)", ", ".join(ya_mostrados),
                        )
                        await _send(
                            ctx,
                            runtime._conv.id,
                            runtime._crm_conv_id,
                            _con_confirmacion_carrito(
                                _titulo_sin_dosis_negada(_cuerpo), runtime
                            ),
                        )
                        return None
                    if not grupos and not ya_mostrados and not no_disponibles and not sin_consultar:
                        # NI UN GRUPO, NI UN AVISO: el turno se quedaba MUDO. Pasó con
                        # «…cuánto cuestan, caricel» (provider 36, 2026-12-18 11:32): el
                        # término real no está en el catálogo y el cliente no recibió nada.
                        # Un humano dice que no lo tiene y pide el nombre de la caja.
                        _termino_mudo = ", ".join(
                            str(t).upper() for t in (medicamentos or []) if str(t).strip()
                        )
                        # Si el cliente YA escribió solo el nombre del producto («Blood Good»),
                        # volver a pedirle «¿me confirmas el nombre como aparece en la caja?» es
                        # un bucle: se le dice, sin más, que no está.
                        _cliente_dijo_el_nombre = bool(
                            (str(getattr(runtime, "texto_cliente", "") or "").strip())
                            and len(
                                re.findall(
                                    r"[A-Za-zÁÉÍÓÚÑáéíóúñ]{2,}",
                                    str(getattr(runtime, "texto_cliente", "") or ""),
                                )
                            ) <= 4
                        )
                        _aviso_mudo = _aviso_sin_el_producto(_termino_mudo, runtime)
                        logger.warning(
                            "receta: sin grupos y sin avisos — se responde que no está (%s)",
                            _termino_mudo or "sin término",
                        )
                        await _send(ctx, runtime._conv.id, runtime._crm_conv_id, _aviso_mudo)
                        return None
                    if grupos:
                        # Guardar la lista GLOBAL de opciones (en el MISMO orden
                        # que ve el cliente: medicamento por medicamento, cada
                        # uno ordenado por precio) para resolver "opción Z" en
                        # el siguiente turno.
                        opciones_global: list[dict[str, Any]] = []
                        # MISMA deduplicación que el texto: si la lista visible tiene
                        # 5 productos, «quiero la opción 6» no puede resolver a uno que
                        # el cliente nunca vio (antes se guardaban las 14 posiciones de
                        # los cuatro grupos repetidos).
                        _vistos_opciones: set[str] = set()
                        for _grupo in grupos:
                            for _p in sorted(
                                _grupo[1],
                                key=lambda p: (
                                    float(p["precio"])
                                    if isinstance(p.get("precio"), (int, float))
                                    else 0.0
                                ),
                            ):
                                _k = _clave_producto(_p)
                                if _k in _vistos_opciones:
                                    continue
                                _vistos_opciones.add(_k)
                                opciones_global.append(_p)
                        if opciones_global:
                            runtime.last_options = opciones_global
                            runtime.last_product = opciones_global[0]
                        # ---- AGREGAR LO QUE EL CLIENTE PIDIÓ Y DARLE EL RESUMEN ----
                        #
                        # Caso real (conv 2109, provider 19, 2026-10-17 03:37):
                        #     cliente: "Me puedes dar el resumen de esto y le agregas
                        #               3 cajas de glymar de 4 MG y 2 toallas securezza x 15"
                        # El cliente dio una ORDEN explícita ("le agregas") con cantidad y
                        # producto. Antes se le ofrecía la lista y tenía que volver a
                        # confirmar; y el resumen del carrito no salía en esa respuesta.
                        # Ahora se añaden (solo los que tienen UN único candidato y
                        # cantidad dicha por el cliente) y se responde con el resumen, que
                        # ya los incluye.
                        if agregables:
                            hechos: list[str] = []
                            for _tit, _prod, _cant in agregables:
                                args_add: dict[str, Any] = {
                                    "productId": _prod.get("productId"),
                                    "producto": _prod.get("producto") or "",
                                    "cantidad": _cant,
                                    "presentacion": _prod.get("presentacion") or "",
                                    "laboratorio": _prod.get("laboratorio") or "",
                                }
                                if _prod.get("precio") is not None:
                                    args_add["precioUsd"] = _prod["precio"]
                                if _prod.get("precioBs") is not None:
                                    args_add["precioBs"] = _prod["precioBs"]
                                await runtime.execute("agregar_al_carrito", args_add)
                                logger.info(
                                    "receta: el cliente lo pidió — agrego '%s' x%d",
                                    args_add["producto"], _cant,
                                )
                                hechos.append(f"- {_cant} de {args_add['producto']}")
                            result = await runtime.execute("ver_carrito", {})
                            if runtime.cart_summary_text:
                                receta_final = (
                                    "✅ Agregado al pedido:\n"
                                    + "\n".join(hechos)
                                    + "\n\n"
                                    + runtime.cart_summary_text
                                )
                                await _send(
                                    ctx,
                                    runtime._conv.id,
                                    runtime._crm_conv_id,
                                    _un_solo_aviso_de_falta(
                                        _grupos_con_el_encabezado_correcto(
                                            _con_confirmacion_carrito(
                                                _titulo_sin_dosis_negada(receta_final),
                                                runtime,
                                            )
                                        )
                                    ),
                                )
                        logger.info(
                            "receta: %d grupo(s) %s · no disponibles %s · ya mostrados %s",
                            len(grupos), [(g[0], len(g[1] or [])) for g in grupos],
                            no_disponibles, ya_mostrados,
                        )
                        receta_final = _formatear_receta(
                            grupos, no_disponibles, avisos,
                            sin_consultar=sin_consultar,
                            nota=(
                                NOTA_RECETA_FOTO
                                if "ESCRITA A MANO" in (user_text or "")
                                else None
                            ),
                        )
                        # La receta se envía DIRECTO desde aquí, así que no pasa por el
                        # post-proceso de `run_turn`: el encabezado se corrige aquí.
                        receta_final = _titulo_sin_dosis_negada(receta_final)
                        receta_final = _con_confirmacion_carrito(receta_final, runtime)
                        # La receta se envía DIRECTO: los avisos de «de X hay N
                        # presentaciones» tienen que pegarse aquí, porque no pasan por el
                        # post-proceso de `run_turn`.
                        receta_final = _con_aviso_de_equivalencias(receta_final, runtime)
                        receta_final = _sin_unicidad_contradicha(receta_final, runtime)
                        # Cada grupo, solo con los productos que nombran su encabezado: en una
                        # receta de varias vitaminas se colaban tres B12 bajo TIAMINA B1
                        # (provider 36, 2026-12-16) porque este camino no pasa por run_turn.
                        receta_final = _grupos_con_el_encabezado_correcto(receta_final)
                        receta_final = _solo_el_match_exacto(receta_final, runtime)
                        receta_final = _un_solo_aviso_de_falta(receta_final)
                        # También aquí, pero comparando el ENCABEZADO del grupo y no el título
                        # del producto: quien pide una marca recibe el genérico (Macrodantina →
                        # NITROFURANTOINA) y el filtro por producto vaciaba cuatro de cinco
                        # grupos. Lo que se corta es el grupo que nadie pidió (TOALLAS en una
                        # consulta por una cincha pélvica).
                        receta_final = _solo_los_grupos_pedidos(receta_final, runtime)
                        # El cierre va al final, también aquí: esta respuesta salió con el
                        # cierre en medio y «Lo tengo en: 50 mg.» pegado al ✅ (provider 36,
                        # 2026-12-17 17:44) porque la receta no pasa por `run_turn`.
                        receta_final = _sin_encabezado_huerfano(receta_final)
                        receta_final = _sin_sobrantes_huerfanos(receta_final)
                        receta_final = _sin_cierre_sin_lista(receta_final)
                        receta_final = _cierre_al_final(receta_final)
                        # GUARDAR LO QUE SE MOSTRÓ. La receta se envía directo y NO pasa por
                        # el final de `run_turn`, así que la lista no quedaba persistida: el
                        # turno siguiente no sabía qué se había mostrado y volvía a pegar el
                        # mismo listado (provider 36, ACICLOVIR, 2026-12-14).
                        try:
                            _mostrados: list[dict[str, Any]] = []
                            _claves_vistas: set[str] = set()
                            for _g in grupos:
                                for _p in _g[1] or []:
                                    _k = _clave_producto(_p)
                                    if _k in _claves_vistas:
                                        continue
                                    _claves_vistas.add(_k)
                                    _mostrados.append(_p)
                            if _mostrados:
                                await ctx.store.update_conversation(
                                    runtime._conv.id,
                                    last_options=_mostrados,
                                    last_term=runtime.last_term or "",
                                )
                        except Exception:  # noqa: BLE001 — no romper el envío
                            logger.warning(
                                "receta: no se pudieron guardar las opciones mostradas",
                                exc_info=True,
                            )
                        await _send(
                            ctx,
                            runtime._conv.id,
                            runtime._crm_conv_id,
                            receta_final,
                        )
                        return None  # turno atendido: no dejar que el LLM reescriba
                    if not no_disponibles and terminos_descartados:
                        # LA IMAGEN NO DEJÓ NINGÚN MEDICAMENTO QUE BUSCAR.
                        # O el OCR leyó solo la marca ('nombre del medicamento calox') o solo
                        # la sal ('clorhidrato'). Cotizar eso devuelve un catálogo al azar, así
                        # que lo honesto es pedir el nombre tal como está en la caja.
                        # Caso real (provider 32, 2026-10-27): la foto de una FEXOFENADINA
                        # CLORHIDRATO CALOX se respondió con 20 productos de la marca CALOX.
                        logger.info(
                            "receta: la imagen no dejó ningún medicamento buscable "
                            "(descartados: %s) — pido el nombre", terminos_descartados,
                        )
                        await _send(
                            ctx,
                            runtime._conv.id,
                            runtime._crm_conv_id,
                            "No consigo leer el nombre del medicamento en la imagen. 🙏\n"
                            "¿Me lo escribes como aparece en la caja? "
                            "(por ejemplo: FEXOFENADINA CLORHIDRATO 120 MG)",
                        )
                        return None  # turno atendido
                ocr_term = _extraer_termino_ocr(user_text)
                # Guardar el término del OCR para el turno SIGUIENTE: el cliente
                # suele preguntar después "¿el producto de la foto lo tienes?"
                # sin repetir el nombre, y buscar "foto" devuelve FOTORRETIN.
                if ocr_term:
                    runtime.last_ocr_term = ocr_term
                if (
                    ocr_term
                    and not runtime.catalog_retried
                    and (not runtime.consulted_catalog or not runtime.med_not_found)
                ):
                    runtime.catalog_retried = True
                    logger.info(
                        "backstop OCR: forzando buscar_medicamento('%s')", ocr_term,
                    )
                    result = await runtime.execute("buscar_medicamento", {"nombre": ocr_term})
                    messages.append(
                        {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "bkp_ocr",
                                    "type": "function",
                                    "function": {
                                        "name": "buscar_medicamento",
                                        "arguments": json.dumps(
                                            {"nombre": ocr_term}, ensure_ascii=False
                                        ),
                                    },
                                }
                            ],
                        }
                    )
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": "bkp_ocr",
                            "content": json.dumps(
                                result, ensure_ascii=False, default=str
                            ),
                        }
                    )
                    continue
                # Transcripción de nota de voz/audio: extraer el medicamento y
                # forzar la consulta (igual que el OCR, para que el LLM no
                # busque el marcador completo con ruido y niegue disponibilidad).
                trans_term = _extraer_termino_transcripcion(user_text)
                if (
                    trans_term
                    and not runtime.catalog_retried
                    and (not runtime.consulted_catalog or not runtime.med_not_found)
                ):
                    runtime.catalog_retried = True
                    logger.info(
                        "backstop transcripción: forzando buscar_medicamento('%s')",
                        trans_term,
                    )
                    result = await runtime.execute(
                        "buscar_medicamento", {"nombre": trans_term}
                    )
                    messages.append(
                        {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "bkp_voz",
                                    "type": "function",
                                    "function": {
                                        "name": "buscar_medicamento",
                                        "arguments": json.dumps(
                                            {"nombre": trans_term}, ensure_ascii=False
                                        ),
                                    },
                                }
                            ],
                        }
                    )
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": "bkp_voz",
                            "content": json.dumps(result, ensure_ascii=False),
                        }
                    )
                    continue
                # Búsqueda por texto del cliente (no OCR).
                term = None
                # Si es una nota de voz/audio, el término se extrae de la
                # TRANSCRIPCIÓN (entre comillas), NUNCA del marcador completo
                # del sistema ("Es una CONSULTA del lead: interpreta la
                # transcripción, extrae el/los medicamento(s)..."). Usar el
                # marcador completo como término devolvía 20 productos
                # irrelevantes (DOL, ALCOHOL, GOTAS DEL CARMEN...).
                trans_term_2 = _extraer_termino_transcripcion(user_text)
                if trans_term_2:
                    term = trans_term_2
                elif not _lead_esta_cerrando(_texto_cliente_sin_marcadores(user_text)):
                    # F15 — LA CAPA DE COMPRENSIÓN DECIDE ANTES DE BUSCAR.
                    # Antes esta decisión la tomaba `_parece_consulta_medicamento`
                    # (forma del texto): cualquier oración sin '?' de ≤4 palabras con
                    # una palabra larga pasaba, y el agente buscaba «ser indu» o «vivo
                    # ciudad bolivar» (13 consultas al catálogo y contaminación de
                    # `med_queries`). Ahora: camino rápido determinista y, en la duda,
                    # la capa (una llamada); si la capa no responde, se conserva la
                    # conducta anterior.
                    candidato = _extraer_termino_medicamento(user_text)
                    hace_falta = (not runtime.consulted_catalog) or (
                        runtime.med_not_found and not runtime.catalog_retried
                    )
                    if not hace_falta:
                        # El LLM ya consultó el catálogo este turno: no hay nada que
                        # decidir y no se gasta una llamada de la capa.
                        term = None
                    elif not bool(getattr(ctx.settings, "intent_layer", True)):
                        term = (
                            candidato
                            if candidato and _parece_consulta_medicamento(user_text)
                            else None
                        )
                    else:
                        # Estado conversacional compacto para la capa (revisión #5):
                        # últimos turnos + qué se mostró antes. Sin esto, la elipsis y
                        # el cambio de producto se juzgan a ciegas.
                        estado_partes = []
                        for m in messages[-3:-1]:
                            rol = m.get("role") or "?"
                            contenido = str(m.get("content") or "")[:220]
                            if contenido:
                                estado_partes.append(f"{rol}: {contenido}")
                        if runtime.last_term:
                            estado_partes.append(f"última búsqueda: {runtime.last_term}")
                        if runtime.last_options:
                            nombres = ", ".join(
                                str(p.get("nombre") or p.get("producto") or "?")
                                for p in runtime.last_options[:4]
                            )
                            estado_partes.append(f"última lista mostrada: {nombres}")
                        ent = await entender_intencion(
                            _texto_cliente_sin_marcadores(user_text) or user_text,
                            llm=ctx.llm,
                            settings=ctx.settings,
                            termino_candidato=candidato,
                            producto_previo=(runtime.last_product or {}).get("nombre")
                            or (runtime.last_product or {}).get("producto"),
                            estado="\n".join(estado_partes) or None,
                        )
                        # Auditoría: viaja con la búsqueda hasta `med_queries` y, además,
                        # se registra la DECISIÓN (también las que NO buscan: revisión #6).
                        runtime.intent_fuente = ent.fuente
                        runtime.intent_acto = ent.acto
                        runtime.intent_motivo = ent.motivo
                        runtime.intent_confianza = ent.confianza
                        runtime.intent_hay_consulta = ent.hay_consulta
                        runtime.intent_termino = ent.termino
                        await runtime.registrar_decision_intencion(candidato)
                        if ent.hay_consulta:
                            term = _el_termino_de_la_capa_respeta_al_cliente(
                                _texto_cliente_sin_marcadores(user_text) or user_text,
                                ent.termino,
                            ) or candidato
                            logger.info(
                                "capa de comprensión: acto=%s (%s) — SE BUSCA %r (confianza %.2f)",
                                ent.acto, ent.fuente, term, ent.confianza,
                            )
                        elif ent.hay_consulta is False:
                            term = None
                            logger.info(
                                "capa de comprensión: acto=%s (%s) — NO se busca "
                                "(el candidato era %r): %s",
                                ent.acto, ent.fuente, candidato, ent.motivo,
                            )
                        else:
                            # NO CONCLUYENTE = NO BUSCAR (fail-closed). Antes se reaplicaba
                            # el heurístico de forma, que era justo el que buscaba basura
                            # ('ser indu', 'vivo ciudad bolivar'): revisión externa,
                            # «fail-open, no fail-safe». Ante la duda, el agente aclara.
                            term = None
                            logger.info(
                                "capa de comprensión: NO concluyente (%s) — no se busca "
                                "(el candidato era %r); el turno aclara",
                                ent.motivo, candidato,
                            )
                # EL TÍTULO TIENE QUE SER EL FÁRMACO, NO LA FRASE. `_extraer_termino_medicamento`
                # quita verbos de consulta y relleno, pero NO el ruido del HABLA (muletillas,
                # coletillas) — eso solo lo hace `_limpiar_transcripcion`. Con una nota de voz
                # el término conservaba la frase y el ENCABEZADO de la respuesta era:
                #     EN QUÉ LA VENDA SOL? LA CAJA TRAE DOS
                # (caso real conv 2834). El cliente lee eso como el nombre del producto.
                # Se vuelve a pasar por el limpiador de audio para que quede 'venda'.
                if term and _texto_transcripcion_completo(user_text):
                    term_audio = _extraer_termino_medicamento(_limpiar_transcripcion(term))
                    if term_audio:
                        term = term_audio
                # El cliente REFERENCIA una imagen anterior ("el producto de la
                # foto lo tienes?") sin aportar un fármaco. Buscar con las
                # palabras de la pregunta devuelve basura por SUBSTRING: 'foto'
                # matchea 'FOTORRETIN' (oftálmico) y el agente responde "sí,
                # tengo el producto de la foto" mostrando ese oftálmico. Se usa
                # el término del OCR de la imagen que el cliente SÍ mandó.
                if _parece_referencia_sin_farmaco(user_text):
                    anterior = runtime.last_ocr_term or runtime.prev_last_ocr_term
                    if anterior:
                        logger.info(
                            "referencia a imagen: buscando con el OCR previo '%s' "
                            "(en vez de con las palabras de la pregunta)",
                            anterior,
                        )
                        term = anterior
                    else:
                        # Referencia a una imagen que no tenemos: no se busca
                        # con basura. El LLM responde honesto.
                        logger.info(
                            "referencia a imagen sin OCR previo: no se fuerza búsqueda",
                        )
                        term = None
                # Forzar búsqueda si:
                # 1. El LLM no consultó el catálogo (not consulted_catalog)
                # 2. O consultó pero no encontró nada (med_not_found) — quizás
                #    usó un término distinto al deterministicamente correcto.
                #    Re-consultar con el término extraído puede encontrar productos.
                # D-A3: UN SOLO intento de búsqueda forzada por término y turno.
                # Antes la condición dependía de `consulted_catalog`, que NUNCA pasa
                # a True si la puerta F15.1 no autoriza el término (capa off, fail-safe
                # o rechazo conclusivo): el backstop re-forzaba el mismo término cada
                # ronda hasta agotar → silencio. Con `catalog_retried` (que ya se pone
                # True al primer intento, igual que los backstops de OCR/voz) se sale
                # del bucle con la respuesta honesta que F15.1 prevé.
                if (
                    term
                    and not runtime.catalog_retried
                    and (not runtime.consulted_catalog or runtime.med_not_found)
                ):
                    # Nunca forzar la búsqueda con una frase que NO parece un
                    # medicamento (reclamos, garantías, saludos, "caja cada
                    # uno"): consultar el catálogo con basura devuelve
                    # productos irrelevantes que el backstop de contradicción
                    # le muestra al cliente (GORRO DE ENFERMERA ante un
                    # reclamo). Se deja que el LLM maneje el turno normal.
                    if not _termino_es_medicamento_plausible(term):
                        logger.info(
                            "backstop: término '%s' no parece medicamento — no fuerzo búsqueda",
                            term,
                        )
                        term = None
                    else:
                        runtime.catalog_retried = True
                        logger.info(
                            "backstop: forzando buscar_medicamento('%s') — consulted=%s med_not_found=%s",
                            term, runtime.consulted_catalog, runtime.med_not_found,
                        )
                        result = await runtime.execute("buscar_medicamento", {"nombre": term})
                        messages.append(
                            {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "bkp",
                                        "type": "function",
                                        "function": {
                                            "name": "buscar_medicamento",
                                            "arguments": json.dumps(
                                                {"nombre": term}, ensure_ascii=False
                                            ),
                                        },
                                    }
                                ],
                            }
                        )
                        messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": "bkp",
                                "content": json.dumps(
                                    result, ensure_ascii=False, default=str
                                ),
                            }
                        )
                        continue  # nueva ronda del LLM, ahora con datos del catálogo
            return reply.content  # turno de puro texto
        # content vacío con tool_calls es normal (turno solo-herramientas)
        # Pero si TODAS las tool-calls vienen con arguments vacíos ({}), es un
        # bucle degenerado del LLM: no avanzan y queman rondas en silencio.
        all_empty = reply.tool_calls and all(not tc.arguments for tc in reply.tool_calls)
        if all_empty:
            empty_rounds += 1
            if empty_rounds >= 3:
                logger.warning(
                    "turno: %d rondas seguidas con tool-calls sin arguments — corto con respaldo",
                    empty_rounds,
                )
                # D-A1: _fallback_farmacia es `async def`; sin `await` se devolvía
                # la coroutine como texto y el turno reventaba en los guards
                # (TypeError) → silencio. Con await (vía _respaldo_sin_texto, que
                # además es resiliente a fallos de catálogo) se envía el respaldo.
                return await _respaldo_sin_texto(user_text, runtime, ctx, farmacia)
        else:
            empty_rounds = 0
        # D-A4: la MISMA llamada (herramienta + argumentos normalizados) repetida
        # ≥3 veces seguidas es un bucle degenerado aunque los argumentos NO estén
        # vacíos (el contador `empty_rounds` solo cubre `{}`): quema rondas y cae
        # en el silencio del final. Una secuencia de búsquedas DISTINTAS no es un
        # bucle (firmas distintas → el contador se reinicia) y no se corta.
        firma_ronda = tuple(
            (tc.name, json.dumps(tc.arguments, ensure_ascii=False, sort_keys=True))
            for tc in reply.tool_calls
        )
        if firma_ronda and firma_ronda == firma_previa:
            rondas_repetidas += 1
        else:
            rondas_repetidas = 1
            firma_previa = firma_ronda
        if rondas_repetidas >= 3:
            logger.warning(
                "turno: %d rondas idénticas de tool-calls (%s) — corto con respaldo",
                rondas_repetidas, firma_ronda[0][0] if firma_ronda else "?",
            )
            return await _respaldo_sin_texto(user_text, runtime, ctx, farmacia)
        messages.append(
            {
                "role": "assistant",
                "content": reply.content,
                "tool_calls": [
                    {
                        "id": tc.id,
                        "type": "function",
                        "function": {
                            "name": tc.name,
                            "arguments": json.dumps(tc.arguments, ensure_ascii=False),
                        },
                    }
                    for tc in reply.tool_calls
                ],
            }
        )
        for tc in reply.tool_calls:
            # GUARD DEL PASO DE ENTREGA: no se puede mostrar el RESUMEN sin haber
            # preguntado antes cómo quiere recibir el pedido. Igual que el guard de
            # finalizar, va en el DESPACHO de tools porque el modelo puede llamar
            # ver_carrito por su cuenta y saltarse la pregunta — que es exactamente
            # lo que hace cuando el cliente dice "no" (medido: el modelo responde
            # "Perfecto, cuando estés listo puedo ayudarte a finalizar" sin tool, o
            # llama finalizar_pedido/ver_carrito directamente).
            #
            # Se intercepta antes de ejecutar: se envía el menú 1/2 y el turno
            # termina ahí. El resumen se mostrará en el turno siguiente, ya con el
            # método elegido (y la dirección si es delivery).
            if (
                farmacia
                and tc.name == "ver_carrito"
                and runtime._conv.delivery_method is None
                and not runtime._conv.delivery_pending
                and not runtime.delivery_pregunta_enviada
            ):
                items_e = await ctx.store.cart_items(
                    runtime._conv.id, session_hours=ctx.settings.cart_session_hours
                )
                if items_e:
                    _faltan_e = await _faltan_medicamentos_anunciados(ctx, runtime, messages)
                    if _faltan_e:
                        logger.info(
                            "guard entrega: el cliente anunció %d medicamento(s) y faltan %s "
                            "— no pregunto entrega todavía",
                            len(_faltan_e) + len(items_e), _faltan_e,
                        )
                        _total_e2 = await _bloque_total_del_carrito(ctx, runtime)
                        await _send(
                            ctx, runtime._conv.id, runtime._crm_conv_id,
                            (_total_e2 + "\n\n" if _total_e2 else "")
                            + "Antes de cerrar: me pediste "
                            + ", ".join(_faltan_e)
                            + ". ¿Te los busco para agregarlos al pedido?",
                        )
                        return None
                    logger.info(
                        "guard entrega: el LLM iba a mostrar el resumen sin preguntar "
                        "la entrega (%d producto(s)) — pregunto delivery/retiro",
                        len(items_e),
                    )
                    await _preguntar_metodo_entrega(ctx, runtime)
                    return None
            # GUARD: NO SE PUEDE FINALIZAR SIN HABER MOSTRADO EL RESUMEN.
            #
            # El cliente debe ver nombre, cajas y subtotal de cada medicamento ANTES
            # de que el pedido quede registrado. Si el LLM llama finalizar_pedido de
            # una vez, el cliente recibe solo "Tu pedido ha sido registrado. Total:
            # $1.80" — sin detalle — y el pedido ya se cerró (cart_clear), así que el
            # resumen es IMPOSIBLE de recuperar después.
            #
            # Caso real (provider 05, 2026-10): el agente preguntó "¿Deseas buscar otro
            # medicamento? (SI/NO)", el cliente dijo "No" y el LLM llamó
            # finalizar_pedido directamente (medido 5/5 con el modelo real). El
            # backstop que fuerza el resumen vive en el bloque `if not reply.tool_calls`,
            # así que NUNCA se evaluó: el modelo llamó una tool y se saltó todos los
            # backstops. El cliente vio su pedido registrado sin ver qué compró.
            #
            # Se sustituye la llamada por el resumen y se le da otra ronda al LLM para
            # que lo presente; el cliente confirma en el turno siguiente y ahí sí
            # finaliza (con `cart_summary_shown` ya activo).
            if (
                farmacia
                and tc.name == "finalizar_pedido"
                and not runtime.summary_forced
                and (
                    not runtime._conv.cart_summary_shown
                    or runtime._conv.delivery_method is None
                )
            ):
                items_cart = await ctx.store.cart_items(
                    runtime._conv.id, session_hours=ctx.settings.cart_session_hours
                )
                # Solo se exige el resumen si HAY algo que resumir: sin carrito,
                # finalizar_pedido devuelve 'carrito_vacio' y no hay nada que mostrar.
                if items_cart:
                    # Si el cliente aún no eligió CÓMO recibirlo, primero el paso de
                    # entrega. Un pedido sin método de entrega deja al humano sin saber
                    # si despachar o preparar para retiro.
                    if runtime._conv.delivery_method is None:
                        _faltan_f = await _faltan_medicamentos_anunciados(ctx, runtime, messages)
                        if _faltan_f:
                            logger.info(
                                "guard finalizar: faltan medicamentos anunciados %s — "
                                "no cierro", _faltan_f,
                            )
                            _total_f = await _bloque_total_del_carrito(ctx, runtime)
                            await _send(
                                ctx, runtime._conv.id, runtime._crm_conv_id,
                                (_total_f + "\n\n" if _total_f else "")
                                + "Antes de cerrar: me pediste "
                                + ", ".join(_faltan_f)
                                + ". ¿Te los busco para agregarlos al pedido?",
                            )
                            return None
                        logger.info(
                            "guard finalizar: sin método de entrega — pregunto "
                            "delivery/retiro antes de cerrar"
                        )
                        await _preguntar_metodo_entrega(ctx, runtime)
                        return None
                    runtime.summary_forced = True
                    logger.info(
                        "guard finalizar: el LLM quiso finalizar sin mostrar el resumen "
                        "(%d producto(s)) — fuerzo ver_carrito antes de cerrar",
                        len(items_cart),
                    )
                    result = await runtime.execute("ver_carrito", {})
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc.id,
                            "content": json.dumps(result, ensure_ascii=False, default=str),
                        }
                    )
                    continue
            result = await runtime.execute(tc.name, tc.arguments)
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": tc.id,
                    "content": json.dumps(result, ensure_ascii=False, default=str),
                }
            )
    # Si el cliente describía un producto sin nombrarlo, el silencio es lo peor que puede
    # pasar: se manda la pregunta canónica.
    if getattr(runtime, "pide_recomendacion", False):
        logger.warning(
            "turno: demasiadas rondas y el cliente describía el producto sin nombrarlo — "
            "se manda la pregunta canónica en vez de silencio"
        )
        return PREGUNTA_RECOMENDACION
    # D-A2: agotar MAX_TOOL_ROUNDS con llamadas válidas pero sin texto NO puede
    # dejar al cliente en silencio. Respaldo determinista con lo que YA se obtuvo
    # del catálogo en el turno (sin inventar precio/stock/disponibilidad).
    logger.warning("turno: demasiadas rondas de herramientas — respaldo determinista en vez de silencio")
    return await _respaldo_sin_texto(user_text, runtime, ctx, farmacia)

SEND_ATTEMPTS = 4  # backoff 1 s, 2 s, 4 s entre intentos (~7 s en el turno)
# Códigos 409 del CRM que NO son transitorios: la instancia de la farmacia no
# puede enviar (token inválido tras recrear la instancia, o número desconectado).
# Reintentar o encolar en pending_send no arregla nada: el mensaje se queda
# girando 24 h y el cliente, esperando. Se deriva a un humano.
SEND_FATAL_CODES = frozenset({"reconnect_required", "not_connected"})


async def _send(ctx: AppContext, conv_id: int, crm_conv_id: str, text: str) -> bool:
    """Envía vía el CRM. Si el turno agota sus reintentos, la respuesta NO se
    descarta: se encola en pending_send y el SenderWorker la reintenta con
    backoff hasta entregar o agotar 24 h (incidente 2026-08-03).

    WhatsApp no acepta mensajes de más de 4096 caracteres (el CRM responde
    422 y la respuesta se perdería — incidente receta de 8 medicamentos,
    4831 chars). Se divide en partes por línea vacía (párrafos) SIN cortar
    opciones de la lista por la mitad; cada parte ≤ WA_MAX_CHARS.
    """
    partes = _partir_mensaje_largo(a_formato_whatsapp(text), WA_MAX_CHARS)
    # Sella el texto para el guard ANTI-REPETICIÓN del próximo turno. Solo respuestas
    # sustantivas: los avisos cortos («⚠️ No tengo X.») se repiten a propósito.
    if len(text.strip()) > 40:
        try:
            await ctx.store.update_conversation(
                conv_id, last_reply_text=_normalizar_para_comparar(text)
            )
        except Exception:
            logger.debug("no pude sellar last_reply_text", exc_info=True)
    # Modo laboratorio (endpoint /api/chat): captura las respuestas en el
    # outbox en vez de enviarlas por WhatsApp. No reenvía, no encola
    # pending_send, no toca la ventana ni la API.
    if ctx.lab_outbox is not None:
        ctx.lab_outbox.extend(partes)
        return True
    ok_todas = True
    for i, parte in enumerate(partes):
        enviado = False
        for attempt in range(SEND_ATTEMPTS):
            try:
                await ctx.crm.send_message(crm_conv_id, parte)
                enviado = True
                break
            except CrmConflict as exc:
                # ai_paused / window_closed: silencio respetuoso, sin reintento.
                if exc.code in SEND_FATAL_CODES:
                    logger.error(
                        "envío imposible (%s): la instancia de esta farmacia no puede "
                        "enviar — handoff a humano, sin reintentos",
                        exc.code,
                    )
                    try:
                        await ctx.crm.post_handoff(crm_conv_id, "error")
                    except Exception:
                        logger.warning(
                            "no pude registrar el handoff tras envío imposible",
                            exc_info=True,
                        )
                    return False
                logger.info("envío bloqueado por el CRM (%s) — silencio", exc.code)
                return False
            except CrmError as exc:
                logger.warning(
                    "envío falló (parte %d/%d, intento %d): %s",
                    i + 1, len(partes), attempt + 1, exc,
                )
                if attempt < SEND_ATTEMPTS - 1:
                    await asyncio.sleep(2.0**attempt)
        if not enviado:
            ok_todas = False
            pending_id = await ctx.store.enqueue_pending_send(conv_id, crm_conv_id, parte)
            logger.error(
                "envío agotó reintentos — parte %d/%d encolada como pending_send %d",
                i + 1, len(partes), pending_id,
            )
    return ok_todas


async def _safe_handoff(ctx: AppContext, crm_conv_id: str, reason: str) -> None:
    try:
        await ctx.crm.post_handoff(crm_conv_id, reason)
        logger.info("handoff registrado en el CRM (reason=%s)", reason)
    except CrmError as exc:
        logger.error("no pude registrar el handoff (%s): %s", reason, exc)


# ------------------------------------------------------------- backstop ---
# Anti-alucinación (farmacia): detecta cuándo el cliente pregunta por un
# medicamento para que, si el LLM responde SIN consultar el catálogo, forcemos
# la consulta y el modelo conteste con datos reales, nunca inventados.

_VERBOS_MEDICAMENTO = re.compile(
    # VERBOS DE PASE A HUMANO: pedir el pase no es pedir un medicamento. Sin esto,
    # "Puedes por favor pasarlo al equipo" buscaba 'pasarlo' en el catálogo.
    r"\b(pasar|pasarlo|pasarla|pasarlos|pasarlas|pasame|pásame|paseme|páseme|pasa|"
    r"pasen|transferir|transferirlo|derivar|derivarlo|derivalo|derivelo|escalar|"
    r"escalalo|escalelo|atender|"
    r"atiendelo|atiéndelo|tienen|tenéis|hay|consigo|me dan|me consigues|tienes|busco|buscando|"
    r"buscar|buscas|necesito|quisiera|quiero|quería|queremos|saber|"
    r"venden|vendes|disponible|disponibles|disponen|disponemos|cuesta|cuestan|precio|"
    r"pueden conseguir|traen|consigues|conseguir|tengo|tiene|hay|mande|"
    r"dime|digan|preguntar|pregunto|estaba|estaban|estuve|andaba)\b",
    re.IGNORECASE,
)

# Palabras de relleno (saludos, cortesía, muletillas) que NUNCA son un
# medicamento. Impide que el backstop busque "hola" o "buenas".
# VOCATIVO / CARIÑO: el cliente saluda y llama al agente "mi amor", "corazón", "cariño".
# Caso real (provider 32, 2026-10-29): "Buenas tardes!! Mi amor que precio tiene la
# nitrofurantoina de 50mg y la vitamina C" → el agente buscó 'AMOR NITROFURANTOINA 50MG',
# avisó "No tengo NITROFURANTOINA. De AMOR 50MG hay esto" y cotizó TE AMO PRESERV. 3PCS.
VOCATIVOS_T = {
    "amor", "cariño", "carino", "corazon", "corazón", "bebe", "bebé", "preciosa",
    "precioso", "linda", "lindo", "hermosa", "hermoso", "bonita", "bonito",
    "principe", "príncipe", "reina", "rey", "amiga", "amigo", "senora", "señora",
    "senor", "señor", "doctor", "doctora", "licenciada", "licenciado", "jefe", "jefa",
    "vecina", "vecino", "pana", "panita", "compatriota",
}
# INTENCIÓN DE COMPRA: no es un medicamento.
INTENCION_COMPRA_T = {
    "quiero", "queria", "quería", "quisiera", "querer", "querría", "querria",
    "deseo", "deseamos", "llevo", "llevare", "llevaré", "llevaria", "llevaría",
    "apartame", "apártame", "separame", "sepárame", "encargame", "encárgame",
}
# REFERENCIA A LA LISTA ANTERIOR: 'de la opción 9', 'la número 3'.
REFERENCIA_LISTA_T = {
    "opcion", "opción", "opciones", "opcioncita", "numerito",
}

# «¿PODRÍAS MOSTRARME MÁS OPCIONES?»: es una PETICIÓN sobre la respuesta anterior,
# no un medicamento. Sin esto, el troceador tomaba el verbo como nombre de producto y
# el guard de «otro fármaco» negaba algo que el cliente nunca pidió.
# Caso real (conv de ácido valproico, 2026-11-23 09:33):
#     cliente: «podrias mostrame mas opciones por favor»
#     agente : «⚠️ No tengo MOSTRAME. No te ofrezco otro medicamento parecido…»
# 'opciones' ya estaba en REFERENCIA_LISTA_T; faltaban los verbos de mostrar y los
# cuantificadores de variedad, que son los que quedaban como término de búsqueda
# ('mostrame', 'muestrame', 'otras', 'alternativas').
PETICION_OPCIONES_T = {
    "mostrar", "mostrarme", "mostrame", "muestrame", "muéstrame", "mostrarte",
    "muestre", "muestren", "muestrenme", "muestrame", "muestrame", "muestras",
    "mostrarles", "ensename", "enséñame", "ensenarme", "verlas", "verlos",
    "otras", "otros", "otra", "otro",
    "alternativas", "alternativa", "adicionales", "adicional",
    "distintas", "distintos", "diferentes", "variedades", "variedad",
    "presentaciones", "presentacion", "versiones",
}

# «¿SOLO LO TIENES POR SEPARADO?» — es una PREGUNTA sobre la respuesta anterior, no un
# producto. Caso real (provider 32, 2026-10-29): tras cotizar la caja de FIN-AL-GRIP FORTE
# como si fueran cuatro medicamentos, el cliente preguntó "No entendí?? Solo lo tienes por
# separado?" y el agente contestó "⚠️ No disponibles en el catálogo: SEPARADO" con un
# ENTERUNI al lado.
POR_SEPARADO_T = {
    "separado", "separada", "separados", "separadas", "suelto", "suelta", "sueltos",
    "sueltas", "individual", "individuales", "independiente", "independientes", "aparte",
}

# «NO ENTENDÍ» — el cliente pide una ACLARACIÓN, no un medicamento. Sin esto, "No entendí??
# Solo lo tienes por separado?" se buscaba como 'ENTENDI SEPARADO' (provider 32, 2026-10-29).
COMPRENSION_T = {
    "entendi", "entiendo", "entender", "entendido", "entendiste", "entendieron",
    "comprendi", "comprendo", "comprender", "comprendido", "comprende",
    "repite", "repites", "repetir", "repitas", "reitero", "reiteras",
    "explicame", "explicar", "explicas", "explicacion", "aclarame", "aclarar", "aclaracion",
    "confundi", "confundido", "confundida", "duda", "dudas",
}

# FELICITACIONES / DESPEDIDA DE BUENAS NOCHES: "Feliz noche, ¿el precio de la buscapina?"
# no es un medicamento llamado "FELIZ NOCHE BUSCAPINA" (provider 32, 2026-10-29).
FELICITACION_T = {
    "feliz", "felicidad", "felices", "abrazo", "abrazos", "beso", "besitos", "besos",
    "bendiciones", "bendicion", "próspero", "prospero", "prospera", "éxito", "exito",
    "exitos", "excelente", "excelentes", "lindas", "hermosos", "bonita", "bonito",
}

# SALUDOS DE TIEMPO EN SINGULAR: "buenas noches" ya estaba, el 'noche' suelto y
# 'feliz noche' no. Son la misma muletilla (provider 32, 2026-10-29).
SALUDO_TIEMPO_T = {
    "noche", "tarde", "dia", "día", "manana", "mañana", "madrugada",
    "nochecita", "medio dia", "medio dia",
}

# BENDICIONES_T AL SALUDAR: "Hola buen día, Dios le bendiga" no es una línea de productos
# (provider 32, 2026-10-30: el agente cotizó COLLAR DIOS / COLLAR PERLA FE CORAZON DIOS
# para una receta de 5 medicamentos que venía en la foto).
BENDICIONES_T = {
    "dios", "diosito", "bendiga", "bendice", "bendecir", "bendecida", "bendecido",
    "bendecidos", "jesus", "jesús", "cristo", "virgen", "amen", "amén", "salmo",
    "oracion", "oración", "bendicion", "bendiciones",
}

# «ME DAN EL PRESUPUESTO DE ESTOS MEDICAMENTOS»: el verbo de la petición y el
# demostrativo no son el nombre de nada. Sin esto quedaba 'dad estos' como término
# (provider 32, 2026-10-30).
DEMOSTRATIVOS_T = {
    "dad", "dan", "dame", "danos", "da", "den", "denme", "deme", "darme", "darnos",
    "estos", "estas", "este", "esta", "esto", "esos", "esas", "eso", "aquel",
    "aquellos", "aquellas", "aquella", "dichos", "dichas", "mencionados",
    "mencionadas", "indicados", "indicadas", "referidos", "referidas", "antelacion",
    "antelación", "sus", "mis",
}

# PETICIÓN DE ENVÍO: "quiero que me lo envíen" no es el nombre de un medicamento. Sin esto,
# el término quedaba en 'envien' y el agente buscaba en el catálogo (provider 19, 2026-10-31).
ENVIO_T = {
    "envio", "envios", "enviar", "enviarlo", "enviarla", "envien", "envienme", "enviame",
    "envian", "envias", "envia", "envie", "mandar", "mandarlo", "mandarla", "manden",
    "mandenme", "mandame", "mandan", "mandas", "manda", "despacho", "despachar",
    "despachenme", "motorizado", "delivery", "domicilio",
}

_FILLER = {
    "hola", "buenas", "buen", "buenos", "buena", "dia", "dias", "tardes",
    "noches", "gracias", "por", "favor", "quisiera", "podria", "puede",
    # FRASE DE CONSULTA: el cliente ANUNCIA la lista antes de enumerarla
    # ("por favor me podrías cotizar los siguientes medicamentos. Glimepiride...,
    # candesatan..., ..."). Sin filtrarlas, esa frase se buscaba como si fuera UN
    # medicamento y el cliente veía "⚠️ No disponibles: COTIZAR SIGUIENTES MEDICAMENTOS".
    # MEDIDO en los 7 providers activos: 0 productos reales. Los 4 aciertos de 'cotizar'
    # en el 27 eran CORTA UÑA/CORTAUÑA y los 3 de 'presupuesto' en el 28 eran
    # PRESTOBARBA: falsos positivos del matcher difuso, o sea el bug que se quiere evitar.
    "cotizar", "cotizame", "cotizacion", "cotizaciones", "cotizarlos",
    # Vocativo, intención de compra y referencia a la lista (gemelos de tools).
    *VOCATIVOS_T, *INTENCION_COMPRA_T, *REFERENCIA_LISTA_T,
    *PETICION_OPCIONES_T,
    *POR_SEPARADO_T,
    *COMPRENSION_T,
    *FELICITACION_T,
    *SALUDO_TIEMPO_T,
    *BENDICIONES_T,
    *DEMOSTRATIVOS_T,
    *ENVIO_T,
    "agregame", "agrégame", "agrega", "agregas", "agregar", "agregale", "añademe",
    "anademe", "añade", "anade", "añadir", "ponme", "meteme", "sumame", "súmame",
    "incluyeme", "adiciona", "apuntame", "apúntame",
    "pedido", "pedidos",
    "siguiente", "siguientes", "medicamento", "medicamentos", "presupuesto",
    # RÓTULOS DEL CAMPO: el OCR devuelve '**Nombre del medicamento:** Fexofenadina
    # Clorhidrato CALOX' y el término quedaba 'nombre del fexofenadina clorhidrato calox'.
    # Con solo la marca ('nombre del medicamento calox') el término era 'nombre del calox' y
    # el detector de laboratorio no lo reconocía (veía tres palabras). Son TRES listas
    # duplicadas: aquí, en tools._PALABRAS_FUNCIONALES y en relevancia._FUNCIONALES — hay
    # que tocar las tres. Caso real provider 32, 2026-10-27.
    "nombre", "nombres", "rotulo", "etiqueta", "descripcion", "presentacion",
    # ACCESORIOS Y CONSUMIBLES DE UN EQUIPO, NO MEDICAMENTOS. Caso real (provider 32,
    # 2026-10-27): "¿el Glucómetro HLM-78 viene con las plaquitas, el lápiz y la pulla o
    # solo el aparato?" → el troceador sacó ['lapiz', 'pulla aparato'] y el cliente recibió
    # 20 LÁPICES de cejas y labiales, más "no disponibles: PULLA APARATO". Ninguna de estas
    # palabras identifica un fármaco por sí sola.
    # OJO: 'tiras' y 'lancetas' NO van aquí — se venden sueltas y son productos reales.
    "lapiz", "lapices", "lapicero", "lapiceros", "pulla", "pullas",
    # 'tratamiento' no es un producto: el catálogo está lleno de TRATAMIENTO CAPILAR.
    "tratamiento", "tratamientos", "tratamientos capilares",
    # CANTIDADES: 'las tres', 'los dos', 'quiero tres'. NO son medicamentos y el matcher
    # difuso los apoya en cualquier cosa (caso real: 'tres' → LITTLE TREES → 15
    # ambientadores cotizados como medicamentos, provider 32).
    "uno", "una", "unos", "unas", "dos", "tres", "cuatro", "cinco", "seis", "siete",
    "ocho", "nueve", "diez", "once", "doce", "quince", "veinte", "ambos", "ambas",
    "par", "pares", "trio", "docena", "mitad", "todas", "todos",
    # "TIENEN A LA VENTA …" es la forma más común de preguntar si vendes algo: 'venta'
    # no forma parte del nombre y descoloca al matcher (provider 32, 2026-10-29:
    # 'venta aceite oregano' devolvía 5 productos de otra cosa).
    "venta", "ventas", "vende", "vendes", "vendia", "vendían",
    # 'todo pediátrico' del final de una lista no es parte del nombre del último
    # medicamento (encabezado real: "CEFIXIMA SUSP TODO PEDIATRICO"), y 'todo' por sí solo
    # es lo que metía DESODORANTE DOVE en una consulta conversacional.
    "todo", "toda",
    # EL EQUIPO / EL PERSONAL: pedir el pase no nombra un producto ("transferir a un
    # asesor" dejaba 'asesor' como término de búsqueda).
    "asesor", "asesora", "supervisor", "encargado", "encargada", "staff",
    # ADVERBIOS/CUANTIFICADORES del habla: 'gracias, muy amable' dejaba el término 'muy'
    # y el matcher difuso lo apoyaba en cualquier cosa.
    "muy", "tan", "bastante", "demasiado", "algo", "mucho", "mucha", "muchos", "muchas",
    "poco", "poca", "pocos", "pocas", "tambien", "también", "solo", "solamente",
    # FOTO/IMAGEN: pedir una foto no es pedir un producto. Buscar 'fotos' en el catálogo
    # devolvía cualquier cosa (caso real provider 32: "Me puede enviar unas fotos" →
    # "Actualmente no tenemos linternas"). Hay guard propio (`_pide_foto`).
    "foto", "fotos", "fotografia", "fotografias", "imagen", "imagenes", "selfie",
    "plaquita", "plaquitas", "tirita", "tiritas",
    "aparato", "aparatos", "equipo", "maquina", "maquinita",
    "estuche", "maletin", "cargador", "cable", "bateria", "baterias",
    "adaptador", "funda", "repuesto", "repuestos",

    # 'resumen' NO es un medicamento. En "dame el resumen de esto y le agregas 3 cajas
    # de glymar" el troceador lo tomaba como un producto más y el cliente leía
    # "⚠️ No disponibles en el catálogo: RESUMEN".
    "resumen", "resumenes", "resúmenes",
    # 'costo'/'porf' NO son medicamentos. Caso real (conv 2109, provider 19):
    # "tiene disponible crema dental sensodyne y que costo porf" → el troceador partía ahí y
    # cotizaba "COSTO PORF" con AMPICILINA 1GR (POR 1 AMPOLLA) y ANTILAX (POR 10 TABLETAS):
    # 'porf' (por favor) casa con el "POR" de los nombres. Y 'costo' daba 0 productos, o sea
    # tampoco es un medicamento. MEDIDO: 'costo' → 0; 'porf' → 2 (ambos por el "POR").
    "porf", "porfa", "porfavor", "porfis", "favorcito",
    "costo", "costos", "costar", "costaria", "costarían", "costaban",
    # ENVASE NO ES EL MEDICAMENTO. "quiero una caja de eszoz" se convertía en el
    # término 'caja eszoz' y el cliente leía
    #     ⚠️ No disponibles en el catálogo: CAJA ESZOZ
    # — el envase presentado como si fuera el nombre del fármaco. Caso real (conv 7,
    # provider 05): "quiero una caja de eszoz, leprit, bumetin, evigax 125 mg, milax
    # 120 gr, bargonil 10 gr". `_PALABRAS_FUNCIONALES` de tools.py YA tenía 'caja' y
    # 'cajas'; esta lista es su gemela y no las tenía, así que el camino de
    # `_extraer_termino_medicamento` (que mira ESTA) las dejaba pasar.
    # Ojo: la cantidad y el envase se siguen leyendo del texto CRUDO en
    # `_pedido_de_envase` (que no usa `_FILLER`), así que quitarlas aquí no pierde
    # ni "3 cajas" ni el filtro de envase.
    "caja", "cajas", "cajita", "cajitas", "blister", "blisters",
    "frasco", "frascos", "pomo", "pomos", "paquete", "paquetes",
    "me", "le", "la", "de", "el", "los", "las", "para", "que", "con",
    "una", "un", "en", "y", "o", "a", "si", "no", "como", "cuanto", "es",
    "son", "tiene", "tienen", "hay", "está", "estan", "disponible",
    "disponibles", "precio", "cuesta", "cuestan", "venden", "necesito",
    # Formas del verbo PODER y otras conjugaciones que faltaban: la lista tenía
    # 'puede'/'pueden'/'podrias' pero NO 'puedes', así que encabezaba la respuesta.
    # Caso real (provider 27): "Buenas tardes, puedes darme precio de las gotas
    # oftalmicas Clarasol." → el título salía con el verbo delante.
    "puedes", "podrian", "podríamos", "podriamos", "se podra", "se podría",
    "tienes", "tiene", "tienen", "tengo", "quisieras", "quieres", "quiere",
    "quisiera", "necesitas", "necesita", "buscas", "busca", "buscamos",
    "busco", "buscando", "buscar", "buscas", "quiero", "quisiera", "consigo",
    "pueden", "consigues", "conseguir", "tengo", "tambien", "algo", "otro",
    "otra", "mas", "más", "cual", "cuales", "donde", "cuando", "quien",
    "esto", "este", "esta", "eso", "esa", "aquello", "estoy", "soy",
    "nada", "nadie", "solo", "solamente", "también", "ahi", "aqui",
    # Cortesía, negación y despedida. NUNCA son parte del nombre del fármaco, y
    # dejarlas en el término contamina la búsqueda: medido contra el catálogo real
    # del provider 19, 'disculpe atamel forte' devolvía 10 productos con ruido
    # (MULTIVITAMINICO VITAMIX FORTE, BREXIN FORTE) mientras 'atamel forte'
    # devolvía 1, el correcto (ATAMEL FORTE 650 MG). El matcher es AND sobre los
    # tokens, así que un token de cortesía arrastra productos irrelevantes.
    "disculpe", "disculpa", "disculpen", "perdone", "perdon", "lamento",
    "molestia", "siento", "regalo", "regala", "regalas", "obsequio",
    "voy", "vas", "vamos", "compro", "comprar", "comprare", "deseo",
    "interesa", "interesada", "interesado", "olvidalo", "dejalo", "adios",
    "chao", "luego", "vemos", "bendiciones", "amable", "atentamente",
    # Verbos de CONSULTA que el cliente escribe antes del medicamento y que no
    # estaban: 'Ok me INDICA el precio del fulgran' → el término salía
    # 'indica del fulgran' y el TÍTULO de la respuesta era "INDICA DEL FULGRAN",
    # presentado al cliente como si fuera el nombre del producto (conv 2826).
    # Son vocabulario del motivo, nunca parte de un nombre comercial: se midió
    # contra el catálogo real del provider 27 y ninguna aparece en nombres.
    "indica", "indico", "indique", "indicas", "indiquen", "indícame", "indicame",
    "menciona", "mencioname", "mencione", "cotiza", "cotizame", "cotizacion",
    "averigua", "averiguame", "averiguar", "consultar", "consulta", "consulto",
    "sabes", "sabe", "dice", "decir", "decirme", "saberme", "confirmame",
    # FORMAS VERBALES CON PRONOMBRE (enclítico). La lista tenía el infinitivo
    # ('dar') y la forma imperativa ('dame') no, así que el verbo ENCABEZABA la
    # respuesta: caso real (provider 27)
    #     "Buenas tardes, puedes darme precio de las gotas oftalmicas Clarasol."
    #     → título "DARME GOTAS OFTALMICAS CLARASOL"
    # Medido contra el catálogo: ninguna de estas formas aparece dentro de un nombre
    # de producto. OJO: 'da' NO se añade — aparece dentro de 'BOCADILLO DE GUAYABA'
    # y el matcher del catálogo es SUBSTRING.
    "darme", "darte", "darnos", "darme", "damelo", "damela", "damelos", "damelas",
    "dame", "damele", "regalame", "regalamelo", "regalas", "regale", "manejas",
    "maneja", "consigues", "consigue", "consigueme", "podrias", "podriame",
    # 'dar' y sus formas: MEDIDO — no estaban en _FILLER, _FILLER_INICIAL ni
    # _VERBOS_MEDICAMENTO, así que encabezaban el título del medicamento. Caso real (conv 2109,
    # provider 19): "me puedes dar el precio del beprospem" →
    #     _extraer_termino_medicamento = 'dar del beprospem'  → el cliente veía
    #     "DAR DEL BEPROSPEM" sobre los productos BEPROSPEN. Sin 'dar' queda 'beprospem'.
    # (La nota vieja del proyecto decía que 'dar' ya estaba filtrado; era falsa: solo estaba
    # en _PALABRAS_FUNCIONALES, que usa otro guard y no limpia el título.)
    "dar", "darme", "darte", "darnos", "darle", "denme", "den", "daria", "darias",
    # VERBOS DE ENTREGA/RESPUESTA: el cliente que CIERRA dice "ya me diste el precio".
    # Caso real (conv 2109, provider 19): "Ya me diste el precio, gracias" →
    #     _extraer_termino_medicamento = 'diste'   ← ¡un verbo como término de búsqueda!
    #     y el catálogo devolvió 1 producto por búsqueda DIFUSA; el agente inventó
    #     "Asumí que buscas DISCOLAYTE" y le mostró COLAYTE SOBRE X 69,7 GR DISCOLAYTE.
    # Sin estos verbos, el mensaje se queda sin término y NO se fuerza ninguna búsqueda.
    # MEDIDO: ninguno aparece como token en un nombre de producto del catálogo.
    "diste", "distes", "dio", "dieron", "entregaste", "entrego", "entregaron",
    "mandaste", "mando", "mandaron", "enviaste", "envio", "enviaron",
    "respondiste", "respondio", "contestaste", "contesto",
    "indicaste", "indico", "dijiste", "dijo", "dijeron", "comentaste", "comento",
    # FUTURO/CONDICIONAL con que el cliente PREGUNTA ('¿Será que tienen X?',
    # '¿Podrá darme X?', '¿Habrá X?'). Caso real (conv 2287, provider 19):
    #     'Será que tienen vitamina e  de vivas' → el término salía 'será vitamina vivas',
    #     que da 0 resultados; sin el 'será' es 'vitamina vivas', que SÍ resuelve a
    #     'VIT E 400 MG X 15 CAPS BLANDAS VIVAX' (el producto que pedía).
    # Medido contra el catálogo real: NINGUNA de estas formas aparece como token en un nombre
    # de producto, así que filtrarlas no borra ningún término legítimo.
    "sera", "será", "seran", "serán", "seria", "sería", "serian", "serían",
    "podra", "podrá", "podran", "podrán", "podria", "podría", "podrian", "podrían",
    "habra", "habrá", "habran", "habrán", "tendra", "tendrá", "tendran", "tendrán",
    # «Y también contarán con:» es el ENCABEZADO de la lista, no un medicamento.
    "contaran", "contarán", "contarian", "contarían", "disponen", "dispondran",
    "dispondrán", "traeran", "traerán",
    "estara", "estará", "estaran", "estarán", "abran", "abrÁ", "abrá",
    "quisiera", "querría", "quiza", "quizá", "quizas", "quizás", "acaso",
}

# Preposiciones y artículos que pueden QUEDAR AL PRINCIPIO del término cuando el cliente
# escribe "el precio DEL fulgran": el recorte deja 'del fulgran'. Se quitan SOLO al
# inicio — nunca en medio, porque 'del' aparece DENTRO de nombres reales del catálogo
# ('JUGO DEL VALLE', 'MIOVIT VITAMINAS DEL COMPLEJO B'). Medido: 3 productos reales lo
# contienen en medio y NINGUNO empieza por él, así que quitarlo al principio no puede
# borrar el término de una búsqueda legítima.
_FILLER_INICIAL = {"del", "de", "la", "el", "los", "las", "un", "una", "al"}

# Unidades de medida / presentación: cuando el usuario responde con una
# CANTIDAD (p. ej. "2 cajas", "3 unidades", "1 blíster"), NO está buscando un
# medicamento nuevo; está respondiendo la pregunta del agente. El backstop debe
# dejar de forzar buscar_medicamento para que el LLM llame agregar_al_carrito.
_UNIDADES_MEDIDA = re.compile(
    r"\b(caja|cajas|unidad|unidades|blister|blíster|tabs|tabletas|tableta|"
    r"comprimidos|comprimido|ampollas|ampolla|frasco|frascos|tubo|tubos|"
    r"unidades|piezas|pieza|pack|sobre|sobres|grageas|gragea|cápsulas|capsulas)\b",
    re.IGNORECASE,
)


def _eleccion_por_un_solo_nombre(
    texto: str, opciones: list[dict] | None
) -> list[tuple[int, int]] | None:
    """La opción que el cliente NOMBRA cuando su número no encaja en la lista actual.

    Caso real (provider 36, 2026-12-26 11:03): tras acotar a una presentación, el cliente
    escribió «Quiero 1 caja de la opción 3. Logat» — el 3 era de la lista ANTERIOR (de cinco),
    así que el guard contestaba «esas opciones no coinciden con la última lista». Pero el
    mensaje sí nombra el producto: con un solo nombre que case, se resuelve por nombre y no se
    le devuelve la pregunta.
    """
    if not texto or not opciones:
        return None
    t = _normalizar_tildes(texto.lower())
    if not re.search(r"\b(?:quiero|queria|quería|necesito|dame|deme|agrega|agregame|"
                     r"agrégame|ponme|llevo|me\s+llevo)\b", t):
        return None
    # CUALQUIER palabra distintiva del título, no solo `_clave_de_opcion`: esa devuelve la
    # MOLÉCULA («alprazolam») y el cliente nombra la MARCA («Logat»).
    elegidas = []
    for i, p in enumerate(opciones):
        if not isinstance(p, dict):
            continue
        titulo = _normalizar_tildes(str(p.get("producto") or p.get("nombre") or "").lower())
        if any(
            len(w) >= 4
            and w not in _PRESENTACION_T
            and w not in _MULETILLAS_T
            and re.search(rf"(?<![a-z0-9]){re.escape(w)}(?![a-z0-9])", t)
            for w in re.split(r"[^a-z0-9]+", titulo)
            if w
        ):
            elegidas.append(i + 1)
    if len(elegidas) != 1:
        return None
    m = re.search(r"\b(\d{1,2})\s*(?:cajas?|unidades?|frascos?|tarros?)\b", t)
    cantidad = int(m.group(1)) if m and 0 < int(m.group(1)) <= 20 else 1
    logger.info(
        "selección por nombre con número que no encaja: opción %d (%s) x%d",
        elegidas[0], str((opciones[elegidas[0] - 1] or {}).get("producto"))[:40], cantidad,
    )
    return [(cantidad, elegidas[0])]


def _opciones_no_encajan(
    elecciones: list[tuple[int, int]] | None, opciones: list[dict[str, Any]] | None
) -> bool:
    """El cliente cita números de opción que NO existen en la lista actual.

    Cuando pasa, el cliente está leyendo OTRA lista —una anterior, o la de su pantalla—
    y resolver por número es puro azar: las opciones que caen dentro del rango se añaden
    (a un producto equivocado) y las demás se descartan en silencio.

    Caso real (conv 2109, provider 19, 2026-10-17 03:33):
        cliente: "X 1 caja opción 6, x 3 opción 12, x 1 opción 16, x 1 opción 18,
                  x 1 opción 23, x 1 opción 27"
        agente : "He agregado al carrito: 1 caja de COLAYTE SOBRE X 69,7 GR DISCOLAYTE"
    El cliente citaba la lista de 29 opciones que tenía delante; `last_options` guardaba
    una de **7**. La opción 6 cabía en las dos, y esa casualidad metió un COLAYTE (de una
    sesión del 9-oct) en el carrito. El cliente respondió "yo no pedí el colayte".

    Ante la duda NO se añade nada: mejor pedirle que repita los números que meterle un
    producto que no pidió.
    """
    if not elecciones:
        return False
    if not opciones:
        return True
    return max(op for _, op in elecciones) > len(opciones)


MENSAJE_OPCIONES_NO_ENCAJAN = (
    "⚠️ Ojo: esas opciones no coinciden con la última lista que te envié.\n\n"
    "¿Me repites los números, o mejor me dices el nombre del medicamento y lo busco?"
)


_SEP_LISTA_NUMEROS = r"(?:\s*[,;./\-]\s*|\s+y\s+|\s+e\s+|\s+)"
# El mensaje ES una lista de números (y nada más): separadores , ; . / - y espacios.
# "1, 10, 17, 19,21,23,30,33," · "1 10 17" · "1, 4 y 8".
_RE_LISTA_DE_NUMEROS = re.compile(
    rf"\d{{1,3}}(?:{_SEP_LISTA_NUMEROS}\d{{1,3}})*[\s,;./\-]*"
)


_NUMEROS_EN_PALABRA = {
    "un": 1, "una": 1, "uno": 1, "dos": 2, "tres": 3, "cuatro": 4, "cinco": 5,
    "seis": 6, "siete": 7, "ocho": 8, "nueve": 9, "diez": 10, "once": 11, "doce": 12,
}


def _numeros_en_palabra(texto: str) -> str:
    """'Quiero dos cajas de la opción 1' → 'Quiero 2 cajas de la opción 1'.

    El cliente escribe la cantidad en palabras («dos cajas», «una caja») y el parser
    exigía dígitos: la selección se aplicaba con cantidad 1 y el modelo, que sí entiende
    «dos», volvía a agregar 2 → el carrito quedaba en 3 cajas (providerId 36,
    2026-11-27). Se normaliza ANTES de parsear.
    """
    if not texto:
        return texto

    def _sub(m: "re.Match[str]") -> str:
        return str(_NUMEROS_EN_PALABRA.get(m.group(1).lower(), m.group(1)))

    return re.sub(r"\b(" + "|".join(_NUMEROS_EN_PALABRA) + r")\b", _sub, texto, flags=re.IGNORECASE)


_NUMEROS_EN_PALABRA = {
    "un": 1, "uno": 1, "una": 1, "dos": 2, "tres": 3, "cuatro": 4, "cinco": 5,
    "seis": 6, "siete": 7, "ocho": 8, "nueve": 9, "diez": 10,
}

# «esas dos», «esos dos», «las dos», «los 2», «ambas», «todos»
_RE_REFERENCIA_CONJUNTO = re.compile(
    r"\b(?:es[oa]s?|l[oa]s)\s+(dos|tres|cuatro|cinco|seis|siete|ocho|nueve|diez|\d{1,2})\b"
)
_RE_AMBAS = re.compile(r"\bamb[oa]s\b")
_RE_TODAS = re.compile(r"\btod[oa]s\s+(?:l[oa]s|es[oa]s)\b")


def _clave_de_opcion(p: dict) -> str:
    """Palabra con la que el cliente nombra un producto de la lista («berberina»)."""
    titulo = str(p.get("producto") or p.get("nombre") or "")
    for w in _palabras_de(titulo):
        if len(w) >= 5 and w not in _PRESENTACION_T and w not in _MULETILLAS_T:
            return w
    return ""


_RE_PIDE_PRECIO = re.compile(
    r"\b(?:precios?|cu[aá]nto\s+(?:cuesta|cuestan|sale|valen?)|cotiza\w*|"
    r"me\s+pueden\s+decir|informaci[oó]n\s+de)\b",
    re.IGNORECASE,
)
# OJO: una CANTIDAD no es una compra. «cuánto cuesta la caja de 10» pregunta por una
# presentación, no pide diez cajas.
_RE_SENAL_DE_COMPRA = re.compile(
    r"\b(?:opci[oó]n|opciones|quiero|necesito|necesitamos|llevo|me\s+llevo|dame|deme|"
    r"agrega\w*|a[ñn][aá]deme|suma\w*|esas|esos|ambas|ambos)\b",
    re.IGNORECASE,
)


_RE_PREGUNTA_UBICACION = re.compile(
    r"\b(?:d[oó]nde\s+(?:es|queda|quedan|est[aá]n?|es\s+eso|ubica\w*)|"
    r"en\s+qu[eé]\s+(?:direcci[oó]n|lugar|parte)|cu[aá]l\s+es\s+la\s+direcci[oó]n|"
    r"direcci[oó]n|ubicaci[oó]n|ubicad[oa]s?|c[oó]mo\s+llego|c[oó]mo\s+llega\w*|"
    r"es\s+eso|esas\s+farmacias?|la\s+esquina|por\s+d[oó]nde|"
    r"mapa|waze|google\s+maps)\b",
    re.IGNORECASE,
)


def _es_pregunta_de_ubicacion(texto: str) -> bool:
    """¿El cliente pregunta POR DÓNDE QUEDA la farmacia?

    Caso real (provider 36, 2026-12-19 09:36):

        «Disculpa dónde es eso» · «Esas farmacia» · «Eso es donde ???» · «En la antigua saas»
        «De ka esquina» · «De unare» · «Por el puentesito»

    El agente buscó en el catálogo «ANTIGUA SAAS», «UNARE» y «PUENTESITO», avisó de que no los
    tenía y llegó a cotizar una FAJA ABDOMINAL. Una pregunta de ubicación no es una consulta de
    medicamentos: se responde con la dirección y el horario, y no se toca el catálogo.
    """
    t = _normalizar_tildes((texto or "").lower())
    if not t:
        return False
    if _RE_PREGUNTA_UBICACION.search(t):
        return True
    # «Eso es donde ???» — el «donde» va al final y el patrón pedía «donde es». En un mensaje
    # corto, la sola palabra «donde» ya es la pregunta.
    if re.search(r"\bdonde\b", t) and len(t.split()) <= 8:
        return True
    # «De unare» / «por el puentesito» a secas, sin más contexto: referencia de lugar.
    return bool(re.fullmatch(r"\s*(?:de|en|por|desde|hasta)\s+(?:el|la|los|las)?\s*[a-z]{3,}\s*[?.!]*\s*", t))


def _es_consulta_sin_compra(texto: str) -> bool:
    """True si pide PRECIOS y no está eligiendo nada.

    El modelo (y el backstop) llamaban `agregar_al_carrito` sobre una consulta de tres
    medicamentos, y el cliente veía «✅ Agregado al carrito: 4 adhesivos» cuando solo quería
    saber cuánto costaban.
    """
    if not texto:
        return False
    t = _normalizar_tildes(texto)
    if not _RE_PIDE_PRECIO.search(t):
        return False
    return not _RE_SENAL_DE_COMPRA.search(t)


_RE_AFIRMACION_SECA = re.compile(
    r"^\s*(?:si|sí|sii+|sip|dale|ok|okay|okey|claro|por\s*favor|porfa|de\s*una|"
    r"listo|correcto|exacto|eso|perfecto|va|vale|quiero|si\s+por\s*favor)[\s.!¡]*$",
    re.IGNORECASE,
)


def _es_afirmacion_seca(texto: str) -> bool:
    """«Si.», «sí», «dale», «ok» — una afirmación sin número ni nombre de producto.

    Caso real (provider 36, 2026-12-26 11:00): el agente preguntó «¿Te aparto 1 caja de
    ALPRAZOLAM LOGAT 2 MG ($6,00)?» y el cliente contestó «Si.». Ni número ni nombre: la
    selección no se resolvía y el carrito seguía vacío («Todavía no tienes nada en el
    pedido»).
    """
    return bool(_RE_AFIRMACION_SECA.match(_normalizar_tildes((texto or "").strip())))


# EL AGENTE OFRECIÓ ANOTAR EL ENCARGO AL EQUIPO. «¿Te la anoto?», «¿Lo anoto así?»,
# «le dejo el encargo al equipo». El cliente contesta «Sí» y ese «Sí» NO es la confirmación de
# un pedido: es aceptar el encargo. Antes caía en el guard de carrito vacío y le respondía
# «Todavía no tienes nada en el pedido 🙂» (Famifarma, 2026-12-26 15:34).
_RE_OFRECE_ENCARGO = re.compile(
    r"\b(?:encargo\s+al\s+equipo|le\s+dejo\s+el\s+encargo|le\s+paso\s+el\s+encargo|"
    r"consulto\s+con\s+el\s+equipo|te\s+(?:la|lo|las|los)\s+consulto|"
    r"te\s+(?:la|lo|las|los)\s+anoto|(?:lo|la)\s+anoto|por\s+encargo|"
    r"lo\s+busco\s+con\s+(?:el\s+equipo|proveedores)|"
    r"se\s+puede(?:n)?\s+conseguir)\b",
    re.IGNORECASE,
)


# …y también cuenta si el último mensaje fue una NEGATIVA de disponibilidad. El cliente
# contesta «Sí» a un «⚠️ No tengo VÁLVULA HEIMLICH», y ese «Sí» no puede significar «confirmo
# mi pedido»: significa «búscamela / anótala». Sin esto le respondía «Todavía no tienes nada en
# el pedido 🙂» (Famifarma, 2026-12-27 00:53, la variante sin la pregunta de encargo).
_RE_NEGATIVA_SIN_STOCK = re.compile(
    r"(?:^|\n)\s*(?:⚠️\s*)?no\s+(?:tengo|tenemos|manejo|manejamos|la\s+tengo|lo\s+tengo)\b"
    r"|no\s+disponibles?\s+en\s+el\s+cat[aá]logo",
    re.IGNORECASE,
)


def _ofrece_encargo(messages: list[dict]) -> bool:
    """¿El último mensaje del asistente ofreció encargo al equipo, o negó tener el producto?"""
    for m in reversed(messages or []):
        if m.get("role") != "assistant":
            continue
        texto = str(m.get("content") or "")
        return bool(_RE_OFRECE_ENCARGO.search(texto) or _RE_NEGATIVA_SIN_STOCK.search(texto))
    return False


def _pregunta_por_agregar(messages: list[dict]) -> bool:
    """¿El último mensaje del asistente ofreció/pidió agregar el producto al carrito?"""
    for m in reversed(messages or []):
        if m.get("role") != "assistant":
            continue
        texto = _normalizar_tildes(str(m.get("content") or "").lower())
        if not texto.strip():
            return False
        return bool(
            re.search(
                r"\b(?:te\s+aparto|te\s+agrego|te\s+lo\s+agrego|agrego|aparto|"
                r"cajas?\s+de\s+la\s+opci|quieres\s+que\s+lo\s+agrege|lo\s+agrego)\b",
                texto,
            )
        )
    return False


def _extraer_eleccion_por_nombre(
    texto: str, opciones: list[dict] | None
) -> list[tuple[int, int]] | None:
    """Selección sin números: «esas dos», «ambas» o «el vitenol y la berberina».

    Caso real (provider 36, 2026-12-16 08:04/08:05): el agente cotizó VITENOL y BERBERINA y el
    cliente contestó «Sí. Necesito esas dos». El parser solo entendía números de opción, así que
    el turno volvió a cotizar el VITENOL y la berberina desapareció: el pedido no se armó.

    - Referencia al conjunto («esas dos», «ambas», «todos esos») solo si el número citado
      CUADRA con lo que hay en la lista; si no cuadra, no se adivina.
    - Por nombre, solo si el cliente nombra DOS o más productos: el caso de uno solo ya lo
      resuelve la búsqueda normal.
    """
    if not texto or not opciones:
        return None
    t = _normalizar_tildes(texto.lower())

    m = _RE_REFERENCIA_CONJUNTO.search(t)
    if m or _RE_AMBAS.search(t) or _RE_TODAS.search(t):
        if m:
            bruto = m.group(1)
            n: int | None = int(bruto) if bruto.isdigit() else _NUMEROS_EN_PALABRA.get(bruto)
        elif _RE_AMBAS.search(t):
            n = 2
        else:
            n = len(opciones)
        if n is None:
            return None
        if n != len(opciones):
            logger.info(
                "selección por referencia: dijo %s y hay %d opción(es) — no se adivina",
                n, len(opciones),
            )
            return None
        logger.info("selección por referencia: «%s» → las %d opciones", m.group(0) if m else t[:20], n)
        return [(1, i + 1) for i in range(n)]

    # HACE FALTA UNA SEÑAL DE COMPRA. «¿tienen levotiroxina?» repetía la molécula de los tres
    # productos y el guard los metía al carrito sin que nadie los pidiera.
    if not re.search(
        r"\b(?:quiero|queria|quería|necesito|necesitamos|me\s+llevo|llevo|dame|deme|"
        r"agrega|agregame|agrégame|agregue|ponme|sirveme|sírveme|esas|esos|ambas|ambos)\b",
        t,
    ):
        return None
    elegidas: list[tuple[int, int]] = []
    claves: set[str] = set()
    for i, p in enumerate(opciones):
        if not isinstance(p, dict):
            continue
        clave = _clave_de_opcion(p)
        if clave and re.search(rf"(?<![a-z0-9]){re.escape(clave)}(?![a-z0-9])", t):
            elegidas.append((1, i + 1))
            claves.add(clave)
    # …y DOS nombres distintos: la misma molécula repetida no es una elección.
    if len(elegidas) >= 2 and len(claves) >= 2:
        logger.info(
            "selección por nombre: %s", [op for _, op in elegidas]
        )
        return elegidas
    return None


def _extraer_eleccion_multiple(texto: str) -> list[tuple[int, int]] | None:
    """Detecta la selección de opciones por número, con cantidades por grupo.

    'quiero 1 caja de 1,4,7 y 8' → [(1,1), (1,4), (1,7), (1,8)]  (cantidad 1)
    'quiero 2 cajas de la opción 3' → [(2,3)]
    'la opción 1' → [(1,1)]
    'quiero 2 cajas de 1 y 1 caja de 3,4,5 y 7' → [(2,1), (1,3), (1,4), (1,5), (1,7)]
    '1, 10, 17, 19,21,23,30,33,' → las ocho opciones, cantidad 1 cada una
    Devuelve None si el texto no es una elección de opciones.
    """
    if not texto:
        return None
    t = _numeros_en_palabra(texto).strip().lower()
    # Número suelto ("2") tras "¿Cuál prefieres?": es la elección de la opción
    # 2 (cantidad 1). El pre-check solo actúa si hay last_options (lista
    # mostrada), así que no choca con "2 cajas" (cantidad).
    if re.fullmatch(r"\d{1,2}", t):
        v = int(t)
        if v >= 1:
            return [(1, v)]
    # ── LISTA DE NÚMEROS PELADOS: "1, 10, 17, 19,21,23,30,33," ────────────────────
    # El cliente marca con números las opciones que acaba de recibir. El parser exigía
    # la palabra "opción", la unidad "cajas" o un verbo ("quiero 1,4,7"), así que una
    # lista suelta no era elección: caía al guard de «otro fármaco» y contestaba
    # «⚠️ No tengo 1 10 17 19.21 23.30 33» (caso real, 2026-11-24 20:43, receta de 36
    # opciones). Se exige que TODO el mensaje sean números y separadores para no comerse
    # «vitamina 12» ni «500 mg»; el llamador, además, exige `last_options`.
    if _RE_LISTA_DE_NUMEROS.fullmatch(t):
        numeros: list[tuple[int, int]] = []
        for n in re.findall(r"\d{1,3}", t):
            v = int(n)
            if v >= 1 and (1, v) not in numeros:
                numeros.append((1, v))
        if numeros:
            return numeros
    # "1 caja de cada uno/a" (tras una receta/lista): selecciona TODAS las
    # opciones mostradas con esa cantidad. Va ANTES de es_eleccion porque no
    # lleva lista de números ("de cada uno" sin comas). La lista concreta la
    # resuelve el pre-check con runtime.last_options (opciones 1..N).
    if re.search(r"\bde\s+cada\s+un[oa]s?\b", t):
        m_cant_each = re.search(r"(\d+)\s*(?:caja|cajas|unidad|unidades)", t)
        cant_each = max(1, int(m_cant_each.group(1))) if m_cant_each else 1
        # Cantidad máxima razonable: el pre-check la recorta a last_options.
        return [(cant_each, i) for i in range(1, 51)]
    # ── VARIOS GRUPOS CON CANTIDAD: "4 cajas de la opción 2 y 2 de la 3" ──────────
    # El atajo de "<N> de la <M>" de más abajo devolvía SOLO el último grupo (el
    # primero se leía como si no hubiera selección). Aquí se recogen todos los pares
    # (cantidad, opción) del mensaje y, si hay dos o más, se devuelven en orden.
    #
    # NO se aplica cuando el mensaje lleva COMAS: ahí es una lista de opciones con la
    # misma cantidad ("2 cajas de 1 y 1 caja de 3,4,5 y 7"), que resuelve el camino de
    # grupos de más abajo.
    if "," not in t:
        pares_multi: list[tuple[int, int]] = []
        usados: list[tuple[int, int]] = []  # rangos [inicio, fin) ya capturados
        # (a) "<N> cajas/unidades de [la] [opción] <M>"
        for m in re.finditer(
            r"(\d{1,2})\s*(?:cajas?|unidades?)\s+de\s+(?:la\s+)?(?:opci[oó]n\s*)?(\d{1,2})\b",
            t,
        ):
            cant, opc = int(m.group(1)), int(m.group(2))
            if 1 <= cant <= 99 and 1 <= opc <= 99 and (cant, opc) not in pares_multi:
                pares_multi.append((cant, opc))
                usados.append((m.start(), m.end()))
        # (b) "<N> de la <M>" / "<N> del <M>" (la segunda mitad de "… y 2 de la 3")
        for m in re.finditer(
            r"\b(\d{1,2})\s*(?:de\s+la|del)\s+(\d{1,2})\b(?!\s*(?:mg|ml|gr|g|mcg|ui|%))",
            t,
        ):
            if any(a <= m.start() < b for a, b in usados):
                continue
            cant, opc = int(m.group(1)), int(m.group(2))
            if 1 <= cant <= 99 and 1 <= opc <= 99 and (cant, opc) not in pares_multi:
                pares_multi.append((cant, opc))
                usados.append((m.start(), m.end()))
        if len(pares_multi) >= 2:
            return pares_multi

    # "<N> del <M>" / "<N> de la <M>" — la forma más corta de elegir: "agrégame 3 del 1",
    # "quiero 3 de la 1", "ponme 2 de la 4".
    #
    # Caso real (provider 19, 2026-10-31): "Agrégame 3 del 1" → "⚠️ No tengo AGREGAME 3 DEL 1"
    # porque no llevaba la palabra "opción" ni la unidad "cajas", y el parser exigía una de las
    # dos. El cliente estaba eligiendo la opción 1.
    m_del = re.search(r"\b(\d{1,2})\s*(?:de\s+la|del|de\s+el)\s*(\d{1,2})\b(?!\s*(?:mg|ml|gr|g|mcg|ui|%))", t)
    if m_del:
        _cant, _opc = int(m_del.group(1)), int(m_del.group(2))
        if 1 <= _cant <= 99 and 1 <= _opc <= 99:
            return [(_cant, _opc)]

    # Detectar intención: menciona "opción" o hay una lista de números con
    # unidad de caja o separada por comas/y, o "quiero" + lista, o "N caja(s) de M".
    es_eleccion = ("opci" in t) or (
        re.search(r"\b(caja|cajas|unidad|unidades)\b", t)
        and re.search(r"\d{1,2}\s*[,y]\s*\d{1,2}", t)
    ) or (
        re.search(r"\b(quiero|quisiera|necesito|dame|me das)\b", t)
        and re.search(r"\d{1,2}\s*[,y]\s*\d{1,2}", t)
    ) or (
        re.search(r"\b(caja|cajas|unidad|unidades)\s+de\s+(\d{1,2})\b", t)
    )
    if not es_eleccion:
        return None

    # ---- FORMA CON LA PALABRA "opción" ------------------------------------------
    # En "<cantidad> caja(s) opción <M>" la cantidad va ANTES de la palabra y el número
    # de opción DESPUÉS. El escaneo genérico de números de más abajo se come el primero
    # como si fuera una opción: la cantidad hacía de opción Y se perdía la cantidad.
    #
    # Caso real (conv 2109, provider 19, 2026-10-17 03:33):
    #     "X 1 caja opción 6, x 3 opción 12, x 1 opción 16, x 1 opción 18,
    #      x 1 opción 23, x 1 opción 27"
    #     antes → [(1,1), (1,6), (1,3), (1,12), (1,16), (1,18), (1,23), (1,27)]
    #             ocho entradas donde el cliente escribió seis: la opción 1 es FANTASMA
    #             ("1 caja") y la opción 12 iba con cantidad 3, no 1.
    #     ahora → [(1,6), (3,12), (1,16), (1,18), (1,23), (1,27)]
    if "opci" in t:
        pares: list[tuple[int, int]] = []
        for m_op in re.finditer(r"opci[oó]n\s+(\d{1,2})", t):
            opcion = int(m_op.group(1))
            cantidad = 1
            # La cantidad es el número inmediatamente anterior ("x 3 opción 12" → 3).
            ventana = t[max(0, m_op.start() - 14):m_op.start()]
            m_cant_antes = re.search(
                r"(\d{1,2})\s*(?:cajas?|unidades?)?\s*(?:de\s+la\s+|la\s+)?\s*$", ventana
            )
            if m_cant_antes:
                v = int(m_cant_antes.group(1))
                if 1 <= v <= 99:
                    cantidad = v
            pares.append((cantidad, opcion))
            # "…opción 5 y 7": el 7 va con la MISMA cantidad. La 'y' tiene que ir pegada
            # al número de opción para no comerse el arranque del bloque siguiente.
            m_mas = re.match(r"\s*[,y]\s*(\d{1,2})\b", t[m_op.end():])
            if m_mas:
                v2 = int(m_mas.group(1))
                if 1 <= v2 <= 99 and (cantidad, v2) not in pares:
                    pares.append((cantidad, v2))
        if pares:
            return pares

    # CANTIDADES POR GRUPO: parsear bloques "N caja(s) de X,Y,Z" que pueden
    # repetirse unidos por "y", p.ej. "2 cajas de 1 y 1 caja de 3,4,5 y 7".
    # Se separa en grupos donde CADA grupo tiene su propia cantidad explícita.
    grupos_raw = re.split(
        r"\b(?:y\s+)?(?=\d+\s*(?:caja|cajas|unidad|unidades)\s+de\b)", t
    )
    grupos_raw = [g for g in grupos_raw if g.strip()]

    resultado: list[tuple[int, int]] = []
    for grupo in grupos_raw:
        grupo = grupo.strip()
        # Cantidad de ESTE grupo (cada grupo trae su propia "N cajas de").
        m_cant = re.search(r"(\d+)\s*(?:caja|cajas|unidad|unidades)\s+de\b", grupo)
        if not m_cant:
            # Grupo sin cantidad propia: hereda la del grupo anterior si hubo,
            # si no, 1 (default).
            cantidad = resultado[-1][0] if resultado else 1
        else:
            cantidad = max(1, int(m_cant.group(1)))
        resto = grupo
        resto = re.sub(r"\d+\s*(?:caja|cajas|unidad|unidades)\s+de\b", " ", resto, count=1)
        # Un número pegado a "caja(s)/unidad(es)" es una CANTIDAD, nunca una opción —
        # aunque no lleve el "de" ("x 2 cajas 3" → cantidad 2, opción 3). Sin esto, la
        # cantidad entra en la lista de opciones y se agrega un producto fantasma.
        resto = re.sub(r"\b\d{1,2}\s*(?:cajas?|unidades?)\b", " ", resto)
        # Opciones: números de 1-2 dígitos en el resto.
        for n in re.findall(r"\b(\d{1,2})\b", resto):
            v = int(n)
            if v >= 1 and (cantidad, v) not in resultado:
                resultado.append((cantidad, v))

    if not resultado:
        return None
    return resultado


def _menciona_opcion_numerada(texto: str) -> bool:
    """F14.2 — True si el mensaje selecciona una opción por número ("opción 9").

    En un mensaje MIXTO ("Precio de la macrodantina?? Voy a querer una vitamina
    C de la opción 9") esa selección es una COMPRA CONFIRMADA contra la lista
    que el cliente YA vio, y manda sobre cualquier búsqueda nueva: resolverla
    antes de extraer término evita que el resto del texto se interprete como
    medicamento ("macrodantina querer vitamina opción").
    """
    if not texto:
        return False
    return bool(
        re.search(
            r"\bopci[oó]n(?:es)?\s*(?:n[úu]mero|n[º°])?\s*#?\s*\d{1,2}\b",
            texto.strip().lower(),
        )
    )


def _extraer_eleccion_opcion(texto: str) -> tuple[int, int] | None:
    """Detecta la elección por número de opción con cantidad.

    'quiero 2 cajas de la opción 3' → (cantidad=2, opcion=3)
    'la opción 1' → (cantidad=1, opcion=1)  (sin cantidad explícita)
    'quiero la 5' / 'la opción 5' → (1, 5)
    Devuelve None si el texto no menciona una opción.
    """
    if not texto:
        return None
    t = texto.strip().lower()
    # "opción N" (con o sin cantidad previa: "2 cajas de la opción 3")
    m = re.search(
        r"(?:de\s+la\s+)?opci[oó]n\s+(\d{1,2})",
        t,
    )
    if m:
        opcion = int(m.group(1))
        cantidad = _extraer_cantidad(texto)
        return cantidad, opcion
    # "quiero la 5" / "la 3" (número después de "la", sin palabra opción)
    m2 = re.search(r"\b(?:quiero|necesito|dame)\s+(?:la\s+|el\s+)?(\d{1,2})\s*(?:cajas?|unidades?)?\s*$", t)
    if m2:
        return 1, int(m2.group(1))
    return None


def _pregunta_es_cantidad(messages: list[dict[str, Any]]) -> bool:
    """True si el último mensaje del asistente en el historial pregunta por
    CANTIDAD ('¿cuántas cajas/unidades?') — el número que responda el cliente
    es una cantidad, no la elección de una opción.

    OJO: se usa `_ultimo_mensaje_asistente` y NO un bucle que corte en el primer
    `user` desde el final. `messages` incluye el mensaje del cliente del turno
    ACTUAL al final, así que ese bucle devolvía siempre False y este guard nunca
    se activaba (dead code): un "2" tras "¿cuántas cajas?" se interpretaba como
    OPCIÓN 2 en vez de CANTIDAD 2."""
    texto = _ultimo_mensaje_asistente(messages)
    if not texto:
        return False
    texto = texto.lower()
    return bool(
        re.search(r"cu[aá]ntas?\s+(?:cajas?|unidades?|blister|ampollas?)", texto)
        or re.search(r"qu[eé] cantidad", texto)
    )


def _es_respuesta_cantidad(texto: str, has_last_product: bool = False) -> bool:
    """True si el texto parece una respuesta de cantidad/unidad (no una
    búsqueda de medicamento). P. ej. '2 cajas', 'si, quiero 3 unidades'.

    Si hay un producto consultado (has_last_product), un número suelto ('1')
    también cuenta como cantidad: el agente acabó de preguntar "¿cuántas
    cajas quiere?" y el cliente responde con un número solo."""
    if not texto:
        return False
    t = texto.strip().lower()
    # Número + unidad de medida → respuesta de cantidad ("2 cajas", "3 unidades").
    if re.search(r"\d+\s*(?:de\s+)?" + _UNIDADES_MEDIDA.pattern, t):
        return True
    # Palabra "una/un" + unidad → cantidad 1 ("una caja", "un frasco").
    if re.search(r"\b(una|un)\s+(?:de\s+)?" + _UNIDADES_MEDIDA.pattern, t):
        return True
    # "si/yes/ok/claro" seguido de cantidad.
    if re.search(r"\b(si|sí|ok|claro|dale|siempre)\b.*\d", t):
        return True
    # Número suelto cuando ya hay un producto consultado (respuesta a "¿cuántas?").
    if has_last_product and re.fullmatch(r"\s*\d{1,3}\s*", t):
        return True
    return False


def _extraer_cantidad(texto: str) -> int:
    """Extrae el número de una respuesta de cantidad ('2 cajas' -> 2)."""
    if not texto:
        return 1
    m = re.search(
        r"(\d+)\s*(?:de\s+)?(?:caja|cajas|unidad|unidades|blister|blíster|"
        r"tabletas|tableta|tabs|comprimidos|comprimido|ampollas|ampolla|"
        r"frasco|frascos|tubo|tubos|piezas|pieza|pack|sobre|sobres|"
        r"grageas|gragea|cápsulas|capsulas)",
        texto.lower(),
    )
    if m:
        try:
            return max(1, int(m.group(1)))
        except ValueError:
            return 1
    return 1


# Intención de VER RESUMEN: el cliente ya no quiere más productos.
_INTENTO_VER_RESUMEN = re.compile(
    r"\b(ver (?:el )?resumen|resumen|listo|no quiero (?:nada )?más|"
    r"no (?:más|otro)|ya (?:está|esta|basta)|eso (?:es|sería) todo|"
    r"terminar|cerrar (?:el )?pedido|finalizar)\b",
    re.IGNORECASE,
)

# Verbos de AGREGAR productos. Ver `_tambien_pide_agregar`.
_RE_PIDE_AGREGAR = re.compile(
    r"\b(agrega|agregas|agregar|agregame|agrégame|agregale|agrégale|agregalo|"
    r"añade|añades|añadir|añademe|añademela|añádele|"
    r"suma|sumas|sumale|súmale|sumame|sumamele|"
    r"incluye|incluyes|incluir|incluyeme|"
    r"ponme|pones|mete|meteme|adiciona|adicionar)\b",
    re.IGNORECASE,
)


def _quiere_info_horario(texto: str) -> bool:
    """True si el cliente pregunta el HORARIO de la farmacia.

    "Hasta que hora esta abierta la farmacia" / "a qué hora abren" / "están
    abiertos?" → hay que llamar info_provider para responder con el horario real
    (campo `hours` del provider en Firestore).

    Sin este backstop el LLM respondía de memoria genérica o directamente
    "no pude obtener la información del horario de la farmacia... ¿paso tu
    consulta a un humano?" — porque el prompt le prohíbe buscar en el catálogo
    con la palabra "horario" y no le quedaba camino para consultar el dato.
    """
    if not texto:
        return False
    t = texto.strip().lower()
    # Una CITA ("a qué hora es mi cita", "mover mi cita") NO es el horario del
    # local: eso lo resuelve el flujo de agendamiento con su propia agenda.
    if re.search(r"\bcita|citas|agenda|turno\b", t):
        return False
    # Si hay un verbo de EFECTO ("abre la nariz", "sirve para", "alivia") la
    # frase habla del fármaco, no del local: "¿el atamel abre la nariz?" usa
    # "abre" en otro sentido y no pregunta cuándo abre la farmacia.
    if re.search(r"\b(alivia|sirve|funciona|desinflama|calma|efecto|"
                 r"abre\s+(?:la|el|las|los)|despeja|quita)\b", t):
        return False
    # Verbos de abrir/cerrar/atender del LOCAL: cubren las frases que no dicen
    # "horario" ("¿están abiertos?", "¿abren los domingos?", "¿cierran hoy?").
    abrir_cerrar = bool(re.search(
        r"\b(abren|abre|abriran|abrir[aá]n|cierran|cierra|cerraran|cerrar[aá]n|"
        r"abiert[oa]s?|cerrad[oa]s?|atienden|atendiendo|atiende)\b", t))
    if re.search(r"\b(horario|horarios|hora|horas|atencion|atención)\b", t):
        # "¿horario?" a secas, o frase corta que ya es inequívoca.
        if len(t.split()) <= 3:
            return True
        return abrir_cerrar or bool(re.search(
            r"(farmacia|local|negocio|atencion|atención|atienden|hasta|"
            r"a\s+qu[eé]\s+hora|me\s+pueden|decir|informaci[oó]n|cu[aá]l)", t))
    # Sin la palabra "horario"/"hora": solo cuenta si habla de abrir/cerrar.
    return abrir_cerrar


def _tambien_pide_agregar(texto: str) -> bool:
    """¿El cliente, ADEMÁS, está agregando productos al carrito?

    Sirve para NO preguntar el método de entrega cuando el pedido aún está creciendo.
    Preguntar "¿cómo prefieres recibirlo?" mientras el cliente todavía dicta productos
    corta el pedido a la mitad y **se traga lo que pidió**.

    Caso real (conv 2109, provider 19, 2026-10-17 03:37):
        cliente: "Me puedes dar el resumen de esto y le agregas 3 cajas de glymar
                  de 4 MG y 2 toallas securezza x 15"
        agente : "Antes de cerrar tu pedido, ¿cómo prefieres recibirlo? 1️⃣ 2️⃣"
    El cliente pedía tres cosas —el resumen, 3 GLYMAR y 2 SECUREZZA— y solo recibió el
    menú de entrega. `_quiere_ver_resumen` veía la palabra "resumen" y el guard de la
    rama 2 cerraba el turno ahí.

    Se detectan los verbos de AGREGAR (agrega/agregas/agregame/añade/sumale/incluye/
    ponme/mete...). Si el cliente sigue agregando, el turno va al LLM, que sí tiene las
    tools del carrito; la pregunta de entrega llegará cuando el pedido se cierre de
    verdad (un "LISTO" o un "dame el resumen" sin más).
    """
    if not texto:
        return False
    return bool(_RE_PIDE_AGREGAR.search(texto.strip().lower()))


def _quiere_ver_resumen(texto: str, tiene_carrito: bool = False) -> bool:
    if not texto:
        return False
    t = texto.strip().lower()
    if _INTENTO_VER_RESUMEN.search(t):
        return True
    # "no" suelto (respuesta a "¿Deseas buscar otro medicamento?") → si hay
    # carrito, el cliente quiere ver el resumen, no más búsquedas.
    # Acepta "no", "no, gracias", "no gracias" (cierre) pero NO "no, quiero X"
    # (sigue buscando otro medicamento).
    if tiene_carrito and re.fullmatch(r"no[.,]?\s*(?:gracias)?\s*", t):
        return True
    return False


# Intención de CONFIRMAR/FINALIZAR el pedido.
_INTENTO_FINALIZAR = re.compile(
    r"\b(confirmar|confirmo|si (?:confirmo|está|esta)|dale (?:así|asi)|"
    r"proceder|adelante|listo (?:confirmo|para)|finalizar pedido|"
    r"haz (?:el )?pedido|registra (?:el )?pedido)\b",
    re.IGNORECASE,
)


def _quiere_finalizar(texto: str) -> bool:
    if not texto:
        return False
    t = texto.strip().lower()
    return bool(_INTENTO_FINALIZAR.search(t))


# La pregunta de cierre del resumen: "¿Está todo correcto o deseas agregar algo
# más?" mezcla DOS intenciones en una sola pregunta. Un "si" como respuesta es
# ambiguo para el LLM, que lo lee como "sí, quiero agregar algo más" (bug 29/09:
# tras confirmar con "si" respondió "¡Perfecto! ¿Qué deseas agregar al pedido?").
_PREGUNTA_CIERRE_RESUMEN = (
    "está todo correcto",
    "esta todo correcto",
    "deseas agregar algo",
    "confirmas el pedido",
    "quieres agregar otro medicamento",
)

# Frases con las que el agente PIDE PRECISAR una búsqueda antes de poder ofrecer
# un producto concreto. No son cierres: son preguntas que dejan la conversación
# a la espera de una respuesta corta ("650", "el de calox", "la de 30").
#
# POR QUÉ IMPORTA (bug de clase, 2026-10): el agente pregunta "¿Qué miligramo
# necesitas?" y el cliente responde "Tabletas 650". Sin saber que ESA pregunta
# estaba en el aire, el turno siguiente trata la respuesta como un mensaje
# suelto: no reconoce que refina la búsqueda anterior y vuelve a listar todo.
# Tres bugs distintos de la misma sesión (la foto, la despedida, el refinamiento)
# comparten esta raíz: el agente no sabía qué pregunta había hecho él mismo.
_PREGUNTAS_PRECISAR = (
    "qué miligramo",
    "que miligramo",
    "cuál miligramo",
    "cual miligramo",
    "qué concentración",
    "que concentracion",
    "qué presentación",
    "que presentacion",
    "qué dosis",
    "que dosis",
    "cuál de estas",
    "cual de estas",
    "cuál necesitas",
    "cual necesitas",
    "cuál prefieres",
    "cual prefieres",
    "de qué marca",
    "de que marca",
    "qué marca",
    "que marca",
    "de qué laboratorio",
    "que laboratorio",
    "cuál te sirve",
    "cual te sirve",
    "qué cantidad de unidades",
    "cuantas unidades",
    "cuántas unidades",
    "de cuántas tabletas",
    "de cuantas tabletas",
    "qué tamaño de caja",
    "que tamano de caja",
    "qué sabor",
    "que sabor",
    "para qué lo necesitas",
    "para que lo necesitas",
)


def _ultimo_mensaje_asistente(messages: list[dict[str, Any]]) -> str | None:
    """Texto del último mensaje del ASISTENTE en `messages`, saltando los
    mensajes del turno actual del cliente (que van al final) y las
    tool-calls/tool-results que los backstops insertan (role 'tool' o assistant
    con content None). Devuelve None si el turno anterior no fue del asistente."""
    for msg in reversed(messages):
        role = msg.get("role")
        if role == "system":
            return None
        if role == "tool":
            continue
        if role == "assistant":
            if msg.get("content"):
                return str(msg["content"])
            continue
        if role == "user":
            continue
    return None


def _pregunta_cierre_resumen(messages: list[dict[str, Any]]) -> bool:
    """True si el último mensaje del asistente es la pregunta de cierre del
    Resumen del Pedido ('¿Está todo correcto o deseas agregar algo más?')."""
    texto = _ultimo_mensaje_asistente(messages)
    if not texto:
        return False
    return any(p in texto.lower() for p in _PREGUNTA_CIERRE_RESUMEN)


# ------------------------------------------------------------- ENTREGA ---
# Antes del Resumen del Pedido se pregunta CÓMO quiere recibirlo:
#   1. Delivery          → se pide la dirección
#   2. Retirar en Farmacia
# El resumen final muestra el bloque MÉTODO DE ENTREGA con ese dato.

# "1" suelto o la palabra delivery. El "1"/"2" solo cuenta si NUESTRA pregunta de
# entrega está pendiente (lo garantiza delivery_pending), así que aquí basta con
# reconocer las formas explícitas y los números.
_DELIVERY_NUM = re.compile(r"\s*1\b")
_PICKUP_NUM = re.compile(r"\s*2\b")

_DELIVERY_PALABRAS = re.compile(
    # «deliveri» es como lo escribe medio WhatsApp. Sin esta forma, «Mi corazón tiene
    # deliveri» se trataba como consulta de medicamento y el cliente recibía «No tengo
    # información confirmada sobre ese medicamento» (provider 36, 2026-12-12 12:28).
    r"\b(delivery|deliveri|deliver|delibery|deliberi|env[íi]o|envios|env[ií]os|enviar|enviarlo|enviarla|"
    r"env[ií]en|envien|env[ií]enme|envienme|env[ií]ame|enviame|env[ií]an|envian|"
    r"env[ií]as|envias|env[ií]a|envia|env[ií]e|envie|mandar|mandarlo|mandarla|manden|"
    r"m[aá]ndenme|mandenme|m[aá]ndame|mandame|mandan|mandas|manda|"
    r"a\s+domicilio|domicilio|a\s+mi\s+casa|traerlo|traelo|llevar|llevarlo|"
    r"despacho|despachar|desp[aá]chenme|motorizado)\b",
    re.IGNORECASE,
)


_RE_PREGUNTA_DELIVERY = re.compile(
    r"(?:tienen|tiene|hay|hacen|hace|manejan|maneja|trabajan|ofrecen|dan)\b[^.?]{0,25}"
    r"(?:deliver\w*|env[ií]os?|domicilio|motorizado)"
    r"|\b(?:hacen|tienen|hay)\s+deliver\w*",
    re.IGNORECASE,
)


def _pregunta_por_el_servicio_de_entrega(texto: str) -> bool:
    """¿Pregunta si la farmacia TIENE delivery? — es una pregunta de SERVICIO, no de fármaco.

    «Mi corazón tiene deliveri» (provider 36, 2026-12-12 12:28) no nombra ningún medicamento:
    el agente buscaba «corazon deliveri» y contestaba «No tengo información confirmada sobre
    ese medicamento». Se responde al servicio: sí hay delivery, ¿qué producto y a dónde?
    """
    return bool(_RE_PREGUNTA_DELIVERY.search(texto or ""))


def _es_peticion_de_envio(texto: str) -> bool:
    """¿El cliente pide que le ENVÍEN el pedido? ('quiero que me lo envíen por favor')

    Caso real (provider 19, 2026-10-31): con esa frase el agente volvió a buscar
    DICLOFENAC y soltó 20 presentaciones (inyectables, gel, gotas oftálmicas) en vez de
    responder al envío.

    «Me pueden MANDAR una foto del producto?» NO es pedir el envío del pedido: el verbo
    «mandar» con una foto es pedir una imagen. Aquí se contesta envío/delivery y el cliente
    se queda sin lo que pidió (medido 2026-12-21).
    """
    if _pide_foto(texto or ""):
        return False
    return bool(_DELIVERY_PALABRAS.search(texto or ""))

# Menú del MÉTODO DE ENTREGA y petición de la dirección. Mensajes DETERMINISTAS:
# se envían tal cual (no pasan por el LLM) para que las opciones 1/2 sean siempre
# las mismas y el cliente pueda responder con un número.
# PRECIO SIN PRODUCTO. El cliente ve el producto en un ESTADO de WhatsApp y escribe
# solo "precio" / "cuál es el precio?". En una sesión NUEVA no hay contexto de qué
# producto es: el modelo inventa uno (o cotiza el medicamento que le parece) y el
# cliente recibe un precio que no es. La respuesta honesta es avisar que un auxiliar
# lo atiende y pasar la conversación a un humano.
RESPUESTA_PRECIO_SIN_PRODUCTO = "En un momento un auxiliar te atiende y te cotiza. ✅"

# Palabras que pueden aparecer en una pregunta de precio SIN nombrar el producto.
_PALABRAS_PREGUNTA_PRECIO = {
    "precio", "precios", "cuesta", "cuestan", "vale", "valen", "sale", "salen",
    "costo", "costos", "cuanto", "cuanta", "es", "el", "la", "los", "las", "de",
    "del", "por", "favor", "hola", "buenas", "buenos", "dias", "dia", "tardes",
    "tarde", "noches", "noche", "gracias", "esta", "estan", "cual", "cuales",
    "seria", "serian", "me", "dice", "dices", "decir", "info", "informacion",
    "y", "a", "en", "su", "este", "senor", "senora", "amigo", "amiga", "disculpe",
    "oye", "ola", "sabes", "podria", "puede", "decirme", "quisiera", "saber",
    "cuanto", "q", "x", "favor",
}


# El saludo del negocio es un mensaje de BIENVENIDA (dirección, pedido de nombre), no algo
# que se diga una vez en la vida del contacto. `_es_primer_turno` cuenta el historial ENTERO,
# así que a un cliente que escribió hace tres días no le volvía a salir nunca: la farmacia
# configuraba su saludo y solo lo veían los contactos nuevos. La ventana es la misma que usa
# el contexto de producto (24 h): el mismo día es la misma sesión; al día siguiente, bienvenida.
SALUDO_SESION_HORAS = LISTA_PRECIOS_TTL_HORAS


def _es_primer_turno_de_la_sesion(
    recientes: list[Any],
    indice_actual: int | None = None,
    ahora: datetime | None = None,
) -> bool:
    """¿El cliente no ha escrito nada en esta SESIÓN (últimas `SALUDO_SESION_HORAS`)?

    `recientes` son los `BotMessage` de la conversación, del más viejo al más nuevo, e
    incluyen el mensaje de ESTE turno — que se descarta por índice para no contarlo como
    «ya escribió antes».
    """
    ahora = ahora or datetime.now(timezone.utc)
    limite = ahora - timedelta(hours=SALUDO_SESION_HORAS)
    for i, m in enumerate(recientes):
        if indice_actual is not None and i == indice_actual:
            continue  # el mensaje de este turno
        if getattr(m, "role", None) != "user":
            continue
        creado = getattr(m, "created_at", None)
        if creado is None:
            return False  # sin fecha: conservador, no repetir la bienvenida
        if getattr(creado, "tzinfo", None) is None:
            creado = creado.replace(tzinfo=timezone.utc)
        if creado >= limite:
            return False  # ya escribió en esta sesión
    return True


def _es_primer_turno(messages: list[dict[str, Any]]) -> bool:
    """¿Este es el PRIMER mensaje del cliente en la sesión?

    `messages` trae el system + el historial + el mensaje de este turno. Si hay un solo
    `user`, la conversación arranca aquí: no hay producto previo del que hablar.
    """
    return sum(1 for m in messages if m.get("role") == "user") <= 1


def _pregunta_precio_sin_producto(texto: str) -> bool:
    """¿El mensaje pregunta SOLO el precio, sin nombrar ningún producto?

    'precio' · 'cuál es el precio?' · 'cuanto cuesta' · 'buenas, en cuanto sale?'
      → True (no hay forma de saber de qué producto habla)
    'precio del atamel' · 'cuanto cuesta la insulina'
      → False (hay producto: lo resuelve el flujo normal)
    """
    t = _normalizar_tildes((texto or "").lower())
    palabras = [w for w in re.findall(r"[a-zñ]+", t) if w]
    if not palabras or len(palabras) > 8:
        return False
    if not any(w in {"precio", "precios", "cuesta", "cuestan", "vale", "valen",
                     "sale", "salen", "costo", "costos", "cuanto", "cuanta"}
               for w in palabras):
        return False
    return all(w in _PALABRAS_PREGUNTA_PRECIO for w in palabras)


MENSAJE_METODO_ENTREGA = (
    "Antes de cerrar tu pedido, ¿cómo prefieres recibirlo?\n\n"
    "1️⃣ Delivery (envío a tu dirección)\n"
    "2️⃣ Retirar en Farmacia\n\n"
    "Responde *1* o *2*."
)

# Respuestas NEGATIVAS a "¿Confirmas el pedido con un *SI*, o quieres agregar otro
# medicamento?". Se comparan contra el mensaje COMPLETO (fullmatch): un "no tengo la
# receta" o un "no, tráeme atamel" NO son una negativa a confirmar, son otra cosa.
_NEGATIVAS_CONFIRMACION = re.compile(
    r"\s*(?:no|nop|nope|nel|no\s+gracias|no,?\s+gracias|no\s+por\s+ahora|"
    r"no\s+todavia|no\s+todavía|todavia\s+no|todavía\s+no|aun\s+no|aún\s+no|"
    r"no\s+quiero|no\s+confirmo|no\s+confirmar|dejalo\s+asi|déjalo\s+así|"
    r"no\s+por\s+los\s+momentos)[.!,\s]*",
    re.IGNORECASE,
)


# Relleno que acompaña a un saludo sin aportar tema: "hola de nuevo", "buenas, otra vez".
_RE_RELLENO_SALUDO = re.compile(
    r"\b(?:de\s+nuevo|otra\s+vez|por\s+aca|por\s+acá|que\s+tal|como\s+estas|"
    r"cómo\s+estás|como\s+estan|cómo\s+están|espero\s+que\s+bien|"
    r"disculpa|disculpe|perdon|perdón|amig[oa]|senor|señor|senora|señora)\b",
    re.IGNORECASE,
)


# Vocabulario ESTRICTO de saludo. NO se usa `_es_solo_saludo` de tools.py porque ese
# incluye cortesías que en el flujo significan otra cosa: «listo» abre el resumen del
# carrito, «si» confirma el pedido, «ok» cierra. Tomarlas por saludo rompe el flujo
# (medido justo después de desplegar la primera versión de este guard: «listo» y «1»
# recibieron la respuesta de saludo).
_PALABRAS_SALUDO = frozenset({
    "hola", "holi", "holaa", "buenas", "buenos", "buen", "buena", "dia", "dias",
    "tardes", "noches", "saludos", "saludo", "epa", "hey", "tal", "que", "como",
    "estas", "esta", "amigo", "amiga", "doc", "doctor", "doctores", "gente",
})
_CORE_SALUDO = frozenset({"hola", "holi", "holaa", "buenas", "buenos", "buen", "saludos", "saludo", "epa", "hey"})


def _horas_del_pedido(conv: Any) -> float | None:
    """Horas desde el último AVANCE real del pedido (None si no hay sello).

    Se usa `avance_at`, que se sella al ofrecer la lista, mover el carrito, elegir la
    entrega o mostrar el resumen: es el «esto sigue vivo» del hilo. `updated_at` no sirve
    porque lo mueve cualquier mensaje, incluido el saludo que estamos contestando.
    """
    sello = getattr(conv, "avance_at", None)
    if sello is None:
        return None
    if getattr(sello, "tzinfo", None) is None:
        sello = sello.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - sello).total_seconds() / 3600.0


def _es_saludo_suelto(texto: str) -> bool:
    """¿El mensaje es SOLO un saludo, sin consulta ni cifras detrás?

    'hola' → True · 'hola de nuevo' → True · 'buen dia amigo' → True
    'hola, tienes atamel' → False · 'listo' → False · '1' → False · 'si' → False

    Se exige (a) ninguna cifra, (b) al menos una palabra de saludo de verdad y (c) que
    TODAS las palabras restantes sean de saludo. Así «listo», «si», «ok» y «1» siguen su
    camino normal en el flujo del carrito.
    """
    crudo = (texto or "").strip()
    if not crudo or re.search(r"\d", crudo):
        return False
    limpio = _RE_RELLENO_SALUDO.sub(" ", crudo)
    palabras = [
        _normalizar_tildes(p) for p in re.findall(r"[a-záéíóúüñÁÉÍÓÚÜÑ]+", limpio.lower())
    ]
    if not palabras or len(palabras) > 6:
        return False
    if not (set(palabras) & _CORE_SALUDO):
        return False
    return all(p in _PALABRAS_SALUDO for p in palabras)


def _es_negativa_de_confirmacion(texto: str) -> bool:
    """¿El cliente dijo NO a la pregunta de confirmación del resumen?"""
    return bool(_NEGATIVAS_CONFIRMACION.fullmatch((texto or "").strip()))


def _resumen_corto_de_entrega(conv: Any) -> str:
    """Cómo se entrega el pedido, en una línea: para no repetir el bloque entero."""
    if getattr(conv, "delivery_method", None) == "delivery":
        return "con delivery a tu dirección"
    if getattr(conv, "delivery_method", None) == "pickup":
        return "para retirar en farmacia"
    return ""


# OFERTA DE PASE A UN HUMANO. El cliente contesta "Sí" y hay que derivar de verdad: antes
# ese "Sí" caía en el guard de carrito vacío ("Todavía no tienes nada en el pedido").
# Caso real (provider 36, 2026-11-28 12:53).
_RE_OFRECE_HANDOFF = re.compile(
    r"\b(?:comunicar|comunico|comunique|pasar|paso|pase|conectar|conecto|conecte|"
    r"contactar|contacto|contacte|derivar|derivo|derive|transferir|transfiero|transfiera)"
    r"\s+con\s+(?:un|una|el|la)\s+"
    r"(?:asistente|asesor|auxiliar|humano|persona|compa[nñ]er[oa]|farmac[eé]utico)",
    re.IGNORECASE,
)


def _ofrece_handoff(texto: str) -> bool:
    return bool(_RE_OFRECE_HANDOFF.search(texto or ""))


MENSAJE_HANDOFF_CONFIRMADO = (
    "Listo ✅ Ya avisé a un auxiliar de la farmacia con tu consulta; "
    "en un momento te escribe por aquí mismo con el dato confirmado."
)

# EL CLIENTE ESTÁ EN LA PUERTA Y DICE QUE ESTÁ CERRADO. Afirmarle "el horario es 8-6,
# así que debería estar abierta" es contradecir a quien está mirando la reja (provider 36,
# 2026-11-29 10:31). No se puede verificar desde el chat: se reconoce, se avisa al equipo y
# se registra el handoff.
_RE_REPORTA_CERRADO = re.compile(
    r"\b(?:farmacia|local|negocio|tienda|esto)\s+(?:est[aá]n?\s+)?cerrad[oa]\b|"
    r"\bcerrad[oa]\s+(?:la\s+)?(?:farmacia|local|negocio)\b|"
    r"\bno\s+(?:est[aá]n?\s+)?(?:abiert[oa]|abrieron)\b",
    re.IGNORECASE,
)

MENSAJE_LOCAL_CERRADO = (
    "Gracias por avisar 🙏 No puedo verificar desde aquí si la farmacia está abierta, "
    "así que ya dejé el aviso al equipo para que te atiendan en cuanto puedan.\n\n"
    "Tu pedido queda registrado y lo procesan al abrir."
)

MENSAJE_CIERRE_BREVE = (
    "¡Con gusto! 🙌 Si necesitas algo más, aquí estoy."
)

# ── SALUDO SUELTO ────────────────────────────────────────────────────────────────────
# "hola" a las horas de un resumen. El cliente no preguntó un precio ni quiere elegir
# entre opciones: saluda. Se contesta al saludo, recordando en UNA línea lo que quedó
# pendiente para que pueda retomarlo.
MENSAJE_SALUDO = (
    "¡Hola! 👋 ¿Qué medicamento necesitas?\n\n"
    "Escríbeme el nombre y te digo precio y disponibilidad."
)

# El cliente ACABA de recibir una lista y saluda. Preguntarle «¿qué medicamento necesitas?»
# es empezar de cero: no escuchó nada de lo que le acabamos de mandar.
# (provider 36, 2026-12-17 17:44: cinco medicamentos cotizados y a la «Buenas tardes» el
# agente contestó «¡Hola! 👋 ¿Qué medicamento necesitas?»).
MENSAJE_SALUDO_CON_OPCIONES = (
    "¡Hola de nuevo! 👋 Sigo con lo que te mostré.\n\n"
    "Dime si quieres alguna de esas opciones (por ejemplo «2 cajas de la opción 1») "
    "o si buscas otro medicamento."
)

# SEGUNDO saludo seguido, sin que el cliente haya elegido nada. Repetir el mismo párrafo tal cual
# deja al cliente en bucle («Buenos días.» → «¡Hola de nuevo! Sigo con lo que te mostré.» →
# «Buenos días.» → lo mismo, provider 36, 2026-12-21 08:41-08:42). Se contesta distinto y se le
# pone delante la acción concreta.
MENSAJE_SALUDO_OTRA_VEZ = (
    "Aquí sigo 😊 Por si se perdió la lista: las opciones que te mostré siguen disponibles.\n\n"
    "Escríbeme «2 cajas de la opción 1» (o el número que quieras) y te lo dejo en el pedido, "
    "o dime el nombre de otro medicamento y lo busco."
)


# ── PEDIDO DE LA TIENDA ONLINE ────────────────────────────────────────────────────
# El ecommerce manda este bloque cuando el cliente YA cerró un pedido:
#
#     Hola, ¡quiero realizar un pedido!
#     *RESUMEN DE COMPRA:*
#     * 1x OMEGA 3 1000MG X 60 CAP NATURIST - $15.00
#     *Total:* $23.00 (21,559.14 Bs)
#     *DATOS DE FACTURACIÓN:* Nombre / Cédula / Teléfono
#     *MÉTODO DE ENTREGA:* Retirar en Farmacia
#
# No es una consulta: el pedido existe y lo único que falta es que un humano lo despache.
# Contestar —peor, con un guard de «esas opciones no coinciden con la última lista»— le
# habla encima a un pedido ya cerrado y confunde al cliente.
#
# La firma es el BLOQUE, no la frase: «quiero realizar un pedido» lo escribe cualquiera, así
# que se exige el resumen de compra junto con la facturación o el método de entrega.
def _es_pedido_de_la_tienda(texto: str) -> bool:
    t = _normalizar_tildes((texto or "").lower())
    if not t:
        return False
    t = re.sub(r"[*_`]+", " ", t)
    t = re.sub(r"\s+", " ", t)
    if "resumen de compra" not in t:
        return False
    return "datos de facturacion" in t or "metodo de entrega" in t


def _saludo_de_bienvenida(
    profile: Any,
    messages: list[dict[str, Any]] | None,
    primer_turno_sesion: bool | None = None,
) -> str:
    """El saludo que recibe el cliente cuando abre el chat.

    Si la farmacia escribió su SALUDO en el menú Agente del CRM, ese texto manda — y se manda
    VERBATIM (con sus saltos de línea), la primera vez de la conversación. Antes solo viajaba
    al prompt como «saludo sugerido» y el modelo escribía el suyo («¡Hola, buen día! Aquí
    Robi…»), así que la farmacia configuraba un saludo que nadie leía.

    A partir del segundo «hola» se usa el corto: repetir la dirección y el pedido de nombre
    cada vez que el cliente saluda sería ruido.
    """
    primer_turno = (
        _es_primer_turno(messages or [])
        if primer_turno_sesion is None
        else primer_turno_sesion
    )
    if not primer_turno:
        return MENSAJE_SALUDO
    texto = (getattr(profile, "greeting", None) or "").strip()
    return texto or MENSAJE_SALUDO

MENSAJE_SALUDO_CON_PEDIDO = (
    "¡Hola de nuevo! 👋 Tu pedido quedó con {n} producto(s){entrega}.\n\n"
    "¿Lo confirmas con un *SI* o quieres agregar otro medicamento?"
)

MENSAJE_SALUDO_PEDIDO_VIEJO = (
    "¡Hola! 👋 La última vez quedó un pedido con {n} producto(s){entrega}, pero ya pasó "
    "un rato.\n\n"
    "¿Lo retomamos o buscas otro medicamento?"
)

MENSAJE_CARRITO_VACIO_AL_CONFIRMAR = (
    "Todavía no tienes nada en el pedido 🙂\n\n"
    "Dime qué medicamento buscas (y cuántas cajas quieres) y te lo agrego al instante."
)

MENSAJE_CONFIRMACION_SIGUE = (
    "Sin problema 👍 Dejo tu pedido tal cual{entrega}.\n\n"
    "Si quieres agregar otro medicamento, dime cuál y lo busco. "
    "Y cuando quieras cerrarlo, confírmame con un *SI*."
)

MENSAJE_ENTREGA_CONFIRMADA = (
    "Perfecto, {metodo} 👍 Tu pedido sigue tal cual. "
    "Cuando quieras cerrarlo, confírmame con un *SI*."
)

MENSAJE_PEDIR_DIRECCION = (
    "¡Perfecto! 🛵 Envíame la *dirección* donde quieres recibir el pedido "
    "(calle, número, sector y una referencia si aplica)."
)

# El cliente pide hablar con una persona del negocio. La respuesta es DETERMINISTA:
# reconoce la petición, confirma que YA se avisó al equipo y no promete contactos
# personales (el agente no debe dar teléfonos de empleados). El tono es cálido: el
# cliente que pide un humano suele estar frustrado o con prisa.
MENSAJE_HANDOFF_HUMANO = (
    "¡Claro que sí! Ya avisé al equipo de la farmacia para que te atienda una "
    "persona directamente. 🙌\n\n"
    "En breve se comunican contigo por este mismo chat. Si quieres adelantar algo, "
    "déjame aquí tu consulta y se la paso tal cual."
)

# ------------------------------------------------------------- HANDOFF ---
# Detección DETERMINISTA de "quiero hablar con un humano". El prompt ya pide llamar
# la tool `handoff` "SIEMPRE, a la primera", pero depender del modelo deja el caso al
# azar: medido en producción (conv 2720, 07-oct), el cliente escribió "Pasame el humano"
# y el agente respondió "no puedo pasarte el contacto de ninguna persona directamente"
# SIN hacer el handoff.
_HANDOFF_PALABRAS_PERSONA = (
    "humano", "humana", "persona", "personas", "empleado", "empleada",
    "encargado", "encargada", "gerente", "supervisor", "asesor", "vendedor",
    "alguien", "dueño", "dueña",
    # 'el equipo' es el personal del negocio. Caso real (provider 19, 2026-10-29):
    # "Puedes por favor pasarlo al equipo" no activaba el guard y el agente buscó
    # 'pasarlo' en el catálogo ("⚠️ No tengo PASARLO").
    "equipo", "staff", "farmacéutico", "farmaceutico", "químico", "quimico",
)
_HANDOFF_VERBOS = (
    "pasa", "pasame", "pásame", "pasen", "pasenme", "pasarme", "paselo", "pasamelo",
    "paseme", "páseme", "pasemelo", "quiero", "quisiera", "necesito", "puedo",
    "deseo", "prefiero", "hablar", "comunicar", "comunicarme", "chatear",
    "atiendanme", "atiendeme", "tratar",
    # CON PRONOMBRE: 'pasarlo/pasarla/pasarlos al equipo' es la forma más natural de
    # pedir el pase y no estaba.
    "pasarlo", "pasarla", "pasarlos", "pasarlas", "pasarselo", "pasárselo", "pasarle",
    "transferir", "transferirlo", "derivar", "derivarlo", "escalar", "escalarlo",
    "atienda", "atender", "atiéndelo", "atiendelo",
)
# RAÍCES de los verbos de pase: cubren las formas con pronombre que no se pueden enumerar
# ('derívalo', 'transferirlo', 'escalalo', 'atendedme', 'pásemelo').
_HANDOFF_RAICES = (
    "pas", "transfer", "deriv", "escal", "atien", "atend", "comunic", "hablar", "chate",
    "quier", "necesit", "pued", "dese", "prefier", "tratar", "contact",
)
_PIDE_HUMANO = re.compile(
    r"(\bpas(?:a|ame|en|arme|elo|enme|eme|ame(?:lo)?)\b[^.]{0,25}\b(?:human|person|"
    r"emplead|alguien|encargad|due[ñn]|gerente|supervisor|vendedor|asesor|agente)|"
    r"\b(?:quiero|quisiera|necesito|puedo|deseo|prefiero)\b[^.]{0,25}\b"
    r"(?:hablar|comunicar(?:me)?|chatear|tratar|atend(?:er|erme))\b[^.]{0,20}"
    r"\b(?:human|person|emplead|alguien|encargad|gerente|supervisor|real)|"
    r"\b(?:hablar|comunicar(?:me)?)\s+con\s+(?:un|una|el|la)\s+"
    r"(?:human|person|emplead|encargad|due[ñn]|gerente|supervisor)|"
    r"\b(?:atien(?:de|dan)me|atiendanme)\s+(?:un|una)\s+(?:human|person)|"
    r"\b(?:human|persona)\s+real\b|"
    r"\bhay\s+(?:alguien|una\s+persona)\s+(?:ah[íi]|disponible)\b|"
    r"\b(?:no\s+)?quiero\s+(?:un|una)\s+(?:human|person)|"
    r"\bpasame\s+con\s+(?:alguien|el\s+encargad|el\s+due[ñn])|"
    r"\bpas(?:a|ame|arlo|arla|arlos|arlas|en|enme|eme|elo)\b[^.]{0,30}"
    r"\b(?:equipo|staff|personal|farmac[ée]utic\w*|auxiliar)\b)",
    re.IGNORECASE,
)


def _pide_hablar_con_humano(texto: str) -> bool:
    """¿El cliente pide EXPLÍCITAMENTE hablar con una persona del negocio?

    Se aplica sobre el texto del cliente SIN marcadores del sistema, para que las
    instrucciones internas ("pasa al lead a un humano si…") no lo disparen.

    Dos capas: un patrón de frases completas y una red de seguridad por palabras
    (verbo de petición + palabra de persona) que cubre los typos del cliente.
    """
    if not texto:
        return False
    t = texto.strip().lower()
    if _PIDE_HUMANO.search(t):
        return True
    palabras = re.findall(r"[a-záéíóúüñ]+", t)
    if any(p in t for p in _HANDOFF_PALABRAS_PERSONA) and (
        any(v in t for v in _HANDOFF_VERBOS)
        or any(w.startswith(_HANDOFF_RAICES) for w in palabras)
    ):
        # "te paso con un humano" / "voy a pasarte con alguien" es el AGENTE hablando
        # (o el historial citado), no una petición del cliente: NO cuenta.
        if re.search(r"\b(te|le)\s+paso\b|\bvoy\s+a\s+pasarte\b", t):
            return False
        return True
    return False
_PICKUP_PALABRAS = re.compile(
    r"\b(retirar|retiro|reto|buscar(?:lo)?|voy\s+a\s+buscar|paso\s+a\s+buscar|"
    r"paso\s+por|lo\s+recojo|recojo|recoger|en\s+la\s+farmacia|en\s+tienda|"
    r"presencial|yo\s+lo\s+busco)\b",
    re.IGNORECASE,
)


def _eleccion_entrega(texto: str) -> str | None:
    """¿El cliente eligió delivery o retiro? None si no se reconoce.

    Se usa SOLO cuando el agente acaba de preguntar por el método de entrega
    (`delivery_pending == 'method'`), así que un "1"/"2" suelto es la respuesta a
    ESA pregunta. Las palabras explícitas también se aceptan por si el cliente
    contesta "quiero delivery" o "lo retiro yo".
    """
    if not texto:
        return None
    t = texto.strip().lower()
    # Número suelto (la respuesta más común al menú 1/2).
    if re.fullmatch(r"\s*1\s*[.)]?\s*", t):
        return "delivery"
    if re.fullmatch(r"\s*2\s*[.)]?\s*", t):
        return "pickup"
    # Palabras explícitas. El retiro gana si menciona ambas ("lo retiro, no envío").
    if _PICKUP_PALABRAS.search(t):
        return "pickup"
    if _DELIVERY_PALABRAS.search(t):
        return "delivery"
    return None


def _pide_el_total(texto: str) -> bool:
    """¿El cliente está pidiendo el TOTAL / el resumen del pedido?

    Se evalúa cuando el agente ACABA de preguntar cómo quiere recibir el pedido
    (`delivery_pending == 'method'`) y el cliente, en vez de contestar "1"/"2", pregunta
    cuánto es. Hay que contestarle lo que pide, no repetirle el menú.

    Caso real (conv 1003, provider 19, 2026-10-16):
        22:19  cliente: "Cuánto sería el total."
        22:19  agente : "Antes de cerrar tu pedido, ¿cómo prefieres recibirlo? 1 / 2"
        22:20  cliente: "Cuánto sería el monto total de los 3 productos ?"
               agente : (sin respuesta — el menú se repetía)
    El cliente preguntó el total DOS veces y nunca lo vio.

    NO se usa para decidir si mostrar el resumen: eso ya lo hace `_quiere_ver_resumen`.
    Esto es solo para reconocer que el cliente está INSISTIENDO con el total mientras hay
    una pregunta de entrega en vuelo. Por eso es deliberadamente amplio: en ese contexto,
    'total' o 'monto' sin más ya significan "dame la cuenta".
    """
    if not texto:
        return False
    t = texto.strip().lower()
    if _INTENTO_VER_RESUMEN.search(t):
        return True
    if re.search(r"\b(total|monto|subtotal|cuenta)\b", t):
        return True
    # "cuánto es/sale/vale/sería" sin la palabra total ("¿y cuánto es?", "¿cuánto sale?").
    # Exige el verbo: un 'cuánto' suelto puede ser una pregunta de dosis ("cuánto de X").
    return bool(re.search(
        r"\bcu[aá]nt[oa]s?\s+(?:es|son|sale|salen|vale|valen|ser[íi]a|serian|"
        r"ser[íi]an|me\s+da|da|queda|quedan|cuesta|cuestan)\b", t))


def _es_resumen_de_pedido(texto: str) -> bool:
    """¿El texto es el RESUMEN del pedido (productos + total)?

    Se usa para no mostrarlo antes de que el cliente elija cómo quiere recibirlo.
    """
    if not texto:
        return False
    t = texto
    return ("Productos:" in t or "Cantidad:" in t) and ("Total:" in t or "Subtotal:" in t)


def _es_opcion_numerada(texto: str) -> bool:
    """¿El cliente respondió solo con el número de la opción («2», «la 3», «opción 1»)?

    Se usa para no confundir esa elección con una dirección: `_parece_direccion` acepta
    dígitos sueltos como señal de número de casa.
    """
    t = (texto or "").strip().lower()
    return bool(re.fullmatch(r"(?:la\s+|opci[oó]n\s+|n[uú]mero\s+)?\d{1,2}", t))


# Dosis/presentación: "25/250", "850 mg", "120 dosis", "10 ml". Un texto así es una consulta
# de medicamento, no una dirección.
_PARECE_DOSIS = re.compile(
    r"\d+\s*/\s*\d+"
    r"|\d+\s*(?:mg|mcg|ml|cc|gr?|g|ui|iu|tab|tabs|caps?|comp|comprimidos?|dosis|"
    r"sobres?|ampollas?|gotas?|óvulos|ovulos)\b",
    re.IGNORECASE,
)


# Una FORMA farmacéutica no es un producto. Si el único término buscado es «inhalador»,
# responder «De inhalador no tengo en el catálogo» es tratar la forma como si fuera el
# medicamento. Caso real (provider 04, 2026-12-10): tras mostrarle el inhalador el cliente
# dijo «Solo pregunté si tienen ese inhalador».
_SOLO_FORMA = re.compile(
    r"^(?:(?:el|la|los|las|un|una|ese|esa|este|esta|esos|esas)\s+)?"
    r"(?:inhalador(?:es)?|jarabes?|tabletas?|comprimidos?|capsulas?|cremas?|unguentos?|"
    r"gotas?|ampollas?|supositorios?|ovulos?|solucion|suspension|polvo|parches?|"
    r"sobres?|locion|gel|shampoo|jabon)$",
    re.IGNORECASE,
)


def _es_solo_forma(termino: str) -> bool:
    """¿El término es únicamente una forma farmacéutica («inhalador», «jarabe»)?"""
    t = _normalizar_tildes((termino or "").strip())
    return bool(_SOLO_FORMA.match(t))


def _parece_direccion(texto: str) -> bool:
    """¿El texto parece una dirección de entrega?

    Se evalúa cuando el agente pidió la dirección (`delivery_pending=='address'`),
    así que el mensaje es la respuesta a ESA pregunta. Se exige una señal mínima de
    dirección para no guardar una consulta de medicamento como si fuera dirección.
    """
    if not texto:
        return False
    t = texto.strip()
    if len(t) < 5 or len(t) > 300:
        return False
    # Un ENLACE no es una dirección: "Delivery — https://www.instagram.com/p/DeknSD3nDES"
    # (provider 19, 2026-10-31). Tampoco lo es un texto sin letras.
    if re.search(r"(https?://|www\.|\.com\b|\.ve\b|instagram|facebook|tiktok|maps\.)", t, re.I):
        return False
    if len(re.sub(r"[^A-Za-zÁÉÍÓÚÑáéíóúñ]", "", t)) < 4:
        return False
    # Señales típicas de dirección en Venezuela.
    # OJO: un NÚMERO SUELTO no es una dirección. Antes bastaba `|\d{1,4}` y por eso
    # «Tendrán Seretide 25/250» y «tienen metformina 850» se tomaban por direcciones: el
    # agente contestaba «Anoté la entrega en esa dirección 👌 ¿Confirmas el pedido?» a una
    # consulta de inhalador (provider 04, 2026-12-10 19:23 y otra vez 19:28).
    if _PARECE_DOSIS.search(t):
        return False
    señales = re.compile(
        r"\b(av(?:e|enida)?|calle|callej[oó]n|carrera|carera|urbanizaci[oó]n|urb|"
        r"sector|barrio|manzana|mz|parcela|pc|residencias|edificio|edif|"
        r"torre|apto|apartamento|aparta|piso|casa|quinta|qta|villa|"
        r"vereda|pasaje|pje|transversal|diagonal|bloque|"
        r"centro\s+comercial|c\.?\s?c\.)\b",
        re.IGNORECASE,
    )
    if señales.search(t):
        return True
    # También se dan direcciones sin la palabra «calle»:
    #   "Que estoy ubicada en la sambisente con 53"   (provider 04, 2026-11-30)
    if re.search(
        r"\b(ubicad[oa]s?|vivo\s+en|vivimos\s+en|estoy\s+en|estamos\s+en|"
        r"mi\s+direcci[oó]n|direcci[oó]n\s+es|entrega\s+en|entregar\s+en|"
        r"retirar\s+en|retiro\s+en)\b",
        t,
        re.I,
    ):
        return True
    # "<zona> con <número>" — intersección: "sambisente con 53"
    return bool(re.search(r"[A-Za-zÁÉÍÓÚÑáéíóúñ]{4,}\s+con\s+\d{1,4}\b", t))


def _hay_pregunta_de_entrega(runtime: Any) -> bool:
    """¿El agente está esperando una respuesta del PASO DE ENTREGA?

    Una sola definición para los DOS sitios que resuelven números contra
    `last_options` (el pre-check antes del LLM y el backstop de la rama sin-tools).
    Antes la guarda estaba copiada en ambos, con el riesgo de que uno divergiera.

    Mientras haya una pregunta de entrega en vuelo, un "1"/"2" suelto contesta ESA
    pregunta y NUNCA elige una opción de la lista de medicamentos. Sin esto:
    "2" (LA SANTE), luego "1" (delivery) → el "1" se resolvía como la opción 1 del
    catálogo y se agregaba otro medicamento que el cliente no pidió.
    """
    pendiente = getattr(getattr(runtime, "_conv", None), "delivery_pending", "") or ""
    return bool(pendiente or getattr(runtime, "delivery_pendiente", ""))


def _agente_pidio_precisar(messages: list[dict[str, Any]]) -> bool:
    """True si el turno anterior del agente pidió PRECISAR la búsqueda.

    Es el contexto que da sentido a respuestas cortas como "650", "Tabletas 650",
    "el de calox" o "la de 30": no son mensajes sueltos, son la respuesta a una
    pregunta concreta del agente. Saberlo permite tratar ese turno como un
    REFINAMIENTO de la búsqueda anterior en vez de una consulta nueva.
    """
    texto = _ultimo_mensaje_asistente(messages)
    if not texto:
        return False
    t = texto.lower()
    return any(p in t for p in _PREGUNTAS_PRECISAR)


def filtrar_opciones_mostradas(
    respuesta: str, opciones: list[dict[str, Any]] | None
) -> tuple[list[dict[str, Any]], str]:
    """Filtra la lista de opciones que el cliente YA VIO según su respuesta.

    POR QUÉ NO BASTA RE-CONSULTAR EL CATÁLOGO: el motor del CRM, cuando la
    consulta trae varios tokens, cae al grupo difuso y matchea por el fármaco
    ignorando el resto. Medido contra el catálogo real, 'acetaminofen 650 calox'
    devuelve los MISMOS 20 productos con TODOS los laboratorios (DROTAFARMA,
    ELTER, CALOX, GV, ALESS) — no filtra la marca. Re-consultar tampoco servía
    para el tamaño ('el de 30').

    Pero el agente guarda `last_options`: la lista EXACTA que el cliente vio, en
    el mismo orden. Filtrarla localmente es determinista y no depende del matcher
    del catálogo. Medido: 'el de calox' → 2 opciones (las de CALOX), 'el de 30' →
    1, 'la caja de 20' → 1.

    Devuelve (opciones_filtradas, motivo). Si no reconoce la respuesta, devuelve
    la lista completa con motivo '' — nunca vacía, para no esconder productos.
    """
    if not respuesta or not opciones:
        return opciones or [], ""

    def norm(s: object) -> str:
        t = str(s or "").lower()
        for a, b in (("á", "a"), ("é", "e"), ("í", "i"), ("ó", "o"), ("ú", "u"),
                     ("ñ", "n"), ("ü", "u")):
            t = t.replace(a, b)
        return t

    t = norm(respuesta)
    # Un pedido ("2 cajas") o la elección de una opción por número ("la 3") NO son
    # filtros: los resuelve el backstop de carrito. No tocar la lista.
    if re.search(r"\b\d+\s*(?:cajas?|unidades?|frascos?|paquetes?|blisters?)\b", t):
        return opciones, ""
    if re.search(r"\b(?:la|el|opcion|opción|numero|número)\s*\d{1,2}\b", t) and not re.search(
        r"\b\d{3,4}\b", t
    ):
        return opciones, ""

    # 1) DOSIS: número de 3-4 cifras → la concentración en mg del título.
    m = re.search(r"\b(\d{3,4})\b", t)
    if m:
        dosis = m.group(1)
        sel = [p for p in opciones
               if re.search(rf"\b{dosis}\s*mg\b", norm(p.get("nombre") or p.get("producto")))]
        if sel:
            return sel, f"dosis {dosis} mg"

    # 2) TAMAÑO de la caja: número pequeño → el "X N" del título ('el de 30').
    m = re.search(r"\b(\d{1,2})\b", t)
    if m:
        n = m.group(1)
        sel = [p for p in opciones
               if re.search(rf"x\s*{n}\b", norm(p.get("nombre") or p.get("producto")))]
        if sel:
            return sel, f"tamaño x{n}"

    # 3) MARCA o laboratorio: palabra con cuerpo que aparezca en algunos títulos.
    #    Se excluyen las palabras del propio fármaco y las genéricas del dominio
    #    ('tabletas', 'caja', 'marca', 'generico'): no identifican una opción.
    genericas = {
        "acetaminofen", "paracetamol", "tabletas", "tableta", "tab", "capsulas",
        "capsula", "comprimidos", "jarabe", "gotas", "suspension", "caja", "marca",
        "generico", "generica", "laboratorio", "quiero", "dame", "aquel", "esta",
        "este", "esas", "esos", "grande", "pequena", "pequeno", "barato", "caro",
        "unidades", "pastillas", "blister", "sobre",
    }
    for w in re.findall(r"[a-z]{4,}", t):
        if w in genericas:
            continue
        sel = [p for p in opciones
               if w in norm(p.get("nombre") or p.get("producto"))]
        if sel and len(sel) < len(opciones):
            return sel, f'marca "{w}"'

    return opciones, ""


def _es_confirmacion_resumen(texto: str) -> bool:
    """True si el texto, en respuesta a la pregunta de cierre del resumen, es una
    CONFIRMACIÓN de que el pedido está correcto ('si', 'correcto', 'perfecto').
    Un 'si' seguido de un medicamento ('si, atamel') NO cuenta: ahí el cliente
    quiere agregar algo al pedido."""
    if not texto:
        return False
    t = texto.strip().lower()
    # "si, quiero atamel" / "si agrega X" → quiere agregar, no confirmar.
    if re.search(r"\b(agreg|a[ñn]ad|suma|busca|quiero\s+\w{4,})", t):
        return False
    return bool(
        re.fullmatch(
            r"\s*(si|sí|ok|okey|dale|correcto|perfecto|exacto|todo correcto|"
            r"si todo correcto|sí todo correcto|esta bien|está bien|"
            r"asi es|así es|de acuerdo|claro)[.!,\s]*",
            t,
        )
    )


def _append_forced_tool(
    messages: list[dict[str, Any]],
    name: str,
    args: dict[str, Any],
    result: dict[str, Any],
) -> None:
    """Añade una tool-call forzada (backstop) + su resultado a los mensajes LLM."""
    # El id lleva un contador: en un turno puede inyectarse la MISMA herramienta varias
    # veces (pre-búsqueda + backstop de receta) y los ids repetidos rompen la conversación
    # en varias APIs.
    _usados = sum(
        1
        for m in messages
        for tc in (m.get("tool_calls") or [])
        if str(tc.get("id", "")).startswith(f"bkp_{name}")
    )
    _id = f"bkp_{name}" if not _usados else f"bkp_{name}_{_usados}"
    messages.append(
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": _id,
                    "type": "function",
                    "function": {
                        "name": name,
                        "arguments": json.dumps(args, ensure_ascii=False),
                    },
                }
            ],
        }
    )
    messages.append(
        {
            "role": "tool",
            "tool_call_id": _id,
            "content": json.dumps(result, ensure_ascii=False, default=str),
        }
    )


async def _fallback_farmacia(
    user_text: str, runtime: ToolRuntime, ctx: AppContext, farmacia: bool
) -> str:
    """Respuesta de respaldo cuando el LLM entra en bucle de tool-calls sin
    arguments. Consulta el catálogo directamente (si el usuario pidió un
    medicamento) para no dejar al cliente sin respuesta ni inventar datos."""
    if not farmacia:
        return "¿Me cuentas un poco más para ayudarte?"
    term = _extraer_termino_medicamento(user_text)
    if not term:
        return "Disculpa, no te entendí bien. ¿Qué medicamento estás buscando?"
    data = await ctx.crm.get_products(runtime._provider_id_val, q=term, limit=5)
    products = data.get("products") or []
    if not products:
        runtime.med_not_found = True
        return (
            f"Lo siento, no tenemos {term} en nuestro catálogo. "
            "¿Prefieres hablar con un humano que te ayude a conseguirlo?"
        )
    # Lista las presentaciones con precio en USD y Bs (formato amigable 💊).
    from app.tools import _formatear_lista_productos

    lista = _formatear_lista_productos(products, term)
    return lista + "\n\n" + MENSAJE_SUGERIDO_CARRITO


async def _respaldo_sin_texto(
    user_text: str, runtime: ToolRuntime, ctx: AppContext, farmacia: bool
) -> str:
    """D-A2/D-A4: respaldo determinista cuando el bucle de herramientas se agota
    (o se corta por degeneración) sin que el modelo produjera texto.

    Preferimos lo que YA se obtuvo del catálogo en el turno — `productos_turno`
    acumula TODAS las búsquedas con resultados, así ningún medicamento obtenido
    se pierde (caso A4: seis medicamentos en un mensaje). Si no hubo ningún
    resultado, se cae en `_fallback_farmacia` (consulta honesta), que nunca
    inventa precio, stock ni disponibilidad.
    """
    from app.tools import _formatear_lista_productos

    obtenidos = list(getattr(runtime, "productos_turno", None) or runtime.last_products)
    if farmacia and obtenidos:
        term = _extraer_termino_medicamento(user_text) or runtime.last_term or ""
        # NOTA: se intentó agrupar por medicamento AQUÍ y rompía los casos A4/A6 — el catálogo
        # puede devolver títulos que no comparten palabras con el término buscado y los productos
        # se perdían. La agrupación se resuelve ANTES: el turno con siete o más medicamentos
        # recibe rondas suficientes (`_rondas`) para llegar al post-proceso de la receta, que sí
        # agrupa por medicamento.
        return _formatear_lista_productos(obtenidos, term) + "\n\n" + MENSAJE_SUGERIDO_CARRITO
    # Sin resultados: consulta honesta. Si el catálogo está caído (error/timeout),
    # NO se deja al cliente en silencio ni se inventa nada: limitación honesta.
    try:
        return await _fallback_farmacia(user_text, runtime, ctx, farmacia)
    except Exception as exc:  # noqa: BLE001
        logger.warning("respaldo sin texto: el catálogo falló (%s) — limitación honesta", exc)
        return guards.TPL_VERIFICACION_CATALOGO


def _respuesta_envase_agotado(
    termino: str,
    env_pedido: str,
    disponibles: list[str],
    productos: list[dict[str, Any]],
) -> str:
    """Respuesta determinista cuando el cliente pide un TAMAÑO DE CAJA que no hay.

    POR QUÉ EXISTE: el cliente preguntó "No tienes de 10 pastillas?" y el agente
    re-listó los envases de 30 — los MISMOS que ya había mostrado. El cliente se fue
    creyendo que sí había respuesta a su pregunta, cuando la había y era "no". Re-listar
    sin decir el NO es no responder: el cliente no puede distinguir "no tengo" de "no me
    entendió".

    Se responde en dos partes: (1) el NO explícito con los tamaños que SÍ hay — así el
    cliente sabe con precisión qué pedir; (2) la lista de lo disponible, para que pueda
    elegir sin volver a preguntar.
    """
    nombre = termino.strip().upper()
    if disponibles:
        tam = ", ".join(f"{n} unidades" for n in disponibles)
        negativo = (
            f"No tengo {nombre} en envase de {env_pedido} unidades. "
            f"Lo tengo en: {tam}."
        )
    else:
        negativo = f"No tengo {nombre} en envase de {env_pedido} unidades."
    partes = [negativo]
    if productos:
        partes.append(_formatear_lista_productos(productos, termino))
        partes.append(MENSAJE_SUGERIDO_CARRITO)
    return "\n\n".join(partes)


def _extraer_refinamiento(texto: str) -> str:
    """Extrae SOLO el refinamiento de presentación del texto: el número+unidad
    de dosis o la forma ('10 mg', '30 tabletas', 'gotas', 'ampolla').

    'tienes acido folico de 10 mg' → '10 mg'
    '30 mg' → '30 mg'
    'quiero gotas' → 'gotas'

    Devuelve '' si no hay un refinamiento claro. NUNCA incluye verbos de
    consulta ni el nombre del medicamento (evita duplicar el término).

    ORDEN LIBRE (bug reportado 2026-10): el cliente responde a "¿qué miligramo
    necesitas?" escribiendo la FORMA antes del NÚMERO — "Tabletas 650", no "650
    tabletas". La primera versión solo reconocía NÚMERO→FORMA, así que en
    "Tabletas 650" la dosis se perdía y el término quedaba 'acetaminofen
    tabletas': el catálogo devolvía las 20 presentaciones con 325/500/650 mg
    mezcladas, que es exactamente lo que el refinamiento debía evitar.

    Y la forma se TRADUCE a su unidad de dosis: medido contra el catálogo real,
    'acetaminofen 650 tabletas' devuelve 20 productos con 325/500/650 mezclados
    (la palabra 'tabletas' no filtra nada), mientras 'acetaminofen 650 mg'
    devuelve 9, TODOS de 650. 'tabletas/comprimidos/capsulas' → mg; 'jarabe/
    jbe/gotas/suspension/ampolla' → ml.
    """
    if not texto:
        return ""
    t = texto.strip().lower()
    # ORDEN DE LOS CAMINOS: primero el ENVASE ('de 10 pastillas' → '10'), porque si
    # cayera al camino de dosis, la forma se traduciría a 'mg' y buscaríamos la dosis
    # '10 mg' (inexistente) en vez del envase de 10 unidades. Ver `_pedido_de_envase`.
    env = _pedido_de_envase(t)
    if env:
        return env
    # Número + unidad explícita (la forma más fiable, en cualquier orden).
    # Las FORMAS líquidas (jarabe, gotas, ampolla...) entran aquí para que se
    # traduzcan a ml: si se dejan fuera, 'jarabe 120' cae al número suelto y se
    # lee como '120 mg' (una dosis que no existe en un jarabe).
    m = re.search(
        r"\b(\d+(?:[,.]\d+)?)\s*(mg|ml|g|mcg|gotas|tabletas|tab|comprimidos|"
        r"cápsulas|capsulas|cap|jarabe|jbe|suspensión|suspension|ampolla|"
        r"inyectable|solución|solucion)\b",
        t,
    )
    if not m:
        m = re.search(
            r"\b(mg|ml|mcg|gotas|tabletas|tab|comprimidos|cápsulas|capsulas|cap|"
            r"jarabe|jbe|suspensión|suspension|ampolla|inyectable)\s*"
            r"(\d+(?:[,.]\d+)?)\b",
            t,
        )
        if m:
            # Se invierte: la unidad va primero en el texto.
            m = _MatchInvertido(m.group(2), m.group(1))
    if m:
        num, uni = m.group(1), m.group(2)
        # Traducir la FORMA a la UNIDAD de dosis que el catálogo usa en el título.
        # Es lo que hace funcionar el filtro de dosis del CRM: su regex solo
        # reconoce número+unidad ('650 mg'), no número+forma ('650 tabletas').
        uni = _UNIDAD_DE_FORMA.get(uni, uni)
        return f"{num} {uni}".strip()
    # Número de dosis "suelto" ('de 650', 'las de 650'): el cliente responde a la
    # pregunta por el miligramo sin repetir la unidad. Se acepta solo si el número
    # tiene 3-4 cifras (una dosis plausible, no una cantidad de cajas).
    #
    # Si el mensaje menciona una forma LÍQUIDA ('jarabe', 'gotas', 'suspension'),
    # el número es un VOLUMEN: se devuelve en ml. Sin esto 'jarabe 120' → '120 mg',
    # una dosis que no existe. El umbral de cifras cubre los dos casos: un volumen
    # de jarabe es 60/120/240 y una dosis sólida 400/500/650.
    m = re.search(r"\b(\d{3,4})\b", t)
    if m and not re.search(r"\b(cajas?|unidades?|frascos?|paquetes?|blisters?)\b", t):
        liquida = re.search(
            r"\b(jarabe|jbe|gotas|suspensión|suspension|ampolla|inyectable|"
            r"solución|solucion|solución|locion|loción)\b",
            t,
        )
        return f"{m.group(1)} {'ml' if liquida else 'mg'}"
    # Presentación sin número (solo si está al final o es el foco del mensaje).
    m = re.search(r"\b(gotas|jarabe|jbe|tabletas|comprimidos|inyectable|ampolla|crema|ungüento)\b", t)
    if m:
        return m.group(1)
    return ""


class _MatchInvertido:
    """Adaptador para reutilizar el código cuando la UNIDAD va antes del número.

    `re.Match` es inmutable, así que se emula con la misma interfaz (group(n)).
    """

    def __init__(self, num: str, uni: str) -> None:
        self._num = num
        self._uni = uni

    def group(self, n: int) -> str:
        return self._num if n == 1 else self._uni


# Forma farmacéutica → unidad de DOSIS con la que el catálogo titula el producto.
# Es lo que hace que el filtro de dosis del CRM funcione: su regex solo reconoce
# número+unidad ('40 mg'), no número+forma ('40 tabletas').
_UNIDAD_DE_FORMA = {
    "tabletas": "mg", "tableta": "mg", "tab": "mg", "comprimidos": "mg",
    "comprimido": "mg", "capsulas": "mg", "cápsulas": "mg", "cap": "mg",
    "grageas": "mg", "pastillas": "mg",
    "jarabe": "ml", "jbe": "ml", "gotas": "ml", "suspension": "ml",
    "suspensión": "ml", "ampolla": "ml", "inyectable": "ml", "solucion": "ml",
    "solución": "ml", "locion": "ml", "loción": "ml",
}


# Formas CONTABLES de presentación: agrupan unidades dentro de una caja. El número que
# las acompaña es el TAMAÑO del envase ("10 pastillas" = caja de 10 unidades), NO una
# dosis. Deliberadamente NO incluye 'unidades', 'blisters', 'sobres', 'frascos': esas
# palabras acompañan una CANTIDAD DE COMPRA ("quiero 3 unidades"), no una presentación.
_FORMAS_CONTABLES = (
    "pastillas", "pastilla", "tabletas", "tableta", "tabs", "tab",
    "capsulas", "cápsulas", "caps", "cap", "comprimidos", "comprimido",
    "grageas", "gragea",
)

# Tamaño de envase: 1-2 cifras (4..99: 7, 10, 14, 20, 28, 30, 60). El mismo umbral que ya
# usa el camino de la dosis suelta: 3-4 cifras es una DOSIS plausible (160, 500, 650), no
# un envase. Se empieza en 4 para no confundir una cantidad de compra ('2 pastillas').
_RE_ENVASE_NUM_FORMA = re.compile(
    rf"\b([4-9]|[1-9]\d)\s*(?:{'|'.join(_FORMAS_CONTABLES)})\b"
)
_RE_ENVASE_FORMA_NUM = re.compile(
    rf"\b(?:{'|'.join(_FORMAS_CONTABLES)})\s*([4-9]|[1-9]\d)\b"
)
# Cantidad de COMPRA: no es un tamaño de envase, la resuelve el carrito.
_RE_CANTIDAD_COMPRA = re.compile(r"\b\d+\s*(?:cajas?|unidades?|frascos?|paquetes?|blisters?)\b")

# CANTIDAD QUE EL CLIENTE PIDE AL AGREGAR: "le agregas 3 cajas de glymar", "2 toallas
# securezza". Va ANCLADO AL PRINCIPIO de la línea para no confundirlo con la dosis ni con
# el envase: '3 cajas glymar 4 mg' → 3, pero 'glimepiride 4 mg 30 tab' → nada.
# (Es un regex PROPIO, no `_RE_CANTIDAD_COMPRA`: aquel decide si un número es envase y
# añadirle 'toallas' cambiaría ese juicio.)
_RE_CANTIDAD_PEDIDA = re.compile(
    r"^\s*(\d{1,2})\s*"
    r"(?:cajas?|unidades?|frascos?|paquetes?|blisters?|toallas?|pomos?|tubos?|"
    r"sobres?|rollos?|cajitas?)\b",
    re.IGNORECASE,
)


# Cantidad de compra en una frase libre: "quiero 1 caja de atamel forte".
#
# `_RE_CANTIDAD_PEDIDA` está anclada al principio ("3 cajas de glymar"), así que la
# forma más natural de pedir —con el verbo delante— no se detectaba: el cliente
# escribía "quiero 1 caja de atamel forte" y el agente le mostraba la lista de una
# sola presentación en vez de agregarla. Después su "listo" recibía
#     "Tu pedido todavía está vacío — la caja de ATAMEL FORTE no llegó a agregarse".
# (provider 04, 2026-11-18). Ese "no llegó a agregarse" es cierto pero inútil: el
# cliente YA había dicho cuántas quería.
_RE_CANTIDAD_EN_FRASE = re.compile(
    r"\b(\d{1,2})\s*(cajas?|cajitas?|unidades?|frascos?|paquetes?|blisters?|"
    r"pomos?|tubos?|sobres?|rollos?|toallas?)\b",
    re.IGNORECASE,
)

# Verbos/frases que convierten el mensaje en una PETICIÓN DE COMPRA. "quiero" solo no
# basta para adivinar (quiero saber el precio), por eso va con la cantidad al lado.
_RE_INTENCION_COMPRA = re.compile(
    r"\b(quiero|quisiera|necesito|dame|deme|damelos|damelas|mandame|mándame|"
    r"enviame|envíame|pideme|pídeme|vendeme|véndeme|reservame|resérvame|"
    r"me\s+llevo|me\s+das|me\s+vendes|apartame|apártame)\b",
    re.IGNORECASE,
)


_RE_PIDE_PRECIO = re.compile(
    r"\b(precio|precios|cuanto|cuánto|cuanta|cuánta|cuesta|cuestan|vale|valen|"
    r"saber|informacion|información|cotizacion|cotización)\b",
    re.IGNORECASE,
)


def _cantidad_de_compra(texto: str) -> int:
    """Cuántas cajas/unidades quiere comprar en ESTE mensaje (0 si no lo dice).

    A diferencia de `_cantidad_pedida`, no exige que el número abra el mensaje. Solo
    cuenta si además hay intención de compra (verbo de pedido) o si el mensaje EMPIEZA
    por número+unidad. Un "de 1 caja de 30" (envase) no es una compra.

    Los números que acompañan dosis o envase ("x 10 tab", "650 mg") no cuentan: la
    regex exige una unidad de empaque (cajas, frascos, pomos...).
    """
    t = (texto or "").strip().lower()
    if not t:
        return 0
    # Elegir desde una lista ya mostrada ("1 caja de la opción 3") lo resuelve el
    # backstop del carrito: aquí no se toca.
    if "opcion" in t or "opción" in t:
        return 0
    m = _RE_CANTIDAD_EN_FRASE.search(t)
    if not m:
        return 0
    empieza_con_cantidad = bool(
        re.match(
            r"\s*\d{1,2}\s*(?:cajas?|cajitas?|unidades?|frascos?|paquetes?|"
            r"blisters?|pomos?|tubos?|sobres?|rollos?|toallas?)\b",
            t,
        )
    )
    # PREGUNTAR POR EL PRECIO no es comprar: "¿cuánto cuestan 2 cajas?" o "quiero saber
    # el precio de 2 cajas" no autorizan agregar nada al carrito.
    if _RE_PIDE_PRECIO.search(t) and not _RE_PIDE_AGREGAR.search(t):
        if not re.search(
            r"\b(dame|deme|mandame|mándame|enviame|envíame|pideme|pídeme|vendeme|"
            r"véndeme|apartame|apártame|me\s+llevo|me\s+das|me\s+vendes)\b",
            t,
        ):
            return 0
    if not (_RE_INTENCION_COMPRA.search(t) or _RE_PIDE_AGREGAR.search(t) or empieza_con_cantidad):
        return 0
    try:
        n = int(m.group(1))
    except (TypeError, ValueError):
        return 0
    return n if 1 <= n <= 99 else 0


def _cantidad_pedida(texto: str) -> int:
    """Cuántas unidades pide el cliente en esta línea ('3 cajas de glymar' → 3).

    Devuelve 0 si no hay una cantidad explícita. Sin cantidad explícita NO se agrega
    nada: el agente ofrecería el producto y esperaría la respuesta, que es lo seguro.
    """
    m = _RE_CANTIDAD_PEDIDA.match(texto or "")
    if not m:
        return 0
    try:
        n = int(m.group(1))
    except ValueError:
        return 0
    return n if 1 <= n <= 99 else 0


# El "X N" del título del producto: 'BRASARTAN CTDN 80MG/12.5X10 FARMA' → '10'.
#
# La 'x' tiene que ser un token SUELTO. Antes la regex no miraba lo que había a su
# izquierda, así que la 'x' final del nombre del fármaco se tomaba como separador y
# la DOSIS pasaba a ser tamaño de envase: en
#     "evigax 125 mg, ... milax 120 gr"
# `_envase_de_nombre('evigax 125 mg')` devolvía '125' y 'milax 120 gr' devolvía '120',
# y el cliente leía
#     ⚠️ No tengo envase de 125 unidades. Lo tengo en: 10 unidades, 20 unidades.
# sobre un medicamento de 125 mg. Caso real (conv 7, provider 05).
_RE_X_ENVASE = re.compile(r"x\s*0*(\d{1,3})\b")

# Unidades que, justo ANTES de la 'x', indican forma compacta de envase:
# 'DOL PLUS TAB 650MGX10' → 10 cajas. Sin esto, la 'x' pegada a una letra siempre
# se descartaría y se perderían los envases escritos sin espacio.
_RE_UNIDAD_ANTES_DE_X = re.compile(r"(?:mg|mgs|gr|grs|g|kg|ml|cc|mcg|ug|ui)$")

# Unidades que convierten el número en DOSIS o peso, nunca en envase:
# 'MILAX POLVO X 360 GRAMOS' o 'EVIGAX X 120 GR' no piden 360 ni 120 cajas.
_RE_UNIDAD_DOSIS_TRAS_NUM = re.compile(
    r"^\s*(?:mg|mgs|gr|grs|g|kg|ml|cc|mcg|ug|ui|gramos?|mililitros?|miligramos?)\b"
)


def _pedido_de_envase(texto: str) -> str:
    """Extrae el TAMAÑO DE ENVASE que pide el cliente: 'de 10 pastillas' → '10'.

    POR QUÉ ES DISTINTO DE UNA DOSIS: son dos números con la misma forma pero
    significados opuestos. '650 tabletas' / 'Tabletas 650' es una DOSIS (650 mg), pero
    '10 pastillas' / 'de 10 tabletas' es CUÁNTAS unidades trae la caja. El agente
    traducía ambos con `_UNIDAD_DE_FORMA` a 'mg', así que 'de 10 pastillas' se buscaba
    como la dosis '10 mg' — que no existe — y el catálogo devolvía los envases de 30
    como si fueran la respuesta (caso real BRASARTAN, conv 2714).

    Desambigua por el RANGO, que es lo que ya hace el resto del módulo: una dosis tiene
    3-4 cifras y un envase 1-2. Devuelve '' si no hay un pedido de envase claro.
    """
    if not texto:
        return ""
    t = texto.strip().lower()
    # "quiero 3 unidades" es una CANTIDAD DE COMPRA, no la presentación.
    if _RE_CANTIDAD_COMPRA.search(t):
        return ""
    m = _RE_ENVASE_NUM_FORMA.search(t) or _RE_ENVASE_FORMA_NUM.search(t)
    if not m:
        return ""
    return m.group(1).lstrip("0") or m.group(1)


def _envase_de_nombre(nombre: object) -> str:
    """El tamaño de envase del título de un producto: '... X 30 CAP' → '30'.

    Dos trampas, las dos medidas en el caso conv 7 (provider 05):

    - La 'x' puede ser la ÚLTIMA LETRA del nombre, no un separador: en
      'evigax 125 mg' y 'milax 120 gr' la dosis (125, 120) se leía como envase y el
      cliente recibía "No tengo envase de 125 unidades". Se descarta la 'x' que va
      pegada a una letra, salvo forma compacta tras una unidad ('650MGX10' → 10).
    - Si el número lleva unidad de peso/volumen no es un envase: 'MILAX POLVO X 360
      GRAMOS' son gramos, no 360 cajas.
    """
    texto = str(nombre or "").lower()
    for m in _RE_X_ENVASE.finditer(texto):
        antes = texto[: m.start()]
        if antes and antes[-1].isalpha() and not _RE_UNIDAD_ANTES_DE_X.search(antes):
            continue
        if _RE_UNIDAD_DOSIS_TRAS_NUM.match(texto[m.end():]):
            continue
        return m.group(1).lstrip("0") or m.group(1)
    return ""


def _termino_sin_envase(termino: str, env: str) -> str:
    """Quita del término el número de ENVASE que un refinamiento anterior le pegó.

    POR QUÉ: `last_term` persiste el término de la búsqueda anterior, y el backstop de
    refinamiento lo COMPONE ('brasartan' + '10' → 'brasartan 80 mg 10'). Si el guard
    busca con ese término contaminado, el número de envase va camino del catálogo y puede
    devolver 0 productos — y entonces la respuesta se quedaría sin la parte más útil: en
    qué tamaños SÍ lo tenemos.

    Solo se quita el número si es EXACTAMENTE el envase pedido y va SUELTO al final (sin
    unidad): 'brasartan 80 mg 10' → 'brasartan 80 mg'. La dosis NO se toca: en
    'acetaminofen 650 mg' el 650 va con unidad y es lo que identifica el producto.
    """
    if not termino or not env:
        return termino
    limpio = re.sub(rf"\s+0*{re.escape(env)}\s*$", "", termino.strip())
    return limpio or termino


# Acciones del cliente que NO son una consulta de medicamento: si aparecen, la
# pre-búsqueda determinista se abstiene y el camino normal (modelo) decide.
# Palabras de la conversación que no forman parte del nombre del medicamento.
_PALABRAS_DE_CONSULTA = {
    "hola", "buenas", "buenos", "buen", "buena", "tardes", "tarde", "noches", "dias", "dia",
    "mediodia", "madrugada", "saludos",
    "tienen", "tiene", "tendra", "tendran", "tendrian", "hay", "habra", "venden", "vende",
    "manejan", "maneja", "consigo", "consigue", "precio", "precios", "cuanto", "cuesta",
    "vale", "costo", "del", "de", "el", "la", "los", "las", "un", "una", "unos", "unas",
    "por", "para", "me", "mi", "se", "su", "que", "cual", "como", "donde", "favor",
    "porfa", "gracias", "disculpe", "disculpa", "regalenme", "regalen",
    # verbos de la consulta: «me sirve el de 650 mg» no nombra ningún medicamento
    "sirve", "sirven", "sirvio", "queda", "quedan", "trae", "traen", "tengo", "tienes",
    "tienes", "funciona", "funcionan", "sabe", "saben", "recomienda", "recomiendan",
    "vende", "venden", "vende", "atienden", "abren", "cierran", "aceptan", "hacen",
}
# Cosas que se preguntan a una farmacia y NO son medicamentos: si alguna aparece, la
# pre-búsqueda se abstiene (que decida el modelo, como siempre).
_NO_SON_MEDICAMENTO = {
    "delivery", "deliveri", "domicilio", "envio", "envios", "retiro", "horario",
    "horarios", "direccion", "ubicacion", "estacionamiento", "pago", "pagos", "tarjeta",
    "efectivo", "transferencia", "factura", "facturas", "rif", "catalogo", "inventario",
}


_RE_ACCION_DE_PEDIDO = re.compile(
    r"\b(quiero|agrega|agregame|añade|anade|ponme|carrito|pedido|listo|opcion|opción|"
    r"cajas?|unidades?|confirmo|finalizar|pagar|delivery|deliveri|retiro|efectivo|"
    r"pago movil|pago móvil|tarjeta|debito|débito|cantidad)\b",
    re.IGNORECASE,
)


# Palabras de un PROPÓSITO («para hacer crecer el cabello»): si el trozo de una lista es
# solo esto, no es un medicamento. Sin este filtro el backstop partía
# «aceite para hacer crecer el cabello» en ['aceite', 'crecer cabello'] y el segundo se
# buscaba en el catálogo (provider 36, 2026-12-14).
_PALABRAS_DE_PROPOSITO = {
    "crecer", "crecimiento", "caida", "caída", "cabello", "cabellos", "pelo", "dolor",
    "fiebre", "tos", "gripe", "resfriado", "cicatrizar", "cicatrizacion", "cicatrización",
    "acne", "acné", "piel", "peso", "digestion", "digestión", "colesterol", "azucar",
    "azúcar", "presion", "presión", "ansiedad", "sueno", "sueño", "inflamacion",
    "inflamación", "hacer", "para", "quitar", "aliviar", "bajar", "subir", "dormir",
    "adelgazar", "desinflamar", "mejorar", "curar", "calmar", "combatir", "eliminar",
    "prevenir", "blanquear", "hidratar", "limpiar", "controlar", "manchas", "arrugas",
}


def _es_fragmento_de_proposito(termino: str) -> bool:
    """¿El trozo es solo el propósito de uso, no un producto?"""
    palabras = [
        _normalizar_tildes(w.lower())
        for w in re.findall(r"[A-Za-zÁÉÍÓÚÑáéíóúñ]+", termino or "")
        if len(w) >= 3
    ]
    if not palabras:
        return False
    return all(w in _PALABRAS_DE_PROPOSITO for w in palabras)


def _preseleccion_lista(user_text: str, runtime, farmacia: bool) -> list[str]:
    """Medicamentos de una lista/receta, para buscarlos ANTES del modelo.

    Un turno de cinco medicamentos medía así (provider 36, 2026-12-15): 7 s de primer viaje al
    modelo solo para decidir buscar, ~10 s buscando los cinco, y después el backstop los volvía
    a consultar (cacheado) y el modelo redactaba otros 9 s. Total 37,6 s.

    Si la lista se detecta al entrar, las búsquedas se hacen de una vez y al modelo se le
    entregan hechas: su primer viaje desaparece y no repite trabajo.
    """
    if not farmacia or not user_text:
        return []
    texto = _sin_proposito(user_text.strip())[0]
    if len(texto) > 600:
        return []
    try:
        meds = _medicamentos_enumerados(texto) or _medicamentos_por_dosis(texto)
    except Exception:  # noqa: BLE001
        return []
    meds = [m.strip() for m in meds if m and m.strip()]
    meds = [m for m in meds if not _es_fragmento_de_proposito(m)]
    if len(meds) < 2:
        return []
    # Un solo término útil no es una lista; y «LISTO», «quiero 2 cajas» no son medicamentos.
    if _RE_ACCION_DE_PEDIDO.search(texto):
        return []
    return meds[:12]


def _preseleccion_simple(user_text: str, runtime, farmacia: bool) -> str | None:
    """Término a buscar ANTES de llamar al modelo, o None si hay que dejar que decida.

    El turno de una consulta simple gastaba ~4-5 s en el primer viaje al modelo solo para
    que dijera «busca esto» (medido: «¿Tienen omeprazol de 20 mg?» = 9,4 s, de los cuales
    6,0 s antes de terminar la búsqueda y ~1,5 s de CRM). Cuando el mensaje es UN
    medicamento claro, la búsqueda se hace directamente y al modelo se le entrega el
    resultado ya hecho, con lo que solo tiene que redactar.

    Es conservador a propósito: ante cualquier duda devuelve None y sigue el camino de
    siempre (el modelo elige la herramienta). La autorización F15 NO se salta — la
    búsqueda pasa por `buscar_medicamento`, que la consulta igual.
    """
    if not farmacia or not user_text:
        return None
    texto = _sin_proposito(user_text.strip())[0]
    if len(texto) > 120 or _RE_ACCION_DE_PEDIDO.search(texto):
        return None
    # Un refinamiento («de 5 mg», «en gotas») lo resuelve el backstop con el término previo.
    if getattr(runtime, "last_term", None) and _es_refinamiento_presentacion(texto):
        return None
    # Extracción propia: `_medicamentos_enumerados` busca LISTAS y aquí viene prosa
    # («¿Tienen omeprazol de 20 mg?»). Se quitan las palabras de la conversación y del
    # pedido, y lo que queda —con su dosis— es el término.
    # Se comparan las palabras SIN tildes: «tendrán» y «tendran» son la misma palabra de
    # la conversación (si no, el término salía «tendrán ácido fólico jarabe»).
    crudas = re.findall(r"[A-Za-zÁÉÍÓÚÑáéíóúñ0-9/.,]+", texto.lower())
    palabras = [
        t
        for t in crudas
        if t
        and _normalizar_tildes(t) not in _PALABRAS_DE_CONSULTA
        and not _es_solo_muletilla_habla(_normalizar_tildes(t))
    ]
    if not 1 <= len(palabras) <= 4:
        return None
    if any(_normalizar_tildes(t) in _NO_SON_MEDICAMENTO for t in palabras):
        return None
    termino = " ".join(palabras).strip(" .,")
    if not termino or not any(len(t) >= 5 for t in palabras):
        return None
    # Tiene que parecer un medicamento: o trae dosis/forma, o supera el filtro de
    # plausibilidad (que descarta verbos y frases del cliente).
    if not (_tiene_evidencia_de_producto(termino) or _termino_es_medicamento_plausible(termino)):
        return None
    return termino


def _pide_forma_ya_negada(user_text: str, runtime) -> bool:
    """¿El cliente pide una forma que el agente YA dijo que no tiene en este turno?

    Caso de origen (provider 36, 2026-12-13): preguntó «ácido fólico jarabe», se le contestó
    «No tengo ACIDO FOLICO en jarabe. Lo tengo en: inyectable, tabletas», y al volver a
    escribir el agente salió a buscar «ácido fólico gotas» y «ácido fólico gotas jarabe»,
    negando por tercera vez lo mismo. Cuando la forma ya está negada, el refinamiento no se
    fuerza: se responde con lo que sí hay.
    """
    negadas = getattr(runtime, "formas_negadas", None)
    if not negadas:
        return False
    texto = (user_text or "").lower()
    for familia in negadas:
        # Las palabras que nombran cada familia (jarabe, gotas, solución…).
        for etiqueta, fam in _FAMILIA_DE_FORMA.items():
            if fam != familia:
                continue
            if etiqueta and etiqueta in texto:
                logger.info(
                    "refinamiento: '%s' pide una forma ya negada (%s) — no se insiste",
                    user_text.strip()[:40], etiqueta,
                )
                return True
    return False


def _trae_medicamento_propio(user_text: str, last_term: str) -> bool:
    """True si el mensaje del cliente trae un MEDICAMENTO PROPIO (no solo una forma).

    POR QUÉ EXISTE: el backstop de refinamiento compone `term = last_term + refinamiento`
    para responder a "¿qué miligramo necesitas?". Eso es correcto cuando el cliente solo
    precisa la presentación ("de 20 mg", "tabletas 650", "el de calox"). Pero si el mensaje
    trae un fármaco NUEVO, es una CONSULTA NUEVA y usar el término viejo devuelve el producto
    equivocado.

    Caso real (conv 2287, provider 19):
        last_term = 'vivas'   (del turno anterior, donde el título fue 'VIVAS')
        cliente   = "Precio de airfen gotas ped"
        compuesto = 'vivas' + 'gotas' = 'VIVAS GOTAS'  → 5 productos VIVAX
    El cliente pedía AIRFEN (2 productos en el catálogo), que estaba en su propio mensaje.

    CÓMO: se extrae el término del mensaje, se le quitan las FORMAS de presentación y las
    palabras que YA están en `last_term`; si queda alguna palabra con cuerpo de fármaco, es
    un medicamento nuevo.
    """
    if not user_text:
        return False
    propio = _extraer_termino_medicamento(user_text) or ""
    if not propio.strip():
        return False
    # Palabras del mensaje que NO aportan un fármaco nuevo.
    # OJO: aquí van TODAS las formas y TODOS los tamaños de envase, porque el cliente que
    # solo precisa la presentación ("de 10 pastillas", "jarabe 120") está REFINANDO, no
    # consultando. Cobertura medida con el caso real de BRASARTAN (conv 2714): si 'pastillas'
    # no estuviera aquí, "No tienes de 10 pastillas?" quedaría bloqueado y el cliente con
    # envase de 30 volvería a recibir el de 30.
    formas = {
        # formas farmacéuticas
        "gotas", "jarabe", "jbe", "suspension", "susp", "crema", "gel", "spray",
        "tabletas", "tableta", "tab", "tabs", "comprimidos", "comprimido", "pastillas",
        "pastilla", "capsulas", "capsula", "cap", "caps", "cápsulas", "grageas", "perlas",
        "ampolla", "ampollas", "inyectable", "supositorio", "supositorios", "solucion",
        "pomada", "unguento", "sobres", "sobre", "polvo", "ovulos", "ovulo", "parche",
        "locion", "shampoo", "enema", "jalea", "colirio", "gotero", "spray nasal",
        # unidades de medida
        "mg", "ml", "mcg", "gr", "gramos", "gramo", "unidades", "unidad", "cajas",
        "caja", "tabletas.", "cc", "ui", "meq", "pct", "por",
        # audiencia / presentación comercial
        "pediatrica", "pediatrico", "pediatricas", "pediatricos", "ped", "pedi",
        "adulto", "adulta", "adultos", "adultas", "junior", "infantil", "nino", "nina",
        "forte", "plus", "duo", "retard", "grageas",
        # palabras funcionales
        "de", "del", "la", "el", "los", "las", "x", "para", "con", "sin",
    }
    previas = set(re.findall(r"[a-záéíóúüñ0-9]+", _normalizar_tildes((last_term or "").lower())))
    nuevas = [
        w for w in re.findall(r"[a-záéíóúüñ]{4,}", _normalizar_tildes(propio.lower()))
        if w not in formas and w not in previas
    ]
    return bool(nuevas)


def _es_refinamiento_presentacion(texto: str) -> bool:
    """True si el texto es un refinamiento de presentación ('30 mg', '50 mg',
    'gotas', 'jarabe', 'Tabletas 650') más que una nueva búsqueda de medicamento.

    Se delega en `_extraer_refinamiento` para que AMBAS funciones reconozcan los
    mismos casos: antes tenían regex separados y divergían — 'capsulas 500' daba
    '' en extracción pero tampoco era refinamiento, así que la dosis se perdía por
    los dos lados.
    """
    if not texto:
        return False
    t = texto.strip().lower()
    # Número + unidad de dosis/presentación (en cualquier orden).
    if re.search(
        r"\b\d+\s*(mg|ml|g|mcg|gotas|tabletas|tab|comprimidos|cápsulas|capsulas|cap)\b",
        t,
    ):
        return True
    if re.search(
        r"\b(mg|ml|mcg|gotas|tabletas|tab|comprimidos|cápsulas|capsulas|cap)\s*\d+\b",
        t,
    ):
        return True
    # PEDIDO DE ENVASE ('de 10 pastillas', 'tabletas 20'): también es precisar la
    # presentación, aunque el número sea un tamaño de caja y no una dosis.
    if _pedido_de_envase(t):
        return True
    # Número de dosis suelto ('de 650', 'las de 650'): respuesta a "¿qué miligramo
    # necesitas?" sin repetir la unidad.
    if re.search(r"\b\d{3,4}\b", t) and not re.search(
        r"\b(cajas?|unidades?|frascos?|paquetes?)\b", t
    ):
        return True
    # Presentación sin número.
    if re.search(
        r"\b(gotas|jarabe|jbe|tabletas|comprimidos|inyectable|ampolla|crema|ungüento)\b",
        t,
    ):
        return True
    return False


def _strip_internal_markup(texto: str) -> str:
    """Elimina el markup interno que el modelo pudo escribir como texto en vez
    de llamar la tool. NUNCA debe llegar al cliente.

    Cubre: `<handoff>...</handoff>`, `<function=handoff>{...}`, y cualquier
    `<handler=<tool>>{...}` o `<function=<tool>>{...}` (p. ej. el agente a veces
    escribe `<handler=agregar_al_carrito>{...} <function=ver_carrito>` como texto
    literal). Todo lo que parezca markup de tool-call se retira del texto final.
    """
    if not texto:
        return ""
    # Cualquier etiqueta <handoff>...</handoff>.
    limpio = re.sub(r"<handoff>.*?</handoff>", "", texto, flags=re.DOTALL | re.IGNORECASE)
    # Cualquier <handler=...> o <function=...> con su contenido hasta el cierre
    # (o hasta el fin si no cierra). Incluye tool-calls como agregar_al_carrito,
    # ver_carrito, etc.
    limpio = re.sub(
        r"<(?:\s*handler\s*=\s*|\s*function\s*=\s*)[a-z_]+[^>]*>.*?(?:</[^>]+>|$)",
        "",
        limpio,
        flags=re.DOTALL | re.IGNORECASE,
    )
    limpio = limpio.strip()
    # JSON de handoff suelto (sin etiquetas): descartarlo si es solo eso.
    if limpio.startswith("{") and '"reason"' in limpio:
        try:
            json.loads(limpio)
            return ""
        except Exception:
            pass
    return limpio


# Frases engañosas que el modelo a veces escribe cuando el medicamento NO está:
# el agente no tiene forma de \"consultar\" fuera del catálogo, así que ofrecerlo
# confunde al cliente. Se retiran del texto final y se fuerza el handoff.
_MENTIRA_CONSULTA = re.compile(
    r"¿?\s*[Qq]uieres\s+que\s+(?:te\s+lo|te)\s+(?:consulte|consiga|busque|averigüe)"
    r"(?:\s+(?:en\s+su\s+lugar|algo|en\s+otra\s+farmacia|después|más\s+tarde|desde\s+allá))?"
    r"\s*[?\.]?\s*",
)


def _quitar_ofrecimiento_consulta(texto: str) -> str:
    """Elimina '¿quieres que te lo consulte?' y similares del texto final."""
    if not texto:
        return texto
    return _MENTIRA_CONSULTA.sub("", texto).strip()


# Cierre tras agradecimiento. El lead dice "gracias" / "de nada" / "ok" / "hasta
# luego" y el agente le DEVUELVE una pregunta ("¿Quieres que busque alguno de los
# medicamentos que mencionaste?"). Casos reales (2026-10), medidos sobre 503
# mensajes del agente: 365 terminaban en pregunta.
#
#   cliente: "gracias"
#   agente : "¡De nada! Si necesitas algo más, no dudes en preguntar.
#             ¿Quieres que busque alguno de los medicamentos que mencionaste?"
#
# Repreguntar tras un agradecimiento suena a bot que no escucha y a presión de
# venta. El prompt YA lo prohíbe (sección CERRAR SIN REPREGUNTAR) — pero en este
# proyecto quedó demostrado que el prompt no es garantía: el arreglo que cuenta es
# el backstop en código.
#
# El marcador se busca AL FINAL del mensaje, no en cualquier parte: la gente cierra
# al final ("Ah, ok. Está bien, gracias"), mientras que un "ok" en medio suele
# anunciar una pregunta nueva ("ok, y cuánto sale el losartan?").
_CIERRE_DEL_LEAD = re.compile(
    r"(?:"
    r"gracias(?:\s+\w+){0,3}"
    r"|de\s+nada|ok(?:ay)?|listo|dale|perfecto|genial"
    r"|hasta\s+luego|nos\s+vemos|chao|adiós|adios|hasta\s+mañana|hasta\s+pronto"
    r"|buenas\s+noches|buen\s+d[ií]a|buenas\s+tardes|feliz\s+\w+"
    r"|bendiciones|am[eé]n|que\s+est[eé]s?\s+bien"
    r"|ya\s+me\s+atendi[oó]\s*\w*|ya\s+est[aá]\s+bien"
    r")\s*[.!¡]*\s*[\U0001F300-\U0001FAFF\u2600-\u27BF\u2764\uFE0F]*\s*$",
    re.IGNORECASE,
)

# Preguntas de reapertura que NO deben seguir a un cierre del lead.
_PREGUNTA_REAPERTURA = re.compile(
    r"(?:"
    r"quieres\s+que\s+(?:busque|te\s+busque|consulte|te\s+muestre|agregue)"
    r"|necesitas\s+(?:algo|algo\s+m[aá]s|informaci[oó]n)"
    r"|te\s+ayudo\s+(?:en\s+)?(?:algo|algo\s+m[aá]s)"
    r"|deseas\s+(?:algo|algo\s+m[aá]s|buscar|que\s+busque)"
    r"|hay\s+algo\s+m[aá]s"
    r"|algo\s+m[aá]s\s+en\s+lo\s+que\s+(?:te\s+)?pueda\s+ayudar"
    r"|te\s+comparto\s+m[aá]s\s+informaci[oó]n"
    r"|(?:te\s+)?gustar[ií]a\s+(?:hacer\s+un\s+pedido|agregarlo?|m[aá]s\s+informaci)"
    r"|qu[eé]\s+puedo\s+hacer\s+por\s+ti"
    r"|en\s+qu[eé]\s+(?:te\s+)?puedo\s+ayudar"
    r"|(?:te\s+)?ayudo\s+con\s+algo\s+m[aá]s"
    r"|puedo\s+ayudarte\s+en\s+algo\s+m[aá]s"
    r"|busco\s+alguno\s+de\s+los\s+medicamentos"
    r")",
    re.IGNORECASE,
)

# Una oración "es pregunta" si lleva '?' o abre con interrogativo. Hace falta este
# filtro ANTES de borrar: si no, una línea de cortesía legítima ("Si necesitas algo
# más, no dudes en preguntar.") matchea el patrón y se lleva por delante la mitad de
# la frase — quedaba "¡De nada! Simás, no dudes en preguntar.alguno de los
# medicamentos que mencionaste?".
_ABRE_PREGUNTA = re.compile(
    r"^\s*(?:¿|qu[eé]\b|cu[aá]l\b|c[oó]mo\b|cu[aá]ndo\b|d[oó]nde\b|qui[eé]n\b|"
    r"tienes\b|hay\b|puedes\b|podr[ií]as\b)",
    re.IGNORECASE,
)


def _es_repregunta(oracion: str) -> bool:
    """True si la oración repregunta al lead sobre algo que el agente ya resolvió."""
    o = (oracion or "").strip()
    if not o or not _PREGUNTA_REAPERTURA.search(o):
        return False
    return "?" in o or bool(_ABRE_PREGUNTA.match(o))


# Dónde EMPIEZA la pregunta dentro del texto: el final de la oración previa. El '¿' se
# EXCLUYE a propósito — de él se encarga el paso siguiente, que corta justo ahí para
# que no quede un '¿' huérfano colgando ("Perfecto, Milagros. ¿").
_INICIO_ORACION = re.compile(r"[.!?…\n]")


def _pide_medicamento_en_el_texto(texto: str | None) -> bool:
    """¿El mensaje NOMBRA un medicamento, aunque termine en cortesía?

    Sirve para que un agradecimiento NO tape la consulta. Caso real (provider 36,
    2026-12-12 09:05) — el cliente escribió una consulta completa y recibió el cierre:

        «Buenos días. ¿Tienen disponible Pramipexol de 1 mg? Estoy buscando este
          medicamento con urgencia Muchas gracias.»
        → «¡Con gusto! 🙌 Si necesitas algo más, aquí estoy.»

    y lo mismo con una lista de cinco medicamentos que acababa en «De antemano gracias».
    Los dos terminaban en «gracias», y `_CIERRE_DEL_LEAD` mira el FINAL del mensaje: el
    cierre se comía la consulta entera.

    Se evalúa el texto SIN el marcador de cierre y se exige que quede un término de
    medicamento plausible (o una enumeración con al menos uno). Así «gracias», «ok
    gracias» o «perfecto, gracias» siguen siendo cierre.
    """
    cuerpo = _CIERRE_DEL_LEAD.sub(" ", texto or "")
    candidatos = [_extraer_termino_medicamento(cuerpo)]
    try:
        candidatos.extend(_medicamentos_enumerados(cuerpo))
    except Exception:  # noqa: BLE001 — un guard nunca debe romper el turno
        pass
    for cand in candidatos:
        if cand and _termino_es_medicamento_plausible(cand):
            return True
    # CÓDIGOS DE VITAMINA Y DE FÓRMULA: «D3+K2», «B12», «Omega 3», «CoQ10» no pasan el filtro de
    # «medicamento plausible» (son letra+número) y el «De antemano gracias» se comía la consulta:
    # el cliente pedía precio y presentación de D3+K2 y recibía «¡Con gusto! Si necesitas algo
    # más, aquí estoy» (provider 36, 2026-12-19 15:40).
    _t = _normalizar_tildes(cuerpo.lower())
    if re.search(r"\b[a-z]{1,4}\s*\d{1,2}\b", _t) and re.search(
        r"\b(?:disponen|dispone|tienen|tiene|venden|manejan|hay|precio|costo|cu[aá]nto|"
        r"presentaci[oó]n|presentaciones|disponibilidad)\b",
        _t,
    ):
        logger.info("no es un cierre: el mensaje pide precio/presentación de un código")
        return True
    return False


def _lead_esta_cerrando(texto: str | None) -> bool:
    """True si el mensaje del lead es un agradecimiento o una despedida.

    Se apoya en `_es_negativa_o_despedida` (ya probado: 30/30 en su batería) y le
    suma los cierres que ese helper no cubre ("ok", "listo", "buenas noches",
    "ya me atendió Bruli"). Los mensajes reales llegan con relleno delante — "Ah, ok.
    Está bien, gracias." — así que el marcador se busca al FINAL, no como mensaje
    completo: un "gracias" en medio suele anunciar una pregunta nueva ("gracias, me
    puedes decir el precio del atamel?").

    Y un agradecimiento al FINAL tampoco cierra si el mensaje NOMBRA un medicamento:
    «¿Tienen disponible Pramipexol de 1 mg? … Muchas gracias» es una consulta, no una
    despedida (`_pide_medicamento_en_el_texto`).
    """
    if not texto:
        return False
    if not (_es_negativa_o_despedida(texto) or _CIERRE_DEL_LEAD.search(texto)):
        return False
    if _pide_medicamento_en_el_texto(texto):
        logger.info(
            "no es un cierre: el mensaje pide un medicamento además de la cortesía (%r)",
            (texto or "")[:60],
        )
        return False
    return True


# ── ANTI-REPETICIÓN DEL TEXTO FINAL ────────────────────────────────────────────────
# Dos frases que el modelo clava iguales turno tras turno y que el cliente lee como que no
# le están escuchando:
#
#   "¿Tienes el nombre exacto que está en la caja? O si prefieres, ¿busco otra presentación
#    o medicamento?"     ← se repite aunque ya se dijo que no hay nada
#   "La farmacia X está en … y trabaja 24 horas."   ← se repite aunque pregunten el TELÉFONO
#
# Caso real (provider 32, 2026-10-28 20:39-20:41), ver el docstring del módulo de la sesión.
_RE_PIDE_NOMBRE_CAJA = re.compile(
    r"(nombre\s+exacto|nombre\s+que\s+(?:est[áa]|aparece|dice|tiene)\s+en\s+la\s+caja|"
    r"otra\s+presentaci[oó]n\s+o\s+medicamento|busco\s+otra\s+presentaci[oó]n)",
    re.IGNORECASE,
)
_RE_DIRECCION_HORARIO = re.compile(
    r"la\s+farmacia[^.\n]{0,90}?(?:est[áa]|queda|se\s+encuentra|atiende)\b[^.\n]{0,140}?"
    r"(?:trabaja|atiende|abre|cierra|24\s*horas)",
    re.IGNORECASE,
)
_RE_CLIENTE_UBICACION = re.compile(
    r"\b(d[oó]nde|ubicaci[oó]n|direcci[oó]n|horario|a\s+qu[eé]\s+hora|abren|cierran|"
    r"24\s*horas|queda|sucursal|local)\b",
    re.IGNORECASE,
)
_RE_CLIENTE_TELEFONO = re.compile(
    # 'tel[eé]fon\w*' cubre teléfono Y telefónico ("el número telefónico", como escribió el
    # cliente del caso real: sin esto el fallback no reconocía la pregunta).
    r"\b(tel[eé]fon\w*|n[uú]mero\s+(?:de\s+|del\s+)?(?:contacto|tel[eé]fon\w*|la\s+farmacia)|"
    r"contactarlos?|llamarlos?|whatsapp\s+de\s+la\s+farmacia)\b",
    re.IGNORECASE,
)

FALLBACK_TELEFONO = (
    "No manejo el teléfono de la farmacia desde aquí. 🙏 Si quieres, te paso con un humano."
)
FALLBACK_PENDIENTE = "Quedo pendiente. ¿Te ayudo con algo más?"


def _quitar_frases(texto: str, patron: re.Pattern[str]) -> str:
    """Quita las frases (separadas por . ! ? o salto) que casan con el patrón."""
    trozos = re.split(r"(?<=[.!?])\s+|\n{2,}", texto)
    quedan = [x for x in trozos if x and not patron.search(x)]
    return "\n\n".join(x.strip() for x in quedan if x.strip()).strip()


def _contexto_fresco(conv: Any) -> bool:
    """¿El contexto de producto (`last_product` / `last_term`) es de las últimas 24 h?

    Sin fecha se presentaba como actual para siempre. Las filas anteriores a la migración
    `011_contexto_at` no tienen el dato: se tratan como NO frescas (mejor no citar un
    producto que citar uno de hace un mes).
    """
    cuando = getattr(conv, "contexto_at", None)
    if cuando is None:
        return False
    if cuando.tzinfo is None:
        cuando = cuando.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - cuando) <= timedelta(hours=LISTA_PRECIOS_TTL_HORAS)


def _sin_lista_vieja(mensaje: Any, ahora: Any) -> str:
    """El texto del mensaje, salvo que sea una LISTA DE PRECIOS vieja.

    Una lista de precios de días atrás no es contexto útil: es una respuesta que el LLM
    acaba copiando como si fuera la de hoy (caso real: 13 días). Se sustituye por una marca
    que conserva el hilo sin dejarle precios que reenviar.
    """
    texto = str(getattr(mensaje, "content", "") or "")
    creado = getattr(mensaje, "created_at", None)
    if not texto or creado is None:
        return texto
    if not _es_lista_de_precios(texto):
        return texto
    if creado.tzinfo is None:
        creado = creado.replace(tzinfo=timezone.utc)
    if (ahora - creado) <= timedelta(hours=LISTA_PRECIOS_TTL_HORAS):
        return texto
    logger.info("contexto: lista de precios de hace %d h fuera del prompt", int((ahora - creado).total_seconds() // 3600))
    return "[lista de precios enviada el %s — desactualizada, no la reenvíes]" % creado.strftime("%d/%m")


def _es_lista_de_precios(texto: str) -> bool:
    """¿El texto afirma un estado de PEDIDO con precio? (lista 💊 o prosa de resumen).

    No basta con mirar las listas `💊`: el 2026-11-13 el agente repitió en prosa un pedido
    de 37 días antes —"Tu pedido es 1 caja de ACETAMINOFEN … por $1.80, ya registrado para
    que un asesor lo procese"— ante un cliente que solo dijo que se le habían borrado los
    chats. Ese texto no tenía `💊` y se colaba.
    """
    t = texto or ""
    if not re.search(r"\$\s*\d|\bBs\b|\d+[.,]\d{2}\s*\$", t):
        return False
    if "💊" in t:
        return True
    # Prosa que da por hecho un pedido: pedido/carrito/total + registrado/procesar/entrega.
    return bool(
        re.search(r"\b(pedido|carrito|compra|total)\b", t, re.I)
        and re.search(r"\b(registrad|proces|entreg|confirmad|apartad|reservad)", t, re.I)
    )


def _texto_del_bot(history: list[Any], cuantos: int = 2) -> str:
    """Los últimos mensajes del BOT del historial, unidos."""
    previos = [
        str(m.content or "") for m in history
        if getattr(m, "role", "") == "assistant" and (m.content or "").strip()
    ]
    return "\n\n".join(previos[-cuantos:])


_RE_AVISO_DOSIS_NEGADA = re.compile(
    r"no\s+tengo\s+de\s+(\d+(?:[.,]\d+)?\s*(?:mg|mcg|g|ml|ui))", re.IGNORECASE
)
_RE_LINEA_DE_LISTA = re.compile(r"💊|\$|\bBs\b|^(?:👉|🛒|✅|⚠️|Ejemplo)", re.IGNORECASE)

# Número SUELTO en un encabezado: «OXITOCINA 20», «IBUPROFENO 400». Sin unidad pegada, así
# que `_RE_DOSIS_ENVASE` no lo ve; y como el cliente puede escribir la dosis con la unidad
# hablada («20 unid»), el título se quedaba con una cantidad que ningún producto tiene.
_RE_NUMERO_SUELTO = re.compile(r"(?<![\w.,])(\d{1,4}(?:[.,]\d+)?)(?![\w.,])")


def _es_linea_de_encabezado(linea: str) -> bool:
    """¿La línea es un ENCABEZADO de lista (todo en mayúsculas, corta, sin precio)?

    Es la condición que separa «OXITOCINA 20» de una frase de prosa que también lleva un
    número («Lo más parecido que tengo es esta presentación (la de 20 unidades no la
    manejamos)»), donde no hay nada que corregir.
    """
    s = (linea or "").strip()
    if not s or len(s) > 60 or _RE_LINEA_DE_LISTA.search(s):
        return False
    letras = [c for c in s if c.isalpha()]
    return bool(letras) and all(c.isupper() for c in letras)


def _titulo_sin_numero_ausente(texto: str) -> str:
    """Quita del encabezado el número que NINGÚN producto de la lista tiene.

    Caso real (provider 36, 2026-12-11 16:52), respuesta a «Ponte una oxitocina 20 unid
    intramuscular» con OXITOCINA 10 U.I/1 ML en catálogo:

        Lo más parecido que tengo es esta presentación (la de 20 unidades no la manejamos):

        OXITOCINA 20                    ← encabeza con lo que acaba de negar
        💊 1. OXITOCINA 10 U.I/1 ML VITALIS   $2,90

    Se queda en «OXITOCINA». Solo aplica a encabezados (`_es_linea_de_encabezado`) y solo
    al número que no aparece en ninguna línea de producto.
    """
    lineas: list[str] = list((texto or "").splitlines())
    productos = " ".join(
        ln for ln in lineas if _RE_LINEA_DE_LISTA.search(ln.strip())
    ).lower().replace(" ", "")
    if not productos:
        return texto
    for i, ln in enumerate(lineas):
        if not _es_linea_de_encabezado(ln):
            continue
        for num in _RE_NUMERO_SUELTO.findall(ln):
            num_n = num.replace(",", ".")
            if num_n in productos:
                continue
            # «INSULINA 70/30» con 70 inexistente: se quita la RELACIÓN completa (70/30), no
            # solo el número — el encabezado salía «INSULINA/30» (provider 36, 2026-12-31).
            _ratio = re.search(
                rf"(?<![\w.,]){re.escape(num)}\s*/\s*\d+(?![\w.,])"
                rf"|(?<![\w.,])\d+\s*/\s*{re.escape(num)}(?![\w.,])",
                ln,
            )
            if _ratio:
                logger.info(
                    "título sin la relación inexistente: quito %s de %r",
                    _ratio.group(0), ln.strip()[:40],
                )
                lineas[i] = re.sub(re.escape(_ratio.group(0)), "", ln, count=1).strip(" -–,:.*")
                return "\n".join(lineas)
            logger.info("título sin el número inexistente: quito %s de %r", num, ln.strip()[:40])
            lineas[i] = re.sub(
                rf"\s*(?<![\w.,]){re.escape(num)}(?![\w.,])", "", ln, count=1
            ).strip(" -–,:.*")
            return "\n".join(lineas)
    return texto


def _grupo_ya_en_carrito(prods: list[dict[str, Any]], runtime: Any) -> bool:
    """¿Alguno de estos productos lo agregó el backstop por elección de opción?"""
    skus = getattr(runtime, "backstop_added_skus", None)
    if not skus:
        return False
    for p in prods or []:
        sku = str(p.get("productId") or p.get("producto") or "")
        if sku and sku in skus:
            return True
    return False


_RE_PREGUNTA_POR_SEPARADO = re.compile(
    r"(?i)(?:\bsolo\b|\bsolamente\b|\bnada\s+m[aá]s\b|\bno\s+m[aá]s\b)"
    r".{0,40}\b(?:separado|separada|separados|separadas|suelto|suelta|sueltos|sueltas|"
    r"individual|individuales|aparte)\b"
    r"|\bpor\s+separado\b"
    r"|\blo\s+tienes\s+suelto\b|\blos\s+tienes\s+sueltos\b",
)


def _pregunta_por_separado(texto: str) -> bool:
    """¿Pregunta si el producto se vende por partes («¿solo lo tienes por separado?»)?"""
    return bool(_RE_PREGUNTA_POR_SEPARADO.search(texto or ""))


def _respuesta_por_separado(producto: dict[str, Any]) -> str:
    """Contesta SIN contradecir la lista anterior: el producto ES uno solo.

    Caso real (provider 32, 2026-10-29): después de cotizar el FIN-AL-GRIP FORTE, el cliente
    preguntó "¿Solo lo tienes por separado?" y el agente respondió "No tengo Fin-Al-Grip FORTE
    como un solo producto. Te puedo buscar los ingredientes por separado" — dos líneas después
    de haberle dado el precio del producto.
    """
    titulo = str(producto.get("producto") or producto.get("nombre") or "").upper()
    # SIN `_lista_con_aviso`: con el nombre completo del producto como término, el aviso de
    # "lo que no tengo" se disparaba con el LABORATORIO del propio título
    # ("⚠️ No tengo DROTAFARMA. De FIN-AL-GRIP FORTE X 10TAB hay esto:").
    return (
        "No hace falta: es un solo producto, no hay que comprarlo por partes.\n\n"
        + _formatear_lista_productos([producto], titulo)
        + "\n\n"
        + MENSAJE_SUGERIDO_CARRITO
    )




# ── «ES LA ÚNICA PRESENTACIÓN» NO PUEDE IR CON «TIENE 3 PRESENTACIONES» ─────────────
#
# Provider 36, 2026-12-12 12:22. La clienta pidió todas las presentaciones de
# HIDROCLOROTIAZIDA 12.5 MG y recibió:
#
#     💊 1. HIDROCLOROTIAZIDA DI-EUDRIN 12.5MG X 30 TAB VO BIOTECH  $6,00
#     «Es la única presentación de hidroclorotiazida 12.5 mg que manejo ahora mismo.»
#     ℹ️ De HIDROCLOROTIAZIDA 12.5 MG el catálogo tiene 3 presentaciones y te muestro 1.
#
# Dos frases seguidas que se contradicen y dejan al cliente sin saber qué creer. La frase de
# unicidad se cae: si el aviso dice que hay más, el aviso manda.
_RE_UNICIDAD_PRESENTACION = re.compile(
    r"(?:es|ser[ií]a)\s+la\s+[úu]nica\s+(?:presentaci[óo]n|opci[óo]n|marca|versi[óo]n)"
    # «solo tengo ESTA presentación» (visto en producción 2026-12-12 16:44): el
    # demostrativo es tan común como «una sola».
    r"|solo\s+(?:tengo|manejo|hay|me\s+queda|viene|existe)\s+"
    r"(?:una\s+|un\s+|1\s+|esta\s+|esa\s+|la\s+)?"
    r"(?:presentaci[óo]n|opci[óo]n|marca|versi[óo]n)"
    r"|no\s+(?:tengo|hay|manejo)\s+(?:otras?|m[áa]s)\s+(?:presentaciones|opciones|marcas)"
    r"|(?:una|1)\s+sola\s+(?:presentaci[óo]n|opci[óo]n)",
    re.IGNORECASE,
)


def _sin_unicidad_contradicha(texto: str, runtime: Any) -> str:
    """Quita «es la única presentación de X» cuando el aviso dice que el catálogo tiene más."""
    avisos = [a for a in (getattr(runtime, "avisos_equivalencias", None) or []) if a]
    if not texto or not avisos:
        return texto
    # Nombres de fármaco con aviso de que hay más: «ℹ️ De HIDROCLOROTIAZIDA 12.5 MG en …»
    drogas = set()
    for a in avisos:
        m = re.match(r"ℹ️\s+De\s+(.+?)\s+(?:en|ahora mismo|el catálogo)", a)
        if not m:
            continue
        completo = m.group(1).strip().upper()
        drogas.add(completo)
        # también el nombre SIN la dosis: «HIDROCLOROTIAZIDA 12.5 MG» → «HIDROCLOROTIAZIDA»,
        # porque la frase del modelo suele nombrar el fármaco sin repetir la concentración.
        sin_dosis = re.sub(
            r"\s*\d+(?:[.,]\d+)?\s*(?:mg|mgs|g|gr|ml|mcg|ui|%)",
            "",
            completo.lower(),
            flags=re.IGNORECASE,
        ).strip().upper()
        if sin_dosis:
            drogas.add(sin_dosis)
    if not drogas:
        return texto
    # Se trabaja LÍNEA a línea: recomponer con `" ".join(...)` aplastaba los saltos y
    # destrozaba la lista de productos.
    lineas = texto.split("\n")
    conservadas = []
    quitadas = 0
    for linea in lineas:
        linea_up = linea.upper()
        # La frase de unicidad se cae si nombra el fármaco del aviso… o si no nombra ninguno
        # (el modelo dice «en el catálogo solo tengo esta presentación:» y el medicamento
        # está en el encabezado de la línea anterior).
        nombra = any(d in linea_up for d in drogas)
        sin_nombre = not any(d.split()[0] in linea_up for d in drogas if d.split())
        if _RE_UNICIDAD_PRESENTACION.search(linea) and (nombra or sin_nombre):
            logger.info(
                "aviso de presentaciones: quito la frase de unicidad «%s»", linea.strip()[:70]
            )
            quitadas += 1
            continue
        conservadas.append(linea)
    if not quitadas:
        return texto
    salida = "\n".join(conservadas)
    return re.sub(r"\n{3,}", "\n\n", salida).strip()


_RE_NEGATIVA = re.compile(
    r"\b(?:no\s+(?:la|lo|las|los)\s+)?(?:no\s+)?(?:tengo|tenemos|aparece|aparecen|est[áa]|"
    r"se\s+encuentra|manejo|manejamos|hay)\b",
)
_RE_NO_APARECE = re.compile(
    r"\bno\s+(?:(?:la|lo|las|los)\s+)?"
    r"(?:tengo|tenemos|aparece|aparecen|est[áa]n?|se\s+encuentra|manejo|manejamos|hay)\b",
    re.IGNORECASE,
)


def _nombres_mostrados(runtime: Any) -> list[tuple[str, str, str]]:
    """(palabra_clave, título, precio) de lo que se mostró en el turno anterior."""
    salida: list[tuple[str, str, str]] = []
    for p in getattr(runtime, "opciones_previas_turno", None) or []:
        if not isinstance(p, dict):
            continue
        titulo = str(p.get("producto") or p.get("nombre") or "").strip()
        if not titulo:
            continue
        precio = ""
        if p.get("precio") is not None:
            precio = f"${_fmt_ve(p.get('precio'))}"
            if p.get("precio_bs") is not None:
                precio += f"  |  Bs {_fmt_ve(p.get('precio_bs'))}"
        clave = ""
        for w in _palabras_de(titulo):
            if len(w) >= 5 and w not in _PRESENTACION_T and w not in _MULETILLAS_T:
                clave = w
                break
        if clave:
            salida.append((clave, titulo, precio))
    return salida


def _sin_contradecir_lo_mostrado(texto: str, runtime: Any) -> str:
    """No negar un medicamento que el mensaje ANTERIOR mostró con precio.

    Caso real (provider 36, 2026-12-16 08:04/08:05): el agente cotizó VITENOL y
    «BERBERINA CAP 500 MG X60TAB HERBAPLANT $23,00»; el cliente contestó «Sí. Necesito esas
    dos» y el turno siguiente dijo «la berberina no aparece en el catálogo, te la puedo dejar
    encargada». Se contradice a sí mismo con 60 segundos de diferencia.

    Si la respuesta niega algo que se mostró, esa frase se cae (el dato bueno está arriba, en
    el historial del chat) y se añade la línea con el producto real.
    """
    if not texto:
        return texto
    mostrados = _nombres_mostrados(runtime)
    if not mostrados:
        return texto
    cliente = _normalizar_tildes(str(getattr(runtime, "texto_cliente", "") or "").lower())
    quitadas: list[str] = []
    agregar: list[tuple[str, str]] = []
    lineas = texto.splitlines()
    for clave, titulo, precio in mostrados:
        if clave not in cliente and clave not in _normalizar_tildes(texto.lower()):
            continue
        salida: list[str] = []
        negado = False
        for linea in lineas:
            # Las líneas de la LISTA no se tocan (el «1.» de «💊 1.» no es un punto y aparte).
            if _RE_LINEA_DE_LISTA.search(linea.strip()) or re.match(r"^\s*\$", linea):
                salida.append(linea)
                continue
            # CLÁUSULA a cláusula: «De Vitenol sí tengo; la berberina no aparece» tiene una
            # parte verdadera y una falsa, y solo se cae la falsa.
            clausulas = re.split(r"(?<=[;!?])\s+|(?<=\.)\s+(?=[A-ZÁÉÍÓÚÑ¡¿])", linea)
            quedan: list[str] = []
            for cl in clausulas:
                n = _normalizar_tildes(cl.lower())
                # La negativa es de ESTE producto y no habla de una DOSIS: «no tengo de
                # 1000 mg» sobre una presentación de 500 mg es correcto, no contradicción.
                if (
                    clave in n
                    and _RE_NO_APARECE.search(cl)
                    and not re.search(r"\d+\s*(?:mg|ml|g|gr|mcg|ui|%)", n)
                ):
                    negado = True
                    quitadas.append(cl.strip()[:80])
                    continue
                quedan.append(cl)
            if quedan:
                salida.append(" ".join(quedan).strip())
        if negado:
            lineas = [ln for ln in salida if ln.strip()]
            if not any(titulo in ln for ln in lineas):
                agregar.append((titulo, precio))
    if not quitadas:
        return texto
    logger.warning(
        "respuesta: negaba %s que el mensaje anterior mostró con precio — se corrige",
        quitadas,
    )
    if agregar:
        n = 0
        for j, ln in enumerate(lineas):
            if re.match(r"^\s*💊\s*\d+\.", ln):
                n += 1
                lineas[j] = re.sub(r"💊\s*\d+\.", f"💊 {n}.", ln, count=1)
        for titulo, precio in agregar:
            n += 1
            lineas.append(f"💊 {n}. {titulo}")
            if precio:
                lineas.append(f"   {precio}")
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lineas)).strip()


def _sin_lista_repetida(texto: str, runtime: Any) -> str:
    """No volver a pegar la lista que el cliente acaba de ver.

    Caso real (provider 36, 2026-12-14): el cliente pidió MADECASSOL y ACICLOVIR y recibió
    cuatro presentaciones de aciclovir; luego escribió «De este no hay, quiero aciclovir
    200 mg/5 ml para 60 ml suspensión» y el agente **repitió la misma lista de cuatro
    productos** con tres avisos encima. Un humano dice «esa suspensión no la tengo; lo que
    hay es lo mismo que ya te mostré».

    Se compara por clave de producto (nombre normalizado) contra lo que se mostró en el
    turno anterior; si TODA la lista es repetida, se quita y se deja una línea que avanza.
    """
    if not texto:
        return texto
    previas = getattr(runtime, "opciones_previas_turno", None) or []
    if not previas:
        return texto
    claves_previas = {_clave_producto(p) for p in previas if isinstance(p, dict)}
    if not claves_previas:
        return texto
    lineas = texto.splitlines()
    idx_lista = [i for i, ln in enumerate(lineas) if _RE_LINEA_DE_LISTA.search(ln.strip())]
    if not idx_lista:
        return texto
    titulos: list[str] = []
    for i in idx_lista:
        m = re.match(r"^\s*💊\s*\d+\.\s*(.+)$", lineas[i].strip())
        if m:
            titulos.append(m.group(1).strip())
    if not titulos:
        return texto
    ya_vistos = sum(
        1 for t in titulos if _clave_producto({"producto": t}) in claves_previas
    )
    if ya_vistos < len(titulos):
        return texto  # hay algo nuevo: la lista se queda
    # Toda la lista es repetida: fuera las líneas de producto y sus precios.
    fuera = set(idx_lista)
    for i in idx_lista:
        if i + 1 < len(lineas) and re.search(r"\$\s*\d", lineas[i + 1]):
            fuera.add(i + 1)
    quedan = [ln for i, ln in enumerate(lineas) if i not in fuera]
    nombres = " · ".join(t.split(" X ")[0][:40] for t in titulos[:4])
    nota = (
        "ℹ️ Son las mismas presentaciones que ya te mostré"
        + (f" ({nombres})" if nombres else "")
        + ", así que no te repito la lista. ¿Te sirve alguna de esas?"
    )
    logger.info("respuesta: la lista es la del turno anterior — no se repite (%d)", len(titulos))
    limpio = "\n".join(quedan).strip()
    return (limpio + "\n\n" + nota).strip() if limpio else nota


_RE_SALUDO_LINEA = re.compile(
    r"^\s*[¡!]*\s*(?:👋\s*)?(?:hola|holi+|buenas|buenos|buen día|buen dia)[^\n]{0,60}$",
    re.IGNORECASE,
)


# «marca ci farma», «de la marca Genven», «laboratorio Calox»
_RE_MARCA_PEDIDA = re.compile(
    r"\b(?:marcas?|laboratorios?)\s+([A-Za-zÁÉÍÓÚÑáéíóúñ0-9][A-Za-zÁÉÍÓÚÑáéíóúñ0-9 .-]{1,26})",
    re.IGNORECASE,
)
_NOMBRE_MARCA_FUERA = {
    "de", "del", "la", "el", "los", "las", "por", "para", "que", "y", "o", "favor",
    "gracias", "porfa", "buenas", "tardes", "dias", "días",
}


def _marca_pedida(texto: str) -> str:
    """La MARCA que pidió el cliente ('marca ci farma' → 'ci farma'), o ''."""
    m = _RE_MARCA_PEDIDA.search(texto or "")
    if not m:
        return ""
    palabras = [
        w.strip(" .,;:?!")
        for w in m.group(1).split()
        if w.strip(" .,;:?!")
    ]
    palabras = [w for w in palabras if w.lower() not in _NOMBRE_MARCA_FUERA][:3]
    return " ".join(palabras).strip()


def _con_aviso_de_marca(texto: str, runtime: Any) -> str:
    """Si pidió una MARCA concreta y no la tengo, decirlo.

    Caso real (provider 36, 2026-12-14): «Busco acetato de ciproterona 0.035 marca ci
    farma» → el agente ofreció CIPROTERONA+ETINILESTRADIOL DANI sin aclarar que es OTRO
    laboratorio. El cliente preguntó por una marca: silenciarlo es hacerle creer que le
    están dando lo que pidió.
    """
    if not texto:
        return texto
    marca = _marca_pedida(getattr(runtime, "texto_cliente", "") or "")
    if not marca:
        marca = str(getattr(runtime, "marca_pedida_turno", "") or "")
    if not marca:
        return texto
    productos = getattr(runtime, "last_products", None) or []
    if not productos:
        return texto
    marca_n = _normalizar_tildes(marca.lower())
    if any(
        marca_n in _normalizar_tildes(
            str(p.get("producto") or p.get("nombre") or p.get("title") or "").lower()
        )
        for p in productos
    ):
        return texto  # la marca pedida SÍ está
    if marca_n in _normalizar_tildes(texto.lower()):
        return texto  # ya se mencionó
    aviso = (
        f"ℹ️ La marca {marca.upper()} no la manejo; te muestro lo que tengo de "
        "otro laboratorio."
    )
    logger.info("respuesta: se avisa que la marca pedida («%s») no está", marca)
    return aviso + "\n\n" + texto


_RE_AVISO_FALTA = re.compile(r"^\s*[⚠️\u26a0\ufe0f]*\s*No tengo\b", re.IGNORECASE)


_RE_LINEA_PRODUCTO = re.compile(r"^\s*💊\s*\d+\.")


# Los CÓDIGOS son palabras: «D3», «K2», «B12», «CoQ10». Sin el número, «D3+K2» quedaba en
# ['d', 'k'] y ningún producto casaba con lo que pidió el cliente.
_RE_PALABRA = re.compile(r"[a-zñáéíóúü]+\d*")


def _palabras_de(texto: str) -> list[str]:
    """Palabras del texto, sin viñetas ni signos pegados.

    Los mensajes salen con la viñeta invisible de WhatsApp («•\u2060TIAMINA B1»), así que un
    `split()` deja el encabezado como «•\u2060tiamina» y ninguna comparación casa: el guard de
    los grupos no recortaba nada en producción y sí en las pruebas.
    """
    return _RE_PALABRA.findall(_normalizar_tildes(texto.lower()))


def _prefijo_comun(a: str, b: str) -> int:
    n = 0
    for x, y in zip(a, b):
        if x != y:
            break
        n += 1
    return n


_RE_NUMERO = re.compile(r"\d+(?:[.,]\d+)?")


def _tokens_del_pedido(pedido: str) -> list[str]:
    """Tokens que identifican lo pedido: palabras con peso y números (la dosis)."""
    t = _normalizar_tildes(pedido.lower())
    tokens: list[str] = []
    for w in _palabras_de(t):
        if len(w) >= 4 and w not in _PRESENTACION_T and w not in _MULETILLAS_T:
            tokens.append(w)
    for n in _RE_NUMERO.findall(t):
        tokens.append(n)
    return list(dict.fromkeys(tokens))


def _titulo_cumple(titulo: str, tokens: list[str]) -> bool:
    t = _normalizar_tildes(titulo.lower())
    palabras = set(_palabras_de(t))
    numeros = set(_RE_NUMERO.findall(t))
    for tok in tokens:
        if tok in numeros:
            continue
        if re.fullmatch(r"\d+(?:[.,]\d+)?", tok):
            return False
        # La palabra tiene que estar (o compartir arranque: AITIREX/AITIREX).
        if tok not in palabras and not any(
            _prefijo_comun(tok, p) >= max(4, len(tok) - 2) for p in palabras
        ):
            return False
    for tok in tokens:
        if re.fullmatch(r"\d+(?:[.,]\d+)?", tok):
            if tok not in numeros and not any(n.startswith(tok) for n in numeros):
                return False
    return True


def _solo_el_match_exacto(texto: str, runtime: Any) -> str:
    """Si UN producto es exactamente lo pedido, se muestra solo ese.

    Caso real (provider 36, 2026-12-16 09:16): el cliente pidió **TIROXIN 100** —lo tenía en la
    foto— y recibió cuatro levotiroxinas (50, 100, 125 mcg y la de marca). «Todos juntos me
    confunde», contestó, y hubo que aclararlo a mano en el turno siguiente.

    La regla no necesita saber de marcas: si el término pedido (nombre + dosis) lo cumple
    **exactamente UN** producto de la lista, las alternativas solo estorban. Si lo cumplen dos o
    más (varias marcas de la misma dosis) o ninguno, la lista se queda como está.
    """
    if not texto or texto.count("💊") < 2 or not runtime:
        return texto
    # Consulta de VARIOS medicamentos: recortar aquí borraría los demás (lo cazó
    # test_tool_loop_respaldo::a4/a6).
    if getattr(runtime, "en_receta", False):
        return texto
    cli = str(getattr(runtime, "texto_cliente", "") or "")
    if re.search(r"[,\n;]", cli) or re.search(r"\s(?:y|e)\s", cli, re.IGNORECASE):
        return texto
    pedido = (
        str(getattr(runtime, "last_term", "") or "").strip()
        or cli.strip()
    )
    tokens = _tokens_del_pedido(pedido)
    # Sin nombre + dosis no hay «match exacto» que valga: «levotiroxina» a secas es una familia.
    if len(tokens) < 2 or not any(re.fullmatch(r"\d+(?:[.,]\d+)?", t) for t in tokens):
        return texto
    lineas = texto.splitlines()
    idx = [i for i, ln in enumerate(lineas) if re.match(r"^\s*💊\s*\d+\.", ln)]
    cumplen = [
        i for i in idx if _titulo_cumple(re.sub(r"^\s*💊\s*\d+\.\s*", "", lineas[i]), tokens)
    ]
    if len(cumplen) != 1:
        return texto
    exacto = cumplen[0]
    fuera = {i for i in idx if i != exacto}
    for i in sorted(fuera):
        if i + 1 < len(lineas) and re.match(r"^\s*\$", lineas[i + 1]):
            fuera.add(i + 1)
    quedan = [ln for i, ln in enumerate(lineas) if i not in fuera]
    # Renumerar: queda una sola opción.
    for j, ln in enumerate(quedan):
        if re.match(r"^\s*💊\s*\d+\.", ln):
            quedan[j] = re.sub(r"💊\s*\d+\.", "💊 1.", ln, count=1)
    logger.info(
        "respuesta: '%s' coincide con UNA sola opción — se quitan %d alternativa(s)",
        pedido[:40], len(fuera),
    )
    return re.sub(r"\n{3,}", "\n\n", "\n".join(quedan)).strip()


def _sin_cierre_sin_lista(texto: str) -> str:
    """Quita el bloque de cierre (👉 🛒 ✅) cuando la respuesta no trae NINGUNA opción.

    Visto en producción (provider 36, 2026-12-16 16:14):

        ⚠️ No tengo AZITROMICINA PPR.

           Ejemplo: quiero 2 cajas de la opción 3

    El «ejemplo» pide elegir una opción de una lista que no existe.
    """
    if not texto or "💊" in texto:
        return texto
    if not any(
        m in texto
        for m in ("Para agregar al carrito", "Otro medicamento", "escribe LISTO", "Ejemplo:")
    ):
        return texto
    quedan = [
        ln
        for ln in texto.splitlines()
        if "Para agregar al carrito" not in ln
        and "Otro medicamento" not in ln
        and "escribe LISTO" not in ln
        and "quiero X cajas" not in ln
        and "Ejemplo:" not in ln
    ]
    limpio = re.sub(r"\n{3,}", "\n\n", "\n".join(quedan)).strip()
    if limpio != texto.strip():
        logger.info("respuesta: bloque de cierre sin ninguna opción — se quita")
    return limpio


def _termino_nombrado_en_productos(termino: str, productos: list[dict[str, Any]]) -> bool:
    """¿Algún producto NOMBRA alguna palabra del término que escribió el cliente?

    «Analper Fem Plus» devuelve cinco ACETAMINOFEN… y `_grupos_con_el_encabezado_correcto`
    borraba los cinco en silencio: el medicamento desaparecía de la respuesta sin decir nada
    (provider 36, 2026-12-17 17:44, de cinco medicamentos quedó uno). Con esto se detecta antes
    y se responde «por principio activo tengo:», que es honesto y conserva la información.
    """
    # Las palabras de marketing/presentación NO identifican el producto: con «Analper Fem
    # Plus» basta que un ACETAMINOFEN PLUS traiga «plus» para darse por nombrado, y el grupo
    # se borraba igual. Manda el núcleo de la marca.
    _GENERICAS = {
        "plus", "forte", "fem", "duo", "junior", "max", "ultra", "natural", "systems",
        "life", "pediatrico", "pediatrica", "jarabe", "crema", "grageas", "capsulas",
        "tabletas", "comprimidos", "gotas", "suspension", "solucion", "ampolla", "lab",
        "laboratorio", "medical", "farma", "generico",
    }
    palabras = [w for w in _palabras_de(termino) if len(w) >= 4 and w not in _GENERICAS]
    if not palabras or not productos:
        return True
    for p in productos:
        titulo = _palabras_de(str(p.get("producto") or p.get("nombre") or p.get("title") or ""))
        for w in palabras:
            for t in titulo:
                if w in t or t in w or _prefijo_comun(w, t) >= 3:
                    return True
                if difflib.SequenceMatcher(None, w, t).ratio() >= 0.8:
                    return True
    return False


def _solo_los_grupos_pedidos(texto: str, runtime: Any) -> str:
    """En una RECETA, un grupo solo vale si su ENCABEZADO es uno de los medicamentos pedidos.

    `_solo_lo_del_turno` compara contra el TÍTULO DEL PRODUCTO, y en una receta eso es
    demasiado estricto: quien pide «Macrodantina» recibe NITROFURANTOINA 100MG, y el guard
    borraba el producto, vaciaba el grupo y se llevaba el encabezado. De cinco medicamentos
    quedó UNO (provider 36, 2026-12-17 23:39: el log dice «1 opción(es)… se quitan» y
    «2 encabezado(s) sin opciones»).

    Lo que sí hay que cortar es el grupo que NADIE pidió: «TOALLAS SANITARIAS POST PARTO» en
    una consulta por una cincha pélvica.
    """
    if not texto or "💊" not in texto or not runtime:
        return texto
    pedidos: set[str] = set()
    fuentes: list[str] = [str(getattr(runtime, "texto_cliente", "") or "")]
    for attr in ("medicamentos_receta", "terminos_receta"):
        valor = getattr(runtime, attr, None)
        if isinstance(valor, (list, tuple)):
            fuentes.extend(str(v) for v in valor)
    for fuente in fuentes:
        # Las VIÑETAS no son parte de la palabra: «*Genurin» daba el token «*genurin» y el
        # grupo de Genurin se borraba por «no pedido» (provider 36, 2026-12-17 23:39).
        pedidos |= {w for w in _palabras_de(re.sub(r"[*#•·▪–—]+", " ", fuente))}
    if not pedidos:
        return texto
    lineas = texto.splitlines()
    salida: list[str] = []
    encabezado = ""
    quitados = 0
    i = 0
    while i < len(lineas):
        linea = lineas[i]
        if _RE_LINEA_PRODUCTO.match(linea):
            bloque = []
            while i < len(lineas) and (
                _RE_LINEA_PRODUCTO.match(lineas[i]) or lineas[i].strip().startswith("$")
            ):
                bloque.append(lineas[i])
                i += 1
            cabeza = next((w for w in _palabras_de(encabezado) if len(w) >= 4), "")
            vale = not cabeza or any(
                cabeza in pedidos
                or _prefijo_comun(cabeza, p) >= 4
                or difflib.SequenceMatcher(None, cabeza, p).ratio() >= 0.85
                for p in pedidos
                if len(p) >= 4
            )
            if vale:
                salida.extend(bloque)
            else:
                quitados += 1
                while salida and salida[-1].strip() and not _RE_LINEA_PRODUCTO.match(salida[-1]):
                    salida.pop()
            continue
        # Solo una línea LIMPIA puede ser encabezado: un aviso («⚠️ No tengo de 100 mg…»,
        # «ℹ️ … por principio activo tengo:») no lo es, y tomarlo como tal borraba el grupo
        # entero porque sus palabras no están en lo que pidió el cliente.
        _limpia = linea.strip()
        if (
            _limpia
            and not _limpia.startswith(("$", "⚠️", "ℹ️", "+", "👉", "🛒", "✅"))
            and "No tengo" not in _limpia
            and "principio activo" not in _limpia
        ):
            encabezado = _limpia
        salida.append(linea)
        i += 1
    if not quitados:
        return texto
    logger.warning("respuesta: %d grupo(s) que el cliente no pidió — se quitan", quitados)
    n = 0
    for j, linea in enumerate(salida):
        if _RE_LINEA_PRODUCTO.match(linea):
            n += 1
            salida[j] = re.sub(r"💊\s*\d+\.", f"💊 {n}.", linea, count=1)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(salida)).strip()


def _cliente_ya_dijo_el_nombre(runtime: Any) -> bool:
    """¿El mensaje del cliente de este turno es SOLO el nombre del producto?

    «Blood Good» a secas: pedirle otra vez «¿me confirmas el nombre como aparece en la caja?»
    es un bucle (provider 36, 2026-12-18 14:56).
    """
    cliente = str(getattr(runtime, "texto_cliente", "") or "").strip()
    if not cliente:
        return False
    return len(re.findall(r"[A-Za-zÁÉÍÓÚÑáéíóúñ]{2,}", cliente)) <= 4


def _aviso_sin_el_producto(termino: str, runtime: Any, *, pedir_nombre: bool = True) -> str:
    """El «no lo tengo» con o sin la petición de confirmar el nombre.

    Sin el nombre a la vista, pedirlo ayuda; si el cliente ACABA de escribirlo, repetirlo es
    no haberlo leído.
    """
    # EL AVISO SE LEE: la composición entera de una caja no cabe en un «no tengo»
    # («⚠️ No tengo OMEXIL ÁCIDO EICOSAPENTAENOICO ÁCIDO DOCOSAHEXAENOICO 90 1200 MG ULTRA
    # OMEGA 3 DHA 260 MG EPA 690 MG LIBERACIÓN PROLONGADA 60 CÁPSULAS BLANDAS», provider 36,
    # 2026-12-29). Se queda con el nombre corto.
    termino = _nombre_legible_de_falta((termino or "").strip()) if termino else ""
    if not termino:
        return (
            "⚠️ No tengo ese producto."
            if _cliente_ya_dijo_el_nombre(runtime)
            else "⚠️ No encontré ese producto. ¿Me confirmas el nombre como aparece en la caja?"
        )
    if pedir_nombre and not _cliente_ya_dijo_el_nombre(runtime):
        return (
            f"⚠️ No tengo {termino}. ¿Me confirmas el nombre del producto como aparece en la "
            "caja?"
        )
    return f"⚠️ No tengo {termino}."


_RE_NOTA_DOSIS = re.compile(r"De\s+([\w.,/]+\s*(?:mg|mcg|g|ml|cc|ui))\s+no hay", re.IGNORECASE)


def _corregir_ortografia_con_los_titulos(termino: str, prods: list[dict]) -> str:
    """La grafía del ENCABEZADO sale de los títulos, no del mensaje del cliente.

    «EMPAGLOFOZINA 25MG» encabezaba una lista de EMPAGLIFLOZINA: el cliente escribe con
    errores y el catálogo no. Se corrige palabra por palabra contra las palabras de los
    títulos (ratio ≥ 0.86 o prefijo común ≥ 6 letras), conservando lo que no haga falta tocar.
    """
    palabras_titulos: list[str] = []
    for p in prods or []:
        titulo = str((p or {}).get("producto") or (p or {}).get("nombre") or "")
        palabras_titulos.extend(re.findall(r"[A-Za-zÁÉÍÓÚÑáéíóúñ]{4,}", titulo))
    if not palabras_titulos:
        return termino
    salida: list[str] = []
    for w in (termino or "").split():
        if len(w) < 5 or re.search(r"\d", w):
            salida.append(w)
            continue
        base = _normalizar_tildes(w.lower())
        mejor, mejor_ratio = w, 0.0
        for cand in palabras_titulos:
            c = _normalizar_tildes(cand.lower())
            if c == base:
                mejor, mejor_ratio = cand, 1.0
                break
            ratio = difflib.SequenceMatcher(None, base, c).ratio()
            if _prefijo_comun(base, c) >= 6:
                ratio = max(ratio, 0.9)
            if ratio > mejor_ratio:
                mejor, mejor_ratio = cand, ratio
        salida.append(mejor.upper() if mejor_ratio >= 0.86 else w)
    return " ".join(salida)


async def _respuesta_de_lista_larga(
    ctx: object, runtime: object, terminos: list[str]
) -> str:
    """Compone la respuesta de una lista de 4+ medicamentos, sin el modelo.

    POR QUÉ. Con nueve medicamentos el modelo necesitaba nueve rondas de herramientas (busca de a
    uno), agotaba `MAX_TOOL_ROUNDS`, saltaba el respaldo y el cliente recibía 34 opciones seguidas
    ordenadas por precio bajo un solo encabezado. Al darle rondas de más llegaba a redactar, pero
    con el contexto largo el modelo devolvía `respuesta vacía` tres veces y el turno acababa en
    silencio + handoff de error (provider 36, 2026-12-22 16:19 y 21:37).

    Aquí las búsquedas y el formato los hace el código: el modelo no interviene, así que el
    resultado es el mismo siempre y no depende de que quiera contestar.
    """
    grupos: list[tuple[str, list[dict]]] = []
    no_disponibles: list[str] = []
    avisos: dict[str, str] = {}
    # El término puede haber quedado en «gotas» (el cliente escribió «gotas para nebulizar» y
    # «nebulizar» se cae al limpiar): con el mensaje hablando de nebulizar, es una consulta de
    # nebulización.
    _texto_cli = str(getattr(runtime, "texto_cliente", "") or "")
    _pide_nebulizar = bool(_RE_NEBULIZAR.search(_texto_cli))
    terminos = [
        _TERMINO_NEBULIZAR
        if (
            _es_termino_de_nebulizar(t)
            or (_pide_nebulizar and (_es_forma_farmaceutica(t or "") or not t))
        )
        else t
        for t in terminos
    ]
    for t in terminos[:14]:
        try:
            res = await runtime.execute("buscar_medicamento", {"nombre": t})
        except Exception:  # noqa: BLE001 — una búsqueda que falle no tumba la lista
            logger.warning("lista larga: falló la búsqueda de '%s'", t, exc_info=True)
            no_disponibles.append(
                (_limpiar_termino_medicamento(t) or _termino_para_mostrar(t)).upper()
            )
            continue
        # Los productos salen del RESULTADO de la herramienta, no de `last_products`: cuando la
        # búsqueda se rechaza (p. ej. «farma» se descarta por ser un laboratorio) el resultado no
        # trae productos pero `last_products` sigue con los de la búsqueda ANTERIOR, y el grupo
        # salía duplicado y con dos encabezados pegados («ACIDO ALFA LIPOICO 600MG · FARMA»).
        _res = res if isinstance(res, dict) else {}
        prods = list(_res.get("products") or [])
        if not prods and _res.get("ok"):
            prods = list(getattr(runtime, "last_products", None) or [])
        if prods:
            # El encabezado sale del término YA LIMPIO: «anexo vitamina B12» encabezaba como
            # «ANEXO VITAMINA B12» porque `_termino_para_mostrar` no quita los marcadores de
            # añadido (los quita `_limpiar_termino_medicamento`).
            titulo = _corregir_forma_farmaceutica(
                _limpiar_termino_medicamento(t) or _termino_para_mostrar(t)
            ).upper()
            # LA GRAFÍA DEL ENCABEZADO, COMO LA DEL CATÁLOGO: «EMPAGLOFOZINA 25MG» (del cliente)
            # encabezaba una lista de EMPAGLIFLOZINA.
            titulo = _corregir_ortografia_con_los_titulos(titulo, prods)
            titulo = _ALIAS_DE_ENCABEZADO.get(titulo.lower().strip(), titulo)
            grupos.append((titulo, prods))
            # LA DOSIS PEDIDA QUE NO ESTÁ SE DICE EN SU GRUPO. Sin esto la foto del tratamiento
            # («Glucoval 10 mg») mostraba solo la de 25 mg sin avisar de que la de 10 no existe:
            # el cliente cree que le cotizaron lo suyo (provider 36, 2026-12-23 16:52).
            _dosis_t = _extraer_dosis(t)
            if _dosis_t:
                _aviso_d = _aviso_dosis_agotada(prods, _dosis_t)
                if _aviso_d:
                    avisos[titulo] = _aviso_d
        else:
            no_disponibles.append(
                (_limpiar_termino_medicamento(t) or _termino_para_mostrar(t)).upper()
            )
    if not grupos:
        logger.info("lista larga: ningún medicamento con opciones — se sigue el camino normal")
        return ""
    logger.info(
        "lista larga: respuesta compuesta por el código — %d grupo(s), %d sin opciones",
        len(grupos), len(no_disponibles),
    )
    texto = _formatear_receta(grupos, no_disponibles or None, avisos or None)
    # `_formatear_receta` YA cierra con el bloque 👉/🛒/✅: añadirlo otra vez lo duplicaba.
    if "👉" not in texto:
        texto = texto + "\n\n" + MENSAJE_SUGERIDO_CARRITO
    return texto


def _respuesta_de_la_sustitucion(runtime: object) -> str:
    """La respuesta de una SUSTITUCIÓN POR PRINCIPIO ACTIVO la escribe el código.

    Cuando el registro resolvió que lo que pidió el cliente es otro nombre del mismo principio
    activo (NEBLUM → sacubitrilo/valsartán), la respuesta no puede quedar a merced de la prosa
    del modelo: en tres corridas idénticas salió aviso+lista, aviso+lista con un «no te puedo dar
    precio» contradictorio delante, y aviso con la lista de dosis truncada y SIN opciones
    (provider 36, 2026-12-21).

    Aquí se compone: aviso exacto + las presentaciones con precio + el cierre. Mismo camino
    determinista que ya usa la receta.
    """
    aviso = str(getattr(runtime, "sustitucion_pa", "") or "").strip()
    prods = list(getattr(runtime, "last_products", None) or [])
    if not aviso or not prods:
        return ""
    from app.tools import _formatear_lista_productos

    term = str(
        getattr(runtime, "last_products_term", "") or getattr(runtime, "last_term", "") or ""
    ).strip()
    # EL ENCABEZADO DE UNA SUSTITUCIÓN ES EL PRINCIPIO ACTIVO, NO LA MARCA PEDIDA:
    # «Benutrex ampolla» encabezaba «BENUTREX» una lista de COMPLEJO B.
    if getattr(runtime, "principio_activo_resuelto", None) and prods:
        _cabeza = _cabeza_comun_de_productos(prods)
        if _cabeza:
            term = _cabeza
    lista = _formatear_lista_productos(prods, term)
    if not lista or "💊" not in lista:
        return ""
    texto = f"{aviso}\n\n{lista}".strip()
    if "👉" not in texto:
        texto = f"{texto}\n\n{MENSAJE_SUGERIDO_CARRITO}"
    logger.info(
        "sustitución por principio activo: respuesta compuesta por el código "
        "(%d opción(es))", lista.count("💊"),
    )
    return texto


def _con_la_dosis_que_falta(texto: str, runtime: object) -> str:
    """Si la búsqueda avisó de que la dosis pedida no existe, el mensaje LO DICE.

    `sustitucion_pa` lo lleva escrito («No tengo NEBLUM 50 MG. De 50 mg no hay. Es
    SACUBITRILO/VALSARTAN; de eso tengo:»), pero el mensaje final lo redacta el modelo y lo
    tiraba: el cliente recibía cinco presentaciones de 24,3 / 49 / 26 / 48,6 mg con el aviso
    «No tengo NEBLUM» y sin enterarse de que NINGUNA es de los 50 mg que pidió (provider 36,
    2026-12-21).
    """
    if not texto or "💊" not in texto:
        return texto
    nota = getattr(runtime, "sustitucion_pa", "") or ""
    m = _RE_NOTA_DOSIS.search(nota)
    if not m:
        return texto
    dosis = m.group(1).strip()
    if dosis.lower() in texto.lower():
        return texto
    lineas = texto.split("\n")
    # Va pegado al AVISO, no encima de la lista: «⚠️ No tengo NEBLUM.» y debajo «De 50 mg no
    # hay.»; así se lee como una sola frase con la lista después.
    for i, ln in enumerate(lineas):
        if ln.strip().startswith("⚠️"):
            lineas.insert(i + 1, f"De {dosis} no hay.")
            return "\n".join(lineas)
    for i, ln in enumerate(lineas):
        if ln.strip().startswith("💊"):
            lineas.insert(i, f"De {dosis} no hay.")
            return "\n".join(lineas)
    return texto


def _una_sola_negativa_en_prosa(texto: str) -> str:
    """Si ya hay un «⚠️ No tengo X», la prosa no lo repite con otras palabras.

    Visto en producción (provider 36, 2026-12-18 14:57):

        ⚠️ No tengo TIRAS REACTIVAS.
        Qué lástima, las tiras reactivas tampoco aparecen en el catálogo que manejo ahora.

    Dos negativas seguidas de lo mismo. Se quita la frase de prosa y se queda el aviso.
    """
    if not texto or "⚠️" not in texto:
        return texto
    lineas = texto.splitlines()
    avisos = [
        ln for ln in lineas
        if _RE_AVISO_FALTA.match(ln.strip()) or "No tengo" in ln
    ]
    if not avisos:
        return texto
    # Palabras del aviso: lo que ya se negó.
    negadas: set[str] = set()
    for a in avisos:
        negadas |= {w for w in _palabras_de(a) if len(w) >= 5}
    if not negadas:
        return texto
    # El clítico va aparte: «tampoco LAS tengo» no casaba con el patrón anterior.
    repite = re.compile(
        r"tampoco (?:(?:lo|la|los|las|le|les)\s+)?"
        r"(?:tengo|tiene|tenemos|aparece|aparecen|est[aá]|est[aá]n|hay|manejo|manejamos)|"
        r"no (?:(?:lo|la|los|las)\s+)?(?:tengo|tenemos|aparece|aparecen|manejo)|"
        r"no (?:est[aá]|est[aá]n) en el cat[aá]logo",
        re.IGNORECASE,
    )
    quedan: list[str] = []
    quitadas = 0
    for ln in lineas:
        if not ln.strip() or _RE_AVISO_FALTA.match(ln.strip()) or "No tengo" in ln:
            quedan.append(ln)
            continue
        # POR ORACIONES dentro de la línea: la oferta («le dejo el encargo al equipo») viene
        # pegada a la repetición y hay que conservarla.
        frases = re.split(r"(?<=[.!?])\s+", ln)
        conservadas = []
        for frase in frases:
            if repite.search(frase) and (negadas & {w for w in _palabras_de(frase) if len(w) >= 5}):
                quitadas += 1
                continue
            conservadas.append(frase)
        if conservadas:
            quedan.append(" ".join(conservadas))
        # si no quedó ninguna frase, la línea entera era la repetición: se va
    if not quitadas:
        return texto
    logger.info("respuesta: %d frase(s) repetían la negativa en prosa — se quitan", quitadas)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(quedan)).strip()


def _sin_sobrantes_huerfanos(texto: str) -> str:
    """«(+1 presentación más; dime si quieres verlas)» sin ninguna opción encima no dice nada.

    Visto en producción (provider 36, 2026-12-19 14:14): el grupo de empagliflozina perdió sus
    líneas y quedó el aviso de dosis más el «(+1 presentación más)» colgando.
    """
    if not texto or "presentación más" not in texto and "presentaciones más" not in texto:
        return texto
    lineas = texto.splitlines()
    fuera: set[int] = set()
    for i, ln in enumerate(lineas):
        if not re.match(r"^\s*\(\+\d+", ln):
            continue
        if not any("💊" in lineas[j] for j in range(max(0, i - 4), i)):
            fuera.add(i)
    if not fuera:
        return texto
    logger.info("respuesta: %d línea(s) de «+N presentaciones» sin opciones — se quitan", len(fuera))
    return re.sub(
        r"\n{3,}", "\n\n", "\n".join(ln for i, ln in enumerate(lineas) if i not in fuera)
    ).strip()


def _encabezado_de_nebulizacion(texto: str) -> str:
    """El encabezado «INH» / «SOL INH» (la abreviatura del catálogo) se lee como lo que es.

    «Precio de las gotas para nebulizar» → grupo titulado «INH» con el bromuro de ipratropio y
    el duovent (provider 36, 2026-12-30). Al cliente se le dice «PARA NEBULIZAR».
    """
    if not texto:
        return texto
    salida: list[str] = []
    for ln in texto.splitlines():
        if ln.strip().upper() in {"INH", "SOL INH", "SOL. INH", "NEbulizar".upper()}:
            salida.append("PARA NEBULIZAR")
        else:
            salida.append(ln)
    return "\n".join(salida)


def _sin_promesa_sin_lista(texto: str) -> str:
    """Si anuncia una lista y no hay lista, el anuncio se va.

    Visto en producción (provider 36, 2026-12-18 14:55):

        En glucómetro esto es lo que manejo (lancetas y kit de repuesto):
        ⚠️ No tengo GLUCOMETRO. ¿Me confirmas el nombre del producto como aparece en la caja?

    Promete una lista y en la línea siguiente dice que no tiene: al cliente se le queda la
    sensación de que el agente se contradice.
    """
    if not texto or "💊" in texto:
        return texto
    lineas = texto.splitlines()
    promesa = re.compile(
        r"esto es lo que (?:manejo|tengo|hay)|"
        r"aqu[ií] (?:est[aá]|est[aá]n|tienes) (?:lo que |lo |las |los )?|"
        r"lo que (?:tenemos|manejamos|hay)|"
        r"tenemos (?:estas|estos|las|los)|"
        r"tenemos disponible|tenemos disponibles|s[ií],?\s+(?:lo\s+)?tenemos|"
        r"te muestro|estas (?:son las )?opciones|opciones 👇|👇",
        re.IGNORECASE,
    )
    quedan = [ln for ln in lineas if not promesa.search(ln)]
    if len(quedan) == len(lineas):
        return texto
    logger.info(
        "respuesta: %d línea(s) anunciaban una lista que no vino — se quitan",
        len(lineas) - len(quedan),
    )
    return re.sub(r"\n{3,}", "\n\n", "\n".join(quedan)).strip()


def _solo_el_pedido_despues_de_agregar(texto: str) -> str:
    """Cuando YA se agregó, no se vuelve a pegar la lista: se muestra el pedido.

    Visto en producción (provider 36, 2026-12-18 08:28): tras «1 caja de la opción 3» la
    respuesta traía el ✅ con el pedido, y ADEMÁS la lista de CLONAZEPAM con su cierre de
    carrito. Dos respuestas en una: la lista no viene a cuento cuando la elección ya se hizo.
    """
    if not texto:
        return texto
    if not re.search(r"Agregado al (?:carrito|pedido)", texto, re.IGNORECASE):
        return texto
    if not re.search(r"En el pedido", texto) or "💊" not in texto:
        return texto
    lineas = texto.splitlines()
    corte = next((i for i, ln in enumerate(lineas) if "En el pedido" in ln), None)
    if corte is None:
        return texto
    cabeza = lineas[:corte]
    cola = lineas[corte:]
    fuera = 0
    limpio: list[str] = []
    for ln in cabeza:
        if (
            _RE_LINEA_PRODUCTO.match(ln)
            or ln.strip().startswith("$")
            or "Para agregar al carrito" in ln
            or "Ejemplo:" in ln
            or "Otro medicamento" in ln
            or "escribe LISTO" in ln
            or re.match(r"^\s*\(\+\d+", ln)
        ):
            fuera += 1
            continue
        limpio.append(ln)
    if not fuera:
        return texto
    logger.info(
        "respuesta: se agregó al pedido — se quitan %d línea(s) de la lista que ya no viene al "
        "caso", fuera,
    )
    cuerpo = _sin_encabezado_huerfano(re.sub(r"\n{3,}", "\n\n", "\n".join(limpio)).strip())
    return (cuerpo + "\n\n" + "\n".join(cola)).strip() if cuerpo else "\n".join(cola).strip()


def _sin_duda_despues_de_agregar(texto: str) -> str:
    """Si YA se agregó al carrito, no se duda del producto ni se ofrece buscarlo.

    Visto en producción (provider 36, 2026-12-18 08:28) al elegir «1 caja de la opción 3»:

        ✅ Agregado al carrito: ALPRAM TAB 2 MG X 30 ×1
        No tengo información confirmada sobre la composición o equivalencia genérica de ese
        medicamento… Puedo buscarlo en el catálogo para darte las opciones reales. ¿Lo buscamos?

    El pedido ya está hecho: esa duda solo asusta al cliente.
    """
    if not texto:
        return texto
    if not re.search(r"Agregado al (?:carrito|pedido)", texto, re.IGNORECASE):
        return texto
    # POR LÍNEAS, no por frases: la duda viene pegada al «✅ Agregado al carrito» en la misma
    # frase y cortar por puntos se llevaría también el encabezado del pedido.
    dudosas = re.compile(
        r"no tengo informaci[oó]n|no quiero darte|datos incorrectos|"
        r"¿lo buscamos|puedo buscarlo|no estoy seguro|no puedo confirmar|"
        r"composici[oó]n o equivalencia",
        re.IGNORECASE,
    )
    lineas = texto.splitlines()
    quedan: list[str] = []
    quitadas = 0
    for ln in lineas:
        if dudosas.search(ln):
            quitadas += 1
            continue
        quedan.append(ln)
    if not quitadas:
        return texto
    logger.info(
        "respuesta: %d línea(s) de duda después de agregar al carrito — se quitan", quitadas
    )
    return re.sub(r"\n{3,}", "\n\n", "\n".join(quedan)).strip()


def _cierre_al_final(texto: str) -> str:
    """El bloque de cierre (👉 Ejemplo 🛒 ✅) va AL FINAL, siempre.

    Visto en producción (provider 36, 2026-12-17 17:44): la lista de TAMSULON salió con su
    cierre y DESPUÉS siguieron «Lo tengo en: 50 mg.» y otro aviso de «No disponibles», así que
    el mensaje se leía como dos respuestas pegadas. Lo que aparezca detrás del cierre se sube
    ANTES del cierre.
    """
    if not texto or "escribe LISTO" not in texto:
        return texto
    lineas = texto.splitlines()
    idx_cierre = next(
        (i for i, ln in enumerate(lineas) if "Para agregar al carrito" in ln), None
    )
    if idx_cierre is None:
        return texto
    idx_fin = next(
        (i for i, ln in enumerate(lineas) if "escribe LISTO" in ln), len(lineas) - 1
    )
    cola = [ln for ln in lineas[idx_fin + 1:] if ln.strip()]
    # El texto puede venir PEGADO en la misma línea del ✅ («…resumen de tu pedido. Lo tengo
    # en: 50 mg.»). Se separa también.
    _cierre_canonico = (
        "✅ Cuando termines, escribe LISTO y te muestro el resumen de tu pedido."
    )
    linea_fin = lineas[idx_fin]
    if linea_fin.strip().startswith(_cierre_canonico.strip()):
        resto = linea_fin.strip()[len(_cierre_canonico.strip()):].strip()
        if resto:
            cola.insert(0, resto)
            lineas = lineas[:idx_fin] + [_cierre_canonico]
    if not cola:
        return texto
    cuerpo = lineas[:idx_cierre]
    while cuerpo and not cuerpo[-1].strip():
        cuerpo.pop()
    logger.info("respuesta: había %d línea(s) después del cierre — se suben antes", len(cola))
    return "\n".join(cuerpo + [""] + cola + [""] + lineas[idx_cierre:idx_fin + 1]).strip()


def _sin_encabezado_huerfano(texto: str) -> str:
    """Quita un encabezado en mayúsculas que se quedó sin ninguna opción debajo.

    Vista en producción (provider 36, 2026-12-16 13:08):

        LOSARTAN

           Ejemplo: quiero 2 cajas de la opción 3

    El grupo se quedó vacío al descartar sus productos y el título sobrevivió.
    """
    if not texto:
        return texto
    lineas = texto.splitlines()

    def _es_encabezado(t: str) -> bool:
        if not t or t.startswith(("$", "👉", "🛒", "✅", "ℹ️", "⚠️", "💊")) or "Ejemplo:" in t:
            return False
        palabras = [w for w in _palabras_de(t) if len(w) >= 3]
        return (
            t == t.upper()
            and 1 <= len(palabras) <= 6
            and bool(re.fullmatch(r"[A-ZÁÉÍÓÚÑ0-9 ./%+-]+", t))
        )

    fuera: set[int] = set()
    for i, ln in enumerate(lineas):
        if not _es_encabezado(ln.strip()):
            continue
        # ¿Hay alguna opción antes del siguiente encabezado o del final? (POR GRUPO: con
        # varias listas en el mensaje, mirar el texto entero no sirve.)
        tiene_opciones = False
        for j in range(i + 1, len(lineas)):
            s = lineas[j].strip()
            if _es_encabezado(s):
                break
            if "💊" in s:
                tiene_opciones = True
                break
        if not tiene_opciones:
            fuera.add(i)
    if not fuera:
        return texto
    logger.info("respuesta: %d encabezado(s) sin opciones — se quitan", len(fuera))
    quedan = [ln for i, ln in enumerate(lineas) if i not in fuera]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(quedan)).strip()


_RE_SEGMENTO_PEDIATRICO = re.compile(
    r"\b(?:pediatric\w*|pedi[aá]tric\w*|infantil\w*|bebe|beb[eé]|nino|niño|niña)\b"
)
_RE_PRESENTACION_LIQUIDA = re.compile(
    r"/\s*\d*\s*ml|\bsusp|\bjbe\b|jarabe|gotas|pediatric|pedi[aá]tric"
)


def _palabras_del_turno(runtime: Any, texto_cliente: str) -> set[str]:
    """Vocabulario de Este turno: lo que el cliente escribió, la receta, el OCR y los alias."""
    palabras: set[str] = set()
    fuentes: list[str] = [texto_cliente or ""]
    for attr in ("medicamentos_receta", "terminos_receta"):
        valor = getattr(runtime, attr, None)
        if isinstance(valor, (list, tuple)):
            fuentes.extend(str(v) for v in valor)
    for attr in ("last_ocr_term", "last_products_term", "last_term"):
        valor = getattr(runtime, attr, None)
        if isinstance(valor, str) and valor:
            fuentes.append(valor)
    alias = getattr(runtime, "alias_usado", None)
    if alias:
        fuentes.extend(str(a) for a in alias)
    for fuente in fuentes:
        # Sin viñetas: «*Genurin» no es la palabra «genurin».
        for w in _palabras_de(re.sub(r"[*#•·▪–—]+", " ", fuente)):
            palabras.add(w)
    return palabras


def _solo_lo_del_turno(texto: str, runtime: Any) -> str:
    """Ninguna opción de un medicamento que el cliente NO nombró en este turno.

    Caso real (provider 36, 2026-12-17 12:38): en un hilo largo, al preguntar por «yelco número
    24 Kx medical» el agente cotizó **MANTECA DE CACAO**, y el aviso de «no disponibles» llevaba
    frases de mensajes anteriores («PENDIENTE LLEGAN BESATAN 300 MG…»). El modelo arrastra texto
    del historial como si fuera de este turno.

    Solo actúa cuando el cliente NOMBRÓ algo (si no, una recomendación legítima no tiene por qué
    compartir palabras con el mensaje). Si al filtrar no queda ninguna opción, no se toca: es
    preferible una lista imperfecta a una respuesta vacía.
    """
    if not texto or "💊" not in texto or not runtime:
        return texto
    cliente = str(getattr(runtime, "texto_cliente", "") or "")
    permitidas = _palabras_del_turno(runtime, cliente)
    if not permitidas:
        return texto
    lineas = texto.splitlines()
    idx = [i for i, ln in enumerate(lineas) if re.match(r"^\s*💊\s*\d+\.", ln)]

    def _nucleo(linea: str) -> str:
        titulo = re.sub(r"^\s*💊\s*\d+\.\s*", "", linea)
        for w in _palabras_de(titulo):
            if len(w) >= 4 and not _es_forma_farmaceutica(w):
                return w
        return ""

    nucleos = [_nucleo(lineas[i]) for i in idx]
    # La válvula de escape es SOLO para una recomendación («algo para el dolor»): ahí no hay
    # término que comparar. Si el cliente nombró o fotografió algo, las opciones tienen que
    # corresponder a eso.
    # Sin NINGÚN término del turno no hay con qué comparar: es una recomendación.
    hay_termino = bool(
        str(getattr(runtime, "last_products_term", "") or "").strip()
        or str(getattr(runtime, "last_term", "") or "").strip()
        or str(getattr(runtime, "last_ocr_term", "") or "").strip()
        or getattr(runtime, "medicamentos_receta", None)
    )
    if getattr(runtime, "pide_recomendacion", False) or not hay_termino:
        return texto
    fuera: set[int] = set()
    opciones_fuera = 0
    for i, nucleo in zip(idx, nucleos):
        if nucleo and nucleo in permitidas:
            continue
        # CUALQUIER palabra del título sirve, no solo la primera: «VITAMINA D3 + K2 X 60 TAB»
        # tiene por núcleo «vitamina» y el cliente pidió «d3 k2», así que el guard borraba el
        # producto correcto y dejaba «No tengo D3 K2» con el D3+K2 en catálogo (provider 36,
        # 2026-12-19 21:30).
        _titulo_i = _palabras_de(re.sub(r"^\s*💊\s*\d+\.\s*", "", lineas[i]))
        if any(
            w in permitidas
            or (
                len(w) >= 4
                and any(_prefijo_comun(w, p) >= 5 for p in permitidas if len(p) >= 4)
            )
            for w in _titulo_i
            if len(w) >= 2
        ):
            continue
        # tolerancia a typo/alias: «jelco» vs «yelco»
        if nucleo and any(
            _prefijo_comun(nucleo, p) >= 4 or difflib.SequenceMatcher(None, nucleo, p).ratio() >= 0.85
            for p in permitidas
            if len(p) >= 4
        ):
            continue
        fuera.add(i)
        opciones_fuera += 1
        if i + 1 < len(lineas) and re.match(r"^\s*\$", lineas[i + 1]):
            fuera.add(i + 1)
    if not fuera:
        return texto
    # TODA la lista es de otro medicamento: se cae y se dice la verdad.
    #
    # Caso real (provider 36, Elsa Bolívar, 2026-12-17 18:33): la clienta mandó la foto de un
    # glucómetro BLOODGOOD y el agente contestó con **ALIVET FORTE FRÍO CALIENTE LIMÓN**. La
    # válvula de escape («si no coincide nada, no filtro») dejaba pasar justo eso.
    if opciones_fuera >= len(idx):
        termino = (
            str(getattr(runtime, "last_products_term", "") or "").strip()
            or str(getattr(runtime, "last_term", "") or "").strip()
        ).upper()
        aviso = _aviso_sin_el_producto(termino, runtime)
        prosa = [
            ln for i, ln in enumerate(lineas)
            if not re.match(r"^\s*💊\s*\d+\.", ln) and not re.match(r"^\s*\$", ln)
        ]
        logger.warning(
            "respuesta: ninguna de las %d opción(es) es del medicamento que el cliente pidió "
            "(%s) — se reemplaza la lista", len(idx), termino or "sin término",
        )
        cuerpo = _sin_encabezado_huerfano(
            re.sub(r"\n{3,}", "\n\n", "\n".join(prosa)).strip()
        )
        return f"{cuerpo}\n\n{aviso}".strip() if cuerpo else aviso
    quedan = [ln for i, ln in enumerate(lineas) if i not in fuera]
    n = 0
    for j, ln in enumerate(quedan):
        if re.match(r"^\s*💊\s*\d+\.", ln):
            n += 1
            quedan[j] = re.sub(r"💊\s*\d+\.", f"💊 {n}.", ln, count=1)
    logger.warning(
        "respuesta: %d opción(es) de medicamentos que el cliente no nombró en este turno — se quitan",
        opciones_fuera,
    )
    # El encabezado del grupo que se quedó sin opciones también se va («MANTECA» y nada más).
    return _sin_encabezado_huerfano(re.sub(r"\n{3,}", "\n\n", "\n".join(quedan)).strip())


def _solo_del_segmento_pedido(texto: str, runtime: Any) -> str:
    """Si el cliente pide «pediátrica», no se le ofrecen tabletas de 500 mg.

    Caso real (provider 36, 2026-12-16): «precio de la Azitromicina pediátrica» devolvía tres
    opciones —dos cajas de tabletas de 500 mg y la suspensión— cuando lo pedido es la
    suspensión. La lista no estaba mal, estaba de más.

    Pediátrico = presentación líquida (suspensión, jarabe, gotas) o título que lo diga. Si
    ninguno de los productos la tiene, la lista se queda como está: mejor mostrar tabletas
    diciendo que es lo único que hay, que negar todo.
    """
    if not texto or texto.count("💊") < 2 or not runtime:
        return texto
    cliente = _normalizar_tildes(
        str(getattr(runtime, "texto_cliente", "") or "").lower()
    )
    if not _RE_SEGMENTO_PEDIATRICO.search(cliente):
        return texto
    lineas = texto.splitlines()
    idx = [i for i, ln in enumerate(lineas) if re.match(r"^\s*💊\s*\d+\.", ln)]
    if len(idx) < 2:
        return texto
    ped = [
        i for i in idx if _RE_PRESENTACION_LIQUIDA.search(_normalizar_tildes(lineas[i].lower()))
    ]
    if not ped or len(ped) == len(idx):
        return texto
    fuera = {i for i in idx if i not in ped}
    for i in sorted(fuera):
        if i + 1 < len(lineas) and re.match(r"^\s*\$", lineas[i + 1]):
            fuera.add(i + 1)
    quedan = [ln for i, ln in enumerate(lineas) if i not in fuera]
    n = 0
    for j, ln in enumerate(quedan):
        if re.match(r"^\s*💊\s*\d+\.", ln):
            n += 1
            quedan[j] = re.sub(r"💊\s*\d+\.", f"💊 {n}.", ln, count=1)
    logger.info(
        "respuesta: pidió presentación pediátrica — se quitan %d opción(es) que no lo son",
        len(fuera) - len([i for i in fuera if i not in idx]),
    )
    return re.sub(r"\n{3,}", "\n\n", "\n".join(quedan)).strip()


def _grupos_con_el_encabezado_correcto(texto: str) -> str:
    """Cada grupo solo puede listar productos que nombren lo del ENCABEZADO.

    Caso real (provider 36, 2026-12-16 07:18): la clienta pidió «Tiamina (V- B1)» y el grupo
    TIAMINA B1 salió con tres VITAMINA B12 — «tiamina» y «vitamina» se parecen demasiado para
    el corrector, pero son fármacos distintos.

    Si los productos son de OTRO principio activo, el texto tiene que decirlo («por principio
    activo tengo:»); si no lo dice, el grupo se cae. La comparación por PREFIJO conserva los
    casos legítimos: «pregabalis» → PREGABALINA, «clorotrimazol» → CLOTRIMAZOL.
    """
    if not texto or "💊" not in texto:
        return texto
    avisa_principio = bool(
        re.search(r"principio\s+activo|por\s+equivalente|equivalente", texto, re.IGNORECASE)
    )
    lineas = texto.splitlines()
    salida: list[str] = []
    encabezado = ""
    i = 0
    quitados = 0
    while i < len(lineas):
        linea = lineas[i]
        if _RE_LINEA_PRODUCTO.match(linea):
            # «PARA NEBULIZAR» ES UN RÓTULO, NO UN FÁRMACO: los productos son «SOL. INH»
            # (bromuro de ipratropio, duovent) y este guard los quitaba por no nombrar
            # «nebulizar» (2026-12-30). Se salta SOLO ese bloque.
            _es_rotulo_nebulizar = bool(
                re.match(r"\s*para\s+nebulizar\s*$", encabezado or "", re.IGNORECASE)
            )
            # Bloque de productos consecutivos bajo el encabezado actual.
            bloque: list[str] = []
            while i < len(lineas) and (
                _RE_LINEA_PRODUCTO.match(lineas[i])
                or (lineas[i].strip().startswith("$"))
            ):
                bloque.append(lineas[i])
                i += 1
            titulos = [
                _normalizar_tildes(b.lower())
                for b in bloque
                if _RE_LINEA_PRODUCTO.match(b)
            ]
            cabeza = ""
            for tok in _palabras_de(encabezado):
                if len(tok) >= 4:
                    cabeza = tok
                    break
            # LÍNEA POR LÍNEA: en el mismo grupo puede haber una opción buena y tres de otra
            # molécula (TIAMINA B1 con SULBUTIAMINA correcta + tres VITAMINA B12).
            if cabeza and not avisa_principio:
                titulos_bloque = [(j, " ".join(_palabras_de(b)))
                                  for j, b in enumerate(bloque) if _RE_LINEA_PRODUCTO.match(b)]
                casan, otros = [], []
                for j, t in titulos_bloque:
                    if any(
                        cabeza in t or _prefijo_comun(cabeza, tok) >= 3
                        for tok in t.split()
                    ):
                        casan.append(j)
                    else:
                        otros.append((j, t))
                # Solo se recorta si los que NO casan son la MISMA otra molécula (todas sus
                # fichas comparten una palabra). Si son fármacos distintos es el respaldo de
                # una lista de varios medicamentos con un encabezado suelto, y ahí recortar
                # borra medicamentos que el cliente pidió (test_tool_loop_respaldo::a4).
                comun = None
                if otros:
                    conjuntos = [{w for w in t.split() if len(w) >= 4} for _, t in otros]
                    comun = set.intersection(*conjuntos) if conjuntos else set()
                    comun = {w for w in comun if w not in _PRESENTACION_T}
                # Al menos DOS de la misma otra molécula: una sola ficha distinta suele ser
                # el respaldo mezclado, no una sustitución (test_tool_loop_respaldo::a6).
                if len(otros) >= 2 and comun and not _es_rotulo_nebulizar:
                    logger.info(
                        "guard encabezado: '%s' quita %s (común=%s · casan=%s)",
                        encabezado.strip()[:30],
                        [t[:28] for _, t in otros][:4],
                        sorted(comun)[:3],
                        [bloque[j][:28] for j in casan][:3],
                    )
                    for j, _ in otros:
                        bloque[j] = ""
                        quitados += 1
                        if j + 1 < len(bloque) and bloque[j + 1].strip().startswith("$"):
                            bloque[j + 1] = ""
            bloque = [b for b in bloque if b != ""]
            if bloque:
                salida.extend(bloque)
            else:
                # Sin productos no hay grupo: se va también el encabezado.
                while salida and salida[-1].strip() and not _RE_LINEA_PRODUCTO.match(salida[-1]):
                    salida.pop()
            continue
        # UN AVISO NO ES UN ENCABEZADO. El grupo se imprime así:
        #     EMPAGLIFOZINA
        #     ⚠️ No tengo de 10 mg. Lo tengo en: 25 mg.
        #     💊 1. EMPAGLIFLOZINA 25MG …
        # y la línea del aviso PISABA el encabezado: `cabeza` pasaba a ser «tengo» y el guard
        # borraba los productos del grupo (provider 36, 2026-12-19 15:27: dejó sin opciones a
        # empagliflozina y tadalafilo, con las presentaciones de 25 y 20 mg disponibles).
        _limpia = linea.strip()
        if (
            _limpia
            and not _limpia.startswith(("$", "⚠️", "ℹ️", "+", "👉", "🛒", "✅"))
            and "No tengo" not in _limpia
            and "Lo tengo en" not in _limpia
            and "principio activo" not in _limpia
        ):
            encabezado = _limpia
        salida.append(linea)
        i += 1
    if not quitados:
        return texto
    logger.info(
        "respuesta: %d producto(s) fuera por no nombrar lo del encabezado", quitados
    )
    # Al quitar opciones los números quedan con huecos: se renumeran corridos, que es la
    # numeración con la que el cliente pide («quiero 2 cajas de la opción 3»).
    n = 0
    for j, linea in enumerate(salida):
        if _RE_LINEA_PRODUCTO.match(linea):
            n += 1
            salida[j] = re.sub(r"💊\s*\d+\.", f"💊 {n}.", linea, count=1)
    limpio = "\n".join(salida)
    return re.sub(r"\n{3,}", "\n\n", limpio).strip()


def _sin_productos_de_otro_farmaco(texto: str, runtime: Any) -> str:
    """Quita la lista cuando NINGÚN producto tiene la palabra que el cliente pidió.

    Caso real (provider 36, 2026-12-15): «hierro bisglicinato 65 mg por porción» respondido con
    HIERRO SACAROSA y FERGANIC HIERRO. No es el mismo producto —el bisglicinato es un quelado
    oral y la sacarosa es intravenosa—; el código lo detecta a veces, pero si el modelo busca
    primero sin el calificativo («hierro 65 mg»), esa lista ya está armada y se queda.

    Se comprueba sobre el TEXTO FINAL, así que el orden de las búsquedas deja de importar.
    """
    if not texto or "💊" not in texto or not runtime:
        return texto
    cliente = str(getattr(runtime, "texto_cliente", "") or "").strip()
    # La CONDICIÓN negativa no es parte del nombre: «losartan de 100 NO INDIA» pedía losartan
    # 100 mg sin importar de la India, y el guard lo dejó sin nada.
    cliente = re.sub(
        r"\b(?:que\s+)?(?:no|sin|menos|nada\s+de)\s+\w+", " ", cliente, flags=re.IGNORECASE
    ).strip()
    if not cliente:
        return texto
    # Solo mensajes de UN producto. En una lista, las palabras de los demás medicamentos
    # también «faltarían» y se llevarían por delante las listas buenas: el respaldo de
    # «busco losartan 50 mg y amoxicilina 500 mg» quedó vacío (lo cazó
    # test_tool_loop_respaldo::a4). Se exige: pocas palabras, sin comas, sin saltos de línea
    # y sin conjunción que una dos medicamentos.
    if not cliente or len(cliente.split()) > 8:
        return texto
    if re.search(r"[,\n;]", cliente) or re.search(r"\s(?:y|e|tambien|también)\s", cliente, re.I):
        return texto
    titulos = _normalizar_tildes(
        " ".join(ln for ln in texto.splitlines() if "💊" in ln).lower()
    )
    if not titulos.strip():
        return texto
    # SI LA PALABRA SE RESOLVIÓ POR ALIAS, NO FALTA: «yelco» → JELCO. Sin esto el guard
    # borraba la lista y la respuesta quedaba en «Sí, el Jelco 24 está disponible» sin
    # ninguna opción debajo (provider 36, 2026-12-17 12:38).
    _alias = getattr(runtime, "alias_usado", None)
    _palabras_alias: set[str] = set()
    if _alias:
        for _p in _alias:
            for _w in _normalizar_tildes(str(_p or "").lower()).split():
                if len(_w) >= 3:
                    _palabras_alias.add(_w)
    # El LABORATORIO que el cliente escribe («KX MEDICAL») tampoco: está en la ficha.
    for _p in (getattr(runtime, "last_products", None) or getattr(runtime, "productos_turno", None) or []):
        if isinstance(_p, dict):
            for _w in _normalizar_tildes(str(_p.get("laboratorio") or "").lower()).split():
                if len(_w) >= 3:
                    _palabras_alias.add(_w)
    faltan: list[str] = []
    for bruto in _normalizar_tildes(cliente.lower()).split():
        palabra = bruto.strip(".,;:?!()[]")
        if len(palabra) < 5 or re.search(r"\d", palabra):
            continue
        if (
            palabra in _PALABRAS_DE_CONSULTA
            or palabra in _MULETILLAS_T
            or palabra in _SALES_NO_DISTINTIVAS
            or palabra in _PALABRAS_DE_PROPOSITO
            or palabra in _ORIGEN_NO_PRODUCTO
            # El SEGMENTO tampoco: «azitromicina pediátrica» está en el catálogo como
            # AZITROMICINA 200MG/5ML y el agente la negaba (provider 36, 2026-12-16 16:20).
            or palabra in _ATRIBUTOS_NO_PRODUCTO
            # «No tienen NINGÚN OMEGA?»: el guard exigía que «ningún» estuviera en los
            # títulos, no lo estaba y borraba la lista del OMEGA 3,6,9 que la búsqueda SÍ
            # había encontrado (provider 36, 2026-12-29 11:51).
            or palabra in _PALABRAS_FUNCIONALES
            # La FORMA no es el nombre: «azitromicina jarabe» = AZITROMICINA 200MG/5ML.
            or _es_forma_farmaceutica(palabra)
            # Verbos de la CONSULTA («busco», «necesito», «quisiera»): no son el producto.
            or _es_palabra_del_motivo(palabra)
            or palabra in {"buscar", "busca", "buscando", "quiero", "queria", "quería"}
        ):
            continue
        if palabra in _palabras_alias:
            continue
        if palabra in titulos:
            continue
        # TOLERANCIA AL TYPO: «empaglifozina» (como lo escribió el cliente) vs
        # EMPAGLIFLOZINA. Exacto no casa y el guard borraba la lista que la búsqueda SÍ había
        # encontrado — el cliente veía «No tengo de 10 mg» sin ninguna opción (provider 36,
        # 2026-12-19 14:04).
        _titulos_tokens = set(titulos.split())
        if any(
            (len(palabra) >= 5 and _prefijo_comun(palabra, t) >= 5)
            or difflib.SequenceMatcher(None, palabra, t).ratio() >= 0.85
            for t in _titulos_tokens
            if len(t) >= 5
        ):
            continue
        faltan.append(palabra)
    if not faltan:
        return texto
    # El nombre va como lo PIDIÓ el cliente (con su calificativo), pero SIN el saludo ni las
    # muletillas: «HOLA BURNAS TARDES AZITROMICINA JARABE PPR FAVOR» no es un medicamento
    # (provider 36, 2026-12-16 16:13).
    _prop = getattr(runtime, "proposito_pedido", "") or ""
    _cli_limpio = _sin_proposito(cliente)[0] if _prop else cliente
    _cli_limpio = _termino_para_mostrar(_cli_limpio) or _cli_limpio
    termino = (
        _cli_limpio or getattr(runtime, "last_products_term", "") or cliente
    ).strip().upper()
    # Fuera la lista, los precios y el bloque de cierre: se queda la prosa útil.
    quedan = [
        ln
        for ln in texto.splitlines()
        if "💊" not in ln
        and not re.match(r"^\s*\$", ln)
        and "Para agregar al carrito" not in ln
        and "Otro medicamento" not in ln
        and "escribe LISTO" not in ln
        and "quiero X cajas" not in ln
    ]
    aviso = (
        f"⚠️ No tengo {termino}. Lo que aparece con el mismo nombre genérico no es el "
        "mismo producto, así que no te lo ofrezco."
    )
    logger.info(
        "respuesta: ninguna opción tiene %s — se quita la lista de %s",
        faltan, termino,
    )
    cuerpo = "\n".join(quedan).strip()
    return f"{aviso}\n\n{cuerpo}".strip() if cuerpo else aviso


def _un_solo_aviso_de_falta(texto: str) -> str:
    """Deja UN «no tengo» cuando la respuesta trae varios.

    Caso real (provider 36, 2026-12-15, foto de un suplemento de hierro):

        ⚠️ No tengo HIERRO BISGLICINATO 65 MG POR PORCIÓN.
        ⚠️ No tengo de 65 mg. Lo tengo en: 100 mg/5 ml.
        ⚠️ No tengo HIERRO BISGLICINATO 65 MG PORCION. De HIERRO BISGLICINATO 65 MG hay esto:
        HIERRO BISGLICINATO
        💊 1. HIERRO SACAROSA 100MG/5ML AMP …

    Tres negativas seguidas de lo mismo, cada una de una capa distinta (nombre, dosis,
    variante). Se queda la MÁS INFORMATIVA (la más larga) y las demás se van; si alguna trae
    el detalle «Lo tengo en: …» y la elegida no, ese detalle se conserva.
    """
    if not texto:
        return texto
    # Varios avisos pueden venir en la MISMA línea («⚠️ No tengo de 65 mg. ⚠️ No tengo
    # HIERRO BISGLICINATO 65 MG.»): se reducen también.
    # SOLO dentro de la MISMA línea. Antes se partía el texto ENTERO por cada ⚠️ y se
    # fusionaban avisos de medicamentos distintos: en una receta de cinco, los de MACRODANTINA
    # y TAMSULOM se juntaban en uno y quedaba «TAMSULOM. Lo tengo en: 0.» además de perder los
    # encabezados (provider 36, 2026-12-17 17:44).
    _lineas_previas = texto.splitlines()
    _rehechas: list[str] = []
    _fusionadas = 0
    for _ln in _lineas_previas:
        _trozos_ln = re.split(r"\s*(?=⚠️|⚠)", _ln)
        _avisos_ln = [t for t in _trozos_ln if _RE_AVISO_FALTA.match(t.strip())]
        if len(_avisos_ln) >= 2:
            _elegido = max((t.strip() for t in _avisos_ln), key=len)
            _det = ""
            for a in _avisos_ln:
                m = re.search(r"Lo tengo en:[^.]*\.", a)
                if m and m.group(0) not in _elegido:
                    _det = m.group(0).strip()
                    break
            if _det and _det not in _elegido:
                _elegido = (
                    f"{_elegido} {_det}" if _elegido.rstrip().endswith(":")
                    else f"{_elegido.rstrip('.')}. {_det}"
                )
            _rehechas.append(_elegido)
            _fusionadas += 1
        else:
            _rehechas.append(_ln)
    if _fusionadas:
        logger.info("respuesta: %d línea(s) con varios «no tengo» se reducen a uno", _fusionadas)
        texto = "\n".join(_rehechas)
    _trozos = re.split(r"\s*(?=⚠️|⚠)", texto)
    _avisos_linea = [t for t in _trozos if _RE_AVISO_FALTA.match(t.strip())]
    if False:
        elegido = max((t.strip() for t in _avisos_linea), key=len)
        # El «Lo tengo en: …» de un aviso descartado no se pierde.
        _detalle = ""
        for a in _avisos_linea:
            m = re.search(r"Lo tengo en:[^.]*\.", a)
            if m and m.group(0) not in elegido:
                _detalle = m.group(0).strip()
                break
        if _detalle and _detalle not in elegido:
            elegido = (
                f"{elegido} {_detalle}" if elegido.rstrip().endswith(":")
                else f"{elegido.rstrip('.')}. {_detalle}"
            )
        resto = [t for t in _trozos if t.strip() and t not in _avisos_linea]
        logger.info(
            "respuesta: %d avisos de «no tengo» en la misma línea se reducen a uno",
            len(_avisos_linea),
        )
        texto = "\n\n".join([elegido] + [r.strip() for r in resto])
    lineas = texto.splitlines()
    # SOLO avisos CONTIGUOS: si están separados por el encabezado o la lista de otro
    # medicamento, son de otro grupo y fusionarlos le pone a un medicamento el aviso de otro
    # («MACRODANTINA ⚠️ No tengo de 0.4 mg…», que era de TAMSULOM).
    idx: list[int] = []
    for i, ln in enumerate(lineas):
        if not _RE_AVISO_FALTA.match(ln.strip()):
            continue
        # Se admite una línea en blanco entre avisos (el caso del hierro venía así), pero no
        # un encabezado ni una lista: eso ya es otro medicamento.
        if idx and any(ln.strip() for ln in lineas[idx[-1] + 1:i]):
            break
        idx.append(i)
    if len(idx) < 2:
        return texto
    avisos = [lineas[i].strip() for i in idx]
    # La más informativa: la que más dice (nombre + dosis > solo dosis).
    elegido = max(avisos, key=len)
    detalle = ""
    for a in avisos:
        m = re.search(r"Lo tengo en:[^.]*\.", a)
        if m and m.group(0) not in elegido:
            detalle = m.group(0).strip()
            break
    if detalle and detalle not in elegido:
        # «…hay esto:» ya lleva dos puntos: no se le pega un punto detrás.
        elegido = (
            f"{elegido} {detalle}" if elegido.rstrip().endswith(":")
            else f"{elegido.rstrip('.')}. {detalle}"
        )
    nuevo: list[str] = []
    puesto = False
    for i, ln in enumerate(lineas):
        if i in idx:
            if not puesto:
                nuevo.append(elegido)
                puesto = True
            continue
        nuevo.append(ln)
    logger.info(
        "respuesta: %d avisos de «no tengo» se reducen a uno", len(idx)
    )
    limpio = "\n".join(nuevo)
    return re.sub(r"\n{3,}", "\n\n", limpio).strip()


def _saludo_al_principio(texto: str) -> str:
    """Sube el saludo a la primera línea.

    Caso real (provider 36, 2026-12-14): la respuesta salió así —
        ⚠️ No tengo de 0.035 mg. Lo tengo en: 2 mg.
        ⚠️ No tengo ACETATO DE CIPROTERONA 0.035 MG. De CIPROTERONA tengo:
        Buenas tardes, Gabriel 👋 Busqué la marca Ci Farma y no la manejo…
    El saludo en medio de la respuesta, después de dos negativas, se lee como si fueran dos
    mensajes distintos. Un humano saluda primero.
    """
    if not texto:
        return texto
    lineas = texto.splitlines()
    idx = None
    for i, ln in enumerate(lineas[:6]):
        if i == 0:
            continue  # ya está arriba
        if ln.strip() and _RE_SALUDO_LINEA.match(ln.strip()):
            idx = i
            break
    if idx is None:
        return texto
    saludo = lineas.pop(idx).strip()
    logger.info("respuesta: el saludo estaba en medio — se sube al principio")
    # Se coloca antes del primer aviso, dejando una línea en blanco de separación.
    return (saludo + "\n\n" + "\n".join(lineas).lstrip()).strip()


def _con_aviso_de_equivalencias(texto: str, runtime: Any) -> str:
    """Añade «de X el catálogo tiene N presentaciones; te muestro M».

    El cliente pidió cinco medicamentos y vio UNA sola opción de hidroclorotiazida sin saber
    si era todo lo que hay (provider 36, 2026-12-12). Los avisos se acumulan por turno en
    `runtime.avisos_equivalencias` y aquí se pegan ANTES del bloque de cierre
    («👉 Para agregar…»), que es donde el cliente sigue leyendo.
    """
    avisos = [a for a in (getattr(runtime, "avisos_equivalencias", None) or []) if a]
    if not texto or not avisos:
        return texto
    # EN UNA CONSULTA DE VARIOS MEDICAMENTOS, LA NOTA SOBRA.
    #
    # «ℹ️ De X el catálogo tiene N presentaciones» es útil cuando el cliente pregunta por UN
    # medicamento; en una lista de seis enreda y alarga (Blanca Obando, provider 36,
    # 2026-12-13: «no debe indicar mostrar más presentaciones, enreda más la consulta»).
    if texto.count("💊") >= 2:
        logger.info("aviso de presentaciones: la respuesta es multi-medicamento — no se añade")
        return texto
    # La misma nota llega dos veces si el turno buscó «CITRATO DE MAGNESIO 500 MG» y
    # «CITRATO MAGNESIO 500MG»: se compara sin dosis ni tildes.
    _vistos: set[str] = set()
    _unicos: list[str] = []
    for a in avisos:
        _clave_n = _normalizar_tildes(
            re.sub(r"[\d.,]+\s*(?:mg|mgs|g|gr|ml|mcg|ui|%)", "", a.lower())
        )
        # «CITRATO DE MAGNESIO» y «CITRATO MAGNESIO» son la misma nota.
        _clave_n = re.sub(r"\b(?:de|del|la|el|los|las)\b", " ", _clave_n)
        _clave_n = re.sub(r"\s+", " ", _clave_n).strip()
        if _clave_n in _vistos:
            continue
        _vistos.add(_clave_n)
        _unicos.append(a)
    avisos = _unicos
    nuevos = []
    for a in avisos:
        # el nombre del fármaco, para no repetir un aviso que ya está en el texto
        clave = a.split(" el catálogo tiene")[0].replace("ℹ️ De ", "").strip()
        if clave and clave.lower() in texto.lower() and "presentaciones" in texto.lower():
            continue
        if a in texto:
            continue
        nuevos.append(a)
    if not nuevos:
        return texto
    bloque = "\n".join(nuevos)
    marca = "👉 Para agregar al carrito"
    if marca in texto:
        antes, _, despues = texto.partition(marca)
        return f"{antes.rstrip()}\n\n{bloque}\n\n{marca}{despues}"
    return f"{texto.rstrip()}\n\n{bloque}"


def _con_confirmacion_carrito(texto: str, runtime: Any) -> str:
    """Antepone lo que el backstop agregó al carrito si la respuesta no lo dice.

    El cliente pidió DOS cosas ("precio de la macrodantina" + "quiero la opción 9") y la
    respuesta solo traía la lista de precios: el producto se agregó en silencio.
    """
    confs = list(getattr(runtime, "cart_confirmaciones", None) or [])
    if not confs:
        return texto
    # OJO con la guarda: el cierre canónico dice "👉 Para agregar al carrito…", así que
    # buscar 'carrito' + 'agreg' daba positivo SIEMPRE y la confirmación nunca se ponía.
    # OJO también con el ✅ suelto: el cierre canónico dice "✅ Cuando termines, escribe
    # LISTO…", así que un ✅ cualquiera tampoco vale como confirmación.
    if re.search(
        r"(?i)(?:✅\s*(?:agregad|listo,?\s*agreg)|he\s+agregado|agregu[eé]\s+al|"
        r"agregad[oa]s?\s+(?:al?\s+)?(?:carrito|pedido)|"
        r"(?:carrito|pedido)\s+(?:actualizado|con))",
        texto or "",
    ):
        return texto
    if len(confs) == 1:
        cabecera = "✅ Agregado al carrito: " + confs[0].lstrip("• ")
    else:
        cabecera = "✅ Agregado al carrito:\n" + "\n".join(confs)
    logger.info("confirmación de carrito antepuesta (%d)", len(confs))
    return cabecera + "\n\n" + (texto or "")


def _titulo_sin_dosis_negada(texto: str) -> str:
    """Encabezado sin la forma negada, sin la dosis negada y sin números que no existen."""
    return _titulo_sin_numero_ausente(
        _titulo_sin_forma_negada(_titulo_sin_dosis_negada_base(texto))
    )


# «No tengo ACIDO FOLICO en jarabe» / «No tengo de 5 mg. Lo tengo en: …»
_RE_AVISO_FORMA_NEGADA = re.compile(
    r"no tengo[^\n]*?\ben\s+(jarabe|gotas|suspensi[oó]n|crema|óvulos|ovulos|supositorios|"
    r"inyectable|tabletas|comprimidos|c[aá]psulas|ampollas|jbe|soluc[ií]on|gel|pomada|"
    r"polvo|sobres?|parches?)\b",
    re.IGNORECASE,
)


def _titulo_sin_forma_negada(texto: str) -> str:
    """Quita del encabezado la FORMA que el mensaje acaba de negar.

    Caso real (provider 36, 2026-12-13):
        ACIDO FOLICO JARABE
        ⚠️ No tengo ACIDO FOLICO en jarabe. Lo tengo en: inyectable, tabletas.
        💊 1. ACIDO FOLICO 5MG X30 TAB PLUSANDEX
    El título anunciaba un jarabe que la lista no tiene; lo coherente es «ACIDO FOLICO».
    """
    if not texto:
        return texto
    avisos = {m.group(1).lower() for m in _RE_AVISO_FORMA_NEGADA.finditer(texto)}
    if not avisos:
        return texto
    lineas = texto.splitlines()
    for i, ln in enumerate(lineas):
        s = ln.strip()
        if not s or _RE_LINEA_DE_LISTA.search(s) or "no tengo" in s.lower():
            continue
        # SOLO ENCABEZADOS. El aviso y la prosa del modelo pueden nombrar la forma («En gotas
        # no lo manejo…») y quitarle la palabra dejaba la frase coja: «En  no lo manejo».
        # Un encabezado es corto y va en mayúsculas.
        letras = [c for c in s if c.isalpha()]
        if len(s) > 60 or not letras or sum(c.isupper() for c in letras) / len(letras) < 0.8:
            continue
        palabras = {
            _normalizar_tildes(p.lower())
            for p in re.findall(r"[A-Za-zÁÉÍÓÚÑáéíóúñ]+", s)
        }
        # `_normalizar_tildes` NO baja a minúsculas: se normaliza el aviso también.
        if not any(_normalizar_tildes(a.lower()) in palabras for a in avisos):
            continue
        for forma in avisos:
            s = re.sub(rf"\b{re.escape(forma)}\b", "", s, flags=re.IGNORECASE)
        nuevo = re.sub(r"\s{2,}", " ", s).strip(" -–,:.*")
        if nuevo and nuevo != ln.strip():
            logger.info("título sin forma negada: %r → %r", ln.strip()[:36], nuevo[:36])
            lineas[i] = nuevo
        return "\n".join(lineas)
    return texto


def _titulo_sin_dosis_negada_base(texto: str) -> str:
    """Quita del ENCABEZADO la concentración que el propio mensaje acaba de negar.

    El aviso y el título pueden venir de caminos distintos (tool → backstop, o el LLM
    copiando el formato), así que la corrección se hace sobre el TEXTO FINAL: si el mensaje
    dice "No tengo de 20 mg" y su primera línea de encabezado es "RIVAROXABAN 20 MG", se
    queda en "RIVAROXABAN".

    Caso real (provider 32, 2026-10-29, foto del RIVAROXABAN 20 mg DISTRILAB):
        RIVAROXABAN 20 MG
        ⚠️ No tengo de 20 mg. Lo tengo en: 15 mg.
    """
    m = _RE_AVISO_DOSIS_NEGADA.search(texto or "")
    if not m:
        # CASO 2: sin aviso previo, pero el encabezado lleva una concentración que NINGÚN
        # producto de la lista tiene. Caso real (provider 32, 2026-10-29): el LLM tituló
        # "RIVAROXABAN 20 MG" sobre dos presentaciones de 15 mg, sin avisar de nada.
        lineas_txt = (texto or "").splitlines()
        # El texto de los PRODUCTOS son las líneas de la lista (💊 / precio). Todo lo demás
        # es encabezado o prosa.
        productos = " ".join(
            ln for ln in lineas_txt if _RE_LINEA_DE_LISTA.search(ln.strip())
        ).lower().replace(" ", "")
        if not productos:
            return texto
        for i, ln in enumerate(lineas_txt):
            s = ln.strip()
            if not s or _RE_LINEA_DE_LISTA.search(s):
                continue
            dosis_enc = _RE_DOSIS_ENVASE.findall(s)
            if not dosis_enc:
                continue  # esta línea no lleva concentración: es prosa
            for num, unidad in dosis_enc:
                num_n = num.replace(",", ".")
                clave = f"{num_n}{unidad.lower()}"
                if clave not in productos:
                    logger.info(
                        "título sin dosis inexistente: quito %s %s de %r",
                        num, unidad, s[:40],
                    )
                    lineas_txt[i] = _RE_DOSIS_ENVASE.sub("", s).strip(" -–,:.*")
                    return "\n".join(lineas_txt)
            return texto  # la primera línea con dosis SÍ existe en la lista
        return texto
    dosis = m.group(1).strip()
    num = (re.match(r"[\d.,]+", dosis) or re.match(r"", dosis)).group(0)
    if not num:
        return texto
    # CON unidad («20 MG») o SIN ella («EUTIROX 100»): el cliente escribe la dosis sin unidad y
    # el encabezado se quedaba con ella, contradiciendo al aviso que la niega. Caso real:
    #     EUTIROX 100
    #     ⚠️ No tengo de 100 mcg. Lo tengo en: 50 mcg, 75 mcg, 125 mcg, 150 mcg.   (2026-12-21)
    patron = re.compile(
        rf"\s*\b{re.escape(num)}\s*(?:mg|mcg|g|ml|ui)?\b", re.IGNORECASE
    )
    lineas = texto.splitlines()
    for i, ln in enumerate(lineas):
        s = ln.strip()
        if not s or _RE_LINEA_DE_LISTA.search(s):
            continue
        if patron.search(s):
            _nuevo = patron.sub("", s).strip(" -–,:.")
            if not _nuevo or len(_nuevo.strip(" -–,:.")) < 3:
                continue  # quitar la cifra dejaría el encabezado vacío
            lineas[i] = _nuevo
            logger.info(
                "título sin la dosis negada: %r → %r", s[:40], lineas[i][:40]
            )
            break
    return "\n".join(lineas)


def _quitar_repeticiones(texto: str, user_text: str, history: list[Any]) -> str:
    """No repetir lo que ya se dijo y no colar la dirección cuando no la pidieron."""
    if not texto:
        return texto
    previo = _texto_del_bot(history)
    cliente = _texto_cliente_sin_marcadores(user_text) or user_text or ""

    # 1) La MISMA pregunta de siempre (nombre de la caja / otra presentación).
    if _RE_PIDE_NOMBRE_CAJA.search(texto) and _RE_PIDE_NOMBRE_CAJA.search(previo):
        logger.info("anti-repetición: quito la pregunta del nombre de la caja (ya se hizo)")
        texto = _quitar_frases(texto, _RE_PIDE_NOMBRE_CAJA)

    # 2) Dirección/horario cuando NO los pidieron y ya se dieron antes.
    if (
        _RE_DIRECCION_HORARIO.search(texto)
        and not _RE_CLIENTE_UBICACION.search(cliente)
        and _RE_DIRECCION_HORARIO.search(previo)
    ):
        logger.info("anti-repetición: quito la dirección/horario (ya se dio y no la pidieron)")
        texto = _quitar_frases(texto, _RE_DIRECCION_HORARIO)

    if _RE_PIDE_NOMBRE_CAJA.search(texto) or _RE_DIRECCION_HORARIO.search(texto):
        texto = texto.strip()
    if texto and re.search(r"[A-Za-zÁÉÍÓÚÑáéíóúñ]{3,}", texto):
        return texto
    # Se quedó vacío: se responde a lo que SÍ preguntó, sin muletillas.
    if _RE_CLIENTE_TELEFONO.search(cliente):
        return FALLBACK_TELEFONO
    return FALLBACK_PENDIENTE


# ── «NO ES EL MEDICAMENTO QUE PEDISTE» ─────────────────────────────────────────────
# Caso real (provider 32, 2026-10-28 20:59): el cliente pidió ESPIRAMICINA, el buscador no
# devolvió nada y el modelo "asumió" ESPIRONOLACTONA y cotizó diez presentaciones del diurético
# como si fuera el antibiótico. Dos fármacos distintos: eso no es un typo, es una dispensación
# equivocada.
#
# El umbral se compara sobre el NÚCLEO del término (la primera palabra significativa) con la
# misma medida que `tools._UMBRAL_NUCLEO_MISMO_FARMACO`: por encima de 0.75 se considera el
# mismo fármaco escrito de otra forma ('atamle'→'atamel', 'omeprasol'→'omeprazol').
def _el_termino_de_la_capa_respeta_al_cliente(
    texto_cliente: str, termino_capa: str | None
) -> str | None:
    """El término que propone la capa de comprensión, salvo que se haya inventado otra cosa.

    Caso real (provider 04, 2026-12-11 18:53). La clienta escribió un mensaje largo diciendo
    que se había llevado el medicamento equivocado (Cortynase) y que **lo que necesita es
    Fexofenadina**. La capa devolvió `termino='allegra'` con confianza 0.85 y motivo «Allegra
    es marca de la fexofenadina que pide» — un principio activo DEGRADADO a marca. El agente
    buscó «allegra», no lo encontró y contestó «De allegra no tengo en el catálogo», sobre un
    producto que la clienta no había nombrado y con la fexofenadina disponible.

    Regla: la capa puede CORREGIR la escritura («omeprasol» → «omeprazol») o traducir un
    nombre coloquial a su principio (lo sabe `_SINONIMOS_PRODUCTO`), pero no puede sustituir
    una palabra del cliente por otra que no aparece en su mensaje. Si lo hace y el cliente
    nombró un fármaco plausible, manda el del cliente.
    """
    if not termino_capa:
        return termino_capa
    texto = (texto_cliente or "").strip()
    if not texto:
        return termino_capa
    capa_n = _normalizar_tildes(termino_capa.lower()).strip()
    texto_n = _normalizar_tildes(texto.lower())
    # 1) aparece tal cual en el mensaje → es palabra del cliente (o su corrección)
    if capa_n and capa_n in texto_n:
        return termino_capa
    # 2) alguna palabra del mensaje se parece mucho → corrección de escritura
    palabras = re.findall(r"[a-zñ0-9]+", texto_n)
    for w in palabras:
        if len(w) < 4:
            continue
        if difflib.SequenceMatcher(None, capa_n.split()[0], w).ratio() >= 0.8:
            return termino_capa
    # 3) el cliente usó un nombre coloquial que el vocabulario traduce (píldora del día
    #    después → levonorgestrel): la traducción de la capa es legítima.
    try:
        if _sinonimo_en_texto(texto):
            return termino_capa
    except Exception:  # noqa: BLE001
        pass
    # 4) el cliente nombró un fármaco plausible → manda el suyo
    propio = _extraer_termino_medicamento(_sin_motivo(texto)) or ""
    if not (propio and _termino_es_medicamento_plausible(propio)):
        # En un mensaje LARGO `_extraer_termino_medicamento` devuelve la frase entera, que no
        # es plausible. Se busca el último token que parezca fármaco: lo que el cliente pide
        # suele quedar al final («… lo que realmente necesito es Fexofenadina»).
        propio = ""
        for w in reversed(re.findall(r"[a-zñ][a-zñ0-9]{4,}", texto_n)):
            if (
                w in _MULETILLAS_CONVERSACION
                or w in _PALABRAS_FUNCIONALES
                or w in _PRESENTACION
                or w in _ATRIBUTOS_NO_PRODUCTO
                or w in _NO_PRODUCTO_COMUN
            ):
                continue
            if _termino_es_medicamento_plausible(w):
                propio = w
                break
    if propio and _termino_es_medicamento_plausible(propio):
        logger.warning(
            "capa de comprensión: propuso %r, que no está en el mensaje; manda el término "
            "del cliente %r",
            termino_capa, propio,
        )
        return propio
    return termino_capa


def _vino_de_un_sinonimo(cliente: str, runtime: Any) -> bool:
    """¿El término que escribió el cliente es uno que ESTE turno tradujo?

    `busqueda_por_sinonimo` solo describe la ÚLTIMA búsqueda; con dos búsquedas en el turno
    se apaga y el guard negaba el producto recién encontrado. El mapa de traducciones del
    turno es lo que hay que consultar.
    """
    c = _normalizar_tildes((cliente or "").lower()).strip()
    if not c:
        return False
    for origen in (getattr(runtime, "sinonimos_usados", None) or {}):
        o = _normalizar_tildes(str(origen).lower()).strip()
        if not o:
            continue
        if c == o or c in o or o in c:
            return True
        if difflib.SequenceMatcher(None, c, o).ratio() >= 0.75:
            return True
    return False


def _farmaco_distinto(user_text: str, runtime: Any) -> str | None:
    """El término del cliente si lo que se cotizó es OTRO fármaco. None si todo cuadra."""
    if getattr(runtime, "busqueda_por_principio", False):
        return None  # marca → principio activo: cambio legítimo
    if getattr(runtime, "busqueda_por_sinonimo", False):
        # "tapabocas" → "mascarilla": el cliente y el catálogo llaman distinto a lo
        # mismo. Sin esto, el guard negaba el producto ("No tengo TAPABOCAS") justo
        # después de haberlo encontrado por su otro nombre.
        return None
    # ── SIN BÚSQUEDA EN ESTE TURNO NO HAY NADA QUE CORREGIR ──────────────────────────
    #
    # `last_term` y `last_products` pueden venir del TURNO ANTERIOR. Caso real (provider 36,
    # 2026-12-12 19:26): el cliente pidió seis medicamentos (el último cotizado fue EQUALIV) y
    # después escribió «Amlodipina 5mg»; el guard comparó 'amlodipina' con 'equaliv'
    # (similitud 0.35) y respondió «⚠️ No tengo AMLODIPINA 5MG. No te ofrezco otro medicamento
    # parecido…» sin haber buscado amlodipina siquiera.
    # (Por defecto True: los dobles de prueba del guard simulan un turno que YA cotizó. El
    # `ToolRuntime` real lo pone en False y lo enciende en la primera búsqueda del turno.)
    if not getattr(runtime, "busqueda_en_turno", True):
        return None
    # ── SI SU PROPIO TÉRMINO SE BUSCÓ Y TRAJO PRODUCTOS, NO HAY NADA QUE CORREGIR ─────
    #
    # Con varios medicamentos en el turno, `last_term` es el ÚLTIMO buscado (aquí 'equaliv') y
    # comparar contra él disparaba el «no tengo AMLODIPINA» aunque amlodipina se hubiera
    # buscado y tuviera resultados. El guard es para el caso de que se cotizara OTRA COSA; si
    # lo que el cliente pidió está en el cache del turno con productos, está atendido.
    _clave_cliente = _clave_busqueda(
        _extraer_termino_medicamento(
            _texto_cliente_sin_marcadores(user_text) or user_text or ""
        )
        or ""
    )
    _previas = getattr(runtime, "busquedas_previas", None) or {}
    if _clave_cliente and _clave_cliente in _previas and (_previas[_clave_cliente][0] or []):
        logger.info(
            "otro fármaco: '%s' se buscó en este turno y trajo %d producto(s) — no se niega",
            _clave_cliente, len(_previas[_clave_cliente][0]),
        )
        return None
    term_buscado = str(getattr(runtime, "last_term", "") or "").strip()
    if not term_buscado or not getattr(runtime, "last_products", None):
        return None  # sin productos cotizados no hay nada que corregir
    cliente = _extraer_termino_medicamento(
        _texto_cliente_sin_marcadores(user_text) or user_text or ""
    )
    if not cliente or not _termino_es_medicamento_plausible(cliente):
        return None
    if _vino_de_un_sinonimo(cliente, runtime):
        # «pastillas del después» → «levonorgestrel»: lo cotizado ES lo que pidió, con el
        # nombre del catálogo. Negarlo sería corregir la propia traducción del agente.
        return None
    if not re.search(r"[a-záéíóúñ]", cliente):
        # Una lista de números es una SELECCIÓN de opciones, no un fármaco.
        return None
    if _es_solo_dosis(cliente):
        # «de 5mg» NO es otro fármaco: es la dosis que el agente acaba de preguntar, y refina
        # el término anterior (`last_term`). Antes se contestaba «⚠️ No tengo 5MG. No te
        # ofrezco otro medicamento parecido…» justo después de haber mostrado la PREDNISONA
        # (provider 36, 2026-12-12 09:57).
        return None
    if _es_solo_saludo(cliente) or _es_solo_saludo(cliente.split()[0]):
        return None  # 'gracias muy amable' no es un fármaco
    # ── EL MISMO FÁRMACO CON OTRA DOSIS NO ES «OTRO FÁRMACO» ──────────────────────────
    #
    # «Amlodipina 5mg» después de haber cotizado AMLODIPINA 10 MG recibía
    #     «⚠️ No tengo AMLODIPINA 5MG. No te ofrezco otro medicamento parecido para no
    #      confundirte: son cosas distintas.»
    # cuando lo correcto es «no tengo de 5 mg; lo tengo en 10 mg» — el mismo fármaco, otra
    # concentración (provider 36, 2026-12-12 13:38 y 18:47). Se comparan los términos SIN la
    # dosis: si el nombre coincide, la diferencia es la concentración y la dice el aviso de
    # dosis, no este guard.
    _cliente_sin_dosis = re.sub(
        r"\b\d+(?:[.,]\d+)?\s*(?:mg|mgs|gr|g|ml|mcg|ui|%)\b", " ", cliente.lower()
    ).strip()
    _buscado_sin_dosis = re.sub(
        r"\b\d+(?:[.,]\d+)?\s*(?:mg|mgs|gr|g|ml|mcg|ui|%)\b", " ", term_buscado.lower()
    ).strip()
    if _cliente_sin_dosis and _buscado_sin_dosis:
        _sim = difflib.SequenceMatcher(
            None,
            _normalizar_tildes(_cliente_sin_dosis),
            _normalizar_tildes(_buscado_sin_dosis),
        ).ratio()
        if _sim >= 0.85:
            logger.info(
                "otro fármaco: '%s' es el MISMO fármaco que '%s' con otra dosis (%.2f) — "
                "no se niega", cliente, term_buscado, _sim,
            )
            return None
    # ── EL PRODUCTO PEDIDO ESTÁ EN LO COTIZADO: NO ES "OTRO FÁRMACO" ──
    #
    # Este guard comparaba el término del cliente con `last_term` (la última búsqueda)
    # y, si no se parecían, contestaba "⚠️ No tengo X". Pero `last_term` puede quedar
    # apuntando a OTRA búsqueda del mismo turno —la que devuelve cero resultados NO lo
    # limpia a propósito, para el backstop de refinamiento— y entonces el aviso salía
    # sobre un producto que SÍ estaba cotizado delante del cliente.
    #
    # Caso real (provider 04, 2026-11-19 18:20): el cliente escribió "Tapabocas" (no hay
    # en el catálogo) y después "Mascarilla", con DOS mascarillas devueltas. La respuesta
    # fue "⚠️ No tengo MASCARILLA. No te ofrezco otro medicamento parecido…" teniéndolas
    # ahí mismo. La comprobación de fondo no depende del orden de las búsquedas: si la
    # palabra que pidió el cliente aparece en los títulos cotizados, hay producto.
    # Se comparan las PALABRAS CON CONTENIDO, y basta con que UNA pareja se parezca: antes
    # se miraba solo la primera palabra, así que 'venta aceite oregano' (el cliente dijo
    # "tienen a la venta…") contra 'aceite oregano' daba 'venta' vs 'aceite' y el guard
    # concluía que era OTRO fármaco cuando era el mismo producto.
    _FUNC_COMP = set(_FILLER) | set(_VIAS_ADMINISTRACION) | set(_CATEGORIAS_TERAPEUTICAS)
    cli_palabras = [
        w for w in re.findall(r"[a-záéíóúüñ0-9]+", cliente.lower())
        if len(w) >= 3 and w not in _FUNC_COMP
    ] or (cliente.split() or [""])
    # Si alguna palabra con contenido que dijo el cliente está en los títulos que se
    # cotizaron, el producto ES el que pidió: no hay nada que corregir.
    _titulos = " ".join(
        _normalizar_tildes(str(p.get("nombre") or p.get("producto") or "").lower())
        for p in (runtime.last_products or [])
    )
    if _titulos and any(
        re.search(rf"(?<![a-z0-9]){re.escape(w)}(?![a-z0-9])", _titulos)
        for w in cli_palabras
    ):
        return None
    bus_palabras = [
        w for w in re.findall(r"[a-záéíóúüñ0-9]+", term_buscado.lower())
        if len(w) >= 3 and w not in _FUNC_COMP
    ] or (term_buscado.split() or [""])
    ratio = max(
        (
            difflib.SequenceMatcher(None, a, b).ratio()
            for a in cli_palabras
            for b in bus_palabras
        ),
        default=0.0,
    )
    if ratio >= 0.75:
        return None
    logger.info(
        "otro fármaco: el cliente pidió '%s' y se cotizó '%s' (similitud %.2f) — se corrige",
        cliente, term_buscado, ratio,
    )
    return cliente


def _respuesta_no_es_ese_farmaco(cliente: str) -> str:
    return (
        f"⚠️ No tengo {cliente.upper()}. No te ofrezco otro medicamento parecido para no "
        "confundirte: son cosas distintas.\n"
        "¿Me confirmas el nombre tal como viene en la caja, o te paso con un auxiliar?"
    )



# ── NADA DE LIMITACIONES INVENTADAS CON EL CARRITO ──────────────────────────────────
#
# Provider 36, 2026-12-12. El cliente pidió una caja del Omega 3 y la respuesta fue:
#
#     «El Omega 3,6,9 te lo dejo anotado en el pedido para que el equipo lo sume al
#      procesarlo, porque desde aquí no me deja cargarlo al carrito.»
#
# No hay ninguna limitación: `agregar_al_carrito` funciona y el producto estaba en la
# lista que el cliente acababa de ver. El modelo se inventó un impedimento y, peor, una
# promesa que nadie va a cumplir («el equipo lo suma»). Un pedido que dice tener algo que
# el carrito no tiene es un pedido roto.
#
# La regla es la que pidió el dueño: si de verdad no se pudo agregar, se dice TAL CUAL.
_RE_LIMITACION_INVENTADA = re.compile(
    r"(desde aqu[ií] no (?:me )?(?:deja|dejan|permite|permiten|puedo)"
    r"|no (?:me )?(?:deja|dejan|permite|permiten) (?:cargarl[oa]|agregarl[oa]|sumarl[oa]|meterl[oa])"
    r"|no puedo (?:cargarl[oa]|agregarl[oa]|sumarl[oa]|meterl[oa])"
    r"|te lo(?:s)? dejo anotad[oa]s?"
    r"|(?:lo|los|la|las) (?:dejo|dejamos) anotad[oa]s?"
    r"|queda(?:n)? anotad[oa]s?"
    r"|el equipo (?:lo|los|la|las) (?:suma|sumar[áa]|agrega|agregar[áa])"
    r"|(?:lo|los|la|las) (?:sume|sumen|agregue|agreguen) al procesar"
    r"|para que el equipo (?:lo|los|la|las) (?:sume|agregue))",
    re.IGNORECASE,
)
_AVISO_CARRITO_HONESTO = "⚠️ No pude agregarlo al pedido."


def _carrito_sin_limitaciones_inventadas(texto: str, runtime: Any) -> str:
    """Cambia la excusa inventada por la verdad: no se pudo agregar, ¿me confirmas la opción?

    Solo actúa si el texto afirma una limitación del carrito o promete que «el equipo lo
    suma»; el resto de la respuesta se conserva.
    """
    if not texto:
        return texto
    coincidencia = _RE_LIMITACION_INVENTADA.search(texto)
    if coincidencia is None:
        return texto
    # SOLO si el texto habla del carrito/pedido. Si la respuesta dice «no lo tengo, puedo
    # dejar el encargo al equipo», cambiar esa frase por «no pude agregarlo al pedido» es
    # inventar una acción que el cliente no pidió (provider 36, hierro bisglicinato,
    # 2026-12-15).
    if not re.search(r"\b(?:carrito|pedido|agreg\w*|sumar\w*)\b", texto, re.IGNORECASE):
        return texto
    tiene_opciones = bool(getattr(runtime, "last_options", None))
    logger.warning(
        "carrito: el modelo inventó una limitación («%s») — se dice tal cual",
        coincidencia.group(0),
    )
    # Se descarta la FRASE ENTERA que contiene la excusa: recortar solo lo que casa con la
    # expresión deja colgando «...en el pedido al procesarlo, porque cargarlo al carrito».
    frases = re.split(r"(?<=[.!?])\s+", texto)
    cuerpo = " ".join(
        f.strip() for f in frases if f.strip() and not _RE_LIMITACION_INVENTADA.search(f)
    ).strip()
    # Si la respuesta final no lleva NINGUNA lista, no se puede pedir «el número de la
    # opción»: no hay números que mirar.
    aviso = _AVISO_CARRITO_HONESTO + (
        " ¿Me confirmas la opción? (responde el número de la lista)"
        if tiene_opciones
        else " ¿Me confirmas cuál es el producto?"
    )
    return f"{cuerpo}\n\n{aviso}".strip() if cuerpo else aviso


def _quitar_repregunta_tras_cierre(texto: str, ultimo_del_lead: str | None) -> str:
    """Quita la repregunta si el lead acaba de agradecer o despedirse.

    Se CORTA DESDE EL INICIO DE LA PREGUNTA hasta el final, no se borra la frase que
    matchea. Borrar solo el fragmento rompía la cortesía que lo precedía —
    "¡De nada! Si necesitas algo más, no dudes en preguntar. ¿Quieres que busque…?"
    quedaba como "¡De nada! Simás, no dudes en preguntar.alguno de los
    medicamentos…?", que es peor que la repregunta original.

    El corte es por ORACIÓN, no por palabra, porque la cortesía y la pregunta suelen
    vivir en la MISMA oración: "De nada 😊 ¿Necesitas algo más en lo que pueda
    ayudarte?" (un solo bloque, sin punto intermedio).

    Si el mensaje del lead no es un cierre, o si al quitar la pregunta no queda nada,
    devuelve el texto intacto: borrar una respuesta legítima o dejar al cliente sin
    mensaje es peor que la repregunta.
    """
    if not texto or not ultimo_del_lead:
        return texto
    if not _lead_esta_cerrando(ultimo_del_lead):
        return texto

    # Se recorre cada repregunta y se calcula dónde arranca su oración. Se toma la
    # MÁS TEMPRANA: así cae también el "¿Algo más?" que venga detrás.
    corte: int | None = None
    for m in _PREGUNTA_REAPERTURA.finditer(texto):
        inicio = 0
        for b in _INICIO_ORACION.finditer(texto, 0, m.start()):
            inicio = b.end()
        # Retrocede hasta el '¿' que abre la pregunta (si lo hay): sin esto queda un
        # "Perfecto, Milagros. ¿" colgando, que el cliente ve como un error.
        hueco = texto[inicio:m.start()]
        interrogante = hueco.rfind("¿")
        if interrogante != -1:
            inicio = inicio + interrogante
        # Solo si desde ahí hasta el final hay una pregunta de verdad.
        cola = texto[inicio:]
        if "?" not in cola:
            continue
        corte = inicio if corte is None else min(corte, inicio)
    if corte is None:
        return texto
    limpio = texto[:corte].strip().rstrip("¿¡,;:—-")
    if not limpio:
        # El mensaje ERA solo la pregunta: quitarlo dejaría al cliente sin respuesta.
        return texto
    return limpio


# Frases redundantes del LLM que invitan al carrito de forma libre y duplican
# el MENSAJE_SUGERIDO_CARRITO estándar que se adjunta al final ("Si deseas
# agregarlo a tu carrito, solo indícame cuántas cajas quieres. 🛒"). Se retiran
# para que el cliente vea UNA sola instrucción de carrito (la canónica).
_INVITO_CARRITO = re.compile(
    r"""\s*[Ss]i\s+deseas\s+agregarlo?\s+(?:al\s+carrito|a\s+tu\s+carrito)\s*[,.:]?\s*(?:solo\s+)?[Ii]nd[ií]came\s+(?:cu[aá]ntas\s+cajas\s+quieres|la\s+cantidad|cu[aá]ntas\s+cajas)[^\n]*?\n?\s*""",
    re.X,
)


def _quitar_invito_carrito(texto: str) -> str:
    """Elimina frases redundantes de invitación al carrito del texto final."""
    if not texto:
        return texto
    
    new_text = _INVITO_CARRITO.sub("", texto)
    # Casos de variantes que no cayeron en el patrón exacto (emojis o redactado
    # distinto): retira cualquier línea final que mencione "cuántas cajas" y
    # "carrito" a la vez (invitación libre que se duplica con el bloque).
    lines = new_text.split("\n")
    lines = [
        l
        for l in lines
        if not (
            "cuántas cajas" in l.lower()
            and "carrito" in l.lower()
            and "opción" not in l.lower()
        )
    ]
    out = "\n".join(lines).strip()
    return out


def _quitar_pie_carrito_duplicado(texto: str) -> str:
    """Elimina las copias del pie de carrito que generó el LLM, dejando el texto
    listo para que el backstop adjunte UNA sola vez el bloque canónico.

    El LLM imita el pie del historial y lo escribe por su cuenta, a veces 2-3
    veces y con VARIANTES: cambia el número de la opción, y sobre todo la tercera
    línea ("¿Necesitas buscar otro medicamento?" en vez de "¿Otro medicamento?
    Escríbeme el nombre y lo busco."). Un patrón que exija las CUATRO líneas
    literales y contiguas falla con esas variantes; peor aún, puede borrar el pie
    CANÓNICO y dejar la variante, y entonces el backstop adjunta el canónico otra
    vez → el cliente ve DOS pies (bug reportado con "Budecort").

    Por eso se ancla en el INICIO del pie (la línea "👉 Para agregar al carrito…",
    que el LLM reproduce casi literal) y se corta desde ahí hasta el final: lo que
    venga después del último producto es el pie (o pies) que el propio modelo
    escribió, y el backstop repone el canónico.
    """
    if not texto:
        return texto
    # Se eliminan los BLOQUES de pie (no "todo lo que sigue"), para que un pie
    # escrito por el LLM ANTES de la lista no se lleve la lista por delante.
    # Un bloque del pie son líneas consecutivas que empiezan con 👉 / Ejemplo: /
    # 🛒 / ✅ (y las líneas en blanco entre ellas). Se corta al aparecer una línea
    # que no pertenece al pie (p. ej. "💊 1. BUDECORT...").
    es_pie = re.compile(r"^\s*(?:👉|Ejemplo:|🛒|✅)", re.IGNORECASE)
    lineas = texto.split("\n")
    out: list[str] = []
    i = 0
    while i < len(lineas):
        linea = lineas[i]
        if es_pie.match(linea):
            # Saltar el bloque entero (incluidas líneas vacías y pies pegados).
            while i < len(lineas) and (es_pie.match(lineas[i]) or not lineas[i].strip()):
                # Una línea vacía solo se salta si aún queda pie por delante.
                if not lineas[i].strip():
                    j = i
                    while j < len(lineas) and not lineas[j].strip():
                        j += 1
                    if j < len(lineas) and es_pie.match(lineas[j]):
                        i = j
                        continue
                    break
                i += 1
            continue
        out.append(linea)
        i += 1
    # Colapsar saltos de línea múltiples que quedan al quitar el pie.
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()


# Un nombre de PRODUCTO escrito pelado ("Shampo Dreene", "Dreene", "Atamel") es
# una consulta aunque no traiga verbo. Los clientes escriben así todo el tiempo:
# en el caso real, "Shampo Dreene" (sin verbo) no disparaba el backstop → el LLM
# contestaba de memoria "No tengo información sobre el shampoo Dreene", mientras
# que "Drene" (una palabra) o "tienes dreene" sí buscaban. Es la MISMA consulta.
_SALUDOS_CONSULTA = {
    "hola", "buenas", "buenos", "buena", "dia", "dias", "tardes", "noches",
    "gracias", "saludos", "epa", "hey", "que", "tal", "como", "estas", "esta",
    "quien", "donde", "cuando", "hora", "horario", "ubicacion", "direccion",
    "si", "no", "ok", "okay", "listo", "claro", "dale", "por", "favor",
    "algo", "mas", "otro", "otra", "nada", "eso", "este", "buen",
}


def _parece_nombre_producto(texto: str) -> bool:
    """True si el texto parece el NOMBRE de un producto escrito pelado.

    Criterio deliberadamente estrecho para no forzar búsquedas con basura:
    pocas palabras, todas "de nombre" (letras, sin signos de pregunta ni
    conjunciones largas) y al menos una suficientemente larga para ser marca o
    fármaco. 'Shampo Dreene' → True. '2 cajas' → False (número). 'que tal' →
    False (saludo). 'no tengo información' → False (frase verbal).
    """
    if not texto:
        return False
    t = texto.strip()
    if not t or len(t) > 60:
        return False
    # Una pregunta explícita no entra aquí: la maneja el verbo.
    if "?" in t or "¿" in t:
        return False
    palabras = re.findall(r"[a-záéíóúüñ]+", t.lower())
    # 1 o 2 palabras: el caso típico de "Dreene" / "Shampo Dreene". 3-4 se
    # aceptan solo si TODAS parecen de nombre (ver abajo).
    if not palabras or len(palabras) > 4:
        return False
    # CANTIDAD de un pedido, no un nombre: "2 cajas", "1 frasco". El agente
    # pregunta "¿cuántas cajas?" y esa respuesta NO debe consultar el catálogo.
    # Se exige número + palabra de envase (un nombre de producto no lleva
    # "cajas"/"unidades"), así "ATORVASTATINA 80 MG" sigue siendo válido.
    if re.search(r"\d", t) and any(
        w in {"cajas", "caja", "unidades", "unidad", "frascos", "frasco",
              "blisters", "blister", "paquetes", "paquete", "docenas"}
        for w in palabras
    ):
        return False
    # Referencia a una opción de la lista ya mostrada ("la opcion 3", "opción
    # 2"): el agente ya consultó el catálogo, no hay que volver a buscar. Sin
    # este guard, el nombre "opcion" (6 letras) pasaría el filtro de cuerpo.
    if any(w in {"opcion", "opciones", "numero", "alternativa"} for w in palabras):
        return False
    # Un número suelto tampoco es un medicamento.
    if t.replace(",", "").replace(".", "").isdigit():
        return False
    # Ninguna palabra de relleno/saludo puede estar: si aparece una, es frase.
    for w in palabras:
        if w in _SALUDOS_CONSULTA:
            return False
    # Debe haber al menos una palabra con cuerpo (>=5 letras): marca o fármaco.
    # Evita disparar con "la de", "dos mg" o interjecciones cortas.
    if not any(len(w) >= 5 for w in palabras):
        return False
    # Y ninguna palabra puede ser un verbo de consulta/acción conocido: si lo
    # fuera, `_parece_consulta_medicamento` ya devolvió True antes (o es otra
    # intención, p. ej. "quiero dos").
    return True


def _parece_consulta_medicamento(texto: str) -> bool:
    if not texto:
        return False
    t = texto.strip().lower()
    if not t:
        return False
    # Un verbo de consulta de medicamento ("busco", "tienes", "necesito",
    # "estoy buscando", ...) indica búsqueda, incluso si el texto menciona
    # presentación ("10 tabletas") o cifras — eso describe el producto, no es
    # una cantidad pedida.
    if _VERBOS_MEDICAMENTO.search(t) or "medicamento" in t:
        return True
    # Sin verbo: un NOMBRE de producto pelado también es una consulta. Antes se
    # exigía verbo, así que "Shampo Dreene" no la disparaba y el LLM negaba de
    # memoria ("No tengo información sobre el shampoo Dreene") pese a que el
    # catálogo SÍ lo tiene. "2 cajas" (cantidad) o "que tal" (saludo) siguen
    # fuera, que es lo que este guard debe proteger.
    return _parece_nombre_producto(texto)


async def _resolver_registro(
    ctx: object, provider_id: str, user_text: str
) -> list[dict]:
    """Resuelve el medicamento que pidió el cliente contra `medicamentos_inhrr`.

    EL PROBLEMA QUE CIERRA. El término de búsqueda lo elige el modelo, y con una MARCA que la
    farmacia no tiene (NEBLUM) inventa una equivalencia («Neblum es marca de nebivolol» — falso,
    es sacubitrilo/valsartán) o busca cualquier cosa. Los guards perseguían al modelo y llegaban
    tarde: la misma consulta dio seis respuestas distintas en seis corridas (provider 36,
    2026-12-21).

    Aquí el sistema resuelve, UNA vez y ANTES del prompt, qué es lo que pidió el cliente y qué
    hay de eso en el inventario. El modelo lo recibe resuelto y no tiene nada que adivinar.
    """
    try:
        terminos = _medicamentos_enumerados(user_text or "") or _medicamentos_por_dosis(
            user_text or ""
        )
    except Exception:  # noqa: BLE001 — nunca romper el turno por esto
        return []
    if not terminos:
        # FALLBACK: la enumeración no reconoce «tienen Neblum de 50 mg» como lista (no hay
        # comas ni viñetas). El limpiador de término sí saca «neblum 50 mg».
        _suelto = str(_limpiar_termino_medicamento(user_text or "") or "").strip()
        # …pero un saludo no es un término: «buenas tardes, gracias» limpia a «buenas tardes»
        # y no hay nada que preguntar al registro.
        _palabras_sueltas = [
            w for w in _suelto.lower().split() if w not in _MULETILLAS_T
        ]
        if _suelto and any(len(w) >= 4 and not re.search(r"\d", w) for w in _palabras_sueltas):
            terminos = [_suelto]
    limpios: list[str] = []
    for t in terminos[:3]:
        limpio = str(_limpiar_termino_medicamento(t) or "").strip()
        if limpio and limpio not in limpios:
            limpios.append(limpio)
    if not limpios:
        return []

    async def _uno(term: str) -> tuple[str, dict]:
        try:
            return term, await ctx.crm.get_equivalente(provider_id, term) or {}
        except Exception:  # noqa: BLE001
            return term, {}

    pares = await asyncio.gather(*[_uno(t) for t in limpios])

    # MARCAS QUE EL REGISTRO NO RESUELVE. En INHRR el `nombre` es la marca en unos productos y el
    # genérico en otros: de 15 marcas conocidas, 5 no aparecen por ningún prefijo (Eutirox,
    # Amoxidal, Tapsin, Dolocordralan, Glucophage), medido el 2026-12-21. Para esas está la tabla
    # `marcas_pa` (migración 023), que solo se consulta cuando el registro no dijo nada.
    marcas: dict[str, str] = {}
    try:
        for fila in await ctx.store.list_marcas_pa():
            m = str(fila.get("marca") or "").strip().lower()
            pa = str(fila.get("principio_activo") or "").strip()
            if m and pa:
                marcas[m] = pa
    except Exception:  # noqa: BLE001
        marcas = {}

    datos: list[dict] = []
    for term, info in pares:
        pas = [str(x) for x in (info.get("principioActivo") or []) if str(x).strip()]
        if not pas and marcas:
            # La marca puede venir con dosis o forma: se prueba palabra por palabra.
            for w in _normalizar_tildes(term.lower()).split():
                if w in marcas:
                    pas = [marcas[w]]
                    logger.info(
                        "registro oficial: '%s' no está en INHRR — marca de la tabla: %s → %s",
                        term, w, pas,
                    )
                    break
        if not pas:
            continue
        datos.append(
            {
                "term": term,
                "pas": pas,
                "dosis_ref": info.get("dosis") or "",
                "por_dosis": (info.get("presentaciones") or {}).get("porDosis") or {},
                "pedida": _extraer_dosis(term),
            }
        )
    return datos


def _bloque_desde_registro(datos: list[dict]) -> str:
    """El bloque que ve el modelo, a partir de lo que resolvió el registro."""
    lineas: list[str] = []
    for d in datos or []:
        term = d["term"]
        pas = d["pas"]
        dosis_ref = d.get("dosis_ref") or ""
        por_dosis = d.get("por_dosis") or {}
        pedida = d.get("pedida") or ""
        pa_txt = ", ".join(p.upper() for p in pas)
        lineas.append(
            f'- «{term.upper()}» es {pa_txt}'
            + (f" (presentación registrada: {dosis_ref})" if dosis_ref else "")
            + "."
        )
        if por_dosis:
            # FORMATO VENEZOLANO: coma decimal. El endpoint devuelve «24.3 mg» y el mensaje
            # salía con punto («Lo tengo en: 24.3 mg»).
            disponibles = ", ".join(
                re.sub(r"(\d)\.(\d)", r"\1,\2", d) for d in sorted(por_dosis)
            )
            # NO ES INVENTARIO: `por_dosis` sale del registro sanitario (INHRR), no del
            # catálogo de la farmacia. Decir «Dosis que HAY en esta farmacia» hacía que el
            # agente prometiera «de eso tengo en 90 g» un salicilato que la farmacia NO tiene,
            # y al pedirle el costo ya no había precio que dar (provider 36, 2026-12-28 10:35:
            # «lafarcaina» → «de eso tengo en 90 g» → «¿de cuál producto quieres el precio?»).
            lineas.append(
                f"  Presentaciones que registra el INHRR (NO es el catálogo de la farmacia): "
                f"{disponibles}."
            )
            falta = bool(pedida) and not any(
                pedida.replace(" ", "") == d.replace(" ", "") for d in por_dosis
            )
            if falta:
                lineas.append(f"  Dosis que pidió el cliente: {pedida} — NO está.")
            # FRASE PARA COPIAR. El modelo, con los datos sueltos, mezclaba el aviso y la
            # lista de dosis y salía «No tengo de 50 mg.3 mg, 26 mg…» (truncado, dos veces
            # en tres corridas). Una frase cerrada la copia tal cual.
            _frase = f"No tengo {term.upper()}. Es {pa_txt.lower()}"
            if falta:
                _frase += f"; de {pedida.lower()} no hay, y en el registro figura en {disponibles}"
            else:
                _frase += f"; en el registro figura en {disponibles}"
            lineas.append(f'  Frase EXACTA para empezar (cópiala tal cual): "{_frase}."')
        lineas.append(
            "  NUNCA cambies el principio activo por otro ni inventes una marca equivalente."
        )
    if not lineas:
        return ""
    return (
        "REGISTRO OFICIAL DE MEDICAMENTOS (resuelto por el sistema con el registro sanitario; "
        "NO lo adivines ni lo contradigas). OJO: el registro dice QUÉ EXISTE en el mercado, "
        "NO qué tiene esta farmacia — «tengo» solo si el resultado de buscar_medicamento lo "
        "confirma; si la búsqueda no lo trajo, di que no está en catálogo y ofrece anotar el "
        "encargo al equipo, sin prometer presentaciones:\n" + "\n".join(lineas)
    )


_RE_DOSIS_TITULO = re.compile(r"(\d+(?:[.,]\d+)?)\s*(mg|mcg|g|ml|ui|cc|%)", re.IGNORECASE)


def _dosis_de_los_productos(productos: list[dict]) -> list[str]:
    """Las dosis de las OPCIONES QUE SE MUESTRAN, no las de todo el conjunto.

    «SACUBITRILO/VALSARTAN 24,3MG/25.7MGx30 TAB» → «24,3/25,7 mg». Antes se listaba el `porDosis`
    del registro completo (24 mg, 97 mg…) y el aviso hablaba de dosis que el cliente no ve en
    ninguna opción (provider 36, 2026-12-21).
    """
    vistas: dict[float, str] = {}
    for p in productos or []:
        titulo = str(p.get("producto") or p.get("nombre") or p.get("title") or "")
        matches = list(_RE_DOSIS_TITULO.finditer(titulo))
        if not matches:
            continue
        primero = matches[0]
        numero = primero.group(1)
        unidad = primero.group(2).lower()
        if len(matches) > 1:
            # Combinación a/b: solo si entre las dos cifras no hay nada más que «/» o espacio.
            entre = titulo[primero.end() : matches[1].start()].strip()
            if entre in ("", "/"):
                numero = f"{numero}/{matches[1].group(1)}"
        numero = re.sub(r"(\d)\.(\d)", r"\1,\2", numero)
        texto = f"{numero} {unidad}"
        try:
            clave = float(re.split(r"[/]", numero.replace(",", "."))[0])
        except ValueError:
            clave = 0.0
        vistas.setdefault(clave, texto)
    return [vistas[k] for k in sorted(vistas)]


def _aviso_de_la_sustitucion(d: dict, productos: list[dict] | None = None) -> str:
    """«No tengo NEBLUM 50 MG. Es SACUBITRILO, VALSARTAN; de 50 mg no hay, y de eso tengo en…»"""
    pa_txt = ", ".join(p.upper() for p in d["pas"])
    por_dosis = d.get("por_dosis") or {}
    pedida = d.get("pedida") or ""
    # Lo que se dice son las dosis de las opciones que van a aparecer; el `porDosis` del
    # registro solo se usa si los títulos no declaran ninguna dosis.
    disponibles = ", ".join(
        _dosis_de_los_productos(productos)
        or [re.sub(r"(\d)\.(\d)", r"\1,\2", x) for x in sorted(por_dosis)]
    )
    frase = f"⚠️ No tengo {d['term'].upper()}. Es {pa_txt}"
    # La dosis pedida se compara con lo que se va a MOSTRAR (y con el registro si no hay títulos).
    _mostradas = _dosis_de_los_productos(productos or []) if productos else []
    _referencia = _mostradas or list(por_dosis)
    falta = bool(pedida) and not any(
        pedida.replace(" ", "").lower() in str(x).replace(" ", "").lower()
        or str(x).replace(" ", "").lower() in pedida.replace(" ", "").lower()
        for x in _referencia
    )
    if falta:
        frase += f"; de {pedida.lower()} no hay"
    if disponibles:
        frase += f", y de eso tengo en {disponibles}"
    return frase + ":"


def _dedupe_por_nombre(products: list[dict]) -> list[dict]:
    """Un producto por nombre (el catálogo repite títulos entre lotes)."""
    vistos: set[str] = set()
    salida: list[dict] = []
    for p in products or []:
        clave = str(p.get("producto") or p.get("nombre") or p.get("title") or "").strip().lower()
        if clave and clave not in vistos:
            vistos.add(clave)
            salida.append(p)
    return salida


# PALABRAS QUE NO IDENTIFICAN UN PRINCIPIO ACTIVO. Un PA como «vitaminas del complejo b»
# tiene UNA palabra específica («complejo b») y varias genéricas; exigir solo «vitaminas» deja
# pasar cualquier multivitamínico.
_PA_GENERICAS = {
    "vitamina", "vitaminas", "minerales", "mineral", "suplemento", "suplementos",
    "multivitaminas", "multivitaminico", "multivitaminicos", "nutrientes", "del", "de",
    "la", "el", "los", "las", "y", "con", "para",
}


def _acotar_al_pa(productos: list[dict], consulta_pa: str) -> list[dict]:
    """Deja solo los productos que traen las palabras ESPECÍFICAS del principio activo.

    «vitaminas del complejo b» devolvía PROVIM «VITAMINAS Y MINERALES», PRENATALES, NATURISTIK y
    CENTAB-BETA — multivitamínicos que solo comparten la palabra genérica «vitaminas» — y dejaba
    fuera NEUROMIX COMPLEJO B X3 AMP, que es lo que el cliente pedía (provider 36, 2026-12-26).
    """
    clave = [
        w for w in _normalizar_tildes((consulta_pa or "").lower()).split()
        if len(w) >= 2 and w not in _PA_GENERICAS
    ]
    if not clave:
        return productos
    dentro = [
        p for p in productos
        if all(
            w in _normalizar_tildes(
                str(p.get("producto") or p.get("nombre") or "").lower()
            )
            for w in clave
        )
    ]
    if dentro and len(dentro) < len(productos):
        logger.info(
            "pre-vuelo: PA '%s' — se descartan %d producto(s) que solo compartían palabra "
            "genérica",
            consulta_pa, len(productos) - len(dentro),
        )
    return dentro or productos


async def _prevuelo_principio_activo(
    ctx: object,
    provider_id: str,
    user_text: str,
    datos: list[dict],
    total_medicamentos: int = 1,
) -> tuple[str, list[dict]]:
    """PRE-VUELO: si la marca no está pero el principio activo sí, responde el código.

    Es el último escalón del problema. Aunque el registro ya se inyecta en el prompt, el
    desenlace seguía dependiendo de por dónde decidiera buscar el modelo: tres corridas
    idénticas dieron «no tengo, son cosas distintas» dos veces y una lista correcta (provider 36,
    2026-12-21). Aquí, cuando hay UN medicamento, la marca no aparece en el catálogo y el registro
    sí sabe qué principio activo es, la respuesta se compone y se envía ANTES del bucle de
    herramientas: el modelo no llega a elegir.

    Devuelve "" para seguir el camino normal (marca en catálogo, varios medicamentos, o el
    registro no la conoce).
    """
    # UN SOLO medicamento EN EL MENSAJE, no «uno resuelto»: en una lista de seis el registro
    # puede resolver la marca de uno solo y el pre-vuelo contestaba únicamente ese, dejando a los
    # otros cinco sin precio (provider 36, 2026-12-21 21:08: calcort/eterobic/colchicina/
    # metformina/omega/gilbenclamida → solo DEFLAZACORT).
    if len(datos) != 1 or not provider_id or total_medicamentos != 1:
        return "", []
    d = datos[0]
    term = d["term"]
    # ANTES DE SUSTITUIR POR PRINCIPIO ACTIVO: ¿la MARCA está en el catálogo aunque el término
    # traiga una dosis que no existe o un typo? «cripsomet 50/500 mg» no se encontraba (el
    # catálogo tiene CRISOMET 50/850) y el registro lo resolvía a GABAPENTIN — una colisión de
    # marcas real: el INHRR tiene «crisomet 300 mg capsulas» de gabapentina — así que el agente
    # contestaba «Es GABAPENTIN» teniendo el CRISOMET de sitagliptina+metformina en el
    # catálogo (provider 36, 2026-12-30 18:57).
    _marca_sola = next(
        (
            w for w in re.findall(r"[A-Za-zÁÉÍÓÚÑáéíóúñ]{4,}", term or "")
        ),
        "",
    )
    if _marca_sola:
        try:
            _por_marca = await ctx.crm.get_products(provider_id, q=_marca_sola, limit=20)
            from app.relevancia import filtrar_relevantes as _filtrar
            _cand_marca = _dedupe_por_nombre(_por_marca.get("products") or [])
            if _filtrar(_marca_sola, _cand_marca, permitir_typo=True):
                logger.info(
                    "pre-vuelo: la marca '%s' SÍ está en el catálogo (buscada sola) — "
                    "no se sustituye por %s", _marca_sola, d.get("pas"),
                )
                return "", []
        except Exception:  # noqa: BLE001 — si falla, sigue el camino normal
            pass
    # ¿La MARCA está en el catálogo? Si está, manda el camino normal (precio y presentaciones
    # de lo que pidió, sin sustituir nada).
    try:
        directa = await ctx.crm.get_products(provider_id, q=term, limit=20)
    except Exception:  # noqa: BLE001
        return ""
    from app.relevancia import filtrar_relevantes

    candidatos = _dedupe_por_nombre(directa.get("products") or [])
    propias = filtrar_relevantes(term, candidatos, permitir_typo=False)
    if propias:
        logger.info("pre-vuelo: '%s' está en el catálogo — camino normal", term)
        return "", []
    # El principio activo, buscado como lo titula el catálogo (con barra y sin ella).
    consulta_pa = " ".join(d["pas"])
    try:
        por_pa = await ctx.crm.get_products(provider_id, q=consulta_pa, limit=20)
    except Exception:  # noqa: BLE001
        return "", []
    # EL FILTRO DE RELEVANCIA SE EQUIVOCA CON UN PA GENÉRICO: para «vitaminas del complejo b»
    # toma «vitaminas» como el fármaco y se queda con los multivitamínicos (PROVIM, PRENATALES,
    # NATURISTIK, CENTAB-BETA), descartando las ampollas de complejo B. Por eso el acotado por
    # las palabras ESPECÍFICAS del PA se hace sobre los candidatos CRUDOS y manda si encuentra.
    _crudos_pa = _dedupe_por_nombre(por_pa.get("products") or [])
    productos = _acotar_al_pa(_crudos_pa, consulta_pa)
    if not productos:
        productos = filtrar_relevantes(consulta_pa, _crudos_pa, permitir_typo=False)
    # LA FORMA QUE PIDIÓ EL CLIENTE MANDA TAMBIÉN AQUÍ. «Benutrex ampolla» → el pre-vuelo
    # ofrecía comprimidos y cápsulas de un multivitamínico (provider 36, 2026-12-26 18:12)
    # cuando el catálogo SÍ tiene complejo B en ampolla (NEUROMIX COMPLEJO B X3 AMP I.M).
    _forma_cliente = _forma_pedida(user_text or "")
    if _forma_cliente[0]:
        productos, _aviso_f = _aplicar_forma(productos, term, _forma_cliente)
    if not productos:
        logger.info("pre-vuelo: '%s' → %s sin presentaciones en el catálogo", term, d["pas"])
        return "", []
    # EL ENCABEZADO ES COMO LO TITULA EL CATÁLOGO, no el orden en que se consultó:
    # «VALSARTAN SACUBITRILO» (orden del registro) en vez de «SACUBITRILO/VALSARTAN» (la caja).
    _titulo_pa = consulta_pa
    _primero = str(
        (productos[0] or {}).get("producto") or (productos[0] or {}).get("nombre") or ""
    ).strip()
    _sin_dosis = []
    for _w in _primero.split():
        if re.search(r"\d", _w):
            break
        _sin_dosis.append(_w)
    if len(_sin_dosis) >= 1:
        _titulo_pa = " ".join(_sin_dosis)
    lista = _formatear_lista_productos(productos, _titulo_pa)
    if "💊" not in lista:
        return "", []
    texto = f"{_aviso_de_la_sustitucion(d, productos)}\n\n{lista}".strip()
    if "👉" not in texto:
        texto = f"{texto}\n\n{MENSAJE_SUGERIDO_CARRITO}"
    logger.info(
        "PRE-VUELO principio activo: '%s' no está, es %s — %d presentación(es), respuesta "
        "compuesta sin pasar por el modelo", term, d["pas"], lista.count("💊"),
    )
    return texto, productos


def _build_state_block(
    conv: Conversation,
    cart: list[CartItem],
    respuesta_cliente: str | None = None,
    pidio_precisar: bool = False,
    contexto_fresco: bool = True,
) -> str:
    """Resumen de estado determinista inyectado en el system prompt.

    Le dice al LLM exactamente en qué fase está la conversación y qué datos
    reales hay (producto consultado, carrito), para que no invente contexto
    entre turnos. Esto contiene el no-determinismo del flujo encadenado.

    `pidio_precisar`: el turno anterior del agente pidió precisar la búsqueda
    ("¿qué miligramo necesitas?"). Con eso, la respuesta corta del cliente
    ("Tabletas 650", "el de calox") se trata como REFINAMIENTO de la lista ya
    mostrada, no como una consulta nueva — que es lo que provocaba que el agente
    volviera a listar las 20 presentaciones mezcladas.
    """
    lines: list[str] = ["ESTADO ACTUAL DE ESTA CONVERSACIÓN (dato real, no inventar):"]

    # Fase
    fase_map = {
        "descubrimiento": "inicial — el cliente aún no ha elegido medicamento",
        "insight": "explorando opciones",
        "agendando": "armando pedido",
        "cerrada": "conversación cerrada",
        "salida": "despedida en curso",
    }
    fase = fase_map.get(conv.phase, conv.phase)
    lines.append(f"- Fase: {fase}.")

    # CONTEXTO DE PRODUCTO CADUCADO: `last_product` / `last_term` se presentaban siempre
    # como "lo último", aunque fueran de hace semanas. Con eso el modelo reconstruyó un
    # pedido de 37 días antes ante un mensaje que no tenía nada que ver.
    if not contexto_fresco:
        if conv.last_product or conv.last_term:
            lines.append(
                "- SIN contexto de producto reciente: la última búsqueda o el último "
                "producto de esta conversación son VIEJOS. NO cites productos, precios, "
                "pedidos ni totales anteriores; si hace falta, busca de nuevo."
            )
        return "\n".join(lines)

    # Último producto consultado
    if conv.last_product and isinstance(conv.last_product, dict):
        prod = conv.last_product
        nombre = prod.get("producto") or prod.get("title") or ""
        precio = prod.get("precio") or prod.get("precioUsd")
        if nombre:
            precio_str = f" (${precio})" if precio else ""
            lines.append(f"- Último producto que el cliente vio: {nombre}{precio_str}.")
            lines.append("  Si el cliente responde con una cantidad (un número), llama agregar_al_carrito con este producto.")

    # Último término buscado
    if conv.last_term:
        lines.append(f"- Última búsqueda de medicamento: '{conv.last_term}'.")

    # REFINAMIENTO EN CURSO: el turno anterior TÚ preguntaste por la dosis, marca
    # o presentación y el cliente acaba de responder. Sin esta nota, el modelo
    # lee la respuesta como un mensaje suelto y vuelve a listar todo.
    if pidio_precisar and conv.last_term:
        lines.append(
            "- ATENCIÓN — REFINAMIENTO EN CURSO: en tu mensaje anterior pediste "
            "precisar la búsqueda y el cliente acaba de responder. Su respuesta "
            f"NO es una consulta nueva: está acotando la búsqueda '{conv.last_term}' "
            "que ya hiciste."
        )
        if respuesta_cliente:
            lines.append(f"  Su respuesta: \"{respuesta_cliente}\".")
        lines.append(
            "  Vuelve a llamar buscar_medicamento con un término que JUNTE el "
            f"medicamento y el dato nuevo (p. ej. '{conv.last_term} 650 mg'), NO "
            "vuelvas a buscar solo el medicamento ni muestres la lista completa "
            "otra vez. Si el dato nuevo es una marca, un tamaño de caja o el "
            "precio, filtra la lista que ya mostraste y presenta solo las "
            "opciones que encajan."
        )

    # Carrito
    if cart:
        items_str = "; ".join(f"{it.producto} x{it.cantidad}" for it in cart)
        total = sum((it.precio_usd or 0) * it.cantidad for it in cart)
        lines.append(f"- Carrito actual: {items_str}. Total parcial: ${total:.2f}.")

    # MÉTODO DE ENTREGA. Se le dice al modelo en qué punto del paso va, para que no
    # invente la entrega ni contradiga lo que ya eligió el cliente.
    if conv.delivery_pending == "method":
        lines.append(
            "- ENTREGA: le preguntaste cómo quiere recibir el pedido (1. Delivery / "
            "2. Retirar en Farmacia) y aún NO responde. No avances al resumen."
        )
    elif conv.delivery_pending == "address":
        lines.append(
            "- ENTREGA: el cliente eligió DELIVERY y le pediste la dirección; aún no "
            "la dio. No avances al resumen."
        )
    elif conv.delivery_method == "delivery":
        dir_ = conv.delivery_address or "(sin dirección registrada)"
        lines.append(f"- ENTREGA: DELIVERY a '{dir_}'. Ya está registrada.")
    elif conv.delivery_method == "pickup":
        lines.append("- ENTREGA: RETIRAR EN FARMACIA. Ya está registrado.")

    # Si no hay estado relevante (sin producto, término ni carrito), no inyectar
    if (
        not conv.last_product
        and not conv.last_term
        and not cart
        and not conv.delivery_method
        and not conv.delivery_pending
    ):
        return ""

    lines.append("Usa este estado para responder con coherencia. NO inventes productos, precios ni cantidades que no estén aquí.")
    return "\n".join(lines)


# ── EQUIVALENTE POR COMPONENTE ───────────────────────────────────────────────
# "ASI LOGANIL PERO, MISMOS COMPONENTES PREFERIBLEMENTE 100ML": el cliente no nombra otro
# fármaco, describe el que quiere. Si la farmacia no tiene LOGANIL, lo correcto es resolver
# su PRINCIPIO ACTIVO en el catálogo oficial del INHRR y buscar el equivalente en el tenant.
# Antes eso dependía de que el modelo recordara la composición — y G5 lo veta sin respaldo
# (provider 36, 2026-11-28).
_RE_PIDE_EQUIVALENTE = re.compile(
    r"\b(?:mismos?\s+componentes|mismo\s+componente|misma\s+composicion|misma\s+composición|"
    r"lo\s+mismo|equivalente|equivalencia|similar|parecido|sustituto|"
    r"igual\s+(?:pero|que)|algo\s+as[ií]|otro\s+que\s+tenga)\b",
    re.IGNORECASE,
)
_RE_DOSIS_O_VOLUMEN = re.compile(r"\b\d+(?:[.,]\d+)?\s*(?:mg|mcg|g|gr|ml|cc|ui|%)\b", re.I)


# ELECCIÓN POR PRECIO: "Si el de 4 dólares". El cliente ya vio la lista y elige por precio
# en vez de por número de opción; sin esto el turno se iba al guard de "otro fármaco" y
# respondía "⚠️ No tengo 4 DOLARES AKI AFUERA" (provider 36, 2026-11-29 10:26).
_RE_PRECIO_ELEGIDO = re.compile(
    r"\b(?:el|la|los|las)?\s*(?:de|por|a)\s*\$?\s*(\d{1,3}(?:[.,]\d{1,2})?)\s*"
    r"(?:d[oó]lares|usd|bol[ií]vares)?\b",
    re.IGNORECASE,
)


# «Disculpe la primera es la 70/30 ???» — el cliente señala una opción de la lista que
# tiene delante con un ORDINAL y pregunta si es la que busca. Antes eso se buscaba en el
# catálogo: «PRIMERA 70/30» → el registro lo resolvía a ACICLOVIR y el cliente recibía una
# lista de aciclovir sin haberlo pedido (provider 36, 2026-12-31 12:25).
_ORDINALES_DE_LISTA = {
    "primer": 1, "primera": 1, "primero": 1,
    "segunda": 2, "segundo": 2,
    "tercera": 3, "tercero": 3,
    "cuarta": 4, "cuarto": 4,
    "quinta": 5, "quinto": 5,
    "sexta": 6, "sexto": 6,
    "septima": 7, "septimo": 7,
    "octava": 8, "octavo": 8,
    "novena": 9, "noveno": 9,
    "decima": 10, "decimo": 10,
    "ultima": -1, "ultimo": -1,
}

# Palabras que NO forman parte de la comparación («la primera ES LA 70/30»).
_RE_FUNCIONAL_COMPARACION = re.compile(
    r"^(?:la|el|lo|los|las|un|una|es|son|sera|seran|esa|ese|eso|esta|este|esto|del|de|"
    r"que|cual|cuales|y|o|a|al|en|con|por|para|mi|mis|su|sus|si|no|pero|disculpe|"
    r"disculpa|perdon|oiga|mire|verdad|cierto|entonces|opcion|numero|favor|porfa|"
    r"gracias|hola|buenas|buenos|dias|tardes|noches)$"
)


def _opcion_por_ordinal(
    texto: str, opciones: list[dict[str, Any]] | None
) -> tuple[int, list[str]] | None:
    """(número de opción, palabras que el cliente compara) si habla de la lista por ordinal.

    Devuelve None cuando no hay ordinal, cuando la lista está vacía o cuando el número se
    sale de la lista. Las palabras de la comparación sirven para contestar «no, la 1 es…».
    """
    if not opciones or not texto:
        return None
    t = _normalizar_tildes(texto.lower())
    palabras = re.findall(r"[a-z0-9]+(?:/[a-z0-9]+)*", t)
    idx = None
    for w in palabras:
        if w in _ORDINALES_DE_LISTA:
            idx = _ORDINALES_DE_LISTA[w]
            break
    if idx is None:
        return None
    if idx == -1:
        idx = len(opciones)
    if idx < 1 or idx > len(opciones):
        return None
    extra = [
        w for w in palabras
        if w not in _ORDINALES_DE_LISTA
        and not _RE_FUNCIONAL_COMPARACION.match(w)
        and len(w) >= 2
    ]
    return idx, extra


def _es_pregunta_por_ordinal(texto: str) -> bool:
    """¿Pregunta por una opción (en vez de elegirla)? «la primera es la 70/30?»."""
    t = _normalizar_tildes((texto or "").lower())
    if not t:
        return False
    if "?" in (texto or "") or t.startswith(("es ", "disculpe", "disculpa", "perdon")):
        return True
    return bool(re.search(r"\b(?:es|son|sera|seran)\s+(?:la|el|lo|los|las)\b", t))


def _respuesta_opcion_por_ordinal(
    idx: int, opciones: list[dict[str, Any]], extra: list[str]
) -> str:
    """Contesta por la opción señalada, y corrige si el cliente la confunde con otra cosa."""
    op = opciones[idx - 1] or {}
    titulo = str(op.get("producto") or op.get("nombre") or "").strip()
    precio = _precio_ve(op.get("precio")) if op.get("precio") is not None else ""
    titulo_tokens = set(re.findall(r"[a-z0-9]+(?:/[a-z0-9]+)*", _normalizar_tildes(titulo.lower())))
    # ¿El cliente la está confundiendo con otra cosa? («es la 70/30?»). «100u» casa con
    # «100U/ML»: se compara por prefijo para no negar una coincidencia real.
    sobran = [
        w
        for w in extra
        if not any(w == tk or tk.startswith(w) or w.startswith(tk) for tk in titulo_tokens)
    ]
    linea = f"la opción {idx} es {titulo}" + (f" ({precio})" if precio else "")
    if sobran:
        return f"No, {linea}. ¿Te sirve esa?"
    return f"Sí, {linea}. ¿Te la aparto?"


def _opcion_por_precio(texto: str, opciones: list[dict[str, Any]] | None) -> int | None:
    """Número de opción (1-based) que coincide con el precio que dijo el cliente.

    Devuelve None si no menciona precio, si no hay opciones o si hay más de una coincidencia.
    """
    if not opciones:
        return None
    m = _RE_PRECIO_ELEGIDO.search(texto or "")
    if not m:
        return None
    try:
        valor = float(m.group(1).replace(",", "."))
    except ValueError:
        return None
    if valor <= 0:
        return None
    coins = [
        i + 1 for i, p in enumerate(opciones)
        if isinstance(p.get("precio"), (int, float)) and abs(float(p["precio"]) - valor) <= 0.06
    ]
    return coins[0] if len(coins) == 1 else None


def _pide_equivalente(texto: str) -> bool:
    """¿El cliente pide un equivalente ('mismos componentes', 'lo mismo pero de 100 ml')?"""
    return bool(_RE_PIDE_EQUIVALENTE.search(texto or ""))


# El INHRR guarda el principio activo con la SAL delante ("S- CARBOXIMETILCISTEINA",
# "CLORHIDRATO DE X") y con combinaciones separadas por guion. El catálogo de la farmacia
# usa el nombre pelado ("CARBOXIMETILCISTEINA 250 MG"): sin limpiar, la búsqueda da 0.
_RE_SAL_INICIAL = re.compile(
    r"^(?:s|r|l|d|dl)\s*-\s*|^(?:clorhidrato|bromhidrato|mesilato|sulfato|fumarato|"
    r"tartrato|maleato|citrato|fosfato|succinato|acetato|sodico|sodica|potasico|potasica)"
    r"\s+(?:de\s+)?",
    re.IGNORECASE,
)


def _principio_activo_buscable(pa: str) -> str:
    """'S- CARBOXIMETILCISTEINA' → 'CARBOXIMETILCISTEINA'; combinaciones → primer componente."""
    t = (pa or "").strip()
    if " - " in t:
        t = t.split(" - ")[0].strip()
    previo = None
    while previo != t:
        previo = t
        t = _RE_SAL_INICIAL.sub("", t).strip(" -,.")
    return t


def _nombre_sin_dosis(termino: str) -> str:
    """'loganil 100ml' → 'loganil' (la dosis/volumen no identifica la marca)."""
    t = _RE_DOSIS_O_VOLUMEN.sub(" ", termino or "")
    return " ".join(t.split())


async def _resolver_equivalente_por_componente(
    ctx: Any, runtime: Any, user_text: str
) -> bool:
    """Resuelve el equivalente por principio activo y responde. True = turno atendido.

    Pasos:
      1. el producto tal cual NO está en el catálogo de la farmacia (si está, flujo normal);
      2. el INHRR dice qué principio activo tiene;
      3. se busca ese principio activo en el catálogo del tenant;
      4. se responde la lista avisando de dónde sale la equivalencia.
    """
    cliente = _texto_cliente_sin_marcadores(user_text) or ""
    base = _nombre_sin_dosis(
        _extraer_termino_medicamento(_sin_motivo(cliente)) or ""
    )
    if not base or not _termino_es_medicamento_plausible(base):
        return False
    provider = getattr(runtime, "_provider_id", None)
    if not provider:
        return False

    # 1) ¿lo tiene la farmacia? entonces no hay nada que sustituir
    try:
        directo = await ctx.crm.get_products(provider, q=base, limit=8)
    except Exception:  # noqa: BLE001
        return False
    if directo.get("products"):
        return False

    # 2) principio activo oficial
    oficial = await ctx.crm.get_medicamento_oficial(base)
    if not oficial:
        logger.info("equivalente: '%s' no está en el catálogo oficial del INHRR", base)
        return False
    pa = (oficial.get("principioActivo") or "").strip()
    if not pa:
        logger.info("equivalente: '%s' está en el INHRR pero sin principio activo", base)
        return False

    # 3) equivalente en el catálogo del tenant (con el nombre PELADO del principio activo)
    pa_busqueda = _principio_activo_buscable(pa) or pa
    try:
        eq = await ctx.crm.get_products(provider, q=pa_busqueda, limit=8)
    except Exception:  # noqa: BLE001
        return False
    productos = [p for p in (eq.get("products") or []) if isinstance(p.get("precio"), (int, float))]
    if not productos:
        logger.info(
            "equivalente: '%s' es %s pero la farmacia no tiene ninguno de ese componente",
            base, pa,
        )
        # Se le dice al cliente el dato oficial sin prometer stock: es información real.
        await _send(
            ctx, runtime._conv.id, runtime._crm_conv_id,
            f"*{base.upper()}* es *{pa_busqueda.capitalize()}*, pero en este momento no tengo ningún "
            f"producto con ese componente. ¿Quieres que busque otra alternativa?",
        )
        return True

    logger.info(
        "equivalente: '%s' → %s (%d productos en el catálogo de la farmacia)",
        base, pa, len(productos),
    )
    productos.sort(key=lambda p: p.get("precio") or 0)
    runtime.last_products = productos
    runtime.last_product = productos[0]
    runtime.last_options = productos
    runtime.last_term = pa
    # El título y la nota usan el nombre BUSCABLE (sin la sal delante): "S- CARBOXIMETIL-
    # CISTEINA" en el encabezado se lee como si el medicamento fuera otro.
    nota = (
        f"💡 *{base.upper()}* es *{pa_busqueda.capitalize()}*. "
        "Te muestro lo que tengo con ese componente:"
    )
    texto = _formatear_receta([(pa_busqueda.upper(), productos)], nota=nota)
    try:
        await ctx.store.update_conversation(
            runtime._conv.id, last_options=productos, last_term=pa,
        )
    except Exception:  # noqa: BLE001
        logger.warning("no se pudieron guardar las opciones del equivalente", exc_info=True)
    await _send(ctx, runtime._conv.id, runtime._crm_conv_id, texto)
    return True


def _es_despedida_o_handoff(texto: str) -> bool:
    """True si el texto es una despedida o pase a humano ('adiós', 'hablar con
    un humano', 'puedo pasarte con alguien', etc.) — cuando hay productos
    disponibles, esto es un handoff injustificado."""
    if not texto:
        return False
    t = texto.lower()
    despedidas = (
        r"adi[óo]s|hablar\s+con\s+(?:un|una)\s+(?:humano|persona)|"
        r"pas(?:e|ar)\s+(?:tu\s+)?(?:pregunta|consulta)?\s*(?:con|a)\s+(?:un\s+)?humano|"
        r"puedo\s+pasarte|te\s+lo\s+pas(?:e|amos)?|"
        r"alguien\s+te\s+ayud|un\s+profesional|"
        r"pasa\s+a\s+hablar"
    )
    if re.search(despedidas, t):
        return True
    return False


def _niega_disponibilidad(texto: str) -> bool:
    """True si el texto niega disponibilidad de un medicamento ('no tengo',
    'no tenemos', 'no está disponible', 'no lo tenemos', 'agotado', etc.)."""
    if not texto:
        return False
    t = texto.strip().lower()
    negaciones = (
        r"no\s+(?:tengo|tenemos|tenéis|tiene|tienen|hay|está|esta|estan|están|"
        r"lo\s+tenemos|lo\s+tengo|disponemos|contamos|encuentro|encontramos|"
        r"existe|existen)"
        r"|no\s+(?:está|esta|estan|están)\s+disponible"
        # «NO TRAE LA COMBINACIÓN». El LLM negaba la COMBINACIÓN —no el fármaco— y la
        # negativa se escapaba de esta guarda. Caso real (provider 36, 2026-12-11 13:29):
        #
        #     cliente: "precio por favor de la Amoxicilina con ácido cuavulonico?"
        #     agente : "El catálogo no trae la combinación con ácido clavulánico, pero esto
        #               es lo que tengo en amoxicilina:" + AMOXICILINA 500MG (sin clavulánico)
        #
        # mientras el catálogo tenía CLAVUTRIM CL AMOXICILINA/AC. CLAVULANICO 500/125 ($7) y
        # AMOXICILINA C/AC. CLAVULANICO 875/125 CALOX ($20,00). Negar la presentación pedida
        # ES negar disponibilidad: el cliente se queda sin el antibiótico que sí hay.
        r"|no\s+(?:trae|traen|traemos|maneja|manejamos|cuenta\s+con|contamos\s+con|"
        r"trabajamos|llega|lleg[oó])\b"
        r"[^.\n]{0,60}?\b(?:combinaci[oó]n|esa\s+dosis|esta\s+dosis|esa\s+presentaci[oó]n|"
        r"esa\s+marca|ese\s+principio|ácido|acido)"
        r"|no\s+tiene\s+(?:información|ese|este|ese\s+medicamento|el)"
        r"|sin\s+(?:stock|existencia|disponibilidad)"
        r"|agotado|agotada|agotados"
        r"|no\s+disponible"
    )
    return bool(re.search(negaciones, t))


def _parsear_precio(texto: str) -> float | None:
    """Convierte '$4,10' (Venezuela), '$4.10' o '$4' a float. Devuelve None si
    no es un número plausible."""
    s = texto.strip().replace(" ", "")
    # Venezuela: "4,10" → punto decimal. Estándar: "4.10" → punto decimal.
    # Distinguir "1.234,56" (miles con punto) de "4.10" (decimal con punto).
    if "," in s:
        # Tratar coma como decimal: quitar puntos de miles si existen.
        s = s.replace(".", "").replace(",", ".")
    try:
        return round(float(s), 2)
    except ValueError:
        return None


def _lista_desordenada(texto: str, products: list[dict[str, Any]]) -> bool:
    """True si el texto enumera TODOS los precios reales de la consulta pero
    en un ORDEN distinto al canónico (precio ascendente).

    Caso real: el LLM mostró las 5 presentaciones de ATAMEL sin ordenar por
    precio (3,70 / 4,11 / 4,83 / 4,16 / 2,22). El cliente elige "1" contra la
    lista que VIO (ATAMEL FORTE $3,70), pero el backstop de carrito resuelve
    "opción 1" contra la lista ordenada por precio ($2,22) → agrega el
    producto equivocado. La solución robusta: jamás dejar salir una lista
    desordenada — se reemplaza por la canónica (precio ascendente) antes de
    enviar, así el número que el cliente ve SIEMPRE coincide con last_options.
    """
    if not texto or len(products) < 2:
        return False
    # Precios reales en orden canónico (precio ascendente).
    precios_ordenados = [
        round(float(p.get("precio") or 0), 2)
        for p in sorted(
            products,
            key=lambda p: (p.get("precio") if isinstance(p.get("precio"), (int, float)) else 0),  # type: ignore[arg-type,return-value]
        )
        if p.get("precio")
    ]
    if len(precios_ordenados) < 2:
        return False
    # Precios USD citados en el texto, en el orden de aparición.
    citados = []
    for m in re.finditer(r"\$\s*([0-9][0-9.,]*)", texto):
        v = _parsear_precio(m.group(1))
        if v is not None and v not in precios_ordenados:
            return False  # cita un precio inventado → lo maneja otro backstop
        if v is not None and (not citados or citados[-1] != v):
            citados.append(v)
    # Debe citar TODOS los precios reales (es la lista completa desordenada,
    # no una mención suelta de uno).
    if len(citados) < len(precios_ordenados):
        return False
    return citados != precios_ordenados


def _formato_no_canonico(texto: str, products: list[dict[str, Any]]) -> bool:
    """True si el texto enumera los productos (≥2) pero SIN el formato canónico
    del catálogo: '💊 N. NOMBRE' + precio en línea aparte con USD | Bs.

    Caso real: el LLM respondió con markdown propio ('1. *ATAMEL X 60 ML...*
    - $2.22' con punto decimal, sin 💊, sin Bs). El orden y los precios eran
    correctos → ningún backstop previo actuó, pero el formato viola el estándar
    de presentación (precio venezolano coma decimal + Bs + emoji por opción) y
    el usuario lo espera fijo.

    DEBE ENUMERAR ALGO. Este backstop SUSTITUYE el texto por la lista del catálogo,
    así que solo tiene sentido si el texto ERA una enumeración mal formateada. Antes
    bastaba con que hubiera 2+ productos y el texto no tuviera 💊: una CORTESÍA
    ("¡Con gusto! Que te vaya bien 😊") cumplía ambas condiciones y era reemplazada
    por el catálogo completo. Caso real (conv 2826): el cliente se despidió con "Ok
    gracias pasaré por allá" y recibió NAPROXENO otra vez — la misma lista que ya
    había visto, en lugar del adiós.
    """
    if not texto or len(products) < 2:
        return False
    # El texto tiene que estar ENUMERANDO: varias líneas, o referencias a los
    # productos/precios. Un texto de una sola frase sin ninguna mención no es una
    # enumeración mal formateada, es otra cosa (una cortesía, una pregunta).
    if not _enumera_productos(texto, products):
        return False
    if "💊" not in texto:
        return True
    # Tiene 💊 pero puede faltar el precio en línea aparte (USD | Bs).
    # Canónico: cada opción es '💊 N. ...' seguida de '   $X,XX  |  Bs Y'.
    lineas = [ln for ln in texto.splitlines() if "💊" in ln]
    if len(lineas) < 2:
        return True
    # EL NÚMERO DE OPCIÓN. El formato canónico es '💊 N. NOMBRE', y el número no es
    # decorativo: es lo que el cliente cita para pedir ("quiero 2 cajas de la opción 3").
    #
    # Caso real (FarmaUnion, provider 19): la respuesta traía
    #     💊 GOTAS NASAL (AIRFEN) PEDIATRICA X 15 ML
    #        $6,64  |  Bs 5.820,86
    #     💊 GOTAS NASALES (AIRFEN) X 15 ML ADULT
    #        $7,99  |  Bs 7.009,07
    # El PRECIO estaba bien formado, así que el chequeo de abajo daba 'canónico' y este
    # backstop no actuaba: el cliente recibía opciones SIN numerar y sin el bloque de cierre
    # ('👉 Para agregar al carrito…', '🛒 ¿Otro medicamento?', '✅ LISTO'), imposible de citar.
    sin_numero = [ln for ln in lineas if not re.search(r"💊\s*\d+\s*[.)]", ln)]
    if sin_numero:
        return True
    # Verificar que al menos la mayoría de las opciones tienen la línea de
    # precio en el formato 'USD | Bs' inmediatamente después.
    ok_formato = 0
    lineas_todas = texto.splitlines()
    for ln in lineas:
        idx = lineas_todas.index(ln)
        siguiente = lineas_todas[idx + 1] if idx + 1 < len(lineas_todas) else ""
        if re.search(r"\$.*\|.*Bs", siguiente):
            ok_formato += 1
    return ok_formato < len(lineas)


def _enumera_productos(texto: str, products: list[dict[str, Any]]) -> bool:
    """True si el texto parece estar LISTANDO los productos (no solo mencionarlos).

    Un texto que enumera trae varias líneas o repite la estructura de la lista (números
    de opción, precios, nombres de producto). Una cortesía de una línea, una pregunta, o
    una respuesta conversacional NO enumeran — y por eso no deben ser reemplazadas por la
    lista del catálogo.

    Se usa en los backstops que SUSTITUYEN el texto: sin este filtro cualquier respuesta
    corta con 2+ productos de la consulta anterior entra y el cliente recibe el catálogo
    en vez de la frase que correspondía.
    """
    t = texto.strip()
    if not t:
        return False
    # 3+ líneas con contenido: es una enumeración (la lista canónica o el intento del LLM).
    lineas = [ln for ln in t.splitlines() if ln.strip()]
    if len(lineas) >= 3:
        return True
    # 2 líneas ya es sospechoso de lista si alguna cita un precio.
    if len(lineas) == 2 and re.search(r"\$\s*\d", t):
        return True
    # Una sola línea/parrafo: solo cuenta si enumera con números de opción o cita precios.
    if re.search(r"(?:^|\n)\s*\d{1,2}\s*[.)-]\s+\S", t):
        return True
    if re.search(r"\$\s*\d", t):
        return True
    # O si nombra 2+ productos distintos de la consulta.
    tl = t.lower()
    nombrados = sum(
        1 for p in products
        if str(p.get("producto") or p.get("nombre") or "").lower()[:18] in tl
    )
    return nombrados >= 2


def _cita_precio_inventado(
    texto: str, products: list[dict[str, Any]]
) -> bool:
    """True si el texto cita un precio ($X.XX o Bs) que NO coincide con ningún
    producto del catálogo real. Detecta el caso en que el LLM menciona el
    medicamento (para que el backstop de omisión no actúe) pero inventa
    marcas/precios (p.ej. "PRENATAL Glaxo $4,10" cuando el catálogo tiene
    "ACIDO FOLICO 5MG ... $2,12"). El cliente jamás recibe un precio falso."""
    if not texto or not products:
        return False
    # Precios USD del catálogo, redondeados a 2 decimales (comparación tolerante).
    precios_reales = {
        round(float(p.get("precio") or 0), 2) for p in products if p.get("precio")
    }
    # Buscar todos los precios "$X.XX" en el texto.
    for m in re.finditer(r"\$\s*([0-9][0-9.,]*)", texto):
        citado = _parsear_precio(m.group(1))
        if citado is None:
            continue
        # Si cita un precio y ese precio no está en el catálogo → inventado.
        if citado not in precios_reales:
            return True
    return False


def _menciona_producto(
    texto: str, products: list[dict[str, Any]], term: str
) -> bool:
    """True si el texto menciona el medicamento consultado: el término o el
    nombre de alguno de los productos devueltos por el catálogo."""
    if not texto:
        return False
    t = texto.lower()
    # El término consultado (p.ej. "atamel forte") o una palabra clave suya.
    if term:
        term_low = term.lower()
        if term_low in t:
            return True
        # Palabras significativas del término (>=4 chars) presentes en el texto.
        palabras = [w for w in re.findall(r"[a-záéíóúüñ]+", term_low) if len(w) >= 4]
        if palabras and any(p in t for p in palabras):
            return True
    # Nombre de alguno de los productos (>=4 chars significativos).
    for p in products:
        nombre = str(p.get("producto") or p.get("title") or "").lower()
        palabras = [w for w in re.findall(r"[a-záéíóúüñ]+", nombre) if len(w) >= 4]
        if palabras and any(pw in t for pw in palabras):
            return True
    return False


# Marcadores de media.py. Se quitan ENTEROS (encabezado + instrucciones): un
# marcador de audio va de `[Audio del lead` hasta el cierre del bloque, y sus
# instrucciones intermedias contienen comas y "y" que el backstop de receta
# confundía con una LISTA de medicamentos.
#
# El corte es GREEDY hasta el siguiente `[` (no hasta el primer `]`): los
# marcadores NO anidan, y cortar por el `]` del encabezado
# (`[Audio del lead, transcrita]`) dejaba vivas las instrucciones que siguen.
_RE_MARCADOR_AUDIO = re.compile(
    r"\[(?:Nota de voz|Audio) del lead[^\[]*", re.IGNORECASE | re.DOTALL
)
# Hasta el `]` QUE CIERRA EL MARCADOR. Antes se comía todo lo que viniera después:
# «[El lead mandó una imagen …] Buenas tardes, precio por favor» perdía el mensaje del
# cliente y solo quedaba el OCR (o, si el marcador era otro, quedaban sueltas las
# instrucciones y el backstop las buscaba como fármacos: 'lead adjunta', 'consultalo
# catalogo', 'inventes').
_RE_MARCADOR_EL_LEAD = re.compile(
    r"\[El lead .*?\](?=\s|$)", re.IGNORECASE | re.DOTALL
)
_RE_MARCADOR_DOCUMENTO = re.compile(
    r"\[Documento '[^']*'[^\[]*", re.IGNORECASE | re.DOTALL
)


def _texto_cliente_sin_marcadores(user_text: str) -> str:
    """Devuelve SOLO lo que dijo el cliente, sin los marcadores del sistema.

    `media.py` describe la multimedia con marcadores que son INSTRUCCIONES
    NUESTRAS, no texto del cliente::

        [Audio del lead, transcrita]: "ya llegó la nifedipina de 30 mg". Es una
        CONSULTA del lead: interpreta la transcripción, extrae el/los
        medicamento(s) que pide y consúltalos en el catálogo
        (buscar_medicamento). No inventes disponibilidad.]

    Esos marcadores traen comas y "y" DENTRO de la frase. Al trocearlos, sus
    pedazos parecen una LISTA de fármacos y el backstop de receta los consulta
    como medicamentos. Caso real (tenant 27): un audio que solo decía "ya llegó
    la nifedipina de 30 miligramos" buscó `'audio del lead'` y
    `'extrae medicamento pide'`; el primero cayó por fuzzy en `'leda' ≈ 'seda'`
    y el cliente recibió SUTURA SEDA.

    Este helper extrae los DATOS del cliente que viven dentro de los marcadores
    (la transcripción, el OCR, el caption, el contenido del documento) y
    descarta las instrucciones. Sin marcadores devuelve el texto tal cual.
    """
    if not user_text:
        return ""
    if not re.search(r"\[(?:Nota de voz|Audio|El lead|Documento)\b", user_text,
                     re.IGNORECASE):
        return user_text
    trozos: list[str] = []
    # Transcripción de la nota de voz / audio.
    for m in re.finditer(
        r'(?:Nota de voz|Audio) del lead, transcrita\]:\s*"?([^"\]]+)"?',
        user_text, re.IGNORECASE,
    ):
        trozos.append(m.group(1).strip())
    # OCR de la imagen (puede ser una receta de varias líneas).
    for m in re.finditer(r'OCR de la imagen:\s*"([^"]+)"', user_text,
                         re.IGNORECASE | re.DOTALL):
        trozos.append(m.group(1).strip())
    # Caption que el cliente escribió junto al archivo.
    for m in re.finditer(r'Nota del lead junto a [^:]+:\s*"([^"]+)"', user_text,
                         re.IGNORECASE):
        trozos.append(m.group(1).strip())
    # Documento: el contenido extraído va tras el marcador.
    m = re.search(r'contenido extraído\]:\s*(.+)', user_text,
                  re.IGNORECASE | re.DOTALL)
    if m:
        trozos.append(m.group(1).strip())
    # Texto que el cliente escribió FUERA de los marcadores (una ráfaga puede
    # traer "hola" + un audio). Los marcadores se quitan ENTEROS, incluidas sus
    # instrucciones: si se cortan por el `]` del encabezado
    # (`[Audio del lead, transcrita]`), el resto de la instrucción ("... extrae
    # el/los medicamento(s) que pide ...") queda suelto y el backstop de receta
    # lo vuelve a leer como si fueran fármacos.
    restante = _RE_MARCADOR_AUDIO.sub(" ", user_text)
    restante = _RE_MARCADOR_EL_LEAD.sub(" ", restante)
    restante = _RE_MARCADOR_DOCUMENTO.sub(" ", restante)
    restante = restante.strip()
    if restante:
        trozos.append(restante)
    return "\n".join(t for t in trozos if t)


def _texto_ocr_completo(user_text: str) -> str:
    """Extrae el texto OCR COMPLETO del marcador de imagen (puede tener varias
    líneas: una receta con varios medicamentos).

    'OCR de la imagen: "ESOZ 40 MG\nLEPRIT 25 MG"'
    → 'ESOZ 40 MG\nLEPRIT 25 MG'
    """
    m = re.search(r'OCR de la imagen:\s*"([^"]+)"', user_text, re.IGNORECASE | re.DOTALL)
    if not m:
        return ""
    return m.group(1).strip()


# Muletillas del HABLA (no del texto): una nota de voz viene con saludo,
# cortesía y verbos de conversación ("buenas tardes mi linda, mire en cuanto a
# que salen las lancetas y las tiras reactivas de 50 por favor dame el precio
# ahí te agradezco"). El limpiador de texto no las conoce porque casi nunca se
# escriben, pero al dictar aparecen SIEMPRE. Medido contra el catálogo real: el
# término crudo devolvía 11 productos con basura (SALES DE REHIDRATACION,
# MASCARILLA, ÑAME SALVAJE) donde solo 3 eran pertinentes.
_MULETILLAS_HABLA = {
    # saludos y cortesía
    "buenas", "tardes", "buenos", "dias", "noches", "saludos", "bendiciones",
    "gracias", "agradezco", "agradecida", "agradecido", "favor", "porfa",
    "disculpe", "disculpa", "permiso", "regalame", "regálame", "deme",
    "regalas", "regala", "regalar", "regale", "regalen", "obsequia",
    # apelativos
    "linda", "lindo", "amor", "corazon", "corazón", "mi", "mijo", "mija",
    "senora", "señora", "senor", "señor", "doctor", "doctora", "jefe",
    # verbos de habla / relleno conversacional
    "mire", "mira", "vea", "oiga", "escuchame", "escúchame", "diga", "digame",
    "dígame", "saben", "sabes", "sabia", "sabía", "fijate", "fíjate",
    "salen", "sale", "resulta", "quisiera", "queria", "quería", "necesito",
    "ocupo", "dame", "dime", "decir", "saber", "preguntar", "consultar",
    "ayuda", "ayudame", "ayúdame", "podria", "podría", "puede", "puedes",
    # muletillas y adverbios de habla
    "en", "cuanto", "cuánto", "ahi", "ahí", "aqui", "aquí", "pues", "bueno",
    "este", "esto", "esa", "eso", "verdad", "entonces", "ahora", "luego",
    "te", "le", "les", "nos", "se", "ya", "si", "no", "mas", "más",
}

# F14.1: los apelativos de cortesía se quitan TAMBIÉN del texto escrito (no
# solo del habla). El caso real que lo motivó: "Buenas tardes!! Mi amor que
# precio tiene la nitrofurantoina de 50mg y la vitamina C" extraía
# "amor nitrofurantoina 50mg vitamina" y el token 'amor' validaba "TE AMO
# PRESERV. 3PCS" (un preservativo) como resultado relevante. La lista es la
# MISMA que usa el filtro de relevancia (app/relevancia.py, APELATIVOS): una
# sola fuente para ambas capas.
_MULETILLAS_HABLA = _MULETILLAS_HABLA | _APELATIVOS

# Apelativos que además hay que comparar SIN tilde: el texto escrito llega tal
# cual lo escribió el cliente ("corazón", "papi mío") y las listas están sin
# tildes.
_APELATIVOS_EXTRA = {"mio", "mia", "tuyo", "tuya", "lindo", "linda"}
_APELATIVOS = _APELATIVOS | _APELATIVOS_EXTRA
_MULETILLAS_HABLA = _MULETILLAS_HABLA | _APELATIVOS_EXTRA

_MAPA_TILDES = str.maketrans("áéíóúüñÁÉÍÓÚÜÑ", "aeiouun" + "AEIOUUN")


def _sin_tildes(palabra: str) -> str:
    """La palabra en minúsculas y sin tildes: la clave de comparación.

    El término de salida conserva lo que escribió el cliente ('solunoval
    solución bucal'); las listas de relleno/verbos/apelativos están sin tildes,
    así que la comparación va por esta clave ('corazón' → 'corazon')."""
    return palabra.lower().translate(_MAPA_TILDES)


def _limpiar_transcripcion(texto: str) -> str:
    """Quita el ruido conversacional de una transcripción de voz.

    El habla trae muletillas que el cliente nunca escribe ("buenas tardes mi
    linda, mire en cuanto a que salen las lancetas... dame el precio ahí te
    agradezco"). Pasar eso como consulta ensucia la búsqueda: el matcher del
    catálogo hace SUBSTRING, así que palabras de relleno arrastran productos
    falsos ("dame" → MEBENDAZOL/DAMENZOL, "linda" → CLINDAMICINA, "las" → ACE EN
    POLVO LAS LLAVE). Medido: el término crudo daba 11 productos con basura
    donde solo 3 eran pertinentes.

    Se conservan las palabras "de producto" (fármaco, marca, presentación,
    dosis), que son las únicas que deben llegar al catálogo.
    """
    palabras = re.findall(r"[a-záéíóúüñ0-9]+", texto.lower())
    # QUITAR TILDES ANTES DE COMPARAR contra `_FILLER` y `_MULETILLAS_HABLA`. Esas listas
    # están escritas SIN tildes ("dias", "que", "mas"), pero la transcripción trae las
    # tildes del habla ("días", "qué", "más"). Comparando en crudo no coinciden, así que
    # las muletillas SOBREVIVEN y llegan al catálogo. Caso real (conv 2834):
    #     "Buenos días mi amor, en qué precio tienen la venda sol?..."
    #     → 'días qué venda sol caja trae dos'   ← 'días' y 'qué' se colaron
    # y el catálogo, con el matcher difuso, devolvió GALLETA SODA EL SOL / ADRENALINA SOL /
    # ALUMBRE en vez de las VENDAS. Con 'venda' solo, devuelve las 3 vendas correctas.
    palabras = [_normalizar_tildes(w) for w in palabras]
    # Unidad HABLADA → abreviatura ('miligramos' → 'mg'). Sin esto el número que
    # la precede se descarta por corto y la dosis se pierde (ver UNIDADES_HABLADAS).
    palabras = [_normalizar_unidad(w) for w in palabras]
    # Unidades de dosis/presentación: son CORTAS pero esenciales (mismo bug que
    # el limpiador del término — filtrar por largo descarta "mg" y con él la
    # concentración: "omeprazol 20 mg" → "omeprazol", y el cliente recibe todas
    # las dosis). Nunca se descartan.
    unidades = {
        "mg", "ml", "mcg", "gr", "g", "kg", "ui", "cc",
        "tab", "tabs", "tableta", "tabletas", "cap", "caps", "capsula",
        "capsulas", "jab", "jarabe", "crema", "gel", "spray", "gotas",
        "supositorio", "ovulo", "ovulos", "ampolla", "ampollas", "inyectable",
        "sobre", "sobres", "solucion", "suspension", "pomada", "unguento",
    }
    utiles: list[str] = []
    for w in palabras:
        # Un número es DOSIS (nunca relleno): se conserva siempre.
        if w.isdigit():
            utiles.append(w)
            continue
        # Unidad de dosis/presentación: corta pero imprescindible.
        if w in unidades:
            utiles.append(w)
            continue
        if _sin_tildes(w) in _FILLER or _sin_tildes(w) in _MULETILLAS_HABLA:
            continue
        # Las palabras muy cortas (1-2 letras) son siempre conectores del habla
        # ("a", "y", "de", "el", "mi", "te"), nunca un producto.
        if len(w) < 3:
            continue
        utiles.append(w)
    # COLETILLA DEL HABLA: "la caja TRAE dos", "la caja viene con dos". Es una pregunta
    # conversacional sobre el ENVASE, no parte del nombre del producto. Se corta el término
    # en el patrón, porque dejarlo producía títulos como
    #     EN QUÉ LA VENDA SOL? LA CAJA TRAE DOS
    # (caso real conv 2834): el cliente lee la frase entera como nombre del producto.
    #
    # POR QUÉ POR PATRÓN Y NO POR PALABRA: medido contra el catálogo real, 'caja' es token
    # de 'DIOSMINA-HESPER 450/50 MG CAJA X 10 TAB' y 'dos' de 'FRON DOS KETACONAZOL'. Quitar
    # esas palabras sueltas rompería esas búsquedas. Lo que NO existe es la secuencia
    # 'caja' + verbo de habla, así que cortar ahí es seguro.
    corte = re.search(
        r"\b(?:caja|empaque|envase|frase)\s+(?:trae|tiene|viene|traen|tienen|vienen)\b",
        " ".join(utiles),
    )
    if corte:
        utiles = " ".join(utiles)[: corte.start()].split()
    return " ".join(utiles)


def _medicamentos_de_transcripcion(texto: str) -> list[str]:
    """Medicamentos REALES dentro de la transcripción de una nota de voz.

    POR QUÉ NO SIRVE EL TROCEO NORMAL: el habla es una frase conversacional con comas, no
    una receta. Trocear por comas/y produce piezas que no son medicamentos. Caso real
    (conv 2834), "Buenos días mi amor, en qué precio tienen la venda sol? La caja trae dos,
    verdad?" daba:
        ['días amor', 'en qué la venda sol? La caja trae dos', 'verdad']
    y el cliente recibió "⚠️ No disponibles en el catálogo: DÍAS AMOR, VERDAD" con el
    título "EN QUÉ LA VENDA SOL? LA CAJA TRAE DOS" — el saludo, la coletilla y la pregunta
    entera presentados como medicamentos.

    CÓMO: cada pieza se pasa por el pipeline de AUDIO (limpiar el ruido del habla + extraer
    el término) y se exige que parezca un medicamento de verdad. Las piezas que quedan
    vacías o son frases se descartan. Medido: así 0 de 5 consultas habladas se trocean,
    mientras las 3 recetas habladas reales ('necesito esoz, leprit y evigax') siguen
    devolviendo sus 3 medicamentos.

    Devuelve [] cuando no hay 2+ medicamentos: una consulta de UN medicamento no es una
    receta y debe seguir el camino normal (que ya limpia la transcripción).
    """
    if not texto:
        return []
    piezas = [p.strip() for p in _lineas_lista_medicamentos(texto) if p.strip()]
    if len(piezas) < 2:
        return []
    out: list[str] = []
    for p in piezas:
        # El pipeline del audio: quita muletillas del habla y verbos de consulta.
        limpio = _extraer_termino_medicamento(_limpiar_transcripcion(p))
        if not limpio:
            continue
        # Descartar frases ('en qué la venda sol caja trae dos' no es un medicamento).
        if not _termino_es_medicamento_plausible(limpio):
            continue
        if limpio not in out:
            out.append(limpio)
    # Menos de 2 medicamentos REALES no es una receta.
    return out if len(out) >= 2 else []


def _texto_transcripcion_completo(user_text: str) -> str:
    """Extrae el texto de la transcripción del marcador de nota de voz/audio.

    '[Nota de voz del lead, transcrita]: "quería saber atamel forte"'
    → 'quería saber atamel forte'
    También tolera el marcador sin comillas (formato anterior).
    """
    m = re.search(
        r"(?:Nota de voz|Audio) del lead, transcrita\]:\s*\"([^\"]+)\"",
        user_text,
        re.IGNORECASE,
    )
    if m:
        return m.group(1).strip()
    m2 = re.search(
        r"(?:Nota de voz|Audio) del lead, transcrita\]:\s*([^\n\]]+)",
        user_text,
        re.IGNORECASE,
    )
    return m2.group(1).strip() if m2 else ""


def _extraer_termino_transcripcion(user_text: str) -> str | None:
    """Extrae el/los medicamento(s) de la transcripción de una nota de voz.

    '[Nota de voz del lead, transcrita]: "quería saber atamel forte"'
    → 'atamel forte'
    Si menciona varios, devuelve el primero (el resto se resuelven en el
    siguiente turno / flujo de receta).
    """
    texto = _texto_transcripcion_completo(user_text)
    if not texto:
        return None
    # PRIMERO quitar el ruido del habla ("buenas tardes mi linda mire en cuanto a
    # que salen... dame el precio ahí te agradezco"), que el limpiador de texto
    # no conoce porque casi nunca se escribe. Si no se quita, esas palabras
    # llegan al catálogo y arrastran productos falsos ("dame"→MEBENDAZOL).
    limpio = _limpiar_transcripcion(texto)
    if not limpio:
        return None
    # _extraer_termino_medicamento limpia verbos de consulta y relleno
    # ("quería saber atamel forte" → "atamel forte").
    term = _extraer_termino_medicamento(limpio)
    if not term:
        return None
    # Si lo que queda son SOLO palabras de relleno ("nada", "gracias"),
    # no es una consulta de medicamento.
    palabras = set(re.findall(r"[a-záéíóúüñ0-9]+", term.lower()))
    if palabras and palabras <= _FILLER:
        return None
    # Tras quitar el ruido puede quedar solo un número ("...de 50"): eso es la
    # DOSIS que el cliente mencionó, pero sin fármaco no hay nada que buscar.
    # Devolverlo consultaría el catálogo por "50" y traería basura.
    if all(p.isdigit() for p in term.split()):
        return None
    return term


# --------------------------------------------------------------------------- #
# ¿El OCR de una imagen es UNA CAJA o una RECETA de varios medicamentos?
# --------------------------------------------------------------------------- #
# Caso real (provider 27, 2026-10): la foto de UNA caja de TRIMIC FORTE L produjo 27
# productos en 3 bloques. Los encabezados de la respuesta eran EXACTAMENTE las 3 líneas
# del OCR ('TRIMIC FORTE L' / 'Metronidazol 750 mg, Miconazol 200 mg, Lidocaína 100 mg'
# / '7 óvulos (supositorios vaginales)'): el backstop de receta había troceado la
# descripción de UN medicamento y consultado el catálogo 3 veces.
#
# Una CAJA describe UN producto: su nombre, sus principios activos y su presentación.
# Una RECETA (varias cajas o una lista) trae VARIOS nombres comerciales independientes.
_LINEAS_DESCRIPTIVAS = (
    # etiquetas de campo del envase
    "principio activo", "principios activos", "principio activo y concentración",
    "concentración", "concentracion", "concentracin", "presentación", "presentacion",
    "presentacin", "contenido neto", "forma farmacéutica", "forma farmaceutica",
    "vía de administración", "via de administracion", "registro sanitario",
    "laboratorio", "fabricante", "indicaciones", "composición", "composicion",
    "dosis", "descripción", "descripcion", "código", "codigo", "cpe",
    # texto promocional/del envase
    "antibiótico", "antibiotico", "antimicótico", "antimicotico", "antiprotozoario",
    # ETIQUETAS DE USO: describen para quién/cómo es, no son otro medicamento.
    # 'USO PEDIÁTRICO' salía como un grupo propio en la foto del frasco de amoxicilina
    # (provider 32, 2026-10-29).
    "uso pediátrico", "uso pediatrico", "uso adulto", "uso oral", "uso tópico", "uso topico",
    "uso vaginal", "uso oftálmico", "uso oftalmico", "vía oral", "via oral",
    "vía de administración oral", "polvo para", "polvo para suspensión",
    "polvo para suspension", "suspensión oral", "suspension oral", "solución oral",
    "solucion oral", "para suspensión oral", "para suspension oral",
)
# Una línea que empieza por una FORMA farmacéutica es presentación del mismo producto.
_RE_SOLO_FORMA = re.compile(
    r"^\s*\d*\s*(?:óvulos?|ovulos?|supositorios?|cápsulas?|capsulas?|tabletas?|"
    r"comprimidos?|sobres?|ampollas?|frascos?|tubos?|gotas?|crema|gel|polvos?|"
    r"suspensión|suspension|solución|solucion|jarabe|emulsión|emulsion)\b",
    re.IGNORECASE,
)


_PALABRAS_PRESENTACION_ENVASE = {
    "tab", "tabs", "tableta", "tabletas", "caps", "capsula", "capsulas",
    "comp", "comprimido", "comprimidos", "gragea", "grageas", "sobre", "sobres",
    "ampolla", "ampollas", "vial", "viales", "und", "unid", "unidad", "unidades",
    "ml", "gr", "g", "mg", "mcg", "ui", "recubierta", "recubiertas", "recubierto",
    "recubiertos", "masticable", "masticables", "efervescente", "efervescentes",
    "frasco", "pomo", "tubo", "blister", "sachet", "stick", "sticks", "vial",
}


_RE_CODIGO_NOMBRE = re.compile(r"^[a-z]+\d{1,3}$")


def _ES_FORMA_FARMACEUTICA(w: str) -> bool:
    """¿La palabra es nombre de forma farmacéutica ('tableta', 'susp', 'jbe')?"""
    return bool(re.match(
        r"^(tab|tabs|tableta|tabletas|caps?|c[aá]psulas?|comp|comprimidos?|grageas?|"
        r"sob|sobre|sobres|susp|suspension|jbe|jarabes?|crema|gel|pomada|unguent|"
        r"[oó]vulo|ovulos|ovu|supositorios?|spray|solucion|sol|colirio|ampolla|ampollas|"
        r"inyectable|granulado|elixir|locion|shampoo|parche|parches)$",
        w,
    ))


_RE_DECLARA_ENVASE = re.compile(
    r"(?i)\b(tabletas?|tabs?|c[aá]psulas?|caps?|comprimidos?|comp|grageas?|sobres?|"
    r"ampollas?|viales?|vial)\b"
)


_RE_DOSIS_EN_LINEA = re.compile(r"\d+(?:[.,]\d+)?\s*(?:mg|mcg|gr|g|ml|ui|meq)\b", re.I)


def _linea_trae_dosis(linea: str) -> bool:
    return bool(_RE_DOSIS_EN_LINEA.search(linea or ""))


_RE_CONTEO_ENVASE = re.compile(
    r"(?i)\s*\b\d+\s*(tab|tabs|tabletas?|caps?|c[aá]psulas?|comp|comprimidos?|grageas?|"
    r"sobres?|ampollas?|viales?|und|unidades?)\b"
)
_RE_ADJ_ENVASE = re.compile(r"(?i)\s*\b(recubiert[oa]s?|masticables?|efervescentes?)\b")


def _termino_de_un_envase(termino: str) -> str:
    """'metformina 500 mg 30 tabletas recubiertas' → 'metformina 500 mg'.

    El conteo y el adjetivo del envase no son parte del nombre: dejarlos en el término
    producía avisos absurdos del tipo '⚠️ No tengo RECUBIERTAS. De METFORMINA 500 MG 30
    TABLETAS hay esto:' (provider 32, 2026-10-30).
    """
    limpio = _RE_CONTEO_ENVASE.sub(" ", termino or "")
    # 'dapagliflozina 10 mg tabletas recubiertas' no trae conteo: la palabra del envase va
    # sola y también sobra.
    limpio = re.sub(
        r"(?i)\s*\b(tabletas?|c[aá]psulas?|comprimidos?|grageas?|sobres?|ampollas?|"
        r"viales?)\b",
        " ",
        limpio,
    )
    limpio = _RE_ADJ_ENVASE.sub(" ", limpio)
    # Un CONTEO huérfano al final ('metformina 500 mg 30'): el número quedó separado de su
    # 'tabletas' al limpiar el término.
    limpio = re.sub(r"\s+\d{1,3}\s*$", "", limpio)
    limpio = re.sub(r"\s{2,}", " ", limpio).strip(" ,-")
    return limpio or termino


def _todas_las_lineas(ocr: str) -> list[str]:
    return [ln.strip() for ln in (ocr or "").splitlines() if ln.strip()]


def _terminos_por_envase(raw: list[str]) -> list[str]:
    """Un término por ENVASE cuando la foto trae varias cajas.

    Soporta los dos formatos que devuelve el OCR con la misma foto:

        Metformina 500 mg 30 tabletas recubiertas          ← todo en una línea
        Metformina / 500 mg / 30 tabletas recubiertas      ← en tres líneas

    El nombre pendiente se cierra con la dosis de su bloque y se limpia el conteo del envase.
    """
    out: list[str] = []
    pendiente = ""
    dosis_pend = ""
    for ln in raw:
        # La DOSIS va ANTES que la presentación: '500 mg' es una línea de presentación por
        # vocabulario ('mg') y quedaba descartada, así que el nombre se cerraba sin dosis.
        if _es_solo_dosis_y_forma(ln):
            # Solo la DOSIS ('500 mg') se guarda. '30 tabletas recubiertas' también es
            # "solo dosis y forma" y, si se guardaba, pisaba la dosis y el término quedaba
            # en 'metformina' a secas.
            if _linea_trae_dosis(ln) and pendiente and not _linea_trae_dosis(pendiente):
                dosis_pend = ln
            continue
        if _es_linea_descriptiva(ln) or _es_linea_de_presentacion(ln):
            continue
        term = _limpiar_termino_medicamento(ln) or ln.lower()
        if not term:
            continue
        if _linea_trae_dosis(ln):
            out.append(_termino_de_un_envase(term))
            pendiente, dosis_pend = "", ""
        else:
            if pendiente:
                out.append(_termino_de_un_envase(f"{pendiente} {dosis_pend}".strip()))
            pendiente, dosis_pend = term, ""
    if pendiente:
        out.append(_termino_de_un_envase(f"{pendiente} {dosis_pend}".strip()))
    vistos: set[str] = set()
    unicos: list[str] = []
    for m in out:
        nucleo = (m.split() or [""])[0].lower()
        if nucleo and nucleo not in vistos:
            vistos.add(nucleo)
            unicos.append(m)
    return unicos


def _son_varios_envases(lineas: list[str]) -> bool:
    """¿La foto tiene VARIOS envases (una caja por renglón) o UNA caja de combinación?

    Dos señales, y basta con una:

    1. La presentación declarada más de una vez ('30 tabletas recubiertas').
    2. La PRIMERA línea ya trae dosis y hay 2+ líneas con dosis. En una caja de combinación
       el primer renglón es la MARCA a secas ('Fin-Al-Grip FORTE', 'UROCIT', 'RIVAROXABAN')
       y las dosis vienen en los componentes de abajo; en una foto de varias cajas cada
       renglón es un producto completo ('Metformina 500 mg', 'Dapagliflozina 10 mg'…).

    La señal 2 existe porque el OCR a veces omite la presentación: medido con la foto de 4
    cajas, una de cada cuatro pasadas devolvía solo 'Metformina 500 mg / Dapagliflozina
    10 mg / …' y el agente volvía a cotizar una sola.
    """
    if not lineas:
        return False
    # Una caja de COMBINACIÓN también declara dosis en varios renglones (el nombre arriba
    # y la composición abajo: "Flebosmin 450 mg - 50 mg" / "Diosmina 450 mg - Hesperidina
    # 50 mg"). La señal de "varios envases" la partía en dos medicamentos.
    if media.es_caja_con_composicion("\n".join(lineas)):
        return False
    if _declaraciones_de_envase(lineas) >= 2:
        return True
    con_dosis = sum(1 for ln in lineas if _linea_trae_dosis(ln))
    return con_dosis >= 2 and _linea_trae_dosis(lineas[0])


def _declaraciones_de_envase(lineas: list[str]) -> int:
    """¿Cuántas líneas declaran el contenido de UN envase ('30 tabletas recubiertas')?

    Una CAJA lo declara UNA vez. Cuatro cajas en la misma foto lo declaran CUATRO veces
    (caso real, provider 32, 2026-10-30: metformina + dapagliflozina + losartán +
    hidroclorotiazida en una sola imagen se cotizaron como UN producto y el cliente solo
    vio la metformina).
    """
    total = 0
    for ln in lineas:
        l = ln or ""
        if not _RE_DECLARA_ENVASE.search(l):
            continue
        # '"(10 mEq por tableta)"' describe la DOSIS POR UNIDAD, no el contenido del envase:
        # contarla hacía que la caja del UROCIT pareciera dos envases.
        if re.search(r"\(\s*\d", l) or re.search(
            r"(?i)\b(por|per)\s+(tabletas?|c[aá]psulas?|comprimidos?)", l
        ):
            continue
        if not re.search(r"\d", l):
            continue
        total += 1
    return total


def _es_solo_dosis_y_forma(termino: str) -> bool:
    """¿El término NO nomtra fármaco: es solo números, unidades y formas?

    '1080 mg tableta' y '10 meq tableta' no son medicamentos: el catálogo no puede
    responder nada útil y el matcher difuso empareja 'meq' con lo primero que pille
    (ACHICORIA AD. MEQ, provider 32, 2026-10-29 21:21, para la foto del UROCIT).
    """
    palabras = re.findall(r"[a-záéíóúüñ0-9]+", (termino or "").lower())
    if not palabras:
        return True
    unidades = {
        "mg", "ml", "mcg", "gr", "g", "cc", "ui", "kg", "meq",
        "tab", "tabs", "cap", "caps", "comp", "sob", "sobre", "amp", "vial", "und",
        "mg/g", "meqs",
    }
    residuo = [
        w for w in palabras
        if not w.isdigit()
        and w not in _PALABRAS_PRESENTACION_ENVASE
        and w not in unidades
        and not _ES_FORMA_FARMACEUTICA(w)
    ]
    return not residuo


def _es_linea_de_presentacion(linea: str) -> bool:
    """¿La línea dice el CONTENIDO del envase ('10 Tabletas Recubiertas', 'X 60 ML')?

    Es la firma de una CAJA: una receta escrita no termina con "10 tabletas recubiertas".

    Caso real (provider 32, 2026-10-29): la foto del FIN-AL-GRIP FORTE (paracetamol 500 mg +
    fenilefrina 10 mg + cetirizina 5 mg + dextrometorfano 15 mg, 10 tabletas recubiertas) se
    leyó como CINCO medicamentos: cotizó el FIN-AL-GRIP FORTE y además avisó "No disponibles:
    FENILEFRINA 10 MG, DEXTROMETORFANO 15 MG" y ofreció un PARACETAMOL en ampolla y una
    CETIRIZINA en jarabe. La caja no se reconocía porque la cobertura de componentes exige
    que el TÍTULO del catálogo los nombre, y "FIN-AL-GRIP FORTE" no nombra ninguno.
    """
    l = _normalizar_tildes((linea or "").strip().lower())
    l = re.sub(r"^[•·\-\*\u2022●○◦▪▫■□‣∙❖►▶◆◇\u2060\u200b\ufeff]+\s*", "", l)
    # 1) número + nombre del envase ('100 tabletas de liberación prolongada',
    #    '10 tabletas recubiertas'): la frase puede seguir y sigue siendo presentación.
    if re.match(
        r"^\d+\s*[-.,]?\s*"
        r"(tabs?|tabletas?|c[aá]ps?|c[aá]psulas?|comp|comprimidos?|grageas?|sobre?s?|"
        r"ampollas?|viales?|vial|frasco?s?|pomo?s?|tubo?s?|und?s?|unid|sticks?|blister)",
        l,
    ):
        return True
    # 2) todos los términos son vocabulario de envase ('X 60 ml', 'cont. net: 60 ml').
    palabras = re.findall(r"[a-z]+", l)
    if not palabras:
        return False
    return all(w in _PALABRAS_PRESENTACION_ENVASE for w in palabras)


def _es_linea_descriptiva(linea: str) -> bool:
    """¿La línea describe el MISMO producto (no es otro medicamento)?

    'Principio activo: Metronidazol' → sí (descripción)
    'Presentación: 7 óvulos'         → sí
    '7 óvulos (supositorios vaginales)' → sí (solo forma)
    'LEPRIT 25 MG'                   → NO (es un medicamento propio)
    """
    l = linea.strip().lower()
    if not l:
        return True
    # Un bullet del envase ('• Antibiótico', '- Antimicótico') describe el producto.
    l = re.sub(r"^[•·\-\*\u2022●○◦▪▫■□‣∙❖►▶◆◇\u2060\u200b\ufeff]+\s*", "", l)
    if any(l.startswith(e) or f"{e}:" in l for e in _LINEAS_DESCRIPTIVAS):
        return True
    if _RE_SOLO_FORMA.match(l):
        return True
    # '7 óvulos (supositorios vaginales)' — cantidad + forma + paréntesis
    if re.match(r"^\s*\d+\s+\w+\s*\(", l):
        return True
    return False


def _lineas_candidatas_medicamento(ocr: str) -> list[str]:
    """Líneas del OCR que podrían ser un MEDICAMENTO independiente."""
    return [
        l.strip() for l in (ocr or "").splitlines()
        if l.strip() and not _es_linea_descriptiva(l)
    ]


_RE_DOSIS_ENVASE = re.compile(
    r"(\d+(?:[.,]\d+)?)\s*(mg|mcg|gr|g|ml|ui)\b", re.IGNORECASE
)


def _dosis_unica_del_envase(lineas: list[str]) -> str:
    """La concentración del envase SI hay UNA sola ('20 mg').

    Caso real (provider 32, 2026-10-29): la foto del RIVAROXABAN 20 mg devolvía la lista de
    15 mg SIN decir que la de 20 no está — porque el término de la caja se quedaba en
    'rivaroxaban' y la dosis que el cliente veía en la caja se perdía. Con la dosis en el
    término, `_aviso_dosis_agotada` avisa: "No tengo de 20 mg. Lo tengo en: 15 mg".

    Si hay VARIAS concentraciones (combinaciones tipo '400 mg - 57 mg/5 ml') se devuelve ''
    para no ensuciar el término.
    """
    vistas: list[str] = []
    for linea in lineas:
        for m in _RE_DOSIS_ENVASE.finditer(linea or ""):
            valor = f"{m.group(1).replace(',', '.')} {m.group(2).lower()}"
            if valor not in vistas:
                vistas.append(valor)
    return vistas[0] if len(vistas) == 1 else ""


_RE_ALTERNATIVAS = re.compile(r"\s/\s|\s+o\s+", re.IGNORECASE)


async def _resolver_alternativas_de_receta(
    lineas: list[str], meds: list[str], buscar: Any
) -> list[str]:
    """Cambia cada línea con alternativas ('A / B o C') por la PRIMERA marca que exista.

    No se inventan marcas: si ninguna está en el catálogo, se deja el primer candidato para
    que el mensaje pueda decir honestamente que no está.
    """
    con_alternativas = [ln for ln in lineas if _RE_ALTERNATIVAS.search(ln or "")]
    if not con_alternativas:
        return meds
    nuevos: list[str] = []
    for ln in lineas:
        if not _RE_ALTERNATIVAS.search(ln or ""):
            continue
        sin_par = re.sub(r"\([^)]*\)", " ", ln)
        candidatos = [
            c.strip(" .-,;")
            for c in _RE_ALTERNATIVAS.split(sin_par)
            if c and c.strip(" .-,;")
        ]
        elegido = ""
        for cand in candidatos:
            term = _limpiar_termino_medicamento(cand) or cand.lower()
            if not term or _es_solo_dosis_y_forma(term):
                continue
            try:
                prods = await buscar(term)
            except Exception:  # noqa: BLE001
                prods = []
            if prods:
                elegido = term
                logger.info("receta: alternativa '%s' → '%s' (está en el catálogo)", cand, term)
                break
        if not elegido and candidatos:
            elegido = _limpiar_termino_medicamento(candidatos[0]) or candidatos[0].lower()
            logger.info("receta: ninguna alternativa de '%s' está — aviso con la primera", ln[:40])
        if not elegido:
            continue
        # Sustituye el término que salió de ESTA línea (si salió) y no lo duplica.
        ya = [m for m in meds if elegido.split()[0] in m.lower()]
        if ya:
            for m in ya:
                meds[meds.index(m)] = elegido
            continue
        nuevos.append(elegido)
    return meds + nuevos


async def _medicamentos_de_ocr(
    ocr: str, buscar: Any
) -> tuple[list[str], str]:
    """Interpreta el OCR: UNA caja (1 medicamento) o una RECETA (varios).

    Devuelve `(terminos, motivo)`. `buscar` es un callable async que consulta el
    catálogo (`nombre -> list[str]` de nombres de producto).

    El discriminador está VERIFICADO contra el catálogo, porque la estructura del texto
    sola no basta (un OCR de caja sin etiquetas parece una lista):
      · si el NOMBRE de la caja está en el catálogo y ALGÚN producto suyo cubre también
        los demás componentes del OCR → esos componentes son del MISMO envase → es una
        caja, se consulta UNA vez con el nombre (lo más discriminante);
      · si no, es una RECETA y se trocea como siempre.

    Medido: TRIMIC FORTE L (caja) → 1 término; ESOZ/LEPRIT, ACETAMINOFEN/IBUPROFENO/
    OMEPRAZOL y LOSARTAN/METFORMINA/ATORVASTATINA (recetas) → 3 términos cada una.
    """
    # RECETA CON INDICACIONES. Una receta —escrita a mano sobre todo— trae, por cada
    # fármaco, su pauta ("Tomar 1 capsula cada 8 horas por 7 dias", "Dale 8 cc c/12 hrs
    # por 7 dias"). Cuando el OCR la devuelve como un párrafo, `_lineas_candidatas_medicamento`
    # ve UNA sola línea, `componentes` queda vacío y la regla de "caja" la reducía a UN
    # medicamento: el cliente pedía dos y solo recibía el último (provider 33, 2026-11-27).
    # La caja NO lleva pautas, así que esta señal no la confunde con una receta.
    if _pautas_en_ocr(ocr) >= 2:
        terminos = _parsear_medicamentos_receta(ocr)
        distintos = {_clave_busqueda(t) for t in terminos if t}
        if len(distintos) >= 2:
            return terminos, f"receta con pautas ({len(distintos)} fármacos)"

    # UNA CAJA CON SU COMPOSICIÓN es UN medicamento (el nombre comercial). Los
    # componentes ("Diosmina 450 mg - Hesperidina 50 mg") son la fórmula, no una lista.
    if media.es_caja_con_composicion(ocr) and _pautas_en_ocr(ocr) < 2:
        _marca = media.marca_de_caja(ocr)
        if _marca:
            return [_marca], "caja (el envase declara su composición)"

    lineas = _lineas_candidatas_medicamento(ocr)
    if not lineas:
        return [], "sin líneas claras"

    nombre = _limpiar_etiquetas_ocr(lineas[0]) or lineas[0]
    term = " ".join(re.findall(r"[a-záéíóúüñ0-9]+", nombre.lower()))
    componentes = lineas[1:]

    # VARIOS ENVASES EN LA MISMA FOTO. Cuatro cajas apiladas declaran su presentación cuatro
    # veces; una caja de combinación la declara una sola vez. Sin esto, la regla de
    # "un producto cubre los componentes" se cumplía por palabras genéricas ('tabletas',
    # 'recubiertas') y las cuatro cajas se cotizaban como UNA.
    # OJO: la señal se cuenta sobre el OCR CRUDO. Con la misma foto, el OCR puede devolver
    # cada caja en UNA línea o en TRES ('Metformina' / '500 mg' / '30 tabletas recubiertas');
    # en el formato de tres líneas, `_lineas_candidatas_medicamento` se queda solo con los
    # nombres y la presentación desaparece, así que contar sobre las candidatas volvía a
    # colapsar las cuatro cajas en una (medido en producción, 2026-10-30).
    if componentes and _son_varios_envases(_todas_las_lineas(ocr)):
        meds_multi = _terminos_por_envase(_todas_las_lineas(ocr))
        if len(meds_multi) >= 2:
            meds_multi = await _resolver_alternativas_de_receta(lineas, meds_multi, buscar)
            return meds_multi, "varios envases (cada uno declara su presentación)"

    if term:
        try:
            productos = await buscar(term)
        except Exception:  # noqa: BLE001
            productos = []
        if productos:
            if not componentes:
                # RECETA EN UNA SOLA LÍNEA: el OCR no trae saltos, así que el «nombre» es
                # toda la receta («IBECAR 150MG IRBESARTAN 150MG GLUTAPTIN MET 50 500MG…»).
                # Se parte por «nombre + dosis» en vez de buscar el texto entero.
                _partes = _partir_ocr_en_medicamentos(ocr)
                if len(_partes) >= 2:
                    return _partes, f"receta en una línea ({len(_partes)} fármacos)"
                return [term], "caja (el OCR solo trae el nombre)"

            # ¿algún producto del catálogo cubre TAMBIÉN los otros componentes?
            #
            # SOLO cuentan los componentes con palabra ÚTIL (≥5 letras) y que no sean
            # descriptivos: así el laboratorio ('QUIM-FAR' → quim/far de 4 y 3 letras) y
            # las etiquetas ('POLVO PARA SUSPENSIÓN ORAL', 'USO PEDIÁTRICO') no impiden
            # reconocer la caja. Antes exigía cubrirlos TODOS y ninguna caja daba «caja».
            # Un componente solo cuenta si puede ser OTRO medicamento: se descartan las
            # etiquetas, las SALES ('clorhidrato', que la caja imprime bajo el nombre), las
            # categorías ('antialérgico') y el LABORATORIO ('CALOX', 'QUIM-FAR').
            from app.tools import (  # noqa: PLC0415
                _PALABRAS_FUNCIONALES as _FUNC,
                _SALES_FARMACEUTICAS as _SALES,
                _CATEGORIAS_TERAPEUTICAS as _CATS,
            )

            def _comp_es_otro_farmaco(comp: str) -> bool:
                # SIN TILDES: las listas guardan 'generico'/'antialergico' y la caja escribe
                # 'Genérico'/'Antialérgico'; sin normalizar no se reconocían y la caja de una
                # FEXOFENADINA se partía en dos medicamentos.
                palabras = [
                    _normalizar_tildes(w)
                    for w in re.findall(r"[a-záéíóúüñ]{5,}", comp.lower())
                ]
                if not palabras:
                    return False
                if all(w in _SALES or w in _CATS or w in _FUNC for w in palabras):
                    return False
                # `_es_nombre_de_laboratorio` espera dicts con 'producto'/'laboratorio';
                # el `buscar` de este módulo devuelve nombres. Se normaliza aquí.
                _prods = [
                    x if isinstance(x, dict) else {"producto": str(x)} for x in productos
                ]
                if _es_nombre_de_laboratorio(comp, _prods):
                    return False
                return True

            utiles_componentes = [
                comp for comp in componentes
                if not _es_linea_descriptiva(comp) and _comp_es_otro_farmaco(comp)
            ]
            def _palabras_de_farmaco(comp: str) -> list[str]:
                # Las palabras de presentación ('tabletas', 'recubiertas', 'cápsulas') NO
                # identifican a otro fármaco: con ellas la cobertura se cumplía sola y
                # cuatro cajas distintas pasaban por una. Ver `_declaraciones_de_envase`.
                return [
                    w for w in re.findall(r"[a-záéíóúüñ]{5,}", comp.lower())
                    if w not in _PALABRAS_PRESENTACION_ENVASE
                ]

            for prod in productos:
                if all(
                    (not _palabras_de_farmaco(comp))
                    or any(es_relevante(w, prod) for w in _palabras_de_farmaco(comp))
                    for comp in utiles_componentes
                ):
                    # El término lleva también los componentes que el producto cubre
                    # ('AMOXICILINA' + 'ÁCIDO CLAVULÁNICO'): buscar solo 'amoxicilina'
                    # devuelve la monoterapia mezclada con la combinación.
                    completo = " ".join([nombre] + utiles_componentes)
                    term_caja = " ".join(
                        re.findall(
                            r"[a-záéíóúüñ0-9]+",
                            _limpiar_etiquetas_ocr(completo).lower(),
                        )
                    )
                    base = term_caja or term
                    dosis_env = _dosis_unica_del_envase(lineas)
                    if dosis_env and dosis_env not in base:
                        base = f"{base} {dosis_env}"
                    return [base], (
                        "caja (un producto cubre los componentes del envase)"
                    )

    # ANTES DE RENDIRSE: ¿el envase se llama con TODOS los componentes juntos?
    # La búsqueda por el primer nombre devuelve solo la monoterapia (medido: 'amoxicilina'
    # trae 19 presentaciones sueltas y NINGUNA de la combinación, que es lo que había en la
    # foto), así que la cobertura no encuentra producto. Si el nombre completo SÍ existe en
    # el catálogo, entonces el envase es UN producto.
    # Los componentes con PALABRA (≥5 letras) son los que pueden formar parte del nombre;
    # '60 ml' o '400 mg - 57 mg/5 ml' son volumen/dosis y solo ensucian la búsqueda.
    componentes_nombre = [
        c for c in lineas[1:]
        if not _es_linea_descriptiva(c) and re.findall(r"[a-záéíóúüñ]{5,}", c.lower())
    ]
    if term and componentes_nombre:
        completo = " ".join([nombre] + componentes_nombre)
        term_completo = " ".join(
            re.findall(r"[a-záéíóúüñ0-9]+", _limpiar_etiquetas_ocr(completo).lower())
        )
        if term_completo and term_completo != term:
            try:
                prods_completo = await buscar(term_completo)
            except Exception:  # noqa: BLE001
                prods_completo = []
            # NO basta con que la búsqueda devuelva algo (el matcher es difuso: con
            # 'esoz leprit bumetin' devuelve productos sueltos y una RECETA de 3 se
            # colapsaba en una). El producto tiene que cubrir TODAS las palabras de todos
            # los componentes.
            # Incluye TAMBIÉN las palabras del NOMBRE: si solo se exigen las del
            # componente, 'LOSARTAN 50 MG / METFORMINA 850 MG' (dos medicamentos) se
            # colapsaba en uno porque hay productos de metformina.
            todas = [
                w
                for c in [nombre] + componentes_nombre
                for w in re.findall(r"[a-záéíóúüñ]{5,}", c.lower())
            ]
            if prods_completo and todas and any(
                all(es_relevante(w, p) for w in todas) for p in prods_completo
            ):
                dosis_env = _dosis_unica_del_envase(lineas)
                base = term_completo
                if dosis_env and dosis_env not in base:
                    base = f"{base} {dosis_env}"
                return [base], (
                    "caja (el envase se llama con todos los componentes)"
                )

    # ANTES DE RENDIRSE, LA ÚLTIMA SEÑAL DE CAJA: el envase declara su contenido.
    #
    # Caso real (provider 32, 2026-10-29): la foto del FIN-AL-GRIP FORTE (paracetamol 500 mg +
    # fenilefrina 10 mg + cetirizina 5 mg + dextrometorfano 15 mg, 10 tabletas recubiertas) se
    # leyó como CINCO medicamentos: cotizó la caja y además avisó "No disponibles: FENILEFRINA
    # 10 MG, DEXTROMETORFANO 15 MG" y ofreció un PARACETAMOL en ampolla IV y una CETIRIZINA en
    # jarabe. La cobertura de componentes falla aquí porque el título del catálogo no nombra
    # ninguno ('FIN-AL-GRIP FORTE'), pero una receta escrita no termina en "10 tabletas
    # recubiertas". Se comprueba sobre el OCR CRUDO: `_lineas_candidatas_medicamento` filtra
    # esa línea por descriptiva.
    #
    # Va DESPUÉS de la cobertura a propósito: 'AMOXICILINA + ÁCIDO CLAVULÁNICO' también declara
    # su presentación, y ahí el término bueno es el de los componentes ('amoxicilina acido
    # clavulanico'), no la mono-terapia.
    if term and componentes:
        _todas = [ln.strip() for ln in (ocr or "").splitlines() if ln.strip()]
        if any(_es_linea_de_presentacion(ln) for ln in _todas):
            # SIN la dosis del envase: el catálogo puede escribir la MISMA presentación
            # en otra escala ('1080 mg de citrato = UROCIT LP 10MG'), y meter la dosis
            # del paquete produce "⚠️ No tengo de 1080 mg. Lo tengo en: 10 mg" sobre el
            # MISMO producto que el cliente está sosteniendo en la mano.
            return [term], "caja (el envase declara su presentación)"

    # Receta: se devuelven las líneas como medicamentos independientes, con la misma
    # lógica que ya usaba el backstop.
    #
    # Se reusan las líneas YA FILTRADAS: pasar el OCR crudo colaba 'POLVO SUSPENSION' y
    # 'USO PEDIATRICO' como medicamentos (los mismos que `_es_linea_descriptiva` descarta).
    meds = _parsear_medicamentos_receta("\n".join(lineas))
    if not meds and _parece_lista_medicamentos(ocr):
        meds = _parsear_medicamentos_receta(
            "\n".join(_lineas_lista_medicamentos(ocr))
        )
    # ALTERNATIVAS EN UNA LÍNEA: "LACRIFORT / HUMED / TOPTEAR / LAGRIOTOL (gotas
    # oftálmicas)" u "OCUPRED O PREDNISONA (gotas oftálmicas)". El cliente ofrece VARIAS
    # marcas para lo mismo y espera el precio de la que haya; buscar la línea entera como
    # un nombre (o descartarla) pierde el renglón. Caso real (provider 32, 2026-10-30).
    meds = await _resolver_alternativas_de_receta(lineas, meds, buscar)
    # UNA DOSIS Y UNA FORMA NO SON UN MEDICAMENTO. Provider 32, 2026-10-29 (foto del
    # UROCIT): el OCR se partió en cuatro y se buscó '1080 mg tableta' (0 productos →
    # "No disponibles en el catálogo: 1080 MG TABLETA") y '10 meq tableta', que el matcher
    # difuso emparejó con ACHICORIA AD. MEQ 120ML.
    meds = [m for m in meds if not _es_solo_dosis_y_forma(m)]
    return meds, "receta (varios medicamentos independientes)"


_RE_OCR_MEDICAMENTO = re.compile(
    r"([A-ZÁÉÍÓÚÑ][A-ZÁÉÍÓÚÑ0-9 ./%+-]{2,}?)\s+"
    r"(\d+(?:[.,]\d+)?(?:\s*/\s*\d+(?:[.,]\d+)?)?\s*(?:MG|MCG|GR|G|ML|UI|%))",
)


def _partir_ocr_en_medicamentos(texto: str) -> list[str]:
    """Parte una receta OCR que viene en UNA sola línea en sus medicamentos.

    El OCR crudo a veces entrega la receta sin saltos de línea:
    `IBECAR 150MG ( IRBESARTAN 150MG ) GLUTAPTIN MET 50/500MG ROZETIM 20/10 MG`
    y el agente la buscaba como UN término gigante —que no existe— y el encabezado acababa
    mostrando cualquier cosa (VITALIT NATAL D CALCIO bajo «IBECAR GLUTAPTIN ROZETIM»).

    Cada medicamento es «NOMBRE + dosis». Lo que va entre paréntesis es el genérico del mismo
    fármaco, así que se descarta para no duplicar la búsqueda.
    """
    if not texto:
        return []
    limpio = re.sub(r"\([^)]*\)", " ", texto)
    hallados = _RE_OCR_MEDICAMENTO.findall(limpio)
    terminos: list[str] = []
    for nombre, dosis in hallados:
        termino = _extraer_termino_medicamento(f"{nombre.strip()} {dosis.strip()}")
        if termino and termino not in terminos:
            terminos.append(termino)
    return terminos


def _nombre_legible_de_falta(termino: str) -> str:
    """El nombre de un faltante, corto y como lo escribiría una persona.

    La composición entera de una caja salía pegada en el aviso:
    «⚠️ No disponibles en el catálogo: CLORURO CETILPIRIDINIO CLORHIDRATO LIDOCAINA»
    (provider 36, 2026-12-29 09:19). Se queda con las primeras palabras del nombre.
    """
    palabras = [w for w in str(termino or "").split() if w.strip(" ,.-")]
    if len(palabras) <= 3:
        return str(termino or "").strip().upper()
    # hasta la primera palabra con cifra (la dosis) o tres palabras, lo que llegue antes
    recorte: list[str] = []
    for w in palabras:
        if re.search(r"\d", w):
            break
        recorte.append(w)
        if len(recorte) == 3:
            break
    return (" ".join(recorte) or " ".join(palabras[:3])).strip(" ,.-").upper()


def _marca_al_frente_de_la_linea(termino: str) -> str:
    """La marca que abre la línea del OCR, si la hay («Alivet PLUS  Acetaminofén 650 mg…»).

    Devuelve "" si la línea no empieza por algo distinto de su composición (p. ej. ya es solo
    «DEXTROMETORFANO 15MG/5ML»), para no duplicar términos.
    """
    limpio = " ".join((termino or "").split())
    if not limpio:
        return ""
    # Solo tiene sentido en una COMPOSICIÓN (la caja trae marca + 3-4 principios activos). Una
    # línea corta («DEXTROMETORFANO 15MG/5ML») ya lleva su nombre al frente: repetirlo sería
    # una búsqueda de más y un término duplicado.
    if len(limpio.split()) < 8:
        return ""
    cabeza: list[str] = []
    for w in limpio.split():
        if re.search(r"\d", w):
            break
        # La composición arranca con una SAL («Cloruro de Cetilpiridinio», «Clorhidrato de
        # Lidocaína»): ahí se acaba la marca. Sin esto, «Lafarcaina Cloruro de Cetilpiridinio…»
        # daba la marca «lafarcaina cloruro», que no existe en ningún catálogo.
        if w.lower().strip(",.") in _SALES_FARMACEUTICAS or w.lower().strip(",.") in {
            "cloruro", "bromuro", "yoduro", "fluoruro", "oxido", "hidroxido", "carbonato",
            "bicarbonato", "borato", "salicilato", "de", "del",
        }:
            break
        cabeza.append(w)
        if len(cabeza) == 2:  # una marca son una o dos palabras: «Alivet Plus», «Lafarcaina»
            break
    marca = " ".join(cabeza).strip(" ,.-")
    if not marca or marca.lower() == limpio.lower():
        return ""
    if len(marca) < 4:
        return ""
    if not _termino_es_medicamento_plausible(marca):
        return ""
    return marca


def _extraer_terminos_ocr(user_text: str) -> list[str]:
    """Todos los términos OCR del mensaje, en orden y sin repetir.

    El cliente manda DOS imágenes seguidas —una receta y la foto de una caja— y el agente
    contestaba solo la receta: `re.search` devolvía el primer marcador y la segunda imagen se
    quedaba sin leer (provider 36, 2026-12-16 13:27: receta de cuatro fármacos + foto de
    IRBESARTAN 150 mg SPEVAR).
    """
    terminos: list[str] = []
    for m in re.finditer(r'OCR de la imagen:\s*"([^"]+)"', user_text or "", re.IGNORECASE):
        crudo = _limpiar_etiquetas_ocr(m.group(1))
        # Una receta en UNA línea se parte en sus medicamentos (nombre + dosis).
        varios = _partir_ocr_en_medicamentos(crudo)
        if len(varios) >= 2:
            for termino in varios:
                # LA MARCA DEL PRINCIPIO DE LA LÍNEA SE BUSCA TAMBIÉN SOLA. La línea del OCR
                # trae «Alivet PLUS Acetaminofén 650 mg, Dextrometorfano …, Fenilefrina …»:
                # buscar la línea entera matchea los jarabes de dextrometorfano y el ALIVET
                # PLUS GRANULADO —que el catálogo SÍ tiene— desaparece de la respuesta
                # (provider 36, 2026-12-29 09:19). La marca es lo que va antes de la primera
                # cifra, y es lo que el cliente tiene en la mano.
                # Solo cuando la línea es una COMPOSICIÓN (más de tres palabras): ahí el
                # término entero no matchea y la marca sola sí. Una línea corta («ibecar
                # 150mg») ya lleva su marca al frente y no necesita un término extra.
                _marca = (
                    _marca_al_frente_de_la_linea(termino)
                    if len(termino.split()) >= 8
                    else ""
                )
                if _marca and _marca not in terminos:
                    terminos.append(_marca)
                if termino not in terminos:
                    terminos.append(termino)
            continue
        termino = _extraer_termino_medicamento(crudo)
        # UNA SOLA CAJA CON LA COMPOSICIÓN: «Alivet PLUS Acetaminofén 650 mg, Dextrometorfano
        # Bromhidrato 20 mg, Fenilefrina …, Clorfenamina …» es UN término larguísimo que no
        # matchea nada; la marca que abre la línea («Alivet PLUS») sí está en el catálogo.
        _marca = (
            _marca_al_frente_de_la_linea(termino) if len((termino or "").split()) >= 8 else ""
        )
        if _marca and _marca not in terminos:
            terminos.append(_marca)
        if termino and termino not in terminos:
            terminos.append(termino)
    return terminos


def _extraer_termino_ocr(user_text: str) -> str | None:
    """Extrae el término de medicamento del marcador OCR de una imagen.

    'OCR de la imagen: "ACIDO FOLICO 5 MG X 10 TABLETAS DROTOFARMA"'
    → 'acido folico 5 mg 10 tabletas drotofarma'.

    ANTES de limpiar, se quitan las ETIQUETAS del envase que el OCR añade
    ('Principio activo:', 'Concentración:', 'Presentación:', 'Contenido Neto:').
    Sin esto el término queda verboso y el matcher (que es AND sobre los tokens)
    no encuentra nada: medido contra el catálogo real del provider 19, el texto de
    la caja de ácido hialurónico producía 20 productos irrelevantes (ÁCIDO
    TRANEXAMICO, ÁCIDO FOLICO...) y NO el correcto; limpio devuelve 1, el correcto.
    """
    m = re.search(r'OCR de la imagen:\s*"([^"]+)"', user_text, re.IGNORECASE)
    if not m:
        return None
    return _extraer_termino_medicamento(_limpiar_etiquetas_ocr(m.group(1)))


# Etiquetas del envase que el OCR copia y que NO son parte del nombre del fármaco.
# Se conserva el VALOR de cada etiqueta ('Concentración: 2%' → '2%'), que es donde
# suelen venir la dosis y la presentación.
#
# OJO: el modelo varía la PRIMERA etiqueta entre ejecuciones ('Nombre del
# medicamento:', 'Medicamento:', 'Producto:', 'Nombre:'). Medido: con 'Nombre del
# medicamento:' el término quedaba verboso y el catálogo devolvía 15 productos
# irrelevantes (gel fijador, toallas sanitarias) en vez del correcto. Por eso la
# lista cubre todas las variantes vistas, no solo las de la etiqueta física.
_ETIQUETAS_OCR = (
    "principio activo", "principioactivo", "concentración", "concentracion",
    "concentracin", "presentación", "presentacion", "presentacin",
    "contenido neto", "vía de administración", "via de administracion",
    "fórmula magistral", "formula magistral", "registro sanitario",
    "laboratorio", "fabricante",
    # Variantes de la etiqueta de nombre que el modelo inventa al extraer.
    "nombre del medicamento", "nombre del producto", "nombre comercial",
    "nombre", "medicamento", "medicamentos", "producto", "productos",
    "texto", "descripción", "descripcion", "dosis", "forma farmacéutica",
    "forma farmaceutica",
)

# Unidades de dosis/presentación: NUNCA se deduplican ni se descartan, aunque se
# repitan entre líneas. Es el mismo patrón que ya mordió tres veces en este stack:
# los números y sus unidades son la excepción a cualquier regla de limpieza.
_UNIDADES_OCR = {"mg", "ml", "mcg", "g", "ui", "gr", "cc", "%"}


def _es_etiqueta_ocr(t: str) -> bool:
    """True si el texto es (solo) una etiqueta del envase."""
    t = (t or "").strip().lower().rstrip(":")
    return any(
        t == e or t.startswith(e + ":") or (t.startswith(e) and len(t) <= len(e) + 2)
        for e in _ETIQUETAS_OCR
    )


def _limpiar_etiquetas_ocr(texto: str) -> str:
    """Quita etiquetas del envase y une el contenido útil, sin perder dosis.

    - 'Etiqueta: valor' → conserva el VALOR ('Concentración: 2%' → '2%').
    - Línea que es solo la etiqueta → se descarta.
    - Deduplicación POR LÍNEA (quita el nombre repetido dentro de una misma línea),
      NUNCA entre líneas: 'ESOZ 40 MG\\nLEPRIT 25 MG' no debe perder la unidad de
      la segunda dosis.
    """
    lineas: list[str] = []
    for linea in (texto or "").splitlines():
        t = linea.strip()
        if not t:
            continue
        if ":" in t:
            izq, der = t.split(":", 1)
            if _es_etiqueta_ocr(izq):
                der = der.strip()
                if der:
                    lineas.append(der)
                continue
        if _es_etiqueta_ocr(t):
            continue
        lineas.append(t)

    salida: list[str] = []
    for linea in lineas:
        vistos: set[str] = set()
        tokens: list[str] = []
        for tok in linea.split():
            clave = tok.lower()
            # Unidades y números nunca se deduplican (son dosis).
            if clave in vistos and clave not in _UNIDADES_OCR and not tok[:1].isdigit():
                continue
            vistos.add(clave)
            tokens.append(tok)
        if tokens:
            salida.append(" ".join(tokens))
    return " ".join(salida)


def _parece_referencia_sin_farmaco(user_text: str) -> bool:
    """True si el cliente solo REFERENCIA una imagen, sin nombrar un fármaco.

    Caso real (provider 19, 2026-10): el cliente manda la foto de una caja de
    ÁCIDO HIALURÓNICO 2% ÓVULOS y luego pregunta "El producto de la foto lo
    tienes?". El texto no nombra ningún medicamento: solo habla de "la foto".

    Buscar en el catálogo con esas palabras devuelve basura por SUBSTRING:
    'foto' ⊂ 'FOTORRETIN', así que el catálogo devolvía GOTAS OFTALMICA
    (FOTORRETIN) X 5 ML y el agente afirmaba "Sí, tengo el producto que aparece
    en la foto" mostrando un oftálmico ante unos óvulos vaginales.

    En este caso la búsqueda debe usar el término del OCR de la imagen anterior,
    no las palabras de la pregunta.

    Se exige: (a) una referencia explícita a la imagen y (b) que NO quede ningún
    token sustantivo (fármaco) tras quitar las palabras funcionales — si el
    cliente dice "el ácido hialurónico de la foto", SÍ hay fármaco y se busca con
    él.
    """
    if not user_text:
        return False
    t = user_text.lower()
    t_sin = (
        t.replace("á", "a").replace("é", "e").replace("í", "i")
        .replace("ó", "o").replace("ú", "u")
    )
    # (a) ¿menciona la imagen/el envío?
    if not re.search(
        r"\b(?:foto|imagen|captura|pantallazo|adjunto|anexo|envie|enviaste|"
        r"mande|mandaste|mandado|enviado|muestra|aparece|figura)\b",
        t_sin,
    ):
        return False
    # (b) ¿queda algún sustantivo que pueda ser fármaco?
    palabras = re.findall(r"[a-z0-9]+", t_sin)
    for w in palabras:
        if len(w) < 3:
            continue
        if w in _PALABRAS_FUNCIONALES:
            continue
        # Un número suelto o una dosis no es un fármaco por sí solo.
        if w.isdigit():
            continue
        return False  # hay una palabra sustantiva: el cliente nombró algo
    return True


def _es_negativa_o_despedida(texto: str) -> bool:
    """True si el mensaje es una NEGATIVA, disculpa o despedida del cliente.

    Caso real (provider 19, 2026-10):
        cliente: "No gracias no las voy a comprar y disculpe"
        agente : "⚠️ No disponibles en el catálogo: DISCULPE
                  VOY COMPRAR
                  💊 1. CHOCOLATE SAVOY 75 ANOS X 25 GR ..."

    El splitter de listas partía el mensaje por la 'y' y por comas, así que los
    fragmentos 'voy comprar' y 'disculpe' se trataban como DOS medicamentos: se
    consultaba el catálogo con esas frases, no había resultados, y el agente
    respondía con la lista de "no disponibles" — encima con chocolates, que
    matcheaban por casualidad. El cliente se estaba despidiendo y recibió un
    catálogo de chocolates.

    Criterio: cortesía/negativa (disculpa, gracias, negación de compra) Y sin
    ningún verbo de consulta de medicamento. Un mensaje que nombra un fármaco
    ("no, mejor dame el de 40 mg") NO es esto: `_VERBOS_MEDICAMENTO` lo salva.

    OJO con la negación del verbo: "ya no QUIERO nada" lleva 'quiero' (que está en
    `_VERBOS_MEDICAMENTO`) pero es una NEGATIVA, no una consulta. Por eso las
    formas negadas ('no quiero', 'ya no quiero', 'no necesito') se comprueban
    ANTES del corte por verbo.
    """
    if not texto:
        return False
    t = texto.strip().lower()
    t = (t.replace("á", "a").replace("é", "e").replace("í", "i")
         .replace("ó", "o").replace("ú", "u"))

    # (a) Negación DIRECTA del verbo: 'no/ya no' + verbo de consulta. Se evalúa
    # antes del corte por verbo, porque el verbo está pero negado. El pronombre
    # intermedio es opcional ('no LO voy a comprar', 'no LAS voy a comprar').
    #
    # Se EXCLUYE la expresión de DUDA ('no sé si quiero…', 'no estoy seguro si…'):
    # ahí el 'no' no niega la compra, el cliente está comparando opciones y SÍ
    # quiere información. Sin esta exclusión una duda legítima se trataba como
    # despedida y el cliente se quedaba sin respuesta.
    if re.search(r"\bno\s+(?:se|sé|estoy\s+segur\w*|sabria|sabría)\b", t):
        return False
    if re.search(
        r"\b(?:ya\s+)?no\s+(?:\w+\s+){0,2}?"
        r"(?:quiero|necesito|busco|me\s+interesa|voy\s+a?\s*comprar|"
        r"compro|puedo|deseo|pienso\s+comprar)\b",
        t,
    ):
        return True

    # (b) Cualquier otro verbo de consulta: NO es una simple despedida.
    if _VERBOS_MEDICAMENTO.search(t):
        return False
    return bool(
        re.search(
            r"\b(?:disculpe|disculpa|disculpen|perdone|perdon|lo\s+siento|"
            r"no\s+gracias|gracias|dejelo|dejalo|olvidalo|olvídelo|"
            r"no\s+compro|no\s+quiero\s+nada|"
            r"no\s+me\s+interesa|adios|hasta\s+luego|"
            r"nos\s+vemos|que\s+estes?\s+bien|chao)\b",
            t,
        )
    )


# Vocabulario del MOTIVO: precio, disponibilidad, "¿tienes...?". NO acota la consulta a
# un producto — solo dice por qué lo pregunta. Se descarta para contar medicamentos.
# Caso real (provider 27, 2026-10): "Precio de valsartan 80 hidroclorotiazida 12.5 y
# omeprazol" respondía SOLO omeprazol, porque 'precio' está en `_VERBOS_MEDICAMENTO` y
# eso hacía que `_parece_lista_medicamentos` cortara con False. La consulta pedía DOS
# medicamentos (valsartán+hidroclorotiazida es una combinación, y omeprazol aparte).
_VERBOS_MOTIVO = re.compile(
    r"\b(?:precio|precios|cuesta|cuestan|cuanto|cuánto|vale|valen|"
    # CORTESÍA Y MOTIVO EN NOMBRE, no en verbo. Casos reales (2026-11-27):
    #   "Me gustaría conocer el precio de nifedipina de 10 y 30 MG"
    #      → el término salía "gustaria conocer nifedipina 10" y el cliente leía
    #        "⚠️ No disponibles en el catálogo: GUSTARIA".
    #   "Hola xfavor para saber disponibilidad y precio de Diosmina tabletas de 500mg"
    #      → "⚠️ No disponibles en el catálogo: XFAVOR DISPONIBILIDAD".
    r"disponibilidad|disponibilidad|gustaria|gustaría|me gustaria|me gustaría|"
    r"conocer|saber|consultar|cotizar|cotizacion|cotización|informacion|información|"
    r"xfavor|x favor|porfavor|por favor|por davor|davor|porfis|porfa|xfa|favor|deseo|desearia|desearía|"
    # SALUDO SUELTO. "Hola buenos días tendrá el medicamento Meropenen…" dejaba el término
    # "HOLA TENDRA" y el cliente leía "⚠️ No disponibles: HOLA TENDRA" (provider 33,
    # 2026-11-28 12:21). "buenos días" ya se quitaba; "hola" no.
    r"saludo|saludos|hola|buen\s+d[ií]a|buenas|que\s+tal|qu[eé]\s+tal|"
    # «BUENAS TARDES» / «BUENAS NOCHES» dejaban la mitad como medicamento: «buenas» se quitaba
    # y «tardes» o «noches» quedaban pegados al fármaco. Medido en el replay del provider 33
    # contra el 04 (2026-11-30): «Buenas tardes, brasartan ctdn 160-12,5» → el cliente leyó
    # «⚠️ No disponibles en el catálogo: TARDES».
    r"tardes|noches|"
    # «Y en otra SEDE?» no es un medicamento: el cliente pregunta por otra sucursal.
    # Mismo replay: respondió «⚠️ No tengo SEDE». \b mantiene intactos SEDAL y Sedergina.
    r"sede|sedes|sucursal|sucursales|otra farmacia|"
    r"cost[oa]|cost[oó]|costaria|costaría|cuestan|que cuesta|"
    r"tendran|tendrán|tendra|tendrá|tendrian|tendrían|gracias|"
    r"queria|quería|necesitaria|necesitaría|ayuda|ayudame|ayúdame|"
    # "¿CÓMO SE LLAMA?" NO ES PARTE DEL NOMBRE. El cliente identifica el producto
    # ("llamados ilana", "el medicamento se llama ilana") y ese verbo quedaba pegado al
    # término: el agente respondía "⚠️ No disponibles en el catálogo: LLAMADOS ILANA,
    # 600MG" (provider 33, 2026-11-27 20:26).
    # CÓMO QUIERE EL EQUIVALENTE, no el nombre. Caso real (2026-11-28 09:54):
    #   "ASI LOGANIL PERO, MISMOS COMPONENTES PREFERIBLEMENTE 100ML"
    # → "⚠️ No disponibles en el catálogo: ASI LOGANIL PERO, MISMOS COMPONENTES
    #    PREFERIBLEMENTE 100ML". El cliente está describiendo el producto que quiere
    #    ("igual pero de 100 ml"), no nombrando otro fármaco.
    r"mismos?\s+componentes|componentes|preferiblemente|preferible|de\s+preferencia|"
    # «— tanto por separado como juntos —» es CÓMO QUIERE LA COTIZACIÓN, no un producto.
    # Caso real (provider 36, 2026-12-12 10:56): una lista de cinco medicamentos donde el
    # cliente pedía «tanto por separado como juntos» terminó con
    #     «⚠️ No disponibles en el catálogo: TANTO JUNTOS»
    r"tanto|por\s+separado|separad[oa]s?|juntos|juntas|en\s+conjunto|combinad[oa]s?|"
    r"lo\s+mismo|equivalente|equivalencia|similar|parecido|sustituto|gen[eé]rico\s+de|"
    r"asi|así|pero|caja|exactamente|misma\s+presentacion|misma\s+presentación|"
    # DÓNDE ESTÁ EL CLIENTE, no qué medicamento pide. Caso real (provider 36,
    # 2026-11-29): "Si el de 4 dólares estoy aki afuera" → "⚠️ No tengo 4 DOLARES AKI
    # AFUERA"; "Es un paquetito verde no tengo la caja aki" → "⚠️ No tengo PAQUETITO
    # VERDE AKI". Son el contexto de una compra en el mostrador.
    r"aki|aqu[ií]|ac[aá]|afuera|fuera|estoy|estamos|esperando|"
    r"d[oó]lares|bol[ií]vares|paquetito|paquete|retirar|retiro|"
    r"cerrad[oa]|farmacia|verde|blanco|azul|rojo|amarillo|"
    r"llamado|llamada|llamados|llamadas|llama|llaman|se llama|denominado|denominada|"
    r"conocido como|nombre|medicamento|medicamentos|producto|productos|"
    r"disponible|disponibles|disponen|disponemos|tienen|tienes|tiene|tenemos|"
    r"venden|vendes|consigo|consigues|conseguir|hay|manejan|trabajan|"
    r"necesito|busco|quiero|quisiera|dame|me das|"
    # AGREGAR AL CARRITO. El cliente que ya está armando el pedido pide AÑADIR, y ese
    # verbo se quedaba pegado al producto: 'agregas 3 cajas glymar 4 mg' se buscaba como
    # 'agregas 3 glymar 4 mg', y como el catálogo exige TODOS los tokens, la relevancia
    # lo descartaba y GLYMAR salía como "no disponible".
    # Caso real (conv 2109, 2026-10-17): "…y le agregas 3 cajas de glymar de 4 MG y 2
    # toallas securezza x 15" → el agente respondió
    #     "⚠️ No disponibles en el catálogo: RESUMEN, AGREGAS 3 CAJAS GLYMAR 4 MG"
    r"agrega|agregas|agregar|agregale|agrégale|agregalo|agregame|agrégame|"
    r"añade|añades|añadir|añademe|añádele|"
    r"sumale|súmale|sumame|incluye|incluyes|incluir|ponme|mete|adiciona|"
    # APLICAR/DOSIFICAR NO ES EL NOMBRE DEL FÁRMACO. Caso real (provider 36, 2026-12-11
    # 16:52): «Ponte una oxitocina 20 unid intramuscular» dejaba el término
    #     «ponte oxitocina 20 unid»
    # y el cliente leía «⚠️ No tengo UNID. De PONTE OXITOCINA 20 hay esto». Peor: con
    # «ponte» el catálogo devuelve DENCORUB … PONCE (typo ponte→ponce) y el agente ofrece
    # desodorante y champú como si fueran la oxitocina que le recetaron.
    r"ponte|pon|ponle|ponerse|pongase|póngase|poniendose|poniéndose|"
    r"coloca|colocar|coloque|colocate|colócalo|colocalo|"
    r"inyecta|inyectar|inyectarse|inyecte|inyecten|inyecto|inyeccion|inyecciones|"
    r"suministra|suministrar|suministre|administrar|administra|administrese|"
    r"aplicarse|aplico|aplicado|aplicacion|aplicación|"
    # LA UNIDAD NO ES LA CONCENTRACIÓN. «20 unid» son unidades de dosis; el término no
    # puede quedarse con «unid» —«⚠️ No tengo UNID»— como si fuera un fármaco agotado.
    # NO se tocan mg/ml/mcg/ui/g/cc: esas SÍ filtran la concentración.
    r"unid|unids|und|unds|unidades|"
    # USO Y VERBOS DE EMPLEO, no el nombre del medicamento. Caso real (provider 33,
    # 2026-11-28 12:39): la clienta precisó «En gotas que se utilizan para la
    # nebulización» y el agente respondió
    #     "⚠️ No tengo UTILIZAN. No te ofrezco otro medicamento parecido…"
    # El verbo conjugado se convirtió en fármaco. OJO: 'inhalador' NO entra aquí —
    # es la presentación del producto ('budecort inhalador' es una búsqueda válida).
    r"utilizan|utiliza|utilizar|utilizo|se usa|se usan|usar|usando|usado|usa|usan|"
    r"sirve|sirven|servir|nebulizar|nebuliza|nebulizacion|nebulización|"
    r"nebulizador|inhalar|inhalacion|inhalación|aplicar|aplica|aplicado|"
    r"tomar|toma|tomando|consumir|consumo|"
    # CONVERSACIÓN PURA, sin ningún fármaco detrás. Caso real (provider 36,
    # 2026-11-30 10:53): «Hola buen día, amiga por casualidad tendrás estos
    # medicamentos por fa» → el término quedó «casualidad tendras» y el cliente leyó
    #     «⚠️ No tengo CASUALIDAD TENDRAS. No te ofrezco otro medicamento parecido…»
    # El mensaje no nombra NINGÚN medicamento: se refiere a los que ya le mostramos.
    # Faltaban justo las formas que usó: «tendrás» (estaban tendrá/tendran/tendrán),
    # «casualidad», «amiga» y «por fa» (con espacio; solo estaba «porfa»).
    # «¿podrían indicarme el costo de…?» — el verbo de consulta no es un medicamento.
    # Caso real (lista de Progest / Geslutin / Utrogestan / Progendo): la cabecera
    # «Hola buen día, podrían indicarme costo de las siguientes cápsulas porfa» entró
    # como medicamento y el cliente leyó «⚠️ No disponibles en el catálogo: INDICARME».
    r"indicarme|indicame|indícame|indicar|indicaran|indicarnos|indicarnos|"
    r"cotizarme|cotizame|cotizar|cotizacion|cotización|cotizarian|"
    r"informarme|informame|informar|informacion|información|"
    r"decirme|decime|averiguar|averiguame|consultar|consultarme|"
    r"casualidad|por\s+si\s+acaso|de\s+pronto|quizas|quizás|tal\s+vez|"
    r"tendras|tendrás|tendriamos|tendríamos|conseguiras|conseguirás|"
    # «QUE TENGAS BUEN DÍA» cierra igual que «gracias»: el verbo suelto no es un fármaco.
    r"tengas|tenga|tengan|tuvieras|tuviese|hayas|haya|"
    # «ME CONFIRMA EL PRECIO» es un verbo de consulta, no un fármaco: el término quedaba
    # en 'confirma' y el cliente leía «No tengo CONFIRMA».
    r"confirma|confirmas|confirmame|confírmame|confirmar|confirme|confirmen|"
    # LA PRISA ES MOTIVO, NO FÁRMACO. «Estoy buscando este medicamento con urgencia Muchas
    # gracias» (provider 36, 2026-12-12 09:05) dejaba el término
    # «pramipexol 1 mg urgencia» y, peor, el mensaje entero se tomaba por un CIERRE porque
    # acababa en «gracias» (ver `_lead_esta_cerrando`).
    r"urgencia|urgente|urgentemente|urge|prisa|de\s+antemano|antemano|"
    r"amig[oa]s?|senor|señor|senora|señora|"
    # «USTEDES TENDRÁN SEDIVAL … AVÍSAME SI TIENEN». El sujeto y el verbo de aviso se
    # quedaban en el término: «ustedes sedival avisame» → el catálogo devuelve SEDIVAL pero
    # `filtrar_relevantes` lo DESCARTA (no comparte señal con 'ustedes' ni 'avisame') y el
    # cliente lee «no tengo en el catálogo» con SEDIVAL X 30 TAB. en inventario
    # (provider 36, 2026-12-12 12:05).
    r"ustedes|usds?|vosotros|av[ií]same|av[ií]seme|avisen|avisar|avisas|me\s+avisas|"
    r"me\s+avisa|me\s+avisan|me\s+confirman|me\s+confirmas|me\s+dices|me\s+dicen|"
    r"por\s+fa|por\s+fis|"
    r"estos|estas|aquellos|aquellas|esos|esas|ese|esa|eso|"
    r"por\s+favor\s+si|si\s+por\s+favor)\b",
    re.IGNORECASE,
)
# Separadores de ENUMERACIÓN de medicamentos.
_RE_SEP_LISTA = re.compile(
    r"[,;]"
    r"|(?:\s+y\s+)"
    # ' e ' es conjunción, PERO NO cuando es la VITAMINA E. Caso real (conv 2287,
    # provider 19): "Será que tienen vitamina e  de vivas" se partía en
    #     ['Será que tienen vitamina', 'de vivas']
    # y cada trozo se buscaba como un medicamento distinto: 'será vitamina' → 0 (y el
    # cliente recibía "⚠️ No disponibles: SERÁ VITAMINA") y 'vivas' → 5 productos VIVAX
    # encabezados por 'VIVAS'. El cliente pedía VITAMINA E de la marca VIVAX, que ESTÁ en
    # el catálogo ('VIT E 400 MG X 15 CAPS BLANDAS VIVAX').
    # Se excluye con LOOKBEHIND ('vitamina' 8 letras, 'vit' 3: longitudes fijas, válidas).
    r"|(?:(?<!vitamina)(?<!vit)\s+e\s+)"
    r"|(?:ademas|además)"
    # ALTERNATIVA: "inflapred o biopred" son DOS productos, no uno. Caso real (provider 33,
    # 2026-11-28 09:48): el cliente preguntó "tendrán disponible inflapred o biopred?" y el
    # término quedó "saludos inflapred biopred"; no encontró nada y el agente respondió
    # "¿Cuál es el medicamento que buscas?" cuando el cliente lo acababa de decir.
    r"|(?:\s+o\s+)"
    # FIN DE FRASE: son DOS peticiones distintas. Caso real (provider 32, 2026-10-29):
    #     "Precio de la macrodantina?? Voy a querer una vitamina C de la opción 9"
    # se buscaba como UN medicamento ('macrodantina vitamina c 9') y el cliente recibía
    # "⚠️ No tengo MACRODANTINA VITAMINA C 9".
    # VIÑETAS COMO SEPARADOR, no solo como prefijo de línea.
    #
    # WhatsApp a veces entrega la lista en UNA sola línea:
    #   «Precio de ●Crisomet 50/500 ●Glimepiride 4mg ●Tensomax l.p. 60mg ●Candesartan
    #    32mg ●Empaglifozina 25mg»
    # Al no partir por «●», «CRISOMET 50 GLIMEPIRIDE 4MG» quedaba como UN medicamento
    # inexistente y la clienta recibía dos de cinco (provider 36, 2026-12-15).
    r"|[●○◦▪▫■□‣∙❖►▶➤➢➣➥➦→◆◇•·⁃]+"
    r"|[?!]+",
    re.IGNORECASE,
)


_RE_ITEM_CON_PRECIO = re.compile(r"\$\s*\d")
_RE_ITEM_NUMERADO = re.compile(r"💊\s*\d+\.")


def _tiene_medicamento_con_precio(texto: str) -> bool:
    """¿La respuesta ofrece al menos UN medicamento numerado con precio en USD?

    El pie del carrito ("👉 Para agregar al carrito…") solo tiene sentido si hay algo
    que agregar. Caso real (provider 33, 2026-11-28 12:36): el cliente preguntó por
    Imazol spray y Zolpidex, el agente contestó que no los tenía y PEGÓ el pie igual:

        "De Imazol no manejo spray… Y Zolpidex no me aparece en el catálogo…
         👉 Para agregar al carrito: quiero X cajas de la opción Z …"
    """
    t = texto or ""
    return bool(_RE_ITEM_NUMERADO.search(t)) and bool(_RE_ITEM_CON_PRECIO.search(t))


# ── LA COMA DECIMAL ──────────────────────────────────────────────────────────────
# «bisoprolor 2,5 mg» son DOS COMA CINCO mg, no «2» y «5».
#
# Caso real (provider 36, 2026-12-01 12:17): el cliente escribió
#     "bisoprolor 2,5 mg"
# y el agente contestó
#     "⚠️ No tengo de 2 mg. Lo tengo en: 1.25 mg, 2.5 mg, 5 mg, 6.25 mg, 10 mg."
# La coma se leyó como SEPARADOR DE LISTA al trocear (`re.split(r"[,;]+")`) y la dosis
# quedó en «2». El aviso de concentración agotada compara contra las que hay, no
# encontró «2» y avisó — negando justo la que el cliente había pedido.
#
# SOLO se convierte la coma ENTRE DÍGITOS Y SIN ESPACIOS: «500, 850» (dos
# concentraciones) y «2, 3 cajas» siguen siendo listas.
_RE_COMA_DECIMAL = re.compile(r"(?<=\d),(?=\d)")


def _coma_decimal(texto: str) -> str:
    """Coma decimal venezolana → punto. Solo entre dígitos y sin espacios."""
    return _RE_COMA_DECIMAL.sub(".", texto or "")


def _sin_nombre_de_persona(texto: str) -> str:
    """Quita el NOMBRE propio con el que el cliente abre el mensaje.

    «Buenos días amiga María, ustedes tendrán SEDIVAL tabletas avísame si tienen Gracias» →
    «ustedes tendrán SEDIVAL ...». Sin esto el término queda «maria sedival tabletas»: el
    catálogo exige todos los tokens, 'maria' no está en ningún nombre y SEDIVAL X 30 TAB.
    (que SÍ está en inventario) se responde como «no tengo en el catálogo»
    (provider 36, 2026-12-12 12:05).

    SOLO cuando el nombre va precedido de SALUDO o APELATIVO y seguido de COMA: así una lista
    real («atamel, ibuprofeno») no pierde su primer medicamento.
    """
    return _RE_NOMBRE_VOCATIVO.sub("", texto or "", count=1)


_RE_NOMBRE_VOCATIVO = re.compile(
    r"^\s*(?i:(?:hola|buen(?:os|as)?\s+(?:d[ií]as?|tardes|noches)|buen\s+d[ií]a|saludos|epa|"
    r"amig[oa]s?|amiguit[oa]|se[ñn]or(?:a|ita)?|do[ñn]a|don|doctor(?:a)?|licenciad[oa]|"
    r"pan[ao]|herman[oa]|reina|mi\s+amor|cari[ñn]o|coraz[oó]n)\s*,?\s*)+"
    r"([A-ZÁÉÍÓÚÑÜ][a-záéíóúñü]{2,20})\s*,+\s*",
    re.UNICODE,
)


def _sin_motivo(texto: str) -> str:
    """Quita el vocabulario del MOTIVO (precio, cuánto cuesta, tienes...)."""
    return _VERBOS_MOTIVO.sub(" ", _coma_decimal(texto))


def _es_palabra_del_motivo(palabra: str) -> bool:
    """¿La palabra pertenece al vocabulario del MOTIVO (precio, cortesía, aviso...)?

    EL VOCABULARIO ES UNO SOLO: `_sin_motivo` y `_extraer_termino_medicamento` tienen que
    descartar lo mismo, o el término limpio se vuelve a ensuciar al extraerlo.

    Se le pregunta al PATRÓN y no a un set derivado con `re.findall`, porque el patrón escribe
    muchas palabras con clase de caracteres (`av[ií]same`, `aqu[ií]`, `cost[oa]`,
    `cerrad[oa]`) y `findall` solo recupera pedazos ('av', 'i', 'same'). Esas palabras nunca
    se filtraban: «ustedes tendrán SEDIVAL tabletas **avísame**…» dejaba el término
    «ustedes sedival avisame», el catálogo devolvía SEDIVAL X 30 TAB. y el filtro de
    relevancia lo DESCARTABA por no compartir señal con 'ustedes' ni 'avisame' — el cliente
    leyó «no tengo en el catálogo» con el producto en inventario (provider 36, 2026-12-12).
    """
    return bool(_VERBOS_MOTIVO.fullmatch(_sin_tildes(palabra)))


def _sin_vocativo(texto: str) -> str:
    """Quita un VOCATIVO inicial: el nombre de la persona a la que se habla.

    Caso real (conv 2109, provider 19):
        cliente: "Robi, me puedes dar el precio del beprospem"
        agente : ⚠️ No disponibles en el catálogo: ROBI
                 DAR DEL BEPROSPEM
                 💊 1. BEPROSPEN 7 MG AMPOLLA X 1 ML C0N JER
    El producto se encontró, pero el cliente veía 'ROBI' presentado como un medicamento que
    no tenemos. 'Robi' no es un fármaco: es a quien el cliente le habla.

    POR QUÉ: la COMA parte el mensaje en ['Robi', 'me puedes dar...'] y el camino de LISTA
    busca cada trozo como un medicamento distinto. `_parsear_medicamentos_receta('Robi')`
    devuelve ['robi'], así que el trozo no se descarta.

    CUÁNDO: solo si (a) lo que precede a la coma son UNA O DOS palabras y (b) el resto es una
    consulta COMPLETA (trae un verbo de consulta). Así las listas reales no se tocan:
        'esoz, leprit y evigax'      → el resto no trae verbo  → NO se toca (sigue lista)
        'atamel, ibuprofeno'         → el resto no trae verbo  → NO se toca
        'Robi, me puedes dar ...'    → el resto trae 'dar'     → se quita el vocativo

    DOS palabras, no una: el vocativo real casi nunca es un solo token. MEDIDO:
        'mi amor, me das el omeprazol'  → con 1 palabra NO se tocaba y quedaba
                                          ⚠️ No disponibles: AMOR (el mismo bug que 'ROBI')
        'Buenas tardes, puedes darme precio de las gotas oftalmicas Clarasol'
                                        → con 2 palabras se quita el saludo y el término sigue
                                          siendo 'gotas oftalmicas clarasol' (verificado)
    """
    m = re.match(
        r"^\s*((?:[A-Za-zÁÉÍÓÚÑÜáéíóúñü]+\s+){0,1}[A-Za-zÁÉÍÓÚÑÜáéíóúñü]{2,20})"
        r"\s*,\s*(.+)$",
        texto or "",
        re.DOTALL,
    )
    if not m:
        return texto
    resto = m.group(2).strip()
    if not resto:
        return texto
    # SIN TILDES para evaluar los verbos: las listas de verbos vienen sin tildes, así que
    # 'podrías' NUNCA casaba con `\bpodrias\b` y el vocativo no se quitaba. Caso real
    # (conv 2109): "Hola Robi, buenas tardes, por favor me podrías cotizar..." dejaba
    # 'Hola Robi' como trozo → 'ROBI' presentado como medicamento que no tenemos.
    resto_norm = (
        resto.lower()
        .replace("á", "a").replace("é", "e").replace("í", "i")
        .replace("ó", "o").replace("ú", "u").replace("ü", "u")
    )
    tiene_verbo = bool(
        re.search(_VERBOS_MEDICAMENTO.pattern, resto_norm, re.IGNORECASE)
        or re.search(_VERBOS_MOTIVO.pattern, resto_norm, re.IGNORECASE)
        or re.search(
            r"\b(?:dar|dame|darme|darte|darnos|denme|puedes|podrias|podria|podriamos|"
            r"cotizar|cotizame|presupuesto|quiero|"
            r"quisiera|necesito|busco|tienes|hay)\b",
            resto_norm,
            re.IGNORECASE,
        )
    )
    return resto if tiene_verbo else texto


# Corte de una lista escrita en UNA línea sin comas: cada ítem TERMINA en su dosis o en su
# forma («ampolla», «tableta»), así que se corta DESPUÉS de esas marcas.
_RE_CORTE_ITEM = re.compile(
    r"\b\d+(?:[.,]\d+)?\s*(?:mg|mgr|mgs|gr|g|ml|cc|ui|%)\b"
    r"|\b(?:ampollas?|tabletas?|comprimidos?|capsulas?|jarabes?|cremas?|gotas?|"
    r"supositorios?|ovulos?|sobres?)\b"
    r"(?:\s+(?:endovenos[oa]s?|intravenos[oa]s?|intramuscular(?:es)?|oral(?:es)?|"
    r"i\.?\s?m\.?|i\.?\s?v\.?))?",
    re.IGNORECASE,
)


_RE_SOLO_LETRAS = re.compile(r"[a-záéíóúñü]{4,}")


def _separar_dos_nombres(trozo: str) -> list[str]:
    """Parte un trozo que lleva DOS nombres separados solo por cifras.

    «Omega 3.6.9. gilbenclamida de 5mg» → ['Omega 3.6.9.', 'gilbenclamida de 5mg']

    El troceador corta antes de cada DOSIS, así que un complemento cuyo nombre acaba en números
    («Omega 3.6.9») se lleva pegado el medicamento siguiente (provider 36, 2026-12-21 08:19).
    Solo se parte cuando entre el primer nombre y el segundo hay CIFRAS: «acido folico 10 mg» o
    «sacarato de hierro 100 mg» no se tocan.
    """
    toks = (trozo or "").split()
    if len(toks) < 3:
        return [trozo]
    nombres = [
        i
        for i, w in enumerate(toks)
        if _RE_SOLO_LETRAS.fullmatch(w.lower())
        and w.lower() not in _PRESENTACION
        and not _es_forma_farmaceutica(w.lower())
        and w.lower() not in _MULETILLAS_T
    ]
    if len(nombres) < 2:
        return [trozo]
    i1, i2 = nombres[0], nombres[1]
    if i2 <= i1 + 1:
        return [trozo]
    if not any(re.search(r"\d", t) for t in toks[i1 + 1 : i2]):
        return [trozo]
    return [" ".join(toks[:i2]), " ".join(toks[i2:])]


# ACCESORIOS QUE ACOMPAÑAN A UNA AMPOLLA, NO MEDICAMENTOS. «tienen la becentacir en ampolla de
# 250 mg CON EL AGUA LA JERINGA» producía el término «agua jeringa» y el agente cotizaba seis
# jeringas y hasta una SEMAGLUTIDA prellenada de $190 (provider 36, 2026-12-28 12:00). Se
# descartan SOLO si el mensaje trae otro término de verdad: preguntar por jeringas a secas
# sigue siendo una consulta válida.
_ACCESORIOS_DE_APLICACION = {
    "jeringa", "jeringas", "aguja", "agujas", "diluyente", "diluyentes", "solvente",
    "solventes", "agua", "jelco", "jelcos", "macrogotero", "macrogoteros", "bureta",
    "buretas", "sonda", "sondas", "cateter", "cateteres", "cubre", "cubrebotas",
    "torunda", "torundas", "hisopo", "hisopos", "con", "el", "la", "los", "las", "y",
    "de", "para", "su", "una", "un",
}


def _mensaje_trae_otro_medicamento(mensaje: str, termino: str) -> bool:
    """¿El mensaje pide algo más que el accesorio? (para no descartar «¿tienen jeringas?»)."""
    palabras = {
        w for w in re.split(r"[^a-z0-9]+", _normalizar_tildes((mensaje or "").lower()))
        if len(w) >= 4
    }
    del_termino = {
        w for w in re.split(r"[^a-z0-9]+", _normalizar_tildes((termino or "").lower())) if w
    }
    resto = palabras - del_termino - {
        "tienen", "tiene", "necesito", "quiero", "buenas", "buenos", "dias", "tardes",
        "precio", "precios", "cuesta", "costo", "para", "como", "pregunta", "favor",
        "porfa", "gracias", "hola", "disponible", "venden", "manejan", "tienen",
    }
    # «agua»/«jeringa»/«aguja» son accesorios: no cuentan como el otro medicamento.
    return any(w not in _ACCESORIOS_DE_APLICACION for w in resto)


def _es_producto_accesorio(titulo: str) -> bool:
    """¿El PRODUCTO es el accesorio? («JERINGA 1ML INSULINA GDG»).

    Se mira la PRIMERA palabra del título —el sustantivo del producto—: si es un accesorio
    de aplicación (jeringa, aguja, agua…), el producto ES el accesorio aunque el título
    mencione el fármaco. «SEMAVIC (SEMAGLUTIDA) … JERINGA PRELLENADA» no lo es: ahí la
    jeringa es la presentación del medicamento.
    """
    palabras = re.findall(r"[a-z0-9]+", _normalizar_tildes((titulo or "").lower()))
    if not palabras:
        return False
    return palabras[0] in _ACCESORIOS_DE_APLICACION


def _es_solo_accesorio_de_aplicacion(termino: str) -> bool:
    palabras = {
        w for w in re.split(r"[^a-z0-9]+", _normalizar_tildes((termino or "").lower()))
        if len(w) >= 3 and not re.fullmatch(r"\d+(?:[.,]\d+)?(?:ml|cc|mg|g)?", w)
    }
    return bool(palabras) and palabras <= _ACCESORIOS_DE_APLICACION


def _medicamentos_por_dosis(texto: str) -> list[str]:
    """Medicamentos de una lista escrita en UNA línea, sin comas ni saltos de línea.

    Caso real (provider 36, 2026-12-12 20:11). El cliente mandó OCHO medicamentos de una vez:

        "Buen Día por favor precio d Cardesartan de 16mgr Epironolactona de 25mgr complejo B
         En ampolla endovenoso d 10cc Ácido Fólico en ampolla vitamina c en ampolla
         Tiocolchicosido en ampolla endovenoso Ketoprofeno en ampolla endovenoso y
         dexametasona en ampolla endovenoso"

    y el agente contestó SOLO por la dexametasona: los separadores de lista (comas, «y»,
    dobles espacios) no ven esta forma de escribir, así que todo el mensaje era UN ítem y el
    único corte lo dio el «y» final.
    """
    if not texto or len(texto) < 40:
        return []
    # LISTA CON VIÑETAS: cada viñeta es un medicamento y NADA se agrupa por dosis.
    # Sin esto, «-Asaprol Tab 81mg» aportaba su dosis al grupo anterior y salían títulos
    # imposibles: «ACETOMINOFEN AMLODIPINA TAB 81MG», «OMEGA 3 CAPS CITRATO MAGNESIO TAB»
    # (provider 36, 2026-12-12 13:37).
    if re.search(r"(?m)^\s*(?:[-•*·⁃●○◦▪▫■□‣∙❖►▶◆◇][\u2060\u200b\ufeff]*|\d+[.)])\s*\S", texto):
        out_vinetas = _medicamentos_enumerados(texto)
        if len(out_vinetas) >= 2:
            return out_vinetas
    # LA POSOLOGÍA, FUERA ANTES DE TROCEAR: «una capsula cada 12 horas por 3 meses» dejaba los
    # trozos «3 meses» y «capsula cada 12 horas» como medicamentos (provider 36, 2026-12-19
    # 09:32: «⚠️ No disponibles: CAPSULA CADA 12 HORAS, 3 MESES»).
    texto = _sin_posologia(_sin_envase(texto))
    trozos: list[str] = []
    ultimo = 0
    for m in _RE_CORTE_ITEM.finditer(texto):
        trozo = texto[ultimo : m.end()].strip(" ,.;:-")
        if trozo:
            trozos.append(trozo)
        ultimo = m.end()
    resto = texto[ultimo:].strip(" ,.;:-")
    if resto:
        trozos.append(resto)
    if len(trozos) < 2:
        return []
    # «complejo B»: el troceo se come la «B» por ser una letra suelta.
    _hay_complejo_b = bool(re.search(r"complejo\s+b\b", texto, re.IGNORECASE))
    out: list[str] = []
    for trozo in trozos:
        limpio = " ".join(_sin_motivo(trozo).split())
        # Un trozo que es SOLO un volumen/dosis («d 10cc») es la cola del ítem anterior, no
        # un medicamento: el «10cc» del complejo B acababa en la lista como producto.
        if re.fullmatch(r"d?\s*\d+(?:[.,]\d+)?\s*(?:cc|ml|mg|mgr|g)\s*", limpio, re.IGNORECASE):
            continue
        # LA FORMA DEL TROZO VIAJA CON EL TÉRMINO. `_extraer_termino_medicamento` se come
        # «en ampolla endovenoso» y luego el ítem «complejo b» no sabe que pidieron ampolla
        # (mientras «tiocolchicosido ampolla» sí la conservaba). Sin esto la lista agrupada
        # mezclaba tabletas y ampollas del mismo medicamento.
        _forma_trozo = re.search(
            r"\b(ampollas?|tabletas?|comprimidos?|capsulas?|jarabes?|cremas?|gotas?|"
            r"supositorios?|ovulos?|sobres?)\b",
            trozo,
            re.IGNORECASE,
        )
        _partes = _separar_dos_nombres(limpio)
        de = _parsear_medicamentos_receta(_partes[0])
        if len(_partes) > 1:
            # El segundo nombre es un medicamento APARTE, con su propia dosis.
            _de2 = _parsear_medicamentos_receta(_partes[1]) or [
                _limpiar_termino_medicamento(_partes[1]) or _partes[1]
            ]
            de = list(de) + [x for x in _de2 if x]
            logger.info(
                "troceo por dosis: dos nombres en un trozo — %r + %r", _partes[0], _partes[1]
            )
        if not de:
            cand = _limpiar_termino_medicamento(limpio) or limpio
            cand = _extraer_termino_medicamento(cand) or cand
            de = [cand] if cand and _termino_es_medicamento_plausible(cand) else []
        # La forma del trozo se AÑADE al término si no la lleva: da igual quién lo extrajo.
        if _forma_trozo:
            _palabra = _forma_trozo.group(1).lower()
            de = [
                x
                if re.search(
                    r"\b(ampolla|tableta|comprimido|capsula|jarabe|crema|gota|sobre)",
                    x,
                    re.IGNORECASE,
                )
                else f"{x} {_palabra}"
                for x in de
            ]
        for x in de:
            if _hay_complejo_b and "complejo" in x.strip().lower():
                # «complejo B» se conserva entero… sin perder la forma que traía el trozo
                # («complejo b ampolla»).
                x = re.sub(r"^complejo(?:\s+b)?", "complejo b", x.strip(), flags=re.IGNORECASE)
            if x and x not in out:
                out.append(x)
    # EL AGUA Y LA JERINGA NO SON MEDICAMENTOS cuando el mensaje pide otra cosa.
    _reales = [x for x in out if not _es_solo_accesorio_de_aplicacion(x)]
    if _reales and len(_reales) < len(out):
        logger.info(
            "troceo por dosis: se descarta %s (accesorio de aplicación, no medicamento)",
            [x for x in out if x not in _reales],
        )
    _final = _reales or out
    # «Precio de las gotas para nebulizar» deja el término «gotas»: con el mensaje hablando de
    # nebulizar/inhalar, es una consulta de nebulización y en el catálogo esos productos se
    # titulan «SOL. INH» / «SOL INH» (provider 36, 2026-12-30 08:42).
    if _RE_NEBULIZAR.search(texto or ""):
        _final = [
            _TERMINO_NEBULIZAR
            if (_es_forma_farmaceutica(x) or _es_termino_de_nebulizar(x))
            else x
            for x in _final
        ]
    # DOSIS ALTERNATIVAS DEL MISMO FÁRMACO: «pregabalina de 75 o de 150 MG» se fundía en
    # «pregabalina 75 150 mg», y el catálogo contestaba solo las de 150 («No tengo de 75 mg. Lo
    # tengo en: 150 mg») teniendo las de 75 en existencia (provider 36, 2026-12-30 08:42).
    _expandido: list[str] = []
    for x in _final:
        m = re.fullmatch(
            r"(.+?)\s+(\d+(?:[.,]\d+)?)\s+(\d+(?:[.,]\d+)?)\s*(mg|mcg|ml|g|cc|ui)?",
            x.strip(),
        )
        if m and not re.search(r"/", x):
            base, d1, d2, uni = m.groups()
            uni = uni or "mg"
            for d in (d1, d2):
                variante = f"{base} {d} {uni}"
                if variante not in _expandido:
                    _expandido.append(variante)
        elif x not in _expandido:
            _expandido.append(x)
    return _expandido


_INICIO_DE_ITEM = frozenset({
    "ampolla", "ampollas", "bureta", "buretas", "jeringa", "jeringas", "jelco", "jelcos",
    "macrogotero", "macrogoteros", "cubrebotas", "cubre", "aguja", "agujas", "guante",
    "guantes", "gasa", "gasas", "venda", "vendas", "sonda", "cateter", "catéter", "equipo",
    "equipos", "frasco", "sobre", "sobres", "caja", "cajas", "tubo", "fco", "bolsa", "bolsas",
    "tirro", "tela", "algodon", "algodón", "alcohol", "solucion", "solución", "suero",
})


def _medicamentos_por_oraciones(texto: str) -> list[str]:
    """Lista de medicamentos separada por PUNTOS («Ampolla de X. Ampolla de Y. Bureta de 50cc.»).

    Caso real (provider 36, 2026-12-17 12:14): el cliente pidió ocho cosas así —

        Ampolla d ranitidina endovenosa. Ampolla de Clorfenamina. Ampolla de Dexametasona 8mg.
        Bureta de 50 o 100cc. Jelco 20 y 22. Jeringa 10cc. Macrogoteros. Cubrebotas

    — y `_RE_SEP_LISTA` no separa por punto: la lista se partió en DOS trozos («100cc jelco 20» y
    «jeringa»), el agente cotizó un jelco y se quedó mudo con el resto.

    Solo actúa si hay 3+ oraciones y la mayoría EMPIEZA por envase o forma: una receta normal
    («tomar 1 cada 8 horas. volver en 7 días.») no pasa el filtro.
    """
    t = _coma_decimal(_sin_posologia(_sin_envase(texto or "")))
    if "\n" in t.strip():
        return []
    crudos = [p.strip(" .;:") for p in re.split(r"(?<=[a-z0-9])\.\s+", t, flags=re.IGNORECASE)]
    crudos = [p for p in crudos if p]
    if len(crudos) < 3:
        return []
    items: list[str] = []
    for p in crudos:
        # El preámbulo («Xfa precios de la siguiente lista: Ampolla d ranitidina…») se corta.
        if ":" in p:
            p = p.split(":")[-1].strip()
        items.append(p)

    def _parece_item(p: str) -> bool:
        palabras = _normalizar_tildes(p.lower()).split()
        if not palabras:
            return False
        if palabras[0] in _INICIO_DE_ITEM or _es_forma_farmaceutica(palabras[0]):
            return True
        return _tiene_evidencia_de_producto(p)

    elegidos = [p for p in items if _parece_item(p)]
    if len(elegidos) < 3:
        return []
    return elegidos


# ETIQUETAS DE CATEGORÍA DE UNA LISTA ESCRITA A MANO. El cliente agrupa su pedido con
# encabezados («Jabones:», «Medicina:») y el agente los buscaba en el catálogo: la respuesta
# anunciaba «⚠️ No disponibles: JABONES, MEDICINA» (provider 36, 2026-12-25 16:33).
_ETIQUETAS_CATEGORIA = {
    "jabon", "jabones", "medicina", "medicinas", "medicamento", "medicamentos", "crema",
    "cremas", "vitamina", "vitaminas", "suplemento", "suplementos", "pastilla", "pastillas",
    "jarabe", "jarabes", "inyectable", "inyectables", "producto", "productos", "lista",
    "pedido", "otros", "otras", "varios", "surtido", "aseo", "cuidado", "insumos", "de",
}


# NEBULIZAR ES UN USO, NO UN MEDICAMENTO. «Precio de las gotas para nebulizar» se quedaba en
# el término «gotas» y la respuesta era «⚠️ No disponibles en el catálogo: GOTAS», con el
# catálogo teniendo dos soluciones para inhalación (provider 36, 2026-12-30 08:42).
_RE_NEBULIZAR = re.compile(r"\bnebuliz\w*|\binhal\w*", re.IGNORECASE)
# «inh» es el término que trae TODOS los de «SOL. INH»/«SOL INH» (bromuro de ipratropio y
# duovent); «sol inh» solo encontraba el duovent.
_TERMINO_NEBULIZAR = "inh"
_ALIAS_DE_ENCABEZADO = {
    "inh": "PARA NEBULIZAR",
    "sol inh": "PARA NEBULIZAR",
    "sol. inh": "PARA NEBULIZAR",
}


_PALABRAS_DE_NEBULIZAR = {
    "gotas", "gota", "nebulizar", "nebulizacion", "nebulizaciones", "nebulizador",
    "inhalacion", "inhalar", "inhalador", "solucion", "sol", "para", "de", "las", "los",
    "la", "el", "nebuliza", "nebulice",
}


def _es_termino_de_nebulizar(termino: str) -> bool:
    """«gotas», «nebulizar», «solucion para inhalacion»: uso, no fármaco."""
    t = (termino or "").strip().lower()
    if not t:
        return False
    if not _RE_NEBULIZAR.search(t):
        return False
    return set(re.findall(r"[a-záéíóúñ]+", t)) <= _PALABRAS_DE_NEBULIZAR


def _es_consulta_de_nebulizar(crudo: str, limpio: str) -> bool:
    """¿La línea pide «gotas/solución para nebulizar» SIN nombrar un fármaco?"""
    if not _RE_NEBULIZAR.search(crudo or ""):
        return False
    if not limpio:
        return True
    return _es_forma_farmaceutica(limpio) or limpio.lower() in _RE_NEBULIZAR.pattern


def _terminos_por_lineas(texto: str) -> list[str]:
    """Lista escrita a mano: UN ARTÍCULO POR LÍNEA (lo habitual en un pedido por WhatsApp).

        Jabones:
        Isorgan
        Decomed

        Medicina:
        Notolac subligual 30mg
        Supositorio Evigax

        Alcohol absoluto
        Gasas
        Betadine
        Adhesivo

    Los encabezados de categoría (terminan en «:» o son una palabra de `_ETIQUETAS_CATEGORIA`)
    NO son medicamentos. Devuelve [] si no parece una lista (menos de dos artículos), para que
    el mensaje siga su camino normal.
    """
    terminos: list[str] = []
    for linea in (texto or "").splitlines():
        crudo = linea.strip().strip("-•*\t ").strip()
        if not crudo or crudo.endswith(":"):
            continue
        if len(crudo.split()) > 5:  # una frase no es una línea de lista
            continue
        # DOS MEDICAMENTOS EN LA MISMA LÍNEA. «Atorvastina 40mg y Empaglofozina 25mg.» se
        # tomaba como UN término: la respuesta encabezaba «ATORVASTINA 40MG EMPAGLOFOZINA
        # 25MG» y avisaba «No tengo de 40 mg. Lo tengo en: 25 mg» — la dosis de una contra la
        # del otro (provider 36, 2026-12-30 07:53).
        trozos = [crudo]
        if re.search(r"\s(?:y|e|mas|más)\s", crudo, re.IGNORECASE):
            _partes = re.split(r"\s(?:y|e|mas|más)\s", crudo, flags=re.IGNORECASE)
            if (
                len(_partes) == 2
                and all(
                    re.search(r"\d+\s*(?:mg|mcg|gr?|ml|cc|ui)\b", x, re.IGNORECASE)
                    for x in _partes
                )
            ):
                trozos = [x.strip(" .,;") for x in _partes]
        for trozo in trozos:
            limpio = _limpiar_termino_medicamento(trozo)
            if _es_consulta_de_nebulizar(trozo, limpio):
                limpio = _TERMINO_NEBULIZAR
            if not limpio or limpio.lower() in _ETIQUETAS_CATEGORIA:
                continue
            if not _termino_es_medicamento_plausible(limpio):
                continue
            if limpio not in terminos:
                terminos.append(limpio)
    return terminos if len(terminos) >= 2 else []


def _medicamentos_enumerados(texto: str) -> list[str]:
    """Medicamentos de una consulta que ENUMERA varios (con separadores).

    'Precio de valsartan 80 hidroclorotiazida 12.5 y omeprazol'
      → ['valsartan 80 hidroclorotiazida 12', 'omeprazol']
    """
    if not texto:
        return []
    # El nombre de la persona NO es un medicamento de la lista: sin esto la rafaga
    # «…amiga María, ustedes tendrán SEDIVAL…» producia el trozo 'maria' y el cliente
    # leia «No disponibles en el catalogo: MARIA».
    texto = _sin_nombre_de_persona(texto)
    # EL ENVASE, ANTES DE TROCEAR: «Omeprazol 6 Blíster» → «Omeprazol». Si se quita después,
    # queda el «6» suelto y el agente lo lee como dosis («No tengo de 6 mg») — provider 36,
    # 2026-12-19 09:31, siete de ocho medicamentos declarados no disponibles.
    texto = _sin_envase(texto)
    # LA POSOLOGÍA NO ES UN MEDICAMENTO: «una capsula cada 12 horas por 3 meses» producía los
    # términos «CAPSULA CADA 12 HORAS» y «3 MESES» en el aviso de no disponibles.
    texto = _sin_posologia(texto)
    # La coma decimal no separa medicamentos: 'bisoprolol 2,5 mg' es uno solo.
    limpio_txt = _coma_decimal(texto)
    # ── LISTA CON VIÑETAS ────────────────────────────────────────────────────────────────
    #
    # Una viñeta por línea ES la lista (WhatsApp):
    #     -Acetominofen
    #     -Amlodipina
    #     -Asaprol Tab 81mg
    #     -Omega 3 caps
    #     -Citrato de magnesio Tab 500mg
    #     Equaliv Tab.
    # Sin esto el separador solo miraba comas y conjunciones, la lista entera caía en UN
    # término y el agente contestaba «ACETOMINOFEN AMLODIPINA TAB 81MG» (provider 36,
    # 2026-12-12 13:37).
    if re.search(r"(?m)^\s*(?:[-•*·⁃●○◦▪▫■□‣∙❖►▶◆◇][\u2060\u200b\ufeff]*|\d+[.)])\s*\S", limpio_txt):
        # LO QUE VA ANTES DE LA PRIMERA VIÑETA ES EL ENCABEZADO, NO UN MEDICAMENTO.
        # «Y también contarán con:» se buscaba como fármaco y el cliente leía
        # «⚠️ No disponibles en el catálogo: CONTARAN» (provider 36, 2026-12-12 20:09).
        # (línea a línea: el lookahead con `.*?` se comía también la PRIMERA viñeta)
        _lineas_txt = limpio_txt.splitlines()
        for _i, _l in enumerate(_lineas_txt):
            if re.match(r"\s*(?:[-•*·⁃●○◦▪▫■□‣∙❖►▶◆◇][\u2060\u200b\ufeff]*|\d+[.)])\s*\S", _l):
                # PERO SOLO SI DE VERDAD ES UN ENCABEZADO. «Amikacina, Biglin EV 500 MG»
                # abría la lista y se descartaba como si fuera el título: el medicamento
                # desaparecía y el resto se leía como un solo término (provider 36,
                # 2026-12-17 17:44). Si la línea trae DOSIS, es un medicamento más.
                _previas = [x for x in _lineas_txt[:_i] if x.strip()]
                _es_encabezado = bool(_previas) and not any(
                    re.search(r"\d+\s*(?:mg|ml|gr?|mcg|ui|%|g)\b", x, re.I) for x in _previas
                ) and all(
                    x.strip().endswith(":") or len(x.strip().split()) <= 6 for x in _previas
                )
                limpio_txt = "\n".join(_lineas_txt[:_i] if not _es_encabezado else []) + (
                    "\n" if not _es_encabezado else ""
                ) + "\n".join(_lineas_txt[_i:])
                break
        trozos = [
            p.strip()
            for p in re.split(r"(?m)^\s*(?:[-•*·⁃●○◦▪▫■□‣∙❖►▶◆◇][\u2060\u200b\ufeff]*|\d+[.)])\s*", limpio_txt)
            if p.strip()
        ]
        # cada trozo puede traer varias líneas sin viñeta: se separan también
        trozos = [
            t.strip()
            for bruto in trozos
            for t in re.split(r"\n+", bruto)
            if t.strip()
        ]
    else:
        trozos = [p.strip() for p in _RE_SEP_LISTA.split(limpio_txt) if p.strip()]
    if len(trozos) < 2:
        return []
    out: list[str] = []
    for trozo in trozos:
        de = _parsear_medicamentos_receta(_sin_motivo(trozo))
        if de:
            out.extend(de)
        else:
            # Un trozo sin medicamento reconocido puede ser continuación del anterior
            # ('valsartan 80' + 'hidroclorotiazida 12.5' describen la MISMA combinación).
            #
            # PERO tiene que PARECER un medicamento. Antes bastaba una palabra de 5+
            # letras, y con eso se colaba CUALQUIER frase: en
            #     "Buenas tardes, puedes darme precio de las gotas oftalmicas Clarasol."
            # el SALUDO 'Buenas tardes' pasaba el filtro y el cliente recibía
            #     ⚠️ No disponibles en el catálogo: BUENAS TARDES
            # o sea el saludo presentado como un medicamento que no tenemos.
            limpio = " ".join(_sin_motivo(trozo).split())
            if not limpio or not re.search(r"[a-záéíóúüñ]{5,}", limpio):
                continue
            # El motivo se quita ANTES de decidir: en 'puedes darme precio de las gotas
            # oftalmicas Clarasol' lo que sobra es el verbo, no el fármaco.
            cand = _limpiar_termino_medicamento(limpio) or limpio
            # Un saludo ('buenas tardes') NO es un medicamento.
            if _es_solo_saludo(cand) or _es_solo_saludo(limpio):
                continue
            # Título = el fármaco, no la frase del cliente ('gotas oftalmicas clarasol').
            cand = _extraer_termino_medicamento(cand) or cand
            if _termino_es_medicamento_plausible(cand):
                out.append(cand)
    # «gotas» en un mensaje que habla de nebulizar/inhalar: es la solución para inhalación
    # («SOL. INH» en el catálogo), no un producto llamado GOTAS.
    if _RE_NEBULIZAR.search(texto or ""):
        out = [
            _TERMINO_NEBULIZAR
            if (_es_forma_farmaceutica(x) or _es_termino_de_nebulizar(x))
            else x
            for x in out
        ]
    # «pregabalina 75» + «150 mg»: la segunda es la OTRA dosis del mismo fármaco, no un
    # medicamento sin nombre. Se piden las dos por separado (el catálogo contestaba solo 150
    # y avisaba «No tengo de 75 mg» teniendo las de 75).
    _out2: list[str] = []
    for x in out:
        if re.fullmatch(r"\d+(?:[.,]\d+)?\s*(?:mg|mcg|ml|g|cc|ui)", x.strip()):
            if _out2:
                _prev = _out2[-1]
                m = re.fullmatch(r"(.+?)\s+(\d+(?:[.,]\d+)?)\s*(mg|mcg|ml|g|cc|ui)?", _prev.strip())
                if m:
                    base, d1, uni = m.groups()
                    uni = uni or re.sub(r"^\d+(?:[.,]\d+)?\s*", "", x.strip()) or "mg"
                    d2 = re.match(r"\d+(?:[.,]\d+)?", x.strip()).group(0)
                    _out2[-1] = f"{base} {d1} {uni}"
                    _out2.append(f"{base} {d2} {uni}")
                    continue
        if x not in _out2:
            _out2.append(x)
    return _out2 or out


# Palabras del MOTIVO de la consulta: no son medicamentos aunque queden en el trozo
# ("… precio de estos medicamentos farma  D2000 K2D3  …" deja "de estos medicamentos
# farma" al primer trozo).
_RE_RUIDO_LISTA = re.compile(
    r"\b(?:estos?|estas?|medicamentos?|medicinas?|precios?|cuanto|cuánto|vale[n]?|"
    r"gracias|favor|saludos?|buen[oa]s?|dias?|días?|tardes?|noches?|farma|farmacia|"
    r"necesito|quisiera|quiero|tienen|tienes|disponen|dispone|busco|saber|si)\b",
    re.IGNORECASE,
)


# Genéricos de producto que NO son un medicamento por sí solos: "jabón", "crema",
# "gel", "aceite"… El trozo que les sigue es su CALIFICADOR ("íntimo", "de bebé",
# "hidratante"), no otro medicamento.
_GENERICOS_PRODUCTO = {
    "jabon", "jabones", "crema", "cremas", "gel", "geles", "locion", "shampoo",
    "champu", "aceite", "agua", "alcohol", "polvo", "solucion", "gotas", "spray",
    "suero", "leche", "papel", "panal", "panales", "toalla", "toallas", "cepillo",
    "hilo", "protector", "protectores", "preservativo", "preservativos",
    "lubricante", "lubricantes", "jaboncillo", "desodorante", "talco", "enjuague",
}

# Calificadores que acompañan a un genérico: si quedan SOLOS como término, no son un
# medicamento que buscar (generaban "⚠️ No disponibles en el catálogo: INTIMO" y una
# cascada de 8 búsquedas con permutaciones del typo: nitimo, itnimo, initmo…).
_CALIFICADORES_PRODUCTO = {
    "intimo", "intima", "intimos", "intimas", "femenino", "femenina", "masculino",
    "masculina", "infantil", "bebe", "bebes", "natural", "hidratante", "sensitive",
    "sensitivo", "antibacterial", "liquido", "liquida", "barra", "glicerinado",
    "manzanilla", "avena", "pepino", "neutro", "ph", "fresco", "fresh",
}


def _palabras_simples(texto: str) -> list[str]:
    return [w for w in re.findall(r"[a-záéíóúüñ]+", _normalizar_tildes((texto or "").lower())) if w]


def _medicamentos_por_espacios(texto: str) -> list[str]:
    """Medicamentos de una consulta separada por DOBLES ESPACIOS en UNA línea.

    Caso real (2026-11-26): el cliente pegó la lista desde otro lado y llegó como
    una sola línea sin comas, con los productos separados por doble espacio:

        'Buenos días saludos por favor precio de estos medicamentos farma  D2000 K2D3
         alodipina 10  vitamina B12 centrum y magnesio gracias'

    `_medicamentos_enumerados` solo corta por comas y « y », así que devolvía
    ['magnesio'] y `_parece_lista_medicamentos` daba False: el agente buscaba «K2» y
    «VITAMINA» y respondía con TRES VITAMINA C, dejando fuera D2000, amlodipina y
    magnesio. Aquí se parte por 2+ espacios (y por los separadores de lista dentro de
    cada trozo) y se descarta el motivo de la consulta.

    'D2000 K2D3  alodipina 10  vitamina B12 centrum y magnesio'
      → ['d2000 k2d3', 'alodipina 10', 'vitamina b12 centrum', 'magnesio']
    """
    if not texto:
        return []
    texto = _sin_nombre_de_persona(texto)
    t = " ".join(_sin_motivo(texto).split(" ")) if texto else texto
    trozos: list[str] = []
    for pedazo in re.split(r"\s{2,}", (t or texto).strip()):
        trozos.extend(p for p in _RE_SEP_LISTA.split(pedazo) if p.strip())
    # "jabón  íntimo" llega como DOS trozos por los dobles espacios, pero es UN solo
    # producto: se une el genérico con el trozo que lo califica. Sin esto, el agente
    # buscaba "jabon" e "intimo" por separado, respondía dos bloques con el MISMO
    # producto repetido y encabezaba con "⚠️ No disponibles: INTIMO".
    unidos: list[str] = []
    i = 0
    while i < len(trozos):
        actual = trozos[i]
        palabras_act = _palabras_simples(actual)
        # El trozo puede traer artículos pegados ("del jabón"), así que se busca un
        # GENÉRICO en cualquier posición y se une solo si lo que sigue es un
        # CALIFICADOR conocido ("íntimo", "hidratante", "de bebé").
        tiene_generico = any(w in _GENERICOS_PRODUCTO for w in palabras_act)
        if tiene_generico and i + 1 < len(trozos):
            siguiente = trozos[i + 1]
            palabras_sig = _palabras_simples(siguiente)
            es_calificador = bool(palabras_sig) and all(
                w in _CALIFICADORES_PRODUCTO or len(w) <= 2 for w in palabras_sig
            )
            if es_calificador and not re.search(r"\d", siguiente):
                unidos.append(f"{actual.strip()} {siguiente.strip()}")
                i += 2
                continue
        unidos.append(actual)
        i += 1

    out: list[str] = []
    vistos: set[str] = set()
    for trozo in unidos:
        limpio = " ".join(_RE_RUIDO_LISTA.sub(" ", trozo).split())
        if not limpio:
            continue
        # Un CALIFICADOR suelto ("intimo") no es un medicamento: es la segunda mitad de
        # "jabón íntimo". Buscarlo devolvía lubricantes y encabezaba la lista con un
        # "no disponible" que no existe.
        palabras_limpias = _palabras_simples(limpio)
        if len(palabras_limpias) == 1 and palabras_limpias[0] in _CALIFICADORES_PRODUCTO:
            continue
        cand = _limpiar_termino_medicamento(limpio) or limpio
        if _es_solo_saludo(cand) or _es_solo_saludo(limpio):
            continue
        cand = _extraer_termino_medicamento(cand) or cand
        cand = " ".join(cand.split())
        if not cand or cand in vistos:
            continue
        if _termino_es_medicamento_plausible(cand):
            vistos.add(cand)
            out.append(cand)
    return out


def _filtrar_por_dosis(
    products: list[dict[str, Any]], dosis: str
) -> list[dict[str, Any]]:
    """Deja solo los productos cuya CONCENTRACIÓN coincide con la dosis pedida.

    POR QUÉ HACE FALTA FILTRAR LOCALMENTE: buscar con la dosis en el término NO basta.
    Medido contra el catálogo real del provider 05:
        'carvedilol 6.25 mg'      → 5 productos, TODOS de 25 mg   (0 coincidencias)
        'hidroclorotiazida 12.5 mg' → 9 productos, 5 de 12.5 y 4 de 25
        'candesartan 16 mg'       → 2 productos, ambos de 16 mg   (el único que filtra)
    El motor del catálogo cae al grupo difuso y matchea por el FÁRMACO ignorando el número,
    así que devuelve concentraciones mezcladas. Caso real: el cliente pidió 3 medicamentos
    con su dosis y recibió todas las concentraciones de cada uno.

    Si el filtro deja 0 productos NO se descarta todo: se devuelve la lista completa, porque
    es mejor ofrecer las concentraciones disponibles (el cliente elige) que negar el
    medicamento por una dosis que este catálogo quizá no maneja.
    """
    if not dosis or not products:
        return products
    objetivo = dosis.replace(",", ".").strip()
    out: list[dict[str, Any]] = []
    for p in products:
        nom = str(p.get("producto") or p.get("nombre") or p.get("title") or "")
        # Concentraciones escritas en el título: '12.5MG', '6,25', '80/12,5', '80 MG'.
        nums = {
            n.replace(",", ".")
            for n in re.findall(r"\d+(?:[.,]\d+)?", nom)
        }
        if objetivo in nums:
            out.append(p)
    return out or products


def _filtrar_por_envase(
    products: list[dict[str, Any]], envase: str
) -> list[dict[str, Any]]:
    """Deja solo los productos cuyo ENVASE coincide con el que pidió el cliente.

    Es el hermano de `_filtrar_por_dosis`, y hace la misma falta: el motor del catálogo
    matchea por el FÁRMACO e IGNORA los números, así que devuelve los envases mezclados.

    Caso real (conv 2109, provider 19): el cliente pidió
        "Glimepiride de. 4 MG x 30 Tab"
    y recibía 4 opciones, la primera de ellas `GLIMEPIRIDA 4 MG X 10 TAB` — 10 tabletas
    cuando pidió 30. Medido en ese catálogo: 'candesatan 30 tab' devuelve 12 productos
    (10 de envase 30 y 2 de envase 10); 'amlodipina 5 mg 30 tab' devuelve 6 (4 de 30 y
    2 de 10).

    Si el filtro deja 0 productos NO se descarta todo: se devuelve la lista completa. Es
    mejor ofrecer los envases que hay (el cliente elige, o se le puede decir que el de 30
    no está) que negar el medicamento por un envase que este catálogo quizá no maneje.

    Los productos cuyo envase NO se puede leer del título se descartan mientras haya
    otros que sí coincidan: si el cliente pidió 30, no se le puede confirmar que un
    producto ilegible trae 30. (Medido: en estos catálogos el título siempre trae el
    envase, así que no se pierde nada.)
    """
    if not envase or not products:
        return products
    objetivo = envase.lstrip("0") or envase
    out = [
        p for p in products
        if _envase_de_nombre(p.get("producto") or p.get("nombre") or p.get("title"))
        == objetivo
    ]
    return out or products


# Palabras que nombran la FORMA farmacéutica o el vehículo, no un producto: un aviso
# "No tengo BUCAL" no dice nada al cliente (ver `_aviso_no_lo_tengo`).
_PALABRAS_DE_FORMA = frozenset({
    "bucal", "oral", "sublingual", "topica", "topico", "oftalmica", "oftalmico", "otica",
    "nasal", "rectal", "vaginal", "inyectable", "solucion", "suspension", "jarabe",
    "tableta", "tabletas", "tab", "tabs", "comprimido", "comprimidos", "comp", "capsula",
    "capsulas", "cap", "caps", "ampolla", "ampollas", "amp", "inyectable", "gel", "crema",
    "unguento", "pomada", "locion", "shampoo", "gotas", "spray", "polvo", "granulado",
    "sobre", "sob", "supositorio", "supositorios", "ovulo", "ovulos", "ovu", "parche",
    "sol", "susp", "jab", "pediatrico", "adulto", "infantil", "recubiertas", "recubierta",
})


def _norm_simple(texto: str) -> str:
    """minúsculas y sin acentos, para comparar palabras sueltas."""
    base = (texto or "").strip().lower()
    for a, b in (("á", "a"), ("é", "e"), ("í", "i"), ("ó", "o"), ("ú", "u"), ("ü", "u")):
        base = base.replace(a, b)
    return base


# "Vivacina es sertralina", "«X» corresponde a Y", "se llama Y"…
_RE_AFIRMA_EQUIVALENCIA = re.compile(
    r"\b(?:es|corresponde\s+a|equivale\s+a|se\s+llama|su\s+principio\s+activo\s+es)\b",
    re.IGNORECASE,
)


# Ojo con los miles: `\d+(?:[.,]\d{1,2})?` cortaba "Bs 9.415,18" en "9.41". El primer
# grupo reconoce 9.415,18 / 2.629 / 1.234.567,89; el segundo, 7,02 / 7.02.
_RE_MONTO_CITADO = re.compile(
    r"\$\s*(\d{1,3}(?:\.\d{3})+(?:,\d{1,2})?|\d+(?:[.,]\d{1,2})?)"
    r"|\bBs\.?\s*(\d{1,3}(?:\.\d{3})+(?:,\d{1,2})?|\d+(?:[.,]\d{1,2})?)",
    re.I,
)


def _montos_respaldados(texto: str, runtime: Any) -> bool:
    """¿Los importes que cita la respuesta son de la lista que el cliente YA vio?

    G6 vetaba "datos de producto sin respaldo de catálogo" mirando solo
    `last_products` (los del turno actual). Cuando el cliente contesta "Este" o
    "Si tienen disponibilidad." el turno no busca nada, `last_products` está vacío, y el
    agente —que SÍ tiene respaldo, la lista del turno anterior— acababa recibiendo la
    plantilla "No tengo información confirmada sobre ese medicamento…", que no viene a
    cuento. Medido en la prueba en vivo del 2026-11-07 (4 de 4 vetos G6).
    """
    opciones = getattr(runtime, "last_options", None) or []
    if not opciones:
        return False
    reales: list[float] = []
    for p in opciones:
        for clave in ("precio", "precioBs", "precio_bs"):
            v = p.get(clave) if isinstance(p, dict) else None
            if isinstance(v, (int, float)):
                reales.append(round(float(v), 2))
            elif isinstance(v, str):
                try:
                    reales.append(round(float(v.replace(".", "").replace(",", ".")), 2))
                except ValueError:
                    pass
    if not reales:
        return False
    citados = [v for v in (_a_float(a or b) for a, b in _RE_MONTO_CITADO.findall(texto)) if v is not None]
    if not citados:
        return False
    return all(any(abs(c - r) < 0.02 for r in reales) for c in citados)


def _a_float(cifra: str) -> float | None:
    """'7,02' → 7.02 · '6.290,78' → 6290.78 · '2.629' → 2629.0 (formato venezolano)."""
    s = (cifra or "").strip()
    if not s:
        return None
    tiene_coma, tiene_punto = "," in s, "." in s
    try:
        if tiene_coma and tiene_punto:
            return float(s.replace(".", "").replace(",", "."))
        if tiene_coma:
            return float(s.replace(",", "."))
        if tiene_punto:
            entero, _, dec = s.partition(".")
            if len(dec) == 3 and entero:          # '2.629' son miles, no decimales
                return float(s.replace(".", ""))
            return float(s)
        return float(s)
    except ValueError:
        return None


_RE_ES_EQUIVALENTE = re.compile(
    r"\b(?:es|son)\s+equivalentes?\s+(?:a|al|con|del?)\s+([A-Za-zÁÉÍÓÚÑ0-9][\wÁÉÍÓÚÑáéíóúñ/\- ]{1,30})",
    re.IGNORECASE,
)
_RE_ES_LO_MISMO = re.compile(
    r"\b(?:es|son)\s+lo\s+mismo\s+(?:que|al?)\s+([A-Za-zÁÉÍÓÚÑ0-9][\wÁÉÍÓÚÑáéíóúñ/\- ]{1,30})",
    re.IGNORECASE,
)


def _sin_prometer_equivalencia(texto: str) -> str:
    """«Equivalente» es una afirmación reguladora, no un sinónimo de «mismo principio activo».

    Caso real (provider 36, 2026-12-16): el cliente enseñó **SEMAVIC** (semaglutida de
    Geropharm) y preguntó si era equivalente a **OZEMPIC** (Novo Nordisk). Mismo principio
    activo, sí; intercambiables solo si la agencia reguladora lo declara (biosimilaridad). La
    farmacia puede decir «mismo principio activo, otra marca», no «equivalente».
    """
    if not texto:
        return texto
    bajo = texto.lower()
    if "equivalente" not in bajo and "es lo mismo" not in bajo and "son lo mismo" not in bajo:
        return texto
    nuevo = _RE_ES_EQUIVALENTE.sub(
        lambda m: f"tiene el mismo principio activo que {m.group(1).strip()}, pero es otro producto",
        texto,
    )
    nuevo = _RE_ES_LO_MISMO.sub(
        lambda m: f"tiene el mismo principio activo que {m.group(1).strip()}, pero no es el mismo producto",
        nuevo,
    )
    if nuevo != texto:
        logger.warning("respuesta: prometía una equivalencia de marca — se dice «mismo principio activo»")
    return nuevo


def _sin_equivalencia_inventada(texto: str, runtime: Any) -> str:
    """Quita de la respuesta la AFIRMACIÓN de que una marca es un principio activo.

    Prueba en vivo con tráfico real de Ospino (provider 05, 2026-11-06):

        cliente: "tienes vivacina"
        agente : "Vivacina es sertralina, y sí la tengo" + lista de SERTRALINA

    y dos turnos antes, con la MISMA palabra, había contestado DOXICICLINA. El mapeo lo
    adivina el LLM en `_buscar_por_principio_activo`; si no viene de `aliases.py` no hay
    certeza, y afirmarlo es exactamente lo que la regla del negocio prohíbe: si la
    respuesta no es precisa, mejor no ofrecer productos incoherentes.

    Se conserva el ofrecimiento (útil: 'depomedrol' → metilprednisolona), pero como
    PREGUNTA y sin afirmar la equivalencia.
    """
    info = getattr(runtime, "principio_inferido", None)
    if not info or not texto:
        return texto
    marca, principio = info
    marca_n = _norm_simple(marca)
    principio_n = _norm_simple(principio)
    if not marca_n or not principio_n:
        return texto

    lineas = texto.splitlines()
    fuera = False
    conservadas: list[str] = []
    for linea in lineas:
        ln = _norm_simple(linea)
        afirma = (
            marca_n in ln
            and principio_n in ln
            and _RE_AFIRMA_EQUIVALENCIA.search(ln)
        )
        if afirma:
            fuera = True
            continue
        conservadas.append(linea)
    nuevo = "\n".join(conservadas).strip()
    if not fuera:
        return texto

    aviso = (
        f"⚠️ No tengo «{marca.upper()}» en el catálogo con ese nombre. "
        f"Si te sirve el principio activo, tengo {principio.upper()}:"
    )
    logger.info(
        "equivalencia inventada retirada: %r → %r (el mapeo no viene de aliases.py)",
        marca, principio,
    )
    return f"{aviso}\n\n{nuevo}" if nuevo else aviso


def _aviso_no_lo_tengo(term: str, ausente: str) -> str:
    """Aviso cuando el cliente pidió algo que NO está en el catálogo pero hay lista.

    POR QUÉ HACE FALTA: el motor del catálogo exige todos los tokens y, si no los encuentra,
    reintenta con OR — así que una marca que no existe se cae SILENCIOSAMENTE y el cliente
    recibe una lista de otras marcas bajo el TÍTULO DE LO QUE PIDIÓ.

    Caso real (conv 2109, provider 19, 2026-10-17 12:01):
        cliente: "Buenas tardes tiene disponible crema dental sensodyne y que costo porf"
        agente : "CREMA DENTAL SENSODYNE" seguido de 8 productos... NINGUNO de Sensodyne
                 (Colgate Triple Acción, Colgate Kids, Tantum Verde...).
    `sensodyne` da 0 productos en ese catálogo: el título prometía algo que la lista no
    cumplía. Re-listar sin decir el NO es no responder — la misma regla que el aviso de
    envase.

    Devuelve '' si no hay nada que avisar.
    """
    if not term or not ausente:
        return ""
    # La LETRA de la vitamina no es "algo que no tengo": 'vitamina c' producía
    #     ⚠️ No tengo C. De VITAMINA hay esto:
    # encima de una lista de VITAMINA C (provider 32, 2026-10-29).
    if len(ausente.strip()) < 2 or _es_letra_de_vitamina(ausente.strip().lower(), term):
        return ""
    # LA FORMA NO ES UN PRODUCTO. Prueba en vivo con tráfico real (provider 05,
    # 2026-11-06): "pinvex solución bucal" avisó
    #     ⚠️ No tengo BUCAL. De PINVEX hay esto:
    # y "solunoval bucal" avisó
    #     ⚠️ No tengo SOLUNOVAL. De BUCAL hay esto:
    # Las dos frases son incoherentes: 'bucal' no es algo que se tenga o no. De la forma
    # pedida ya se ocupa `_aviso_forma` / el filtro de forma.
    ausente_norm = _norm_simple(ausente)
    if ausente_norm in _PALABRAS_DE_FORMA:
        return ""
    resto = " ".join(w for w in term.split() if w.lower() != ausente.lower())
    resto_util = [w for w in resto.split() if _norm_simple(w) not in _PALABRAS_DE_FORMA]
    # EL NOMBRE COMPLETO. Decir «No tengo B12» cuando el cliente pidió «Hepafol B12» deja la
    # frase sin sujeto: lo que no hay es la presentación HEPAFOL B12 (provider 36,
    # 2026-12-12 20:35). Se nombra el término tal cual y, debajo, lo que sí hay.
    # QUÉ SE NOMBRA. Si la palabra ausente va al PRINCIPIO («amor nitrofurantoina»: 'amor' es
    # el vocativo) se nombra solo esa palabra. Si va DESPUÉS del fármaco («hepafol b12»: falta
    # la variante B12) se nombra el pedido COMPLETO, porque «No tengo B12» deja la frase sin
    # sujeto (provider 36, 2026-12-12 20:35).
    _palabras_term = [w for w in term.split() if w.strip()]
    _ausente_es_primera = bool(_palabras_term) and (
        _norm_simple(_palabras_term[0]) == _norm_simple(ausente)
    )
    _nombrado = ausente.upper() if _ausente_es_primera else (
        _termino_sin_forma(term).strip().upper() or term.strip().upper()
    )
    if resto_util:
        # «De HEPAFOL CAP hay esto» → la forma no va en el nombre del medicamento.
        return f"⚠️ No tengo {_nombrado}. De {' '.join(resto_util).upper()} hay esto:"
    return f"⚠️ No tengo {_nombrado}."


def _aviso_sustitucion(runtime: Any) -> str:
    """Encabezado que deja claro que la lista es una ALTERNATIVA, no lo que se pidió.

    Caso real (provider 36): el cliente pide LOGANIL 250 mg jarabe y el catálogo tiene
    GULAPER — mismo principio activo, misma dosis, misma presentación. Sin este aviso la
    respuesta titula «GULAPER» a secas y el cliente cree que se le vendió su LOGANIL.
    """
    pedido = str(
        getattr(runtime, "last_products_term", None) or getattr(runtime, "last_term", "") or ""
    ).strip()
    pa = ", ".join(getattr(runtime, "principio_activo_resuelto", None) or [])
    base = f"No tengo {pedido.upper()}" if pedido else "No tengo ese medicamento"
    if pa:
        return (
            f"{base} en el catálogo, pero sí tengo el mismo principio activo "
            f"({pa.title()}) con la misma dosis y presentación:"
        )
    return f"{base} en el catálogo, pero sí tengo su equivalente:"


def respuesta_casi_marca(
    termino: str, marca: str, alternativas: list[dict[str, Any]]
) -> str:
    """Confirmación cuando el cliente escribió mal el nombre pero el producto existe.

    Caso real (provider 33, 2026-11-28 12:36): «Me indican precio de budecor» + «Gotas».
    El catálogo tenía BUDECORT SOL P. INHAL 15ML ($10,42) y el agente respondió
    «⚠️ No tengo BUDECOR» DOS VECES, titulando la lista con el nombre mal escrito.

    Aquí no se niega nada: se pregunta si era esa marca y se dan hasta dos presentaciones
    (decisión de producto) ordenadas por precio.
    """
    if not alternativas:
        return ""
    marca_txt = (marca or "").strip().upper()
    if len(alternativas) == 1:
        lineas = [f"¿Escribías *{marca_txt}*? Tengo este:"]
    else:
        lineas = [f"¿Escribías *{marca_txt}*? Tengo:"]
    for i, p in enumerate(alternativas, 1):
        nombre = str(p.get("producto") or p.get("nombre") or "").strip()
        usd = p.get("precio")
        bs = p.get("precioBs")
        usd_s = f"${_fmt_ve(usd)}" if isinstance(usd, (int, float)) else "$—"
        bs_s = f"Bs {_fmt_ve(bs)}" if isinstance(bs, (int, float)) else "Bs —"
        lineas.append(f"💊 {i}. {nombre}")
        lineas.append(f"   {usd_s}  |  {bs_s}")
    if len(alternativas) == 1:
        lineas.append("¿Es ese? Si buscas otra presentación, dime cuál.")
    else:
        lineas.append("Dime cuál te sirve (o si buscas otra presentación).")
    return "\n".join(lineas)


def _normalizar_para_comparar(texto: str) -> str:
    """Texto plano comparable: sin formato de WhatsApp, sin tildes, espacios simples."""
    t = _normalizar_tildes(a_formato_whatsapp(texto or "").lower())
    return re.sub(r"\s+", " ", t).strip()


def _misma_respuesta(nuevo: str, previo: str) -> bool:
    """¿El agente está a punto de enviar lo MISMO que ya envió en el turno anterior?

    Igualdad exacta o casi (≥0.92 de similitud): el modelo suele cambiar una coma o un
    emoji y creer que dijo algo distinto.
    """
    a, b = _normalizar_para_comparar(nuevo), _normalizar_para_comparar(previo)
    if not a or not b:
        return False
    if a == b:
        return True
    return difflib.SequenceMatcher(None, a, b).ratio() >= 0.92


def _mostro_lista_numerada(texto: str) -> bool:
    """¿Ese mensaje del agente traía una lista numerada que el cliente pueda elegir?

    Es la prueba de que «el número de la opción» significa algo. Sin ella, el cliente que
    acababa de leer una NEGATIVA («No tengo PASTILLAS DEL DESPUES») recibía «Respóndeme el
    número de la opción (1, 2…)” sobre un menú que nunca vio.
    """
    t = texto or ""
    if re.search(r"💊\s*1[.)]", t):
        return True
    return bool(re.search(r"(?m)^\s*1[.)]\s+\S", t))


def _acotar_lista_a_la_forma(texto: str, familia: str | None) -> str:
    """RED DE SEGURIDAD: deja en la lista SOLO la forma farmacéutica que pidió el cliente.

    El filtro bueno vive en la búsqueda (`_aplicar_forma`), pero depende de que el término
    buscado y la línea del mensaje compartan palabra: si el cliente escribe «Diclofenac
    inyectable» y el modelo busca «diclofenaco», la forma se perdía y la lista salía con las
    nueve presentaciones (tabletas, gel, crema, colirio) — provider 36 y Famifarma,
    2026-12-26 21:52. Aquí se recorta sobre el texto final, que no depende del modelo.

    Solo quita las presentaciones de OTRA forma conocida; las que no dicen su forma en el
    título se quedan, y si al final no quedaría ninguna se devuelve el texto intacto.
    """
    if not texto or not familia or "💊" not in texto:
        return texto
    lineas = texto.split("\n")
    salida: list[str] = []
    quitadas = 0
    quedan = 0
    i = 0
    while i < len(lineas):
        m = re.match(r"^\s*💊\s*\d+\.\s*(.+)$", lineas[i])
        if not m:
            salida.append(lineas[i])
            i += 1
            continue
        etiqueta = _etiqueta_de_forma(m.group(1))
        fam_producto = _FAMILIA_DE_FORMA.get(etiqueta) if etiqueta else None
        if fam_producto and fam_producto != familia:
            quitadas += 1
            i += 1
            # la línea del precio pertenece a la opción que se va
            if i < len(lineas) and re.match(r"^\s*\$", lineas[i]):
                i += 1
            continue
        quedan += 1
        salida.append(lineas[i])
        i += 1
    if not quitadas or not quedan:
        if quitadas and not quedan:
            logger.info(
                "forma: %d presentación(es) de otra forma — se dejan (no quedaría ninguna)",
                quitadas,
            )
        return texto
    # Renumerar las opciones que quedaron.
    n = 0
    renumerado: list[str] = []
    for ln in salida:
        m = re.match(r"^(\s*💊\s*)\d+(\.\s*.*)$", ln)
        if m:
            n += 1
            renumerado.append(f"{m.group(1)}{n}{m.group(2)}")
        else:
            renumerado.append(ln)
    logger.info(
        "forma: %d presentación(es) fuera de la forma pedida (%s) — lista recortada a %d",
        quitadas, familia, quedan,
    )
    return "\n".join(renumerado)


_RE_PREGUNTA_DEL_CLIENTE = re.compile(
    r"\?|¿|^\s*(?:es|son|tiene|tienen|hay|sirve|cu[aá]l|c[oó]mo|qu[eé]|d[oó]nde|cu[aá]ndo|"
    r"puedo|se\s+puede|me\s+sirve|y\s+es)\b",
    re.IGNORECASE,
)


def _es_pregunta_del_cliente(texto: str) -> bool:
    """¿El cliente pregunta (y no está eligiendo una opción o pidiendo la lista)?"""
    t = (texto or "").strip()
    if not t or len(t.split()) < 2:
        return False
    return bool(_RE_PREGUNTA_DEL_CLIENTE.search(t))


def _precio_ve(valor: Any) -> str:
    """Precio en formato venezolano: punto de miles, coma decimal ($1.234,50)."""
    try:
        n = float(valor)
    except (TypeError, ValueError):
        return ""
    return f"${n:,.2f}".replace(",", "_").replace(".", ",").replace("_", ".")


def _resumen_de_opciones_por_forma(runtime: Any) -> str:
    """«tabletas (1, 2, 4), ampolla (3), gel (6), crema (9)» sobre la lista vigente.

    Es la respuesta a una pregunta de seguimiento sin repetir la lista entera ni mandar al
    cliente a «responde el número de la opción» cuando lo que hizo fue preguntar.
    """
    opciones = getattr(runtime, "last_options", None) or []
    if not opciones or not getattr(runtime, "opciones_frescas", False):
        return ""
    termino = (
        getattr(runtime, "last_products_term", "") or getattr(runtime, "last_term", "") or ""
    ).strip().upper()
    cabecera = f"De {termino} tengo" if termino else "Tengo"
    # UNA SOLA OPCIÓN: se dice cuál y cuánto cuesta, sin mandarlo a elegir un número.
    if len(opciones) == 1:
        op = opciones[0] or {}
        nombre = str(op.get("producto") or op.get("nombre") or "").strip()
        precio = op.get("precio")
        if nombre:
            _precio = f" a {_precio_ve(precio)}" if isinstance(precio, (int, float)) else ""
            return f"{cabecera}: {nombre}{_precio}. ¿Te lo aparto?"
    por_forma: dict[str, list[int]] = {}
    for i, op in enumerate(opciones, start=1):
        titulo = str((op or {}).get("producto") or (op or {}).get("nombre") or "")
        etiqueta = _etiqueta_de_forma(titulo) or ""
        if not etiqueta or etiqueta == "líquido":
            continue
        por_forma.setdefault(etiqueta, []).append(i)
    if len(por_forma) < 2:
        # VARIAS OPCIONES DE LA MISMA FORMA: se enumeran cortas con su precio.
        partes_op = []
        for i, op in enumerate(opciones[:3], start=1):
            nombre = str((op or {}).get("producto") or (op or {}).get("nombre") or "").strip()
            precio = (op or {}).get("precio")
            if not nombre:
                continue
            _p = f" — {_precio_ve(precio)}" if isinstance(precio, (int, float)) else ""
            partes_op.append(f"{i}. {nombre}{_p}")
        if partes_op:
            return f"{cabecera}: " + " · ".join(partes_op) + ". ¿Cuál te aparto?"
        return ""
    partes = ", ".join(
        f"{forma} ({', '.join(str(n) for n in nums)})" for forma, nums in por_forma.items()
    )
    return f"{cabecera}: {partes}. ¿Cuál te sirve? Dime el número y te lo aparto."


def _variante_sin_repetir(runtime: Any) -> str:
    """Respuesta que AVANZA cuando la anterior se repetiría palabra por palabra.

    No es otra negativa ni la misma pregunta con otras comas: da al cliente una salida
    distinta y concreta según el punto del flujo en que esté.
    """
    # Preguntar por «el número de la opción» SOLO tiene sentido si al cliente se le mostró
    # una lista numerada y esa lista es de ahora. Con `last_options` viejo —o cuando el
    # turno anterior fue una negativa («No tengo PASTILLAS DEL DESPUES»)— no hay ninguna
    # opción que elegir y la pregunta deja al cliente mirando un menú inexistente.
    # Caso real (provider 04, 2026-12-09 16:52): el cliente escribió «Diad» y recibió
    # «Respóndeme el número de la opción (1, 2…)» sin haber visto nunca una lista.
    _previo = getattr(getattr(runtime, "_conv", None), "last_reply_text", "") or ""
    # ANTES DE MANDARLO A ELEGIR: si el cliente PREGUNTÓ (no eligió), hay que contestarle.
    # «Es granulada esa Diclofenac es igual?» recibía «Respóndeme el número de la opción»
    # cuando ya tenía la lista delante (provider 36, 2026-12-29 17:53). Se le resume lo que
    # hay por FORMA con su número, que es la respuesta y además deja la lista viva.
    _resumen = _resumen_de_opciones_por_forma(runtime)
    if _resumen and _es_pregunta_del_cliente(getattr(runtime, "texto_cliente", "") or ""):
        return _resumen
    if (
        getattr(runtime, "last_options", None)
        and getattr(runtime, "opciones_frescas", False)
        and _mostro_lista_numerada(_previo)
    ):
        return (
            "Sigo con tu consulta 👌 Respóndeme el *número de la opción* (1, 2…) y te lo "
            "agrego al pedido. Si prefieres, escribe el nombre del medicamento y lo busco de nuevo."
        )
    if getattr(runtime, "cart_summary_text", ""):
        return "¿Confirmas el pedido con un *SI*, o quieres cambiar algo?"
    return "Para ayudarte mejor: ¿me dices el nombre del medicamento o qué necesitas exactamente?"


def _lista_con_aviso(
    productos: list[dict[str, Any]], term: str, cierre: str = ""
) -> str:
    """La lista canónica precedida del aviso, si el cliente pidió algo que NO está.

    POR QUÉ: el motor del catálogo exige todos los tokens y, si no los encuentra, reintenta
    con OR — así que una marca que no existe se cae SILENCIOSAMENTE y el cliente recibe
    otras marcas bajo el TÍTULO DE LO QUE PIDIÓ. Y hay un backstop que EMPEORA el problema:
    cuando el LLM niega disponibilidad y hay productos, le pisa la negativa con la lista.
    Si el LLM tenía razón, pisarlo es exactamente lo que engaña al cliente.

    Caso real (conv 2109, provider 19, 2026-10-17 12:01):
        cliente: "Buenas tardes tiene disponible crema dental sensodyne y que costo porf"
        el LLM : negó disponibilidad — CORRECTAMENTE, 'sensodyne' da 0 productos
        backstop: "el LLM negó disponibilidad pese a 8 productos — reemplazo con lista real"
        cliente: "CREMA DENTAL SENSODYNE" + 8 Colgate y Tantum. NINGUNO de Sensodyne.

    Se usa en TODOS los backstops que reemplazan el texto por la lista: si uno avisa y otro
    no, el mismo mensaje da respuestas distintas según qué backstop salte.

    El título pasa sin el token ausente, para no prometer lo que la lista no trae.
    """
    ausente = _nucleo_ausente(term, productos)
    # ── CASI-COINCIDENCIA DE MARCA ───────────────────────────────────────────────
    # Antes de avisar «No tengo X», comprobar si X es un typo de una marca que SÍ está.
    # El cliente escribe «budecor» y el catálogo tiene BUDECORT: decirle «no tengo» dos
    # veces y titular la lista con su error es lo que pasó el 28-nov (provider 33).
    # Va aquí, y no en un backstop concreto, porque `_lista_con_aviso` es el punto único
    # de los seis caminos que reemplazan el texto del LLM por la lista.
    casi = casi_coincidencia(term, productos)
    if casi:
        alternativas = alternativas_de_marca(term, productos)
        if alternativas:
            logger.info(
                "casi-marca: '%s' ≈ %s (distancia %d) — confirmo en vez de negar",
                term, casi["marca"], casi["distancia"],
            )
            return respuesta_casi_marca(term, casi["marca"], alternativas) + cierre
    resto = (
        " ".join(w for w in term.split() if w.lower() != ausente.lower()).strip()
        if ausente
        else ""
    )
    avisos_lista, titulo_lista = _avisos_de_lista(productos, resto or term)
    # La FORMA pedida (suspensión, tabletas, gotas…) también se avisa aquí: es el punto
    # único de los seis backstops. Los productos llegan ya acotados por la tool.
    _fam_f, _etq_f = _forma_pedida(resto or term)
    # Se acota TAMBIÉN aquí (no solo avisar): la tool ya devuelve los productos filtrados,
    # así que esto es idempotente — pero deja el punto único de los backstops correcto por
    # sí mismo, sin depender de que quien llama lo haya hecho antes.
    if _fam_f and productos:
        productos = _filtrar_por_forma(productos, _fam_f)
    aviso_forma_lista = _aviso_forma(productos, resto or term, _etq_f) if _fam_f else ""
    if aviso_forma_lista:
        avisos_lista = " ".join(
            a for a in (aviso_forma_lista, avisos_lista) if a
        )
        # El encabezado pierde la forma que se acaba de negar. La comparación va sin
        # tildes: el término y el título del cliente no tienen por qué coincidir en
        # acentos ('APIRET SUSPENSION' vs etiqueta 'suspensión').
        _etq_norm = _normalizar_tildes((_etq_f or "").lower())
        if _etq_norm and _etq_norm in _normalizar_tildes((titulo_lista or "").lower()):
            titulo_lista = _termino_sin_forma(titulo_lista)
    # El encabezado no puede prometer un nombre que ningún producto lleva.
    titulo_lista = _titulo_por_marcas(productos, titulo_lista)
    cuerpo = _formatear_lista_productos(productos, titulo_lista)
    if ausente:
        cuerpo = _aviso_no_lo_tengo(term, ausente) + "\n\n" + cuerpo
    if avisos_lista:
        cuerpo = avisos_lista + "\n\n" + cuerpo
    return cuerpo + cierre


def _titulo_sin_dosis(termino: str, dosis: str) -> str:
    """Quita del TÍTULO la concentración que el catálogo no tiene.

    Sin esto el mensaje se contradice: avisa de que no hay 600 mg y el encabezado de la
    lista sigue diciendo 'ACETAMINOFEN 600 MG' sobre productos de 500 y 650.
    """
    m = re.match(r"(\d+(?:[.,]\d+)?)\s*([a-z]+)", (dosis or "").strip().lower())
    if not m or not termino:
        return termino
    patron = re.compile(
        rf"\b{re.escape(m.group(1))}\s*{re.escape(m.group(2))}\b", re.IGNORECASE
    )
    limpio = re.sub(r"\s{2,}", " ", patron.sub("", termino)).strip(" ,-")
    return limpio or termino


def _titulo_por_marcas(productos: list[dict[str, Any]], term: str) -> str:
    """Encabezado con la MARCA real cuando NINGÚN producto lleva el nombre pedido.

    Mismo principio que el título sin dosis: el mensaje no puede encabezar con algo que
    acaba de negar. Caso real (provider 32, 2026-10-28): «Metronidazol ovulos» → aviso
    "No tengo METRONIDAZOL en óvulos con ese nombre" y debajo el encabezado
    "METRONIDAZOL OVULOS", cuando el único producto era OVUMET. Encabeza OVUMET.
    """
    if not productos or not term:
        return term
    nucleo = ((_termino_sin_forma(term) or term).split() or [""])[0].lower()
    titulos = [str(p.get("producto") or p.get("nombre") or "") for p in productos]
    # La comparación tiene que tolerar el TYPO del cliente. «Acetominofen» (como lo escribió)
    # contra «ACETAMINOFEN» (como está en el catálogo) no coincide literalmente, así que esta
    # función concluía «ningún producto lleva el nombre pedido» y encabezaba
    # «ACETAMINOFEN / ACEBLU» — el fármaco mezclado con la marca de un producto
    # (provider 36, 2026-12-12 13:37).
    _nucleo_n = _normalizar_tildes(nucleo)

    def _aparece(x: str) -> bool:
        texto_n = _normalizar_tildes(x.lower())
        if _nucleo_n and _nucleo_n in texto_n:
            return True
        return any(
            difflib.SequenceMatcher(None, _nucleo_n, w).ratio() >= 0.85
            for w in texto_n.split()
            if len(w) >= 5 and len(_nucleo_n) >= 5
        )

    if not nucleo or any(_aparece(x) for x in titulos if x):
        return term  # algún producto sí lleva el nombre (aun con typo): el encabezado está bien
    marcas: list[str] = []
    for x in titulos:
        primera = (x.split() or [""])[0].strip(" -.,:;()[]")
        if len(primera) >= 3 and primera.upper() not in marcas:
            marcas.append(primera.upper())
    return " / ".join(marcas[:2]) if marcas else term


def _avisos_de_lista(productos: list[dict[str, Any]], term: str) -> tuple[str, str]:
    """Avisos que van ENCIMA de una lista y el término que debe usar el TÍTULO.

    Devuelve `(avisos, termino_del_titulo)`. Los avisos son los que pueden aplicar:
    concentración pedida que no está (`_aviso_dosis_agotada`) y envase pedido que no está
    (`_aviso_envase_agotado`). Cuando la concentración falta, el título pierde esa
    concentración: si no, el mensaje avisa del NO y a la vez encabeza con lo que pidió.

    POR QUÉ AQUÍ: `_lista_con_aviso` es el punto único de los seis backstops que
    reemplazan el texto del LLM por la lista real. Si el aviso se añade en el camino de la
    receta pero no aquí, el mismo mensaje se responde distinto según qué backstop salte.

    Caso real (conv 7, provider 05, 2026-10-27): "Acetaminofen de 600mg" no está en el
    catálogo, y la respuesta salió por el backstop de omisión con 11 productos de 650/500
    mg bajo el título "ACETAMINOFEN 600 MG", sin decir que el de 600 no existe.
    """
    if not productos or not term:
        return "", term
    partes: list[str] = []
    titulo = term
    dosis = _extraer_dosis(term)
    if dosis:
        aviso = _aviso_dosis_agotada(productos, dosis)
        if aviso:
            partes.append(aviso)
            titulo = _titulo_sin_dosis(term, dosis)
    envase = _envase_pedido_en_linea(term)
    if envase:
        aviso = _aviso_envase_agotado(productos, envase)
        if aviso:
            partes.append(aviso)
    return " ".join(p for p in partes if p), titulo


# Concentración escrita en el título de un producto: '650 MG', '120MG/5ML', '1 G'.
# La unidad es de DOSIS o peso; nunca TAB/CAP, que son envase.
_RE_CONCENTRACION_DE_NOMBRE = re.compile(
    r"(\d+(?:[.,]\d+)?)\s*(mg|mcg|g|gr|ml|cc|ui)\b"
    r"(?:\s*/\s*(\d+(?:[.,]\d+)?)\s*(ml|cc|g|gr|mg|mcg|ui)\b)?",
    re.IGNORECASE,
)


def _concentracion_de_nombre(nombre: object) -> str:
    """La concentración de un título de producto: 'ACETAMINOFEN 120MG/5ML X 120ML' → '120 mg/5 ml'.

    Se salta los números de ENVASE: los que van tras la 'x' ('X 10 TAB', 'X 120ML') no
    son concentración. Conserva la forma con volumen cuando la hay, porque '120 mg/5 ml'
    de un jarabe no se puede comparar con '500 mg' de una tableta.
    """
    texto = str(nombre or "")
    for m in _RE_CONCENTRACION_DE_NOMBRE.finditer(texto):
        # La «x» del ENVASE es un token suelto («X 120ML»). Mirar solo los 3 caracteres
        # anteriores confundía la X final de una MARCA con el envase: en «LEVOTIROXINA
        # EUTIROX 50MCG» el «X » de EUTIROX hacía que se saltara la concentración y el
        # catálogo quedaba sin dosis — por eso no se avisaba de que no hay de 100 mcg
        # (provider 36, 2026-12-21).
        previo = texto[max(0, m.start() - 12): m.start()].strip().lower()
        if re.search(r"(?:^|[^\w])x$", previo):
            continue
        num = m.group(1).replace(",", ".")
        unidad = m.group(2).lower()
        base = f"{num} {unidad}"
        if m.group(3):
            base += f"/{m.group(3).replace(',', '.')} {m.group(4).lower()}"
        return base
    return ""


# Palabras que la CAJA imprime pero que no son el nombre del medicamento.
# 'Medicamento Genérico' ocupa una línea entera de la caja y el OCR la devuelve pegada al
# nombre ('Medicamento Fexofenadina Clorhidrato Calox'). Caso real 2026-10-27.
_PALABRAS_DE_CAJA = {
    "medicamento", "medicamentos", "generico", "genericos", "generica", "genericas",
    # Etiqueta de un suplemento: «HIERRO BISGLICINATO 65 MG POR PORCIÓN» — «por porción» es
    # la dosis por toma, no el nombre del producto.
    "porcion", "porción", "porciones", "toma", "dosis", "diaria", "diario",
    # Etiquetas: el OCR devuelve el rótulo del campo pegado al nombre. Caso real: la misma
    # caja de FEXOFENADINA se leyó 'Nombre del Fexofenadina Clorhidrato Calox'.
    "nombre", "del", "descripcion", "producto", "presentacion",
}


def _cierra_siempre_los_titulos(token: str, productos: list[dict[str, Any]]) -> bool:
    """¿Ese token aparece en los títulos y SIEMPRE como última palabra?

    Es la firma del LABORATORIO: la marca se escribe al final del título
    ('ACETAMINOFEN 500 MG X 10 TAB CALOX') y el fármaco, nunca — el fármaco abre el título
    o va dentro de un paréntesis. Basta UNA aparición: en una búsqueda de 3 productos puede
    ser que la marca aparezca en uno solo.

    Caso en que NO debe disparar: 'acido folico', donde 'FOLICO' cierra algunos títulos
    ('NONAFOL 5 MG X 30 TAB (ACIDO FOLICO)') pero en otros va en medio → no siempre cierra.
    """
    if not token:
        return False
    apariciones = 0
    for p in productos:
        toks = _tokens_de_titulo(
            _titulo_normalizado(p.get("producto") or p.get("nombre") or p.get("title"))
        )
        if token in toks:
            apariciones += 1
            if toks[-1] != token:
                return False
    return apariciones >= 1


# ── ¿EL EQUIPO VIENE CON LOS MATERIALES? ──────────────────────────────────────────
# El catálogo no guarda el CONTENIDO de la caja: en `products-providers` el doc de un
# glucómetro solo trae ProductTitle ("GLUCOMETRO GLM-78 X 1UND GLUCARE"), precio y stock.
# Así que el agente no puede asegurar qué incluye — pero sí puede ofrecer los CONSUMIBLES
# que vende por separado, que es lo que hace un humano de mostrador.
#
# Caso real (provider 32, 2026-10-27):
#   "Digo q si el Glucómetro viene con todos los materiales o solo el aparato"
_EQUIPOS_CONSUMIBLES: dict[str, tuple[str, ...]] = {
    "glucometro": ("tiras reactivas", "lancetas"),
    "glucometros": ("tiras reactivas", "lancetas"),
}

_RE_PREGUNTA_CONTENIDO = re.compile(
    r"\b(viene\s+con|vienen\s+con|incluye|incluyen|trae|traen|contiene|contienen|"
    r"completo|completa|kit|accesorios?|materiales?|aditamentos?|"
    r"solo\s+el\s+aparato|sola\s+la\s+maquina|unicamente\s+el\s+aparato)\b",
    re.IGNORECASE,
)


def _pregunta_por_contenido(texto: str) -> bool:
    """¿El cliente pregunta qué INCLUYE el producto (caja/kit/accesorios)?"""
    return bool(_RE_PREGUNTA_CONTENIDO.search(_normalizar_tildes((texto or "").lower())))


def _familia_de_equipo(nombre: str) -> str | None:
    """Familia de equipo del término/producto, si es un aparato con consumibles."""
    n = _normalizar_tildes((nombre or "").lower())
    for familia in _EQUIPOS_CONSUMIBLES:
        if re.search(rf"\b{re.escape(familia)}\b", n):
            return familia
    return None


# ── ¿EL CLIENTE PIDE UNA FOTO DEL PRODUCTO? ───────────────────────────────────────
# El agente NO puede enviar fotos desde el catálogo (los productos del tenant no traen
# imagen utilizable), así que decir "aquí tienes la foto" es una alucinación; y buscar
# "fotos" en el catálogo devuelve cualquier cosa (FOTORRETIN, linternas).
#
# Caso real (provider 32, 2026-10-27):
#   "Tendrás una foto"            → "Aquí tienes la foto del producto Atamel…" (falsa)
#   "Me puede enviar unas fotos"  → "Actualmente no tenemos linternas en nuestro catálogo"
_RE_PIDE_FOTO = re.compile(
    r"\b(?:"
    r"puede[sn]?|podrias?|podrian|podria|tendras|tendra|tienes|tiene[n]?|"
    r"enviar|envias|envies|enviame|enviarme|mandar|mandas|mandame|mandarme|"
    r"dame|necesito|quisiera|quiero|solicito|solicitar|consigo|hay"
    r")\b[^.?!]{0,45}\b(?:foto|fotos|fotografia|imagen|imagenes)\b"
    r"|\b(?:foto|fotos|imagen|imagenes)\b[^.?!]{0,25}\?",
    re.IGNORECASE,
)

RESPUESTA_FOTO = (
    "¡Con gusto! En un momento le enviaremos la foto del producto solicitado. 🙌"
)


# ── «¿ME MUESTRAS MÁS OPCIONES?» ──────────────────────────────────────────────────
# Petición sobre la respuesta ANTERIOR, no sobre un medicamento nuevo. Dos cosas:
# (1) el término no puede salir de aquí ('mostrame', 'otras' llegaban al catálogo y el
# guard de «otro fármaco» negaba lo mostrado: «⚠️ No tengo MOSTRAME»), y (2) la respuesta
# correcta es VOLVER A MOSTRAR la lista que ya se cotizó —diciendo la verdad cuando hay
# una sola presentación—, no negar un fármaco que el cliente no pidió.
# Caso real (conv de ácido valproico, 2026-11-23 09:33).
_RE_PIDE_MAS_OPCIONES = re.compile(
    r"\b(?:mas|otras?|otros?|adicionales?|distintas?|distintos?|diferentes|varias?|"
    r"todas|todos)\s+(?:(?:las|los|el)\s+)?"
    r"(?:opciones?|alternativas?|presentaciones?|marcas?|variedades?|productos?|"
    r"laboratorios?|precios?|costos?)\b"
    # «Si por favor los otros precios» / «las demás» / «el resto»: el cliente pide el resto de
    # la lista que acaba de ver. Sin esto la palabra «OTROS» se buscaba en el catálogo y el
    # agente contestaba «⚠️ No tengo OTROS» (provider 36, 2026-12-24 07:48).
    r"|\b(?:los|las|el)\s+(?:otros?|otras?|demas|resto|restantes)\b"
    r"|\b(?:mostrame|muestrame|mostrarme|muestrame|mostrar|muestrame|muestre|muestren|"
    r"muestras|ensename|ensenarme|ver)\b[^.?!]{0,25}\b(?:mas|otras?|otros?|opciones?|"
    r"alternativas?|presentaciones?|todo|todas)\b"
    r"|\b(?:hay|tienen|tienes|manejan|tendra|tendran)\s+(?:mas|otras?|otros?)\b",
    re.IGNORECASE,
)


def _pide_mas_opciones(texto: str) -> bool:
    """¿El cliente pide MÁS opciones/alternativas de lo que ya se le cotizó?"""
    t = _normalizar_tildes((texto or "").lower())
    if not t:
        return False
    return bool(_RE_PIDE_MAS_OPCIONES.search(t))


def _respuesta_mas_opciones(productos: list[dict], termino: str) -> str:
    """Re-muestra la lista ya cotizada, diciendo la verdad si hay una sola presentación.

    No se busca nada: lo que el cliente pide es MÁS de lo mismo, y lo que hay es lo que
    ya se cotizó. Prometer «otras opciones» que no existen es tan malo como negar el
    fármaco.
    """
    if not productos:
        return ""
    # EL TÉRMINO TIENE QUE ESTAR EN LOS TÍTULOS. Si no está (el cliente había escrito el
    # LABORATORIO: «…(blue medical)»), el encabezado salía «BLUE MEDICAL» con cinco tamsulosinas
    # debajo. Se toma la cabeza del primer título, que sí nombra el fármaco.
    _tit = str(productos[0].get("producto") or productos[0].get("nombre") or "").strip()
    # Si el término NO abre el título, no es el nombre del producto (es la marca/laboratorio que
    # el cliente escribió entre paréntesis): el encabezado sale de la cabeza del título.
    if _tit and (
        not termino
        or not _normalizar_tildes(_tit.lower()).startswith(_normalizar_tildes(termino.lower()))
    ):
        # Corte antes del envase: «TAMSULOSINA 0.4 MG X30TAB …» → «TAMSULOSINA 0.4 MG».
        # (`split(" X ")` no sirve: el envase suele venir pegado, «X30TAB», «x 30 comp».)
        _cabeza = re.split(r"\s*[Xx]\s*\d", _tit)[0].strip()
        if len(_cabeza) >= 4:
            termino = _cabeza
    intro = (
        "Es la única presentación que tengo en este momento:"
        if len(productos) == 1
        else "Estas son todas las que tengo en este momento:"
    )
    return (
        intro
        + "\n\n"
        + _lista_con_aviso(list(productos), termino)
        + "\n\n"
        + MENSAJE_SUGERIDO_CARRITO
    )


# ── RECETA ESCRITA A MANO ─────────────────────────────────────────────────────────
# La letra a mano NO se lee con fiabilidad: el OCR adivina nombres y el agente acaba
# cotizando fármacos que nadie recetó. Caso real (provider 32, 2026-10-28): receta
# manuscrita de ISTRILAB ("Amonicilina… Broncef… Budicort gotas… Nistatina… Vit D3…").
#
# Regla del usuario: cuando la receta es manuscrita, NO se traduce — se avisa que un
# auxiliar atiende. El marcador lo pone `media.MARCA_MANUSCRITA` cuando el OCR declara
# que el texto es manuscrito.
PREGUNTA_RECOMENDACION = (
    "Para buscarlo bien necesito el nombre o la marca del producto. 🙏 "
    "¿Cuál es? (por ejemplo el champú, la crema o el tratamiento que usas)"
)


# Se pega al pie de la lista cuando la receta salió de una FOTO escrita a mano: el
# cliente tiene que saber que el nombre es nuestra lectura y confirmarlo antes de pedir.
NOTA_RECETA_FOTO = (
    "📸 Lo leí de tu foto: confírmame el nombre y el miligramaje antes de agregar al carrito."
)

RESPUESTA_RECETA_MANUSCRITA = (
    "Recibí tu receta. 🙏 Como está escrita a mano, prefiero no interpretarla antes que "
    "darte un medicamento equivocado.\n"
    "En un momento un auxiliar te atiende y te la cotiza. ✅"
)

RESPUESTA_RECETA_DUDOSA = (
    "Recibí tu receta. 🙏 No logro leerla con seguridad y prefiero no arriesgarme a darte "
    "un medicamento equivocado.\n"
    "En un momento un auxiliar te atiende y te la cotiza. ✅"
)


def _receta_ilegible(user_text: str) -> str | None:
    """Tipo de receta que NO se transcribe: 'mano', 'dudosa' o None.

    El marcador lo pone `media` cuando el OCR parece receta y la comprobación de
    legibilidad dice que no se puede leer con seguridad.
    """
    t = user_text or ""
    if "RECETA ESCRITA A MANO" in t:
        return "mano"
    if "RECETA DE LECTURA DUDOSA" in t:
        return "dudosa"
    return None


def _pide_foto(texto: str) -> bool:
    """¿El cliente pide una FOTO/imagen del producto? (no cuando él la envía)."""
    t = _normalizar_tildes((texto or "").lower())
    if not t:
        return False
    # 'foto' tiene que aparecer; el patrón exige además un verbo de petición o pregunta.
    if "foto" not in t and "imagen" not in t and "fotografia" not in t:
        return False
    return bool(_RE_PIDE_FOTO.search(t))


def _familia_de_pregunta_contenido(
    user_text: str, last_term: str | None, last_product: Any
) -> str | None:
    """Familia del equipo si el cliente pregunta por el CONTENIDO de ESE equipo.

    Devuelve None si no aplica. El caso «el cliente repite el mismo aparato» NO es una
    consulta nueva: `_trae_medicamento_propio` devuelve True porque el mensaje nombra un
    producto ('Digo q si el Glucómetro viene con todos los materiales…'), y sin esta
    excepción el guard no disparaba nunca.
    """
    if not _pregunta_por_contenido(user_text):
        return None
    en_ctx = str(last_term or "")
    if isinstance(last_product, dict):
        en_ctx = f"{en_ctx} {last_product.get('producto') or last_product.get('nombre') or ''}"
    # El equipo puede estar en el contexto (el turno anterior) o nombrado en el propio
    # mensaje: "¿el glucómetro viene con las tiras?" tiene que funcionar también como
    # primera consulta, sin un turno previo que lo haya listado.
    familia = _familia_de_equipo(en_ctx) or _familia_de_equipo(user_text)
    if not familia:
        return None
    # Si además pide OTRO medicamento, manda el flujo normal: no se puede dejar su
    # petición sin atender por contestar la duda del aparato.
    for term in _medicamentos_enumerados(user_text):
        if (
            term
            and _termino_es_medicamento_plausible(term)
            and _familia_de_equipo(term) != familia
        ):
            return None
    return familia


# --- Formas de pago del tenant ------------------------------------------------
# El cliente pregunta cómo pagar y el modelo contestaba «esa info la maneja el
# equipo directo, ya les paso tu consulta»: un handoff por un dato que SÍ está en
# el CRM (`providers/{id}.paymenType`, el markdown que el dueño edita en el SAAS).
# Medido en producción con provider 04 (2026-11-18): el endpoint del CRM devolvía
# las 8 formas de pago y el agente igualmente derivó a un humano. Con el dato
# disponible, negarlo es mentirle al cliente y perder la venta por una duda de
# pago, así que se responde determinista.
_RE_FORMAS_DE_PAGO = re.compile(
    r"formas?\s+de\s+pago"
    r"|metodos?\s+de\s+pago"
    r"|como\s+(?:puedo|podria|se\s+puede|van\s+a|hago\s+para|hace\s+para)\s+pagar"
    r"|como\s+pago"
    r"|con\s+que\s+(?:pagan|pago|se\s+paga)"
    r"|aceptan\s+(?:tarjeta|efectivo|zelle|cashea|pago\s+movil|binance|biopago|divisa|debito|credito|transferencia)"
    r"|se\s+puede\s+pagar\s+con"
    r"|pagan\s+(?:por|con)\b"
    r"|tienen\s+(?:pago\s+movil|punto\s+de\s+venta|biopago|cashea|zelle)"
    r"|(?:hay|tienen)\s+la\s+opcion\s+de\s+pagar",
    re.IGNORECASE,
)


def _pregunta_formas_de_pago(texto: str) -> bool:
    """¿El cliente está preguntando con qué puede pagar?

    Se compara sobre el texto SIN tildes (el cliente escribe de todo) y se exige
    una fórmula de pregunta: 'tarjeta' suelta no basta, porque aparece en
    conversaciones sobre otros temas.
    """
    limpio = _normalizar_tildes((texto or "").lower())
    return bool(_RE_FORMAS_DE_PAGO.search(limpio))


# ¿La frase se refiere a LO ANTERIOR? «Dime el precio» sin decir de qué, «anexo», «también»,
# «agrego»: el cliente sigue hablando del medicamento del turno anterior (o de la foto).
# Solo los marcadores de AÑADIDO. «cuánto cuesta la metformina» nombra su medicamento y no debe
# arrastrar el del turno anterior; «anexo vitamina B12» / «también necesito X» sí, porque el
# cliente está pidiendo lo de antes MÁS lo nuevo.
_RE_DEICTICO_PREVIO = re.compile(
    r"\b(?:anexo|anexa|a[nñ]ado|a[nñ]ado|a[nñ]adir|agrego|agregar|"
    r"tambi[eé]n|adem[aá]s|aparte|de paso|por cierto)\b",
    re.IGNORECASE,
)


_RE_PREGUNTA_HORARIO = re.compile(
    r"\b(?:horarios?|"
    r"a\s+qu[eé]\s+horas?|"
    r"hasta\s+qu[eé]\s+horas?|"
    r"qu[eé]\s+horas?\s+(?:abren|cierran|atienden|tienen|trabajan)|"
    r"(?:abren|abre|cierran|cierra|atienden|trabajan)\s+"
    r"(?:hoy|ahora|manana|luego|despues)\b|"
    # «Pero hoy estarán hasta las 6?» — la REPREGUNTA por la hora concreta. El cliente ya
    # oyó el horario y quiere confirmar que hoy se cumple: se contestó «⚠️ No tengo PERO HOY
    # ESTARÁN HASTA 6?» y se escaló a una persona (provider 36, 2026-12-31 08:59).
    r"hoy\s+(?:abren|cierran|atienden|trabajan|estaran|estan)\b|"
    r"(?:estan|estaran|esta|estara)\s+hasta\s+las?\s+\d{1,2}\b|"
    r"\bhasta\s+las?\s+\d{1,2}\b|"
    r"\bdesde\s+las?\s+\d{1,2}\b|"
    r"(?:abren|cierran|atienden|trabajan)\s+a\s+las?\s+\d{1,2}\b|"
    r"(?:est[aá]n?|est[aá])\s+(?:abiertos?|cerrados?)|"
    r"abiertos?\s+(?:hoy|ahora)|cerrados?\s+(?:hoy|ahora))\b",
    re.IGNORECASE,
)


def _pregunta_por_horario(texto: str) -> bool:
    """¿El cliente pregunta el HORARIO de la farmacia? (no es una consulta de catálogo)"""
    t = _normalizar_tildes((texto or "").lower())
    if not t or len(t.split()) > 12:
        return False
    # Una DOSIS o una CANTIDAD DE PRODUCTO manda: «hasta 6 mg», «hasta las 6 pastillas» no
    # son preguntas de horario.
    if re.search(r"\d+\s*(?:mg|mcg|ml|cc|gr?|ui)\b", t):
        return False
    if re.search(
        r"\b(?:pastillas?|tabletas?|comprimidos?|capsulas?|cajas?|unidades?|frascos?|"
        r"ampollas?|sobres?|blister|tarros?)\b",
        t,
    ):
        return False
    if _RE_PREGUNTA_HORARIO.search(t):
        return True
    # «abre»/«cierra» sueltos pueden ser de un envase («el envase no abre fácil»): solo cuentan
    # si el mensaje pregunta por horas o por hoy/ahora.
    if re.search(r"\b(?:abren|abre|cierran|cierra|atienden)\b", t):
        return bool(re.search(r"\b(?:hora|horas|hoy|ahora)\b|\?", t))
    return False


def _respuesta_horario(horario: str, direccion: str = "") -> str:
    """El horario del tenant, tal como lo cargó el dueño."""
    lineas = (horario or "").replace("\\n", "\n").strip()
    texto = f"¡Claro! Este es nuestro horario 🕐\n\n{lineas}"
    if direccion:
        texto += f"\n\nEstamos en {direccion.strip().rstrip('.')}."
    return texto + "\n\n¿Te ayudo con algo más?"


def _respuesta_horario_corto(horario: str) -> str:
    """La repregunta por el horario, cuando ya se dio en la conversación."""
    lineas = (horario or "").replace("\\n", "\n").strip()
    return f"🕐 Seguimos con el mismo horario:\n\n{lineas}"


def _respuesta_formas_de_pago(pagos: str) -> str:
    """Respuesta con las formas de pago del tenant, tal como las escribió el dueño."""
    lista = (pagos or "").replace("\\n", "\n").strip()
    return f"¡Claro! Estas son las formas de pago 💳\n\n{lista}\n\n¿Te ayudo con algo más?"


def _respuesta_contenido_equipo(producto: str, consumibles: list[dict[str, Any]]) -> str:
    """Respuesta humana a «¿el aparato viene con los materiales?».

    Honesta en lo que el catálogo NO dice (el contenido de la caja) y ÚTIL en lo que sí
    sabe (los insumos que se venden aparte). Un mostrador contesta exactamente así.
    """
    nombre = (producto or "el aparato").strip().upper()
    partes = [
        f"Te cuento: en el catálogo el {nombre} figura como una unidad y no detalla qué "
        "trae la caja, así que no puedo confirmarte si viene con todos los materiales. "
        "Si quieres, se lo consulto a la farmacia. 🙏"
    ]
    if consumibles:
        partes.append("")
        partes.append("Lo que sí tengo por separado:")
        # Se reutiliza el formateador canónico y se descarta su encabezado: aquí ya lo
        # pone la frase de arriba.
        bloque = _formatear_lista_productos(consumibles, "_")
        partes.append(bloque.split("\n", 1)[1] if "\n" in bloque else bloque)
        partes.append("")
        partes.append("¿Te los agrego al pedido?")
    return "\n".join(partes)


def _titulo_de_lista(titulo: str, productos: list[dict[str, Any]]) -> str:
    """Encabezado de la lista sin el texto de la caja ni el laboratorio.

    Caso real (conv 7, provider 05, 2026-10-27): la foto de una caja de
    `Fexofenadina Clorhidrato CALOX` se leyó como `Medicamento Fexofenadina Clorhidrato
    Calox`, y el encabezado salió tal cual: 'MEDICAMENTO' delante ('Medicamento Genérico'
    es texto de la caja) y la marca detrás.

    El laboratorio NO se detecta por una lista de marcas: se confirma contra los productos
    devueltos con `_es_nombre_de_laboratorio`, que exige que ese token CIERRE la mayoría de
    los títulos. Así 'CALOX' se quita y 'FEXOFENADINA' nunca se toca, porque el fármaco abre
    el título, no lo cierra. Nunca se deja el título vacío ni con una sola palabra.
    """
    palabras = [w for w in re.split(r"\s+", (titulo or "").strip()) if w]
    if not palabras:
        return titulo
    limpio = [
        w for w in palabras
        if _normalizar_tildes(w.lower()).strip(" -.,;:()[]") not in _PALABRAS_DE_CAJA
    ]
    if not limpio:
        return titulo
    if len(limpio) > 2:
        ultimo = _normalizar_tildes(limpio[-1].lower()).strip(" -.,;:()[]")
        if ultimo and (
            _es_nombre_de_laboratorio(ultimo, productos)
            or _cierra_siempre_los_titulos(ultimo, productos)
        ):
            limpio = limpio[:-1]
    return " ".join(limpio).strip() or titulo


def _aviso_dosis_agotada(products: list[dict[str, Any]], dosis: str) -> str:
    """Aviso cuando el cliente pidió una CONCENTRACIÓN que el catálogo no tiene.

    POR QUÉ HACE FALTA: `_filtrar_por_dosis` tiene el mismo fallback que el de envase —
    si nada coincide, devuelve la lista completa para no negar el medicamento. Pero sin
    este aviso el cliente pide 'Acetaminofen de 600 mg' y recibe una lista de 650 y 500 mg
    bajo el título 'ACETAMINOFEN 600MG': cree que le están ofreciendo lo que pidió. Es el
    fallo de «re-listar sin decir el NO», el mismo que ya se arregló para el envase.

    Caso real (conv 7, provider 05, 2026-10-27):
        "Acetaminofen de 600mg" → 11 productos de 650, 500, 120, 150 y 180 mg, sin aviso.

    Devuelve '' si la concentración pedida SÍ está, o si no se puede leer ninguna del
    catálogo (en ese caso no hay nada cierto que prometer).
    """
    if not dosis or not products:
        return ""
    objetivo = dosis.replace(",", ".").strip()
    # ── DOSIS COMPUESTA: «50/500» (sitagliptina 50 + metformina 500) ──────────────────
    #
    # Se compara el PAR. Antes se leía solo el primer número y el aviso decía «No tengo de
    # 500 mg. Lo tengo en: 50 mg» sobre CRISOMET 50MG/850MG: dos cifras inventadas y ninguna
    # cierta (provider 36, 2026-12-15). Lo correcto es «no tengo 50/500; lo tengo en 50/850».
    _m_comp = re.match(r"(\d+(?:\.\d+)?)\s*/\s*(\d+(?:\.\d+)?)", objetivo)
    if _m_comp:
        _pedido = f"{_m_comp.group(1)}/{_m_comp.group(2)}"
        _pares: list[str] = []
        for p in products:
            _titulo = str(p.get("producto") or p.get("nombre") or p.get("title") or "")
            _conc = _concentracion_de_nombre(_titulo)
            _mc = re.match(r"(\d+(?:[.,]\d+)?)\s*[a-z]*\s*/\s*(\d+(?:[.,]\d+)?)", _conc)
            if not _mc:
                continue
            _par = f"{_mc.group(1).replace(',', '.')}/{_mc.group(2).replace(',', '.')}"
            if _par not in _pares:
                _pares.append(_par)
        if not _pares or _pedido in _pares:
            return ""
        # OJO con el orden: «g» antes que «mg» captura la g de «mg». Y con \b para no
        # quedarse con el final de otra unidad.
        _otra_unidad = re.search(
            r"\b(mcg|mg|gr|g|ml|cc|ui)\b", objetivo, re.IGNORECASE
        )
        _unidad = _otra_unidad.group(1) if _otra_unidad else "mg"
        return (
            f"⚠️ No tengo de {_pedido}{(' ' + _unidad) if _unidad else ''}. "
            f"Lo tengo en: {', '.join(_pares)}"
            f"{(' ' + _unidad) if _unidad else ''}."
        )
    m = re.match(r"(\d+(?:\.\d+)?)", objetivo)
    if not m:
        return ""
    num = m.group(1)
    # LA MISMA CIFRA EN OTRA ESCALA. «Acetato de ciproterona 0.035» es la parte de
    # ETINILESTRADIOL de la píldora combinada, y el catálogo la escribe «35/2MG»: el aviso
    # decía «No tengo de 0.035 mg. Lo tengo en: 2 mg» sobre el producto que SÍ es
    # (provider 36, 2026-12-14). Si la cifra —sin decimales ni ceros a la izquierda—
    # aparece en algún título, no falta ninguna concentración.
    # CADENA DE CIFRAS EN EL TÍTULO: «OMEGA 3,6,9 1000 MG» con el cliente pidiendo «omega 3».
    # La cifra 3 está en el nombre como componente de la cadena, no como dosis: el aviso decía
    # «No tengo de 3 mg. Lo tengo en: 1000 mg» sobre el producto que SÍ es (provider 36,
    # 2026-12-29 11:51).
    for p in products:
        titulo_crudo = str(p.get("producto") or p.get("nombre") or p.get("title") or "")
        # DOS separadores o más: «3,6,9». Un decimal («2.5») NO es una cadena y sigue siendo
        # una concentración que puede faltar.
        for cadena in re.findall(r"\d+(?:[.,]\d+){2,}", titulo_crudo):
            partes = {x.replace(",", ".") for x in re.split(r"[.,]", cadena)}
            if num.replace(",", ".") in partes:
                return ""
    _cifra = num.replace(".", "").lstrip("0")
    if _cifra and any(
        re.search(rf"(?<!\d){re.escape(_cifra)}(?!\d)", re.sub(r"[.,]", "", str(
            p.get("producto") or p.get("nombre") or p.get("title") or ""
        ).replace(".", "").replace(",", "")))
        for p in products
    ):
        return ""
    solidos: list[str] = []
    liquidos: list[str] = []
    for p in products:
        titulo = str(p.get("producto") or p.get("nombre") or p.get("title") or "")
        conc = _concentracion_de_nombre(titulo)
        if not conc:
            continue
        es_liquido = "/" in conc or re.search(
            r"\b(?:jbe|jarabe|susp|suspension|suspensión|gotas|gts|solucion|solución)\b",
            titulo,
            re.IGNORECASE,
        )
        destino = liquidos if es_liquido else solidos
        if conc not in destino:
            destino.append(conc)
    if not solidos and not liquidos:
        return ""
    vistos = {c.split()[0].replace(",", ".") for c in solidos + liquidos}
    if num in vistos:
        return ""

    def orden(lista: list[str]) -> list[str]:
        try:
            return sorted(lista, key=lambda c: float(c.split()[0].replace(",", ".")))
        except (ValueError, IndexError):
            return lista

    solidos, liquidos = orden(solidos), orden(liquidos)
    # La pedida se muestra con unidad si el cliente la escribió; si no, con la unidad de
    # la primera alternativa disponible (es la familia del mismo fármaco).
    referencia = (solidos or liquidos)[0]
    pedida = objetivo if re.search(r"[a-z]", objetivo) else f"{num} {referencia.split()[1]}"
    if solidos and liquidos:
        detalle = (
            f"{', '.join(solidos)}. También en jarabe/gotas: {', '.join(liquidos)}"
        )
    else:
        detalle = ", ".join(solidos or liquidos)
    return f"⚠️ No tengo de {pedida}. Lo tengo en: {detalle}."


def _aviso_envase_agotado(products: list[dict[str, Any]], envase: str) -> str:
    """Aviso cuando el cliente pidió un envase que NO existe: 'Lo tengo en: 30 unidades.'

    POR QUÉ HACE FALTA: `_filtrar_por_envase` tiene un fallback —si ningún producto tiene el
    envase pedido, devuelve la lista completa— para no negar el medicamento. Pero sin este
    aviso el cliente ve el envase de 30 SIN QUE NADIE LE DIGA que el de 60 que pidió no
    está: no puede distinguir «no lo tengo en 60» de «no me entendió». Es el mismo fallo que
    ya se arregló en el guard de envase (`_respuesta_envase_agotado`): re-listar sin decir el
    NO es no responder.

    Caso real (conv 2109, provider 19): el cliente pidió 'flextrin x 60' y el catálogo solo
    tiene FLEXTRIN X 30 CAPS BLANDAS. Recibía el de 30 a secas.

    Devuelve '' si no hay nada que avisar (el envase pedido SÍ está, o no se pidió ninguno).
    """
    if not envase or not products:
        return ""
    tamanos: list[str] = []
    for p in products:
        tam = _envase_de_nombre(
            p.get("producto") or p.get("nombre") or p.get("title")
        )
        if tam and tam not in tamanos:
            tamanos.append(tam)
    if not tamanos or envase in tamanos:
        return ""
    try:
        tamanos = sorted(tamanos, key=int)
    except ValueError:
        tamanos = sorted(tamanos)
    detalle = ", ".join(f"{t} unidades" for t in tamanos)
    return f"⚠️ No tengo envase de {envase} unidades. Lo tengo en: {detalle}."


def _envase_pedido_en_linea(linea: str) -> str:
    """El envase que el cliente pidió en ESA línea de la consulta.

    Se prueba primero `_pedido_de_envase` (que exige la forma escrita: 'de 10 pastillas',
    '30 tabletas') y solo si no hay nada se cae a la forma 'X N', que es como escribe la
    mayoría: 'x 30 Tab', 'metformina de 500 x 30', 'flextrin x 60'.

    POR QUÉ NO SE TOCA `_pedido_de_envase`: esa función alimenta el GUARD de envase
    agotado, que decide cuándo se le responde al cliente "no lo tengo en envase de N".
    Ampliarla cambiaría cuándo dispara ese mensaje. Aquí solo se necesita saber el número
    para filtrar, así que la ampliación se queda local.
    """
    pedido = _pedido_de_envase(linea)
    if pedido:
        return pedido
    # La forma 'X N' se resuelve con `_envase_de_nombre`, que ya sabe que la 'x' final
    # del nombre NO es separador ('evigax 125 mg' → 125 es DOSIS, no 125 cajas) y que
    # un número con unidad de peso/volumen tampoco es envase. Antes había aquí una
    # segunda copia del parseo, sin esas salvaguardas: el mismo texto se leía bien por
    # un camino y mal por el otro (caso conv 7, provider 05).
    return _envase_de_nombre(linea)


# Regex de la DOSIS escrita ANTES del envase: en "<nombre> <n> x <m>", el número que
# precede al 'x' es la dosis y el que sigue es el tamaño de caja.
_RE_DOSIS_ANTES_DE_ENVASE = re.compile(r"\b(\d+(?:[.,]\d+)?)\s*x\s*\d+\b", re.IGNORECASE)


def _dosis_antes_del_envase(texto: str) -> str:
    """La DOSIS del patrón '<nombre> <dosis> x <envase> <forma>' — sin unidad escrita.

    El cliente suele escribir la dosis SIN 'mg' cuando ya la acompaña del envase:
        'candesatan 16 x 30 Tab'   → 16 es la dosis (candesartán 16 mg), 30 el envase
        'metformina de  500 x 30'  → 500 la dosis, 30 el envase
    `_extraer_dosis` exige la unidad (`4 MG`), así que en estos dos casos no devolvía
    nada y el filtro de concentración NO se aplicaba: el cliente pedía metformina 500 y
    recibía 850, 1000 y hasta 1 MG mezclados (caso real conv 2109, provider 19).

    El 'x' es el desambiguador que da el propio cliente: el número ANTES es la dosis y
    el DE DESPUÉS el envase (`_pedido_de_envase`). Sin 'x' no se asume nada:
    'flextrin x 60' no tiene dosis, y '2 cajas de metformina 500' lo cubre el guard de
    cantidad de compra.
    """
    m = _RE_DOSIS_ANTES_DE_ENVASE.search(texto or "")
    return m.group(1) if m else ""


# --- RECLAMO: el cliente corrige lo que YA recibió; no pide nada nuevo ---
# Caso real (conv cv_5xcp1rqrsxiegmd4evcz):
#     cliente: "Buenos días, eso no es lo que pedi"
#     agente : "⚠️ No disponibles en el catálogo: DÍAS" + "PEDI" + 20 PEDIATRICOS
# El mensaje es un RECLAMO. `_parece_lista_medicamentos` no lo cubría porque solo excluye
# negativa y despedida, y un reclamo no es ninguna de las dos. Al trocearlo por la coma, las
# piezas ('días', 'pedi') se consultaban como medicamentos.
_RE_RECLAMO = re.compile(
    r"(?:eso|esto|ese|esa)\s+no\s+(?:es|era|fue)\s+lo\s+que"
    r"(?:\s+(?:pedi|pedí|queria|quería|quiero|solicite|solicité|pedia|pedir|mande|envie))?"
    r"|no\s+es\s+lo\s+que\s+(?:pedi|pedí|queria|quería|quiero|solicite|solicité)"
    r"|no\s+(?:era|es)\s+(?:eso|esto|lo\s+que)"
    r"|yo\s+(?:pedi|pedí|queria|quería)\s+(?:otra|otro|esto|eso)"
    r"|me\s+(?:diste|mando|enviaste|dieron)\s+otra\s+cosa"
    r"|(?:otra|otro)\s+vez\s+(?:mal|equivocado)"
    r"|(?:esta|está)\s+mal\s+(?:la\s+)?(?:respuesta|opción|busqueda|búsqueda)"
    r"|no\s+era\s+(?:eso|ese|esta|este)",
    re.IGNORECASE,
)

# --- CORTESÍA EXPLICATIVA: bendiciones y buenos deseos, sin datos de producto ---
# Caso real (misma conversación, 02-Oct), cliente:
#     "Buen día, y dios le bendiga su día, si puedes por favor verificar el nombre se
#      escribe así somazina, es del grupo leti"
# el agente buscó 'DEL GRUPO LETI' y 'DÍA' y respondió con 20 PEDIATRICOS. La consulta real
# (SOMAZINA) ya se había atendido; esto es conversación.
#
# NO se filtra 'día'/'dias' como palabra: medido, es token de 'LINOFEME COMPRIMIDOS 21 DIAS'.
# Se detecta la FRASE de bendición.
_RE_BENDICION = re.compile(
    r"(?:dios\s+le\s+bendiga|que\s+dios|bendiciones|dios\s+te\s+bendiga"
    r"|que\s+(?:tengas?|pases?)\s+(?:un\s+)?(?:buen|feliz|lindo))",
    re.IGNORECASE,
)


def _es_reclamo_o_cortesia(texto: str) -> bool:
    """True si el mensaje es un RECLAMO o CORTESÍA, no una consulta de medicamento.

    POR QUÉ: estos mensajes son conversación y el troceo por comas convierte sus pedazos en
    "medicamentos" que se consultan y se presentan como no disponibles, con una lista de
    productos que nadie pidió. Dos casos reales (conv cv_5xcp1rqrsxiegmd4evcz):
        "Buenos días, eso no es lo que pedi"          → buscó 'días', 'pedi'
        "Buen día, y dios le bendiga su día, ... es del grupo leti" → buscó 'del grupo leti', 'día'
    en ambos el cliente recibió 20 productos PEDIATRICOS.

    NO basta con filtrar las palabras: medido contra el catálogo, 'pedi' es token de
    'APETININ JBE PEDI' y 'dias' de 'LINOFEME COMPRIMIDOS 21 DIAS'. Hay que reconocer el
    MENSAJE, no la palabra.

    Un reclamo o una bendición no piden un producto NUEVO. Si además trae un fármaco real
    ('Buenos días, necesito atamel forte'), el término se busca por el camino normal.
    """
    if not texto:
        return False
    t = texto.strip()
    return bool(_RE_RECLAMO.search(t) or _RE_BENDICION.search(t))


def _medicamentos_con_dosis(texto: str) -> list[tuple[str, str]]:
    """Medicamentos de una consulta enumerada, cada uno con la dosis que el cliente pidió.

    Devuelve [(termino_limpio, dosis_sin_unidad)]. La dosis va SEPARADA del término a
    propósito: el término debe ir limpio para que la cascada de typos resuelva el nombre
    (medido: pegar la dosis convierte 'hidrocoticida 12.5 mg' en 'hidrocoticida 12 5 mg' y
    ya no encuentra el fármaco), y la dosis se aplica después filtrando los productos.

    Caso real (provider 05): "Dame precio de hidrocoticida de 12.5 / Cardesartan de 16 /
    Cardevidol 6.25" — el cliente dijo la dosis de cada uno y recibía todas las
    concentraciones mezcladas.
    """
    if not texto:
        return []
    pares: list[tuple[str, str]] = []
    vistos: set[str] = set()
    # Receta que el OCR devolvió como un párrafo: sin separar, la "línea" trae los dos
    # fármacos y el segundo se pierde ("amoxicilina … Ibuprofeno …" → solo la primera).
    texto = _separar_receta_en_lineas(texto)
    for linea in _lineas_lista_medicamentos(texto):
        original = linea
        # Receta con la indicación pegada ("... 1 tableta cada 8 horas por 3 dias"):
        # el fármaco es el núcleo del renglón.
        linea = _nucleo_receta(linea) or linea
        limpia = _sin_motivo(linea)
        term = _extraer_termino_medicamento(limpia)
        if not term or not _termino_es_medicamento_plausible(term):
            continue
        # La dosis se busca en la LÍNEA (donde vive el número), no en el término ya limpio.
        # OJO: tiene que ser la LÍNEA. El término limpio ya perdió el número cuando el
        # cliente escribió la dosis sin unidad ('candesatan 16 x 30 Tab' → 'candesatan
        # 30 tab'), así que ahí no hay nada que encontrar.
        # Y `_dosis_antes_del_envase` va ANTES de los respaldos sobre el TÉRMINO: el
        # término puede acabar con el tamaño de caja ('metformina 30') y colarse como si
        # fuera la concentración, pisando el '500' que sí está en la línea.
        dosis = (
            _extraer_dosis(original)      # la dosis vive en el renglón ORIGINAL
            or _dosis_antes_del_envase(original)
            or _dosis_sin_unidad(limpia)
            or _dosis_sin_unidad(term)
        )
        if term in vistos:
            continue
        vistos.add(term)
        pares.append((term, dosis))
    return pares


def _parece_lista_medicamentos(texto: str) -> bool:
    """True si la consulta ENUMERA 2+ medicamentos (aunque pida el precio).

    'esoz, leprit y evigax'                          → True
    'Precio de valsartan 80 hidroclorotiazida y omeprazol' → True  ← el caso reportado
    'tienes atamel forte?'                          → False (consulta simple)
    'precio del atamel'                             → False (un solo medicamento)

    OJO — el verbo de consulta NO descalifica la lista. Antes esto cortaba con False en
    cuanto aparecía 'precio'/'tienes', así que pedir el precio de VARIOS medicamentos se
    trataba como consulta simple y el agente respondía solo UNO. Lo que decide es
    CUÁNTOS medicamentos distintos menciona, no el motivo por el que los pide.
    """
    if not texto:
        return False
    # ── LISTA CON VIÑETAS ────────────────────────────────────────────────────────────────
    #
    # Una viñeta por línea ES una enumeración, sin comas ni conjunciones de por medio:
    #     👍Gracias! Y también contarán con:
    #     • Nitazoxanida -tab blister
    #     • Hepagras -cap
    #     • Hepafol B12 -cap
    #     • Flavoxato/Genurin blister
    # Va ANTES de los filtros de cortesía/reclamo: el «Gracias!» del encabezado hacía que el
    # mensaje se tratara como cortesía, se descartara la lista y el agente contestara SOLO el
    # último medicamento (provider 36, 2026-12-12 15:44).
    if re.search(r"(?m)^\s*(?:[-•*·⁃●○◦▪▫■□‣∙❖►▶◆◇][\u2060\u200b\ufeff]*|\d+[.)])\s*\S", texto):
        if len(_medicamentos_enumerados(texto)) >= 2:
            return True

    # Una NEGATIVA o despedida NUNCA es una lista. Sin este guard,
    # "No gracias no las voy a comprar y disculpe" se partía por la 'y' y el agente
    # respondía "No disponibles: DISCULPE VOY COMPRAR" más una lista de chocolates.
    if _es_negativa_o_despedida(texto):
        return False
    # UN RECLAMO O UNA CORTESÍA TAMPOCO ES UNA LISTA. Casos reales (conv
    # cv_5xcp1rqrsxiegmd4evcz): "Buenos días, eso no es lo que pedi" buscó 'días' y 'pedi', y
    # "y dios le bendiga su día ... es del grupo leti" buscó 'del grupo leti' y 'día'. En
    # ambos el cliente recibió 20 productos PEDIATRICOS que no pidió. Es conversación, y sus
    # pedazos parecen medicamentos solo por el troceo.
    #
    # OJO: si el mensaje trae TAMBIÉN un fármaco real, sigue siendo consulta. Se exige que
    # no haya un término de medicamento plausible en el texto.
    if _es_reclamo_o_cortesia(texto):
        # Se QUITAN los tramos que son reclamo/bendición y se mira si queda algún fármaco.
        # Sin quitarlos, 'Buenos días, eso no es lo que pedi' dejaba el resto
        # 'buenos dias pedi', que pasa el filtro de plausibilidad (3 palabras, ninguna
        # funcional) aunque no sea un medicamento. Al quitar el reclamo queda 'Buenos días,'
        # y ahí sí se ve que no pide nada.
        #
        # Así "no es lo que pedí, necesito atamel forte" SIGUE siendo consulta: al quitar el
        # reclamo queda 'necesito atamel forte', con un fármaco real.
        resto = _RE_BENDICION.sub(" ", _RE_RECLAMO.sub(" ", texto))
        resto = _limpiar_termino_medicamento(_sin_motivo(resto)) or ""
        if not _termino_es_medicamento_plausible(resto):
            return False

    # Con separadores de enumeración: contar los medicamentos de cada trozo.
    if _RE_SEP_LISTA.search(texto):
        if len(_medicamentos_enumerados(texto)) >= 2:
            return True
        # El separador puede cortar UN solo trozo (la 'y' de 'centrum y magnesio')
        # y el resto de la lista venir pegada con DOBLES ESPACIOS:
        # '… D2000 K2D3  alodipina 10  vitamina B12 centrum y magnesio'.
        if len(_medicamentos_por_espacios(texto)) >= 2:
            return True
        # Y puede haber UNA sola «y» al final de una lista que va toda seguida, cada ítem
        # cerrado por su dosis o su forma ("… de 16mgr", "… en ampolla endovenoso").
        return len(_medicamentos_por_dosis(texto)) >= 2

    # Sin separadores: varias LÍNEAS con medicamento (receta escrita en vertical).
    lineas = [l.strip() for l in texto.splitlines() if l.strip()]
    if len(lineas) >= 2:
        return len(_parsear_medicamentos_receta(_sin_motivo(texto))) >= 2

    # UNA LÍNEA con los medicamentos separados por DOBLES ESPACIOS: el cliente pegó
    # la lista y no puso comas. Sin esto el agente buscaba solo una parte
    # ('… D2000 K2D3  alodipina 10  vitamina B12 centrum y magnesio …').
    if len(_medicamentos_por_espacios(texto)) >= 2:
        return True
    # UNA LÍNEA sin comas NI dobles espacios: cada ítem acaba en su dosis o en su forma
    # ("… de 16mgr", "… en ampolla endovenoso"). Los OCHO medicamentos que mandó el cliente
    # del provider 36 (2026-12-12) entraban como UNA sola consulta y el agente contestaba
    # solo el último.
    if len(_medicamentos_por_dosis(texto)) >= 2:
        return True
    return False


# Conectores de una consulta con DOS medicamentos en la misma frase.
_CONECTORES_MULTI = re.compile(
    r"\s*(?:,|;|\by\b|\btambien\b|\btambién\b|\bademas\b|\bademás\b)\s*",
    re.IGNORECASE,
)

# Ingredientes de CO-FORMULACIÓN: cuando un lado del conector tiene SOLO estos
# tokens, no es un medicamento aparte sino parte del mismo producto
# (amoxicilina + ácido clavulánico = AUGMENTIN; losartán + hidroclorotiazida;
# vitamina C + zinc). Partirlos mostraría dos listas ajenas al pedido y
# declararía "no disponible" uno de los componentes.
_COFORMULACION = {
    "acido", "clavulanico", "clavulanic", "tazobactam", "sulbactam",
    "cilastatina", "hidroclorotiazida", "trimetoprim", "sulfametoxazol",
    "carbidopa", "benserazida", "cafeina", "zinc", "calcio", "magnesio",
    "hierro", "potasio", "sodio", "fenilefrina", "clorfeniramina", "pseudoefedrina",
}


def _partir_por_conectores(texto: str) -> list[str]:
    """F14.5 — divide por conectores cuando AMBOS lados tienen fármaco.

    Caso real del cliente (C5): "Buenas tardes!! Mi amor que precio tiene la
    nitrofurantoina de 50mg y la vitamina C" son DOS consultas, pero se
    concatenaban en un término ("amor nitrofurantoina 50mg vitamina") y el
    catálogo buscaba una frase que no existe.

    Solo se parte si, tras limpiar cada lado, los DOS tienen un token con
    cuerpo de fármaco (así "tienes atamel y su precio" sigue siendo UNA
    consulta) y ninguno es solo co-formulación. Devuelve [] si no aplica.
    """
    trozos = [p.strip() for p in _CONECTORES_MULTI.split(texto) if p.strip()]
    if len(trozos) < 2:
        return []
    terminos: list[str] = []
    vistos: set[str] = set()
    for trozo in trozos:
        term = _extraer_termino_medicamento(trozo)
        if not term:
            continue
        tokens = tokens_posible_farmaco(term)
        if not tokens:
            continue
        if all(t in _COFORMULACION for t in tokens):
            # Un lado que es SOLO co-formulación: no es una consulta aparte.
            return []
        if term not in vistos:
            vistos.add(term)
            terminos.append(term)
    return terminos if len(terminos) >= 2 else []


def _partir_consulta_multi(texto: str) -> list[str]:
    """Divide una consulta multi-medicamento en UNA línea sin separadores.

    F14.5 — PRIMERO por conectores con fármaco a ambos lados:
    'que precio tiene la nitrofurantoina de 50mg y la vitamina C'
    → ['nitrofurantoina 50mg', 'vitamina c']

    Patrón clásico: 'de <dosis>' repetido 2+ veces separa medicamentos.
    'quiero saber si disponen de clopidogrel de 75 losartan de 50
    atorvastatina de 30 nifedipina de 10 mg'
    → ['clopidogrel', 'losartan', 'atorvastatina', 'nifedipina']

    Devuelve [] si hay menos de 2 medicamentos (consulta simple).
    """
    if not texto:
        return []
    t = texto.strip()
    por_conector = _partir_por_conectores(t)
    if len(por_conector) >= 2:
        return por_conector
    # Ocurrencias de 'de <número>' (dosis): cada una precede a un medicamento.
    matches = list(
        re.finditer(
            r"\bde\s+(\d{1,3})(?:\s*(?:mg|g|mcg|ml|mili|gramos))?", t, re.IGNORECASE
        )
    )
    if len(matches) < 2:
        return []
    # El primer medicamento está ANTES del primer match; los siguientes entre
    # matches consecutivos. La dosis ('de 75') pertenece al medicamento que la
    # precede ('clopidogrel de 75' → 'clopidogrel 75').
    trozos: list[str] = []
    inicio = 0
    for i, m in enumerate(matches):
        trozos.append(t[inicio:m.start()])
        inicio = m.end()
    trozos.append(t[inicio:])  # resto tras el último match
    dosis = [m.group(1) for m in matches]  # 75, 50, 30, 10
    terminos: list[str] = []
    vistos: set[str] = set()
    for i, trozo in enumerate(trozos[:-1]):
        term = _extraer_termino_medicamento(trozo)
        if not term:
            continue
        # La dosis que sigue es parte del término (si no está ya incluida).
        if not re.search(r"\b" + dosis[i] + r"\b", term):
            term = f"{term} {dosis[i]}"
        if term not in vistos:
            vistos.add(term)
            terminos.append(term)
    return terminos if len(terminos) >= 2 else []


def _es_continuacion_de_presentacion(fragmento: str) -> bool:
    """¿El trozo que sigue a un « y » es solo PRESENTACIÓN del mismo producto?

    'magnesio en polvo y efervescente' → True (un solo producto)
    'esoz y leprit'                   → False (dos medicamentos)

    Se acepta el typo del habla ('efervecente' ≈ 'efervescente'): el cliente escribe
    como habla y partir la línea creaba DOS grupos en la receta —uno con los magnesios
    y otro titulado «EFERVECENTE» con REDOZINC— (caso real, 2026-11-24 18:12).
    """
    palabras = [
        w for w in re.findall(r"[a-záéíóúüñ]+", _normalizar_tildes((fragmento or "").lower()))
        if w
    ]
    if not palabras:
        return True
    conocidas = _PALABRAS_PRESENTACION_ENVASE
    for w in palabras:
        if w in conocidas or _ES_FORMA_FARMACEUTICA(w):
            continue
        if any(difflib.SequenceMatcher(None, w, f).ratio() >= 0.85 for f in conocidas):
            continue
        return False
    return True


def _lineas_lista_medicamentos(texto: str) -> list[str]:
    """Convierte una lista de medicamentos en texto en líneas individuales.

    'esoz, leprit y evigax' → ['esoz', 'leprit', 'evigax']
    'ESOZ\nLEPRIT\nEVIGAX' → ['ESOZ', 'LEPRIT', 'EVIGAX']
    'Magnesio en polvo y efervecente' → ['Magnesio en polvo y efervecente']  (UN producto)

    POR QUÉ SE PARTE POR LÍNEAS PRIMERO: antes, si el texto traía UNA coma en cualquier
    parte, se separaba todo por comas y por « y » y las líneas se ignoraban; una lista de
    11 medicamentos con una sola coma acababa en trozos con saltos de línea dentro y el
    último producto partido por un « y » que era parte de su nombre.
    """
    t = (texto or "").strip()
    if not t:
        return []
    resultado: list[str] = []
    # La coma decimal NO es un separador: 'bisoprolol 2,5 mg' es UN medicamento.
    t = _coma_decimal(t)
    for linea in (l.strip() for l in t.splitlines() if l.strip()):
        # La viñeta separa ítems aunque vengan en la misma línea («●A ●B ●C»).
        for trozo in re.split(r"[,;]+|[●○◦▪▫■□‣∙❖►▶➤➢➣➥➦→◆◇•·⁃]+", linea):
            trozo = trozo.strip()
            if not trozo:
                continue
            partes = re.split(r"\s+y\s+", trozo, flags=re.IGNORECASE)
            if len(partes) > 1 and _es_continuacion_de_presentacion(partes[-1]):
                resultado.append(trozo)
            else:
                resultado.extend(p.strip() for p in partes if p.strip())
    return [r for r in resultado if r]


def _es_linea_notificacion_admin(linea: str) -> bool:
    """True si la línea es METADATO de una notificación del sistema (reserva,
    confirmación, recordatorio) y NO un medicamento.

    Caso real: la notificación de reserva de demo llegaba al WhatsApp del agente
    y se procesaba como RECETA —

        Se ha realizado una reserva para una demo:
        *Fecha:* 2/10/2026 a las 10:00 AM
        *Nombre:* Madelaine Altamiranda
        *Farmacia:* FARMAUNO

    → el agente respondía "⚠️ No disponibles en el catálogo: FECHA, NOMBRE
    MADELAINE ALTAMIRANDA, FARMACIA FARMAUNO".

    Detecta: (a) etiquetas con dos puntos ("Fecha:", "*Nombre:*", "Teléfono ="…),
    y (b) los propios nombres de campo de una reserva, sin necesidad de dos
    puntos (una línea suelta "Farmacia FARMAUNO" tampoco es un fármaco).
    """
    if not linea:
        return True
    t = linea.strip().lower()
    if not t:
        return True
    # (a) Etiqueta: "algo:" / "*algo:*" / "algo = valor" al inicio de la línea.
    # Cualquier campo con dos puntos es un metadato, no un nombre de fármaco
    # (los medicamentos no se escriben "ESOZ:" en una receta).
    if re.match(r"^[\s*_>-]*[a-záéíóúüñ][a-záéíóúüñ\s]{1,24}[\s*_]*\s*[:=]", t):
        return True
    # (b) Campos típicos de una reserva/notificación, con o sin dos puntos.
    if re.match(
        r"^[\s*_>-]*(?:fecha|nombre|nombres|apellido|apellidos|farmacia|"
        r"tel[eé]fono|telefonos?|celular|whatsapp|contacto|correo|email|e-?mail|"
        r"direcci[oó]n|hora|horario|d[ií]a|sede|sucursal|ciudad|pa[ií]s|"
        r"c[eé]dula|rif|responsable|paciente|cliente|asunto|motivo|referencia|"
        r"c[oó]digo|reserva|pedido|cita|demo|precio|total|monto|estatus|estado|"
        r"observaci[oó]n(?:es)?|nota|comentario)\b",
        t,
    ):
        return True
    # (c) Encabezados de la propia notificación.
    if re.search(
        r"(se ha realizado una reserva|reserva para una demo|"
        r"ha reservado una demo|nueva reserva|reserva confirmada|"
        r"reserva de demo)",
        t,
    ):
        return True
    return False


def _es_solo_presentacion(linea: str) -> bool:
    """True si la línea es SOLO dosis/presentación sin nombre de fármaco.

    '120 MG' / '10 TABLETAS RECUBIERTAS' / 'X 10 TAB' → True (fragmentos de
    presentación del MISMO medicamento, no medicamentos nuevos).
    'FEXOFENADINA CLORHIDRATO 120 MG' → False (tiene el fármaco).

    Un OCR de una caja de un solo medicamento suele dividirse en líneas:
    'FEXOFENADINA CLORHIDRATO' / '120 MG' / '10 TABLETAS RECUBIERTAS'.
    Las dos últimas no son medicamentos independientes — se descartan para
    no consultar '120 mg' ni '10 tabletas recubiertas' como si fueran
    fármacos (devolvían resultados irrelevantes).
    """
    if not linea:
        return True
    t = linea.strip().lower()
    # Quitar números y unidades de dosis/presentación.
    palabras = re.findall(r"[a-záéíóúüñ]+", t)
    if not palabras:
        return True  # solo números/símbolos
    # Palabras de presentación/dosis genéricas (no identifican fármaco).
    presentacion = {
        "mg", "ml", "g", "mcg", "ui", "x", "tab", "tabs", "tableta",
        "tabletas", "comprimido", "comprimidos", "capsula", "capsulas",
        "cap", "ampolla", "ampollas", "amp", "frasco", "frascos", "vial",
        "viales", "sobre", "sobres", "tubo", "tubos", "jarabe", "susp",
        "suspension", "gotas", "gota", "crema", "unguento", "polvo",
        "recubierta", "recubiertas", "recubierto", "recubiertos", "ped",
        "pediatrico", "pediatrica", "oral", "topica", "topico", "solucion",
        "inyectable", "spray", "inhalador", "granulado", "granulados",
        "pastilla", "pastillas", "blister", "blíster", "gragea", "grageas",
        "unidad", "unidades", "pieza", "piezas", "pack", "fco", "fcos",
    }
    # Si TODAS las palabras son de presentación → es solo presentación.
    return all(w in presentacion for w in palabras)


# COMPOSICIÓN Y CONTENIDO DE LA CAJA: no son medicamentos.
#
# El OCR de una caja lee el prospecto además del nombre. La foto de MIOVIT
# (provider 04, 2026-11-18) se leyó como:
#
#     MIOVIT
#     COMPOSITUM CON LIDOCAÍNA
#     Vitaminas B1+B6+B12
#     SOLUCIÓN INYECTABLE VÍA INTRAMUSCULAR
#     CONTENIDO NETO 3 AMPOLLAS DE 3 mL
#
# Solo la PRIMERA línea es un medicamento. Las demás describen la fórmula y el
# envase, y buscarlas como productos produce respuestas absurdas: el agente ofreció
# MIOVIT y ADEMÁS buscó "VITAMINAS B1 B6" —que el cliente nunca pidió— y contestó
# "⚠️ No tengo B12. De VITAMINAS B1 B6 hay esto:" con tres VITAMINA C.
_RE_COMPOSICION = re.compile(
    r"^\s*(?:"
    r"composici[oó]n|compositum|componentes|ingredientes|excipientes|"
    r"f[oó]rmula|contiene|contienen|"
    r"cada\s+(?:ampolla|tableta|c[aá]psula|sobre|frasco|pomo)\s+contiene|"
    r"contenido\s+neto|cantidad\s+neta|"
    r"soluci[oó]n(?:es)?\s+(?:inyectable|oral|t[oó]pica|est[eé]ril)|"
    r"v[ií]a\s+(?:intramuscular|intravenosa|oral|t[oó]pica|subcut[aá]nea)|"
    r"con\s+lidoca[ií]na|con\s+\w+ca[ií]na|"
    r"compresas?|gasas?|alcohol|"
    # "3 AMPOLLAS DE 3 mL", "2 COMPRIMIDOS": cantidad + forma del envase. NO se
    # incluyen 'cajas' ni 'unidades': un cliente puede escribir "3 cajas de X".
    r"\d{1,3}\s*(?:ampollas?|comprimidos?|c[aá]psulas?|sobres?|tabletas?|ml|"
    r"mililitros?|gramos?|grs?)\b"
    r")",
    re.IGNORECASE,
)

# Complejo B escrito como lista: "B1+B6+B12", "B1 B6 B12", "VITAMINAS B1 B6".
# OJO: 'vitamina' SINGULAR no entra (un cliente pide "vitamina C" de verdad); y el
# plural solo cuenta si lo que sigue son números del complejo B.
_RE_SOLO_VITAMINAS = re.compile(
    r"^\s*(?:vitaminas\s+)?(?:B\d{1,2}\s*[+\-/,]?\s*)+$",
    re.IGNORECASE,
)


def _es_composicion(linea: str) -> bool:
    """¿La línea describe la fórmula o el contenido de la caja, no un producto?"""
    if not linea:
        return False
    limpio = linea.strip()
    return bool(_RE_COMPOSICION.match(limpio) or _RE_SOLO_VITAMINAS.match(limpio))


# Recetas ESCRITAS A MANO: cada renglón suele traer el fármaco y, detrás, la indicación
# ("Rp. Amoxicilina 500 mg capsulas. Tomar 1 capsula cada 8 horas por 7 dias." o
# "- Alproloxilo: Dale 8 cc c/12 hrs por 7 dias."). Pegada al nombre, la indicación
# convierte el término en basura ("amoxicilina 500 mg capsulas tomar 1 capsula cada 8
# horas 7") y el catálogo no encuentra nada, así que la receta se quedaba sin cotizar.
_RE_CORTE_RECETA = re.compile(
    r"\b(?:tomar|t[oó]mese|tomarse|dales?|darle|dar|coloca|colocar|col[oó]quese|"
    r"aplicar|apl[ií]quese|aplicarse|administrar|administrese|"
    r"usar|usese|indicaciones?|via|v[ií]a|segun|seg[uú]n)\b",
    re.IGNORECASE,
)
_RE_CORTE_POSOLOGIA = re.compile(
    r"\b\d+\s*(?:c[aá]ps?ulas?|comp(?:rimidos?)?|tabletas?|tabs?|sobres?|cucharadas?|"
    r"cucharaditas?|gotas?|ml|cc|aplicaciones?|[oó]vulos?|supositorios?|parches?)\b",
    re.IGNORECASE,
)
# "cada 8 horas", "por 7 días", "al día": marcan el FINAL de un renglón en una receta
# que el OCR devolvió como un solo párrafo.
_RE_FIN_POSOLOGIA = re.compile(
    r"(?:\bcada\s+\d+(?:\s*(?:h|hrs|horas))?|\bpor\s+\d+\s*d[ií]as|\bal\s+d[ií]a|"
    r"\bc/\s*\d+\s*(?:h|hrs|horas))\b[.;,]?",
    re.IGNORECASE,
)


# Pauta posológica: la señal que distingue una RECETA de la foto de UNA caja.
_RE_PAUTA = re.compile(
    r"(?:\bcada\s+\d+(?:\s*(?:h|hrs|horas))?|\bc/\s*\d+\s*(?:h|hrs|horas)|"
    r"\bpor\s+\d+\s*d[ií]as|\b\d+\s*veces\s+al\s+d[ií]a|"
    r"\b(?:tomar|t[oó]mese|dale|dales|coloca|colocar|aplicar|apl[ií]quese|"
    r"administrar|administrese)\b)",
    re.IGNORECASE,
)


# Formas farmacéuticas que el cliente puede pedir EXPLÍCITAMENTE ("en tabletas").
_RE_FORMA_FARMACEUTICA = re.compile(
    r"\b(?:tabletas?|tabs?|comprimidos?|capsulas?|c[aá]psulas?|grageas?|"
    r"jarabes?|suspensi[oó]n|gotas?|cremas?|ung[uü]entos?|[oó]vulos?|"
    r"supositorios?|sobres?|ampollas?|inyectables?|polvos?)\b",
    re.IGNORECASE,
)


def _menciona_forma_farmaceutica(texto: str) -> bool:
    return bool(_RE_FORMA_FARMACEUTICA.search(texto or ""))


def _pautas_en_ocr(texto: str) -> int:
    """Cuántas pautas posológicas trae el OCR (2+ ⇒ es una receta, no una caja)."""
    return len(_RE_PAUTA.findall(texto or ""))


def _separar_receta_en_lineas(texto: str) -> str:
    """Receta devuelta por el OCR como un solo párrafo → un renglón por medicamento."""
    t = _coma_decimal(texto or "")
    if "\n" in t.strip():
        return t
    return _RE_FIN_POSOLOGIA.sub(lambda m: m.group(0) + "\n", t)


def _nucleo_receta(linea: str) -> str:
    """Del renglón de una receta, solo el fármaco: sin numeración, "Rp." ni indicación."""
    t = (linea or "").strip(" \t-–—•*·")
    t = re.sub(r"^\s*\d{1,2}\s*[.)\-]\s*", "", t)
    t = re.sub(r"^\s*(?:rp|r/p|receta)\s*[.:]?\s*", "", t, flags=re.IGNORECASE)
    corte = len(t)
    for rx in (_RE_CORTE_RECETA, _RE_CORTE_POSOLOGIA):
        m = rx.search(t)
        if m and m.start() > 0:
            corte = min(corte, m.start())
    t = t[:corte].strip(" \t-–—:.,;")
    # La forma farmacéutica al final no ayuda a buscar: "amoxicilina 500 mg capsulas"
    # no matchea el catálogo ("AMOXICILINA 500MG CAPS X 12"), "amoxicilina 500 mg" sí.
    t = re.sub(
        r"\s+(?:c[aá]ps?ulas?|comprimidos?|tabletas?|tabs?|jarabes?|suspensi[oó]n|"
        r"gotas?|cremas?|ung[uü]entos?|[oó]vulos?|supositorios?|sobres?|"
        r"grageas?|recubiert[oa]s?|ampollas?)\s*$",
        "", t, flags=re.IGNORECASE,
    )
    return t.strip(" \t-–—:.,;")


def _parsear_medicamentos_receta(texto: str) -> list[str]:
    """Extrae la lista de medicamentos de un texto de receta (OCR o lista en
    texto). Cada línea con contenido es un medicamento candidato; se normaliza
    con _extraer_termino_medicamento y se descartan líneas sin sustancia.

    'ESOZ 40 MG\\nLEPRIT 25 MG\\nBUMETIN RETARD 300 MG'
    → ['esoz 40 mg', 'leprit 25 mg', 'bumetin retard 300 mg']
    """
    if not texto:
        return []
    out: list[str] = []
    vistos: set[str] = set()
    texto = _separar_receta_en_lineas(texto)
    for linea in texto.splitlines():
        linea = linea.strip()
        # El fármaco vive al principio del renglón; detrás viene la indicación.
        linea = _nucleo_receta(linea)
        if not linea:
            continue
        # Línea que es SOLO dosis/presentación (sin fármaco): fragmento del
        # MISMO medicamento (OCR de caja), no un medicamento nuevo.
        if _es_solo_presentacion(linea):
            continue
        # Metadato de una notificación del sistema (reserva/cita/confirmación):
        # "*Fecha:* ...", "*Nombre:* ...", "*Farmacia:* ..." NO son medicamentos.
        if _es_linea_notificacion_admin(linea):
            continue
        # Composición / contenido de la caja (no es un medicamento pedido).
        if _es_composicion(linea):
            logger.info("receta: '%s' es composición/contenido, no un medicamento", linea[:50])
            continue
        # Líneas que parecen instrucciones de la receta, no medicamentos.
        if re.fullmatch(
            r"[\d.,\s/]+|(?:tomar|tomese|aplicar|aplicarse|por\s+las?\s+"
            r"(?:manana|tarde|noche)|cada\s+\d+|una?\s+(?:vez|tableta|"
            r"capsula|sobre)s?\s+al\s+d[ií]a).*",
            linea.lower(),
        ):
            continue
        # Campos de ETIQUETA del producto (no medicamentos): los OCR de
        # prospectos/cajas capturan "CONCENTRACIÓN 120 MG, PRESENTACIÓN 10
        # TABLETAS RECUBIERTAS" como líneas — descartarlas.
        if re.match(
            r"^\s*(?:concentraci[oó]n|presentaci[oó]n|registro\s+(?:sanitario|n[oó])|"
            r"laboratorio|fabricante|casa\s+(?:farmac|productor)|"
            r"via\s+de\s+administraci[oó]n|condici[oó]n\s+de\s+(?:venta|dispensaci[oó]n)|"
            r"uso\s+(?:oral|topico|t[oó]pico)|indicaci[oó]n|contraindicaci[oó]n|"
            r"precaucion|advertencia|conservaci[oó]n|fecha\s+de\s+(?:vencimiento|elaboraci[oó]n)|"
            r"lote|expediente|principio\s+activo\s*:?)\b",
            linea.lower(),
        ):
            continue
        term = _extraer_termino_medicamento(linea)
        # Descartar términos que NO parecen medicamentos (frases de contexto,
        # conceptos como 'contrato', 'página', 'chat', 'comparador'). Sin este
        # filtro, un mensaje como "mañana conversamos para dar inicio formal
        # del contrato de la página y el chat y el comparador" se trataba como
        # receta y el agente respondía con una lista de medicamentos.
        if term and not _termino_es_medicamento_plausible(term):
            continue
        # LA DOSIS CON UNIDAD SE CONSERVA; LA QUE VA SIN UNIDAD **NO** SE PEGA AQUÍ.
        #
        # `_extraer_termino_medicamento` ya conserva '20 mg' (número + unidad). Pero
        # cuando el cliente escribe la dosis SIN 'mg' ("Cardesartan de 16"), el número se
        # descarta y el término queda sin dosis.
        #
        # NO se reinyecta aquí a propósito: se MEDIÓ que pegar la dosis rompe la corrección
        # de typos. `_quitar_saludos` convierte el decimal en un espacio
        # ('hidrocoticida 12.5 mg' → 'hidrocoticida 12 5 mg') y la cascada de typos ya no
        # encuentra el fármaco → 0 productos. El typo necesita el nombre LIMPIO.
        #
        # La dosis se aplica DESPUÉS, filtrando los productos devueltos
        # (`_filtrar_por_dosis` en el bucle de la receta). Ver `_dosis_sin_unidad`.
        if term and term not in vistos:
            vistos.add(term)
            out.append(term)
    return out


def _clave_producto(p: dict[str, Any]) -> str:
    """Identidad de un producto para no listarlo dos veces (id, o su nombre)."""
    pid = p.get("id") or p.get("productId") or p.get("sku")
    if pid:
        return str(pid)
    return str(p.get("producto") or p.get("title") or "").strip().upper()


# Cuántas opciones se muestran por medicamento antes de ofrecer el resto.
MAX_OPCIONES_POR_MEDICAMENTO = 4


def _formatear_receta(
    # admite (titulo, productos) y (titulo, productos, nombre_pedido)
    grupos: list[tuple[str, list[dict[str, Any]]]]
    | list[tuple[str, list[dict[str, Any]], str]],
    no_disponibles: list[str] | None = None,
    avisos: dict[str, str] | None = None,
    sin_consultar: list[str] | None = None,
    nota: str | None = None,
) -> str:
    """Genera la respuesta de receta en formato determinista, con numeración
    GLOBAL corrida entre medicamentos:

        ESOZ
        💊 1. ESOZ (ESOMEPRAZOL) 20 MG X 7 CAP
           $3,47  |  Bs 2.617,23
        💊 2. ESOZ 40MG X 7 CAPSULAS PHARMATIQUE
           $5,54  |  Bs 4.184,62

        LEPRIT
        💊 3. LEPRIT 25 MG X 30 TAB (E) PHARMEQUITE
           $7,57  |  Bs 5.716,90

    Sin nombre de farmacia: se consulta la BD de un solo providerId.
    Si hay medicamentos de la receta que NO están en el catálogo, se avisa al
    inicio (p. ej. "No disponibles: BUMETIN, DAFLON") antes de la lista.
    """
    if not grupos:
        return ""
    # DOS NOMBRES, EL MISMO PRODUCTO → UN SOLO ENCABEZADO CON LOS DOS NOMBRES.
    #
    # Caso real (provider 36, 2026-12-18 09:12): el cliente pidió
    #     Tansudex Plus
    #     Dutasterida - Tamsulosina
    # y la respuesta trajo solo «TANSUDEX PLUS»: el segundo renglón desapareció porque sus
    # productos eran los mismos y se descartaba en silencio. El cliente tiene que ver que se
    # le contestó a los dos.
    # El encabezado «INH» / «SOL INH» es la abreviatura del catálogo: al cliente se le dice
    # «PARA NEBULIZAR» (consulta «precio de las gotas para nebulizar», 2026-12-30).
    grupos = [(_ALIAS_DE_ENCABEZADO.get(str(g[0]).strip().lower(), g[0]), *g[1:]) for g in grupos]
    _grupos_prev: list[tuple[str, list[dict[str, Any]], str]] = []
    for _g in grupos:
        _titulo_g = _g[0]
        _prods_g = list(_g[1] or [])
        _nombre_g = _g[2] if len(_g) > 2 else _titulo_g
        _claves_g = frozenset(_clave_producto(p) for p in _prods_g)
        if _claves_g:
            for _i, (_t_prev, _p_prev, _n_prev) in enumerate(_grupos_prev):
                if frozenset(_clave_producto(p) for p in _p_prev) == _claves_g:
                    _nuevo_titulo = _t_prev
                    _ya = [x.upper() for x in _t_prev.split(" · ")]
                    for _nombre in dict.fromkeys(
                        [str(_titulo_g or "").strip(), str(_nombre_g or "").strip()]
                    ):
                        if _nombre and _nombre.upper() not in _ya:
                            _nuevo_titulo = f"{_nuevo_titulo} · {_nombre.upper()}"
                            _ya.append(_nombre.upper())
                    if _nuevo_titulo != _t_prev:
                        logger.info(
                            "receta: '%s' es el mismo producto de '%s' — un solo grupo con los "
                            "dos nombres", _nombre_g, _t_prev,
                        )
                        _grupos_prev[_i] = (_nuevo_titulo, _p_prev, _n_prev)
                        _nombre_g = None
                    break
            else:
                _grupos_prev.append((_titulo_g, _prods_g, _nombre_g))
            if _nombre_g is None:
                continue
        else:
            _grupos_prev.append((_titulo_g, _prods_g, _nombre_g))
    grupos = _grupos_prev  # type: ignore[assignment]
    lineas: list[str] = []
    if no_disponibles:
        nombres = ", ".join(_nombre_legible_de_falta(m) for m in no_disponibles)
        lineas.append(f"⚠️ No disponibles en el catálogo: {nombres}")
        lineas.append("")
    if sin_consultar:
        # Se acabó el presupuesto de tiempo del turno. Honesto: no se consultaron.
        # Prometer "no disponible" sin haber mirado el catálogo es peor que admitirlo.
        nombres = ", ".join(m.upper() for m in sin_consultar)
        lineas.append(f"⚠️ No me alcanzó a consultar: {nombres}. ¿Me los repites?")
        lineas.append("")
    n = 0
    # UN PRODUCTO SALE UNA SOLA VEZ, AUNQUE VARIOS NOMBRES PIDAN LO MISMO.
    #
    # Caso real (provider 04, 2026-12-01 10:20): el cliente pidió
    #     Progest / Geslutin / Utrogestan / Progendo
    # Los cuatro son progesterona (Progest además medroxiprogesterona), así que el
    # catálogo devolvió LOS MISMOS tres productos para cada nombre y el cliente recibió
    # la misma lista CUATRO veces, con la numeración corrida hasta 💊 14. Un humano
    # escribe esa lista una vez y dice «de estos cuatro es lo mismo».
    #
    # Se deduplica por id (o por nombre cuando el motor no trae id) y los nombres que no
    # aportan nada nuevo se resumen en una línea al final.
    ya_listados: set[str] = set()
    repetidos: list[str] = []
    # El tope por medicamento se aplica SOLO cuando la respuesta completa se vuelve un
    # catálogo (más de 8 productos distintos). Con una lista corta se muestran todos: la
    # regla «del mismo principio activo van todas» sigue viva.
    _total_distintos = len(
        {_clave_producto(p) for _, prods, *_ in grupos for p in (prods or [])}
    )
    _tope_por_grupo = (
        MAX_OPCIONES_POR_MEDICAMENTO if _total_distintos > 8 else None
    )
    for grupo in grupos:
        # Los grupos llevan (titulo, productos) y, cuando se sabe, el NOMBRE QUE PIDIÓ
        # el cliente. El título puede haber pasado a la marca real (`_titulo_por_marcas`),
        # así que para decir «de GESLUTIN no hay nada distinto» hace falta el nombre pedido.
        titulo, products = grupo[0], grupo[1]
        pedido = str(grupo[2]).strip() if len(grupo) > 2 and grupo[2] else ""
        if not products:
            continue
        # LA FORMA PEDIDA EN ESTE ÍTEM. «complejo B en ampolla endovenoso» no puede devolver
        # tabletas: si el cliente pide AMPOLLA, solo van ampollas; TAB/CAP/COMP son lo mismo.
        # Sin esto la lista de una receta mezclaba las tres formas y el cliente tenía que
        # buscar a ojo cuál era la ampolla (provider 36, 2026-12-13 20:11).
        _fam_item, _etq_item = _forma_pedida(pedido or titulo)
        _aviso_item = ""
        _grupo_completo_forma = list(products)
        if _fam_item:
            _filtrados = _filtrar_por_forma(products, _fam_item)
            if _filtrados and len(_filtrados) < len(products):
                products = _filtrados
                # La forma pedida SÍ está (TAB ≡ COMPR): no se niega nada, pero si el
                # catálogo también tiene otra presentación se informa — «ℹ️ También hay en
                # suspensión» (provider 36, 2026-12-12 22:40).
                _otras_formas = sorted(
                    {
                        e
                        for e in (
                            _etiqueta_de_forma(str(p.get("producto") or p.get("nombre") or ""))
                            for p in _grupo_completo_forma
                        )
                        if e and e != _etq_item and e != "líquido"
                    }
                )
                if _otras_formas:
                    _aviso_item = f"ℹ️ También hay en {', '.join(_otras_formas)}."
            else:
                _aviso_item = _aviso_forma(products, pedido or titulo, _etq_item)
        nuevos = [p for p in products if _clave_producto(p) not in ya_listados]
        if not nuevos:
            # Todos sus productos ya salieron arriba: no se repite el bloque.
            etiqueta = (pedido or titulo).strip().upper()
            if etiqueta not in repetidos:
                repetidos.append(etiqueta)
            continue
        ya_listados.update(_clave_producto(p) for p in nuevos)
        ordenados = sorted(
            nuevos,
            key=lambda p: (
                p.get("precio") if isinstance(p.get("precio"), (int, float)) else 0
            ),
        )
        # TOPE DE OPCIONES POR MEDICAMENTO. Doce presentaciones de acetaminofén en una sola
        # respuesta se leen como un catálogo, no como una respuesta: el cliente pidió seis
        # medicamentos y recibió 14 líneas de detalle (provider 36, 2026-12-12 13:37).
        # Las más económicas primero y el resto se OFRECE, no se esconde.
        _sobran = 0
        if _tope_por_grupo and len(ordenados) > _tope_por_grupo:
            _sobran = len(ordenados) - _tope_por_grupo
            ordenados = ordenados[:_tope_por_grupo]
        lineas.append(titulo.strip().upper())
        # El aviso va pegado a su medicamento: el cliente acaba de leer el nombre y
        # necesita saber que el envase que pidió no está, ANTES de la lista.
        _aviso = (avisos or {}).get(titulo.strip().upper()) or _aviso_item
        if _aviso:
            lineas.append(_aviso)
            lineas.append("")
        for p in ordenados:
            n += 1
            nombre = str(p.get("producto") or p.get("title") or "").strip()
            usd = p.get("precio")
            bs = p.get("precioBs")
            usd_s = f"${_fmt_ve(usd)}" if isinstance(usd, (int, float)) else "$—"
            bs_s = f"Bs {_fmt_ve(bs)}" if isinstance(bs, (int, float)) else "Bs —"
            lineas.append(f"💊 {n}. {nombre}")
            lineas.append(f"   {usd_s}  |  {bs_s}")
        # NO SE AVISA DEL CONTEO. El dueño lo pidió dos veces: primero «ℹ️ De X hay N
        # presentaciones y te muestro M» (2026-12-24) y después este «(+2 presentaciones más;
        # dime si quieres verlas)» (2026-12-25). Es ruido: la lista ya está y si el cliente
        # quiere más, pregunta. Solo se registra en el log.
        if _sobran:
            logger.info(
                "lista: %d presentación(es) más de '%s' sin mostrar (sin aviso)",
                _sobran, titulo,
            )
        lineas.append("")
    # Los nombres que resolvieron a lo ya listado NO llevan nota: el cliente ve el encabezado
    # de su medicamento y la lista de siempre. La nota «ℹ️ De X los productos son los mismos
    # que ya te mostré…» no aportaba nada, se contradecía cuando la lista SÍ se mostraba y
    # aparecía DOS veces en la misma respuesta (provider 36, 2026-12-17 con DEXAMETASONA).
    # Cierre con el flujo del carrito: cómo pedir cantidades, pedir otro
    # medicamento y ver el resumen.
    lineas.append("")
    # Aviso de origen (receta leída de una foto a mano): va justo antes del cierre,
    # donde el cliente ya vio los precios y va a pedir cantidades.
    if nota:
        lineas.append(nota)
        lineas.append("")
    lineas.append("👉 Para agregar al carrito: quiero X cajas de la opción Z")
    lineas.append("   Ejemplo: quiero 2 cajas de la opción 3")
    lineas.append("🛒 ¿Otro medicamento? Escríbeme el nombre y lo busco.")
    lineas.append("✅ Cuando termines, escribe LISTO y te muestro el resumen de tu pedido.")
    return "\n".join(lineas).rstrip()


def _extraer_termino_medicamento(texto: str) -> str | None:
    """Extrae el término de búsqueda: TODAS las palabras que no son verbos de
    consulta ni relleno, unidas. 'tienes atamel forte?' -> 'atamel forte'.
    'tienes acido folico de 10 mg' -> 'acido folico 10 mg' (incluye mg/ml).

    F14.1: también se quitan los APELATIVOS de cortesía ('mi amor',
    'mami', 'corazón'), que hasta ahora solo se limpiaban en las notas de voz.
    """
    if not texto:
        return None
    # EL NOMBRE DE LA PERSONA no es parte del término. Va antes del lower(): la regla se
    # apoya en la MAYÚSCULA del nombre propio.
    texto = _sin_nombre_de_persona(texto)
    # La FRASE de indicación ('tos seca', 'dolor de cabeza') no es parte del nombre: describe
    # para qué sirve. Sin quitarla, el TÍTULO y el término arrastraban la enfermedad
    # ('BROXOL TOS SECA') y la búsqueda se degradaba de 11 productos a 3 basura.
    texto = _sin_frase_de_indicacion(
        texto.lower()
        .replace("á", "a").replace("é", "e").replace("í", "i")
        .replace("ó", "o").replace("ú", "u")
    )
    # 'de la opción 9' es una REFERENCIA A LA LISTA, no una dosis: el '9' no puede entrar
    # en el término (el catálogo recibía 'macrodantina vitamina c 9').
    texto = re.sub(r"\b(?:opci[oó]n|opciones|n[uú]mero)\s+\d+", " ", texto)
    # DOS CONCENTRACIONES EN EL MISMO MENSAJE = el cliente pide la FAMILIA, no una.
    # "acido valproico 500mg y 250mg" entraba al motor como 'acido valproico 500mg 250mg';
    # la dosis se leía del PRIMER número y el aviso contestaba «No tengo de 500 mg. Lo
    # tengo en: 250 mg.» — negando justo lo que acababa de cotizar (VASTRON CLEO 500).
    # Sin dosis en el término, la búsqueda devuelve todas las presentaciones y no hay
    # aviso falso. Caso real (conv de ácido valproico, 2026-11-23 09:34).
    _dosis_en_texto = re.findall(
        r"\b(\d+(?:[.,]\d+)?)\s*(?:mg|ml|mcg|gr|g|ui|cc)\b", texto
    )
    if len({d.replace(",", ".") for d in _dosis_en_texto}) >= 2:
        texto = re.sub(
            r"\b\d+(?:[.,]\d+)?\s*(?:mg|ml|mcg|gr|g|ui|cc)\b", " ", texto
        )
    palabras = _tokens_con_decimal(texto)
    # La unidad HABLADA se normaliza ANTES de decidir ("nifedipina 30 miligramos"
    # → "nifedipina 30 mg"). Sin esto el 30 se descarta por ir seguido de una
    # palabra que no está en la lista de unidades y la dosis se pierde.
    palabras = [_normalizar_unidad(w) for w in palabras]
    # (Las dos dosis del mismo mensaje ya se quitaron del texto antes de trocear; ver
    # el bloque «DOS CONCENTRACIONES EN EL MISMO MENSAJE» más arriba.)
    # Verbos de consulta, relleno y apelativos de cortesía: nunca son parte del
    # medicamento.
    verbos = set(re.findall(r"[a-záéíóúüñ]+", _VERBOS_MEDICAMENTO.pattern))
    excluidas = (
        _FILLER | verbos | _VIAS_ADMINISTRACION
        | _CATEGORIAS_TERAPEUTICAS | _APELATIVOS
    )
    # Unidades de dosis que SÍ son parte del término: mg, ml, mcg, gotas, etc.
    unidades = {"mg", "ml", "mcg", "gotas", "ampolla", "ampollas", "jarabe",
                "tabletas", "tab", "capsulas", "cap", "crema", "spray",
                "suspension", "supositorio", "inyectable"}
    terminos: list[str] = []
    for i, w in enumerate(palabras):
        # Unidades (mg, ml, tab...) son cortas pero válidas
        if w in unidades:
            terminos.append(w)
            continue
        # LA LETRA DE LA VITAMINA. 'la vitamina C' se quedaba en 'vitamina' y el cliente
        # recibía 20 productos de Vitamina E, K, B12 y colágeno (provider 32, 2026-10-29).
        if _es_letra_de_vitamina(w, " ".join(palabras)):
            terminos.append(w)
            continue
        if len(w) < 3:
            # Dígito (1 o más cifras) seguido de unidad de dosis: incluir.
            # Cubre "5 mg" (1 cifra) y "10 mg" (2 cifras).
            if (
                w.isdigit()
                and i + 1 < len(palabras)
                and palabras[i + 1] in unidades
            ):
                terminos.append(w)
                continue
            # CÓDIGO del nombre ('d3', 'k2', 'b6'): corto pero identifica el producto.
            # Sin esto, 'vitamina d3/k2' se reducía a 'vitamina' y el cliente recibía
            # multivitaminas, B12 y hasta JABÓN CON PROVITAMINA B5. (Hay una regla
            # gemela en `_limpiar_termino_medicamento`; las dos limpian el término por
            # caminos distintos y las dos tienen que conservarlo.)
            if any(c.isdigit() for c in w):
                terminos.append(w)
            continue
        if _sin_tildes(w) in excluidas or _es_palabra_del_motivo(w):
            continue
        if w.isdigit():
            if i + 1 < len(palabras) and palabras[i + 1] in unidades:
                terminos.append(w)
            continue
        terminos.append(w)
    if not terminos:
        return None
    # PRIMERAS palabras funcionales FUERA: 'el precio DEL fulgran' deja 'del fulgran'.
    # Se quitan solo al INICIO (nunca en medio: 'del' vive dentro de nombres reales
    # como 'JUGO DEL VALLE'). Se midió que ningún producto del catálogo EMPIEZA por
    # estas palabras, así que quitarlas aquí no puede borrar un término legítimo.
    while terminos and terminos[0] in _FILLER_INICIAL:
        terminos.pop(0)
    # Igual al final: 'naproxeno por favor' ya está cubierto por _FILLER, pero una
    # preposición suelta al cierre ('... de') no aporta nada al matcher.
    while terminos and terminos[-1] in _FILLER_INICIAL:
        terminos.pop()
    if not terminos:
        return None
    # SIN UNA SOLA LETRA NO HAY MEDICAMENTO. "1, 10, 17, 19,21,23,30,33," (el cliente
    # marcando opciones) se convertía en el término '1 10 17 19.21 23.30 33' y el guard
    # de «otro fármaco» respondía «⚠️ No tengo 1 10 17 19.21 23.30 33» (2026-11-24 20:43).
    # Un nombre de producto siempre trae letras; una dosis suelta ('500 mg') también las
    # trae por la unidad, así que este filtro no borra nada legítimo.
    termino = " ".join(terminos)
    if not re.search(r"[a-záéíóúñ]", termino):
        return None
    return termino
