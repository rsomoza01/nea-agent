"""Webhook de Meta: GET de verificación + POST de eventos.

Reglas duras:
- El POST responde 200 en <1 s SIEMPRE; el procesamiento es asíncrono.
- Firma `x-hub-signature-256` verificada si META_APP_SECRET está configurado
  (inválida o ausente → 401). Sin secret → se acepta (dev).
- El body crudo se encola para el relay al CRM ANTES de cualquier parseo.
- Dedup por `wa_message_id` (INSERT ... ON CONFLICT como gate atómico).
- Identidad: `msg.from` o `msg.from_user_id` (BSUID). Sin ninguna → log + descarte.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, PlainTextResponse

from app.config import canonical_identity
from app.state import AppContext, InboundMessage
from app.turn import handle_flush

logger = logging.getLogger("nea.webhook")

router = APIRouter()

# Referencias vivas a las tareas de fondo (evita que el GC las mate a medias).
_bg_tasks: set[asyncio.Task[None]] = set()


def verify_signature(body: bytes, header: str | None, secret: str | None) -> bool:
    """HMAC-SHA256 del body crudo contra el app secret de Meta."""
    if not secret:
        return True  # sin secret configurado no se exige firma (dev)
    if not header or not header.startswith("sha256="):
        return False
    expected = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(header[len("sha256="):].lower(), expected)


def _extract_text(msg: dict[str, Any]) -> str | None:
    """Texto útil del mensaje; None si es multimedia u otro tipo."""
    mtype = msg.get("type")
    if mtype == "text":
        body = (msg.get("text") or {}).get("body")
        return str(body) if body else None
    if mtype == "button":
        text = (msg.get("button") or {}).get("text")
        return str(text) if text else None
    if mtype == "interactive":
        inter = msg.get("interactive") or {}
        reply = inter.get("button_reply") or inter.get("list_reply") or {}
        title = reply.get("title")
        return str(title) if title else None
    return None


def capture_nontext(payload: dict[str, Any]) -> int:
    """Loguea el JSON crudo de cada mensaje no-texto (spec 002, tras el flag
    CAPTURE_PAYLOADS). Devuelve cuántos capturó — solo para tests."""
    captured = 0
    for entry in payload.get("entry") or []:
        for change in (entry or {}).get("changes") or []:
            for msg in ((change or {}).get("value") or {}).get("messages") or []:
                if isinstance(msg, dict) and msg.get("type") != "text":
                    logger.info(
                        "CAPTURE %s", json.dumps(msg, ensure_ascii=False)
                    )
                    captured += 1
    return captured


def extract_inbound(payload: dict[str, Any]) -> list[InboundMessage]:
    """Parseo tolerante del payload de Meta. Nunca truena por formato raro."""
    out: list[InboundMessage] = []
    for entry in payload.get("entry") or []:
        for change in (entry or {}).get("changes") or []:
            if (change or {}).get("field") == "smb_message_echoes":
                # 008: echoes de coexistence (mensajes que el dueño mandó a
                # mano desde la app del teléfono). NO son entrantes de un lead
                # — solo relay al CRM, jamás abren turno de Nea.
                continue
            value = (change or {}).get("value") or {}
            contacts = value.get("contacts") or []
            profile_name = None
            if contacts and isinstance(contacts[0], dict):
                profile_name = (contacts[0].get("profile") or {}).get("name")
            for msg in value.get("messages") or []:
                if not isinstance(msg, dict):
                    continue
                # Identidad resiliente: teléfono o BSUID — jamás truena sin wa_id.
                # Canónica desde el origen (521→52 MX): el CRM guarda contactos
                # así y todo lo demás (coalesce, BD, followup) hereda la misma.
                identity = msg.get("from") or msg.get("from_user_id")
                if identity:
                    identity = canonical_identity(str(identity))
                if not identity:
                    logger.warning(
                        "mensaje %s sin identidad (ni from ni from_user_id) — descartado",
                        msg.get("id"),
                    )
                    continue
                mtype = str(msg.get("type") or "unknown")
                if mtype == "reaction":
                    # Una reacción no abre turno (solo relay al CRM).
                    continue
                if mtype == "unsupported" and msg.get("errors"):
                    # Fantasma de Meta (p.ej. 131060 "message unavailable"):
                    # llega sin contenido y ~200 ms después Meta RE-ENTREGA el
                    # mensaje real con el mismo wamid. No abrir turno NI marcar
                    # dedup — si se marca, la re-entrega (con texto y referral)
                    # se descarta y Nea contesta "no puedo ver eso" a un texto
                    # normal (visto en vivo 2026-07-30 con un lead real).
                    logger.info(
                        "mensaje %s unsupported con errors de Meta — ignorado "
                        "(se espera re-entrega)",
                        msg.get("id"),
                    )
                    continue
                media = (
                    msg.get(mtype)
                    if mtype in ("audio", "image", "video", "document", "sticker")
                    else None
                ) or {}
                contact_names = []
                if mtype == "contacts":
                    for c in msg.get("contacts") or []:
                        if isinstance(c, dict):
                            name = (c.get("name") or {}).get("formatted_name") or (
                                c.get("name") or {}
                            ).get("first_name")
                            if name:
                                contact_names.append(str(name))
                referral = (msg.get("referral") or {}).get("headline")
                out.append(
                    InboundMessage(
                        wa_message_id=msg.get("id"),
                        identity=str(identity),
                        type=mtype,
                        text=_extract_text(msg),
                        referral_headline=str(referral) if referral else None,
                        profile_name=str(profile_name) if profile_name else None,
                        conversation_id=(
                            str(msg["conversationId"])
                            if msg.get("conversationId")
                            else None
                        ),
                        media_id=str(media["id"]) if media.get("id") else None,
                        media_mime=media.get("mime_type"),
                        media_filename=media.get("filename"),
                        media_caption=media.get("caption"),
                        media_voice=bool(media.get("voice")),
                        location=(
                            msg.get("location") if mtype == "location" else None
                        ),
                        contact_names=contact_names,
                    )
                )
    return out


@router.get("/webhook")
async def verify(request: Request) -> PlainTextResponse:
    """Verificación de suscripción de Meta (hub.challenge)."""
    ctx: AppContext = request.app.state.ctx
    params = request.query_params
    mode = params.get("hub.mode")
    token = params.get("hub.verify_token")
    challenge = params.get("hub.challenge") or ""
    if mode == "subscribe" and token and token == ctx.settings.verify_token:
        return PlainTextResponse(challenge)
    logger.warning("verificación del webhook con token inválido")
    return PlainTextResponse("verify token inválido", status_code=403)


@router.post("/reset")
async def reset(request: Request) -> Any:
    """Reinicia la memoria local de una conversación (la llama el reset del CRM).

    Cuerpo: {conversationId} — el id de la conversación del CRM.
    Borra historial, carrito y la memoria de producto (last_options / last_term /
    last_ocr_term): sin esto el reinicio dejaba al agente ofreciendo el medicamento de la
    prueba anterior (visto en la línea de laboratorio, 2026-12-29).
    """
    ctx: AppContext = request.app.state.ctx
    api_key = request.headers.get("X-API-Key", "")
    if ctx.settings.crm_bot_api_key and api_key != ctx.settings.crm_bot_api_key:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"error": "bad_json"}, status_code=400)
    crm_id = str(payload.get("conversationId") or "").strip()
    if not crm_id:
        return JSONResponse({"error": "missing_conversationId"}, status_code=400)
    try:
        cuantas = await ctx.store.reset_conversation_por_crm(crm_id)
    except Exception as exc:  # noqa: BLE001 — el reset nunca debe tumbar el proceso
        logger.warning("reset %s: no se pudo limpiar la memoria local (%s)", crm_id, exc)
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=200)
    logger.info("reset pedido por el CRM para %s: %d conversación(es) locales", crm_id, cuantas)
    return JSONResponse({"ok": True, "reset": cuantas})


@router.post("/chat")
async def chat(request: Request) -> Any:
    """Endpoint del Laboratorio del CRM: procesa UN turno y devuelve la
    respuesta del agente SIN enviarla por WhatsApp.

    Cuerpo: {conversationId, text, waIdentity}
      - conversationId: conversación is_test del CRM (se resuelve el contexto
        por id, multi-tenant correcto).
      - text: mensaje del cliente simulado (una línea de la persona).
      - waIdentity: identidad sintética del contacto de prueba.

    Devuelve {replies: [...], handoff: reason|null} — el CRM persiste las
    respuestas y construye el transcript para el reporte.
    """
    ctx: AppContext = request.app.state.ctx
    api_key = request.headers.get("X-API-Key", "")
    if ctx.settings.crm_bot_api_key and api_key != ctx.settings.crm_bot_api_key:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"error": "body inválido"}, status_code=400)
    conversation_id = (payload or {}).get("conversationId")
    text = (payload or {}).get("text")
    wa_identity = (payload or {}).get("waIdentity")
    wa_message_id = (payload or {}).get("waMessageId")
    send = bool((payload or {}).get("send"))
    # En modo producción (send=true) la conversación se resuelve por identidad
    # (el webhook Evolution ya la creó en el CRM); conversationId es opcional.
    # text puede venir vacío si la imagen no tiene caption (OCR de receta).
    has_image = bool((payload or {}).get("imageBase64"))
    has_audio = bool((payload or {}).get("audioBase64"))
    if not wa_identity:
        return JSONResponse(
            {"error": "faltan waIdentity"}, status_code=400
        )
    if not text and not has_image and not has_audio:
        return JSONResponse(
            {"error": "faltan text, waIdentity"}, status_code=400
        )
    if not send and not conversation_id:
        return JSONResponse(
            {"error": "faltan conversationId, text, waIdentity"}, status_code=400
        )

    msg = InboundMessage(
        wa_message_id=wa_message_id,
        identity=wa_identity,
        type="text",
        text=str(text),
        conversation_id=conversation_id,
        image_base64=(payload or {}).get("imageBase64"),
        image_mime=(payload or {}).get("imageMime"),
        audio_base64=(payload or {}).get("audioBase64"),
        audio_mime=(payload or {}).get("audioMime"),
    )
    # Dedupe por wa_message_id: si el CRM reintenta /chat (timeout de 60s al
    # procesar recetas largas), no reprocesar el mismo mensaje ni reenviar la
    # respuesta dos veces.
    if wa_message_id:
        fresh = await ctx.store.mark_processed(wa_message_id)
        if not fresh:
            logger.info("dedup /chat: %s ya procesado — ignorado", wa_message_id)
            return JSONResponse({"replies": [], "dedup": True})
    outbox: list[str] = []
    if not send:
        # --- Laboratorio del CRM (send=false): turno INMEDIATO -------------
        # El runner espera las respuestas en el body, así que aquí no se puede
        # debouncear: procesa ya y devuelve `replies`.
        prev = ctx.lab_outbox
        ctx.lab_outbox = outbox
        try:
            await handle_flush(ctx, wa_identity, [msg])
        finally:
            ctx.lab_outbox = prev
    else:
        # --- Producción (send=true, webhook de Evolution): DEBOUNCE ---------
        # El CRM Evolution manda UN POST /chat POR MENSAJE, y este endpoint
        # llamaba a `handle_flush` directo, sin pasar por el coalescer. Una
        # ráfaga real de 3 mensajes abría 3 turnos completos y el cliente
        # recibía 3 respuestas que decían lo mismo con otras palabras.
        #
        # Medido en producción (provider 27, FULGRAM): el cliente mandó foto +
        # "Buenas tardes" + "Lo tiene disponible??" en 13 s y recibió 3
        # respuestas en 11 s, cada una respondiendo a un mensaje DISTINTO sin
        # saber de los otros.
        #
        # El coalescer YA sabe acumular y debouncear por identidad (lo usa el
        # webhook de Meta). Aquí se enruta por él: cada POST acumula su mensaje
        # y (re)inicia el timer; al vencer sale UN turno con la ráfaga entera.
        #
        # El CRM no espera esta respuesta (el agente envía por /api/bot/messages),
        # así que se devuelve 200 YA: el trabajo real lo hace el flush del timer.
        # Ojo: hay que ACUMULAR, no solo debouncear — si se descartara el
        # mensaje, el 2.º y el 3.º se perderían para siempre (cada POST ya cerró
        # con 200 y nadie los reenviaría).
        if ctx.coalescer is None:
            logger.error("coalescer no inicializado — turno inmediato por /chat")
            await handle_flush(ctx, wa_identity, [msg])
        else:
            ctx.coalescer.add(wa_identity, msg)
            # Señal de vida inmediata: el cliente no debe mirar un chat mudo
            # mientras corre el debounce. El webhook de Meta ya lo hacía; el
            # camino de Evolution no lo hacía en absoluto.
            tarea = asyncio.create_task(_early_typing(ctx, wa_identity))
            _bg_tasks.add(tarea)
            tarea.add_done_callback(_bg_tasks.discard)
    return JSONResponse({"replies": outbox})


@router.post("/webhook")
async def receive(request: Request) -> Any:
    """200 inmediato; todo el trabajo real corre en una tarea de fondo."""
    ctx: AppContext = request.app.state.ctx
    body = await request.body()
    signature = request.headers.get("x-hub-signature-256")
    if not verify_signature(body, signature, ctx.settings.meta_app_secret or None):
        logger.warning("firma inválida o ausente en el webhook — 401")
        return JSONResponse({"error": "firma inválida"}, status_code=401)

    task = asyncio.create_task(_process(ctx, body, signature))
    _bg_tasks.add(task)
    task.add_done_callback(_bg_tasks.discard)
    return {"status": "ok"}


async def _process(ctx: AppContext, body: bytes, signature: str | None) -> None:
    # 1) Relay primero: el CRM recibe el payload crudo pase lo que pase.
    try:
        await ctx.store.enqueue_relay(body, signature)
        ctx.relay_wake.set()
    except Exception:
        logger.exception("no pude encolar el relay — se pierde este payload")

    # 2) Parseo tolerante + dedup + coalesce.
    try:
        payload = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        logger.warning("payload del webhook no es JSON — solo relay")
        return
    if not isinstance(payload, dict):
        return
    if ctx.settings.capture_payloads:
        try:
            logger.info("CAPTURE_FULL %s", json.dumps(payload, ensure_ascii=False))
            capture_nontext(payload)
        except Exception:
            logger.exception("captura de payload falló — sigo")
    try:
        inbound = extract_inbound(payload)
    except Exception:
        logger.exception("parseo del payload falló — solo relay")
        return
    typing_identities: set[str] = set()
    for msg in inbound:
        if msg.wa_message_id:
            fresh = await ctx.store.mark_processed(msg.wa_message_id)
            if not fresh:
                logger.info("dedup: %s ya procesado — ignorado", msg.wa_message_id)
                continue
        if ctx.coalescer is None:
            logger.error("coalescer no inicializado — mensaje descartado")
            continue
        ctx.coalescer.add(msg.identity, msg)
        typing_identities.add(msg.identity)

    # "Escribiendo…" casi inmediato (antes de que cierre el coalesce): la señal
    # de vida no espera los segundos de recolección de ráfaga.
    for identity in typing_identities:
        task = asyncio.create_task(_early_typing(ctx, identity))
        _bg_tasks.add(task)
        task.add_done_callback(_bg_tasks.discard)


async def _early_typing(ctx: AppContext, identity: str) -> None:
    """Marca leído + "escribiendo…" ~medio segundo tras recibir el mensaje.

    Best-effort absoluto. Solo cuando ya conocemos la conversación del CRM
    (primer contacto: lo cubre el typing del turno) y pasando la allowlist —
    a quien el bot no va a responder, tampoco le miente con un "escribiendo".
    El CRM además lo omite si la IA está pausada (handoff).
    """
    try:
        await asyncio.sleep(ctx.settings.typing_delay_seconds)
        allowed = ctx.settings.allowed_identities
        if allowed and canonical_identity(identity) not in allowed:
            return
        conv = await ctx.store.get_or_create_conversation(identity)
        if not conv.crm_conversation_id:
            return
        # Conversación ya cerrada por falta de rumbo: no va a haber respuesta,
        # así que un "escribiendo…" sería justo la mentira que este gate evita.
        if conv.stalled_at is not None:
            return
        await ctx.crm.post_typing(str(conv.crm_conversation_id))
    except Exception as exc:
        logger.debug("typing temprano de %s falló (%s) — sigo", identity, exc)


# ------------------------------------------------------------- analytics ---
# Fase 1: dashboard de medicamentos más buscados. Endpoint protegido por
# X-API-Key (misma que el webhook). Filtros: providerId (obligatorio),
# desde/hasta (ISO), top N (default 20).


def _provider_mismatch(ctx: AppContext, provider_id: str) -> bool:
    """F-1 (SECURITY-ACTOR-POLICIES §6, ADR-0008): en instancia mono-tenant el
    `provider_id` del query DEBE coincidir con el de la instancia; la X-API-Key es un
    secreto GLOBAL compartido, así que sin este binding cualquiera que la posea leería
    analytics de cualquier farmacia cambiando el query (IDOR / tenant-crossing).

    Cuando `settings.provider_id` está vacío (p. ej. tests/dev sin tenant fijado) no se
    aplica el binding — el comportamiento no cambia respecto al AS-IS.
    """
    fijado = (ctx.settings.provider_id or "").strip()
    return bool(fijado) and provider_id != fijado

@router.get("/analytics/top-meds")
async def analytics_top_meds(
    request: Request,
    provider_id: str = "",
    desde: str = "",
    hasta: str = "",
    q: str = "",
    page: int = 1,
    limit: int = 20,
) -> JSONResponse:
    ctx: AppContext = request.app.state.ctx
    api_key = request.headers.get("X-API-Key", "")
    if ctx.settings.crm_bot_api_key and api_key != ctx.settings.crm_bot_api_key:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    if not provider_id:
        return JSONResponse({"error": "provider_id requerido"}, status_code=400)
    if _provider_mismatch(ctx, provider_id):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    try:
        data = await ctx.store.top_med_queries(
            provider_id=provider_id,
            desde=desde or None,
            hasta=hasta or None,
            q=q or None,
            limit=max(1, min(limit, 100)),
            offset=max(0, (max(1, page) - 1) * max(1, min(limit, 100))),
        )
        summary = await ctx.store.top_med_summary(
            provider_id=provider_id,
            desde=desde or None,
            hasta=hasta or None,
            q=q or None,
        )
        return JSONResponse({"provider_id": provider_id, **data, "summary": summary})
    except Exception as exc:
        logger.exception("analytics_top_meds: error")
        return JSONResponse({"error": str(exc)}, status_code=500)


# ---------------------------------------------------- pacientes crónicos ---
# Fase 2: lista de pacientes con condición crónica detectada (clasificación
# automática por consultas repetidas de medicamentos crónicos). El CONSENT
# se gestiona en la Fase 3; aquí solo se expone el estado.

@router.get("/analytics/chronic-patients")
async def analytics_chronic_patients(
    request: Request,
    provider_id: str = "",
    consentidos: str = "",
    condicion: str = "",
    wa_identitys: str = "",
    page: int = 1,
    limit: int = 20,
) -> JSONResponse:
    ctx: AppContext = request.app.state.ctx
    api_key = request.headers.get("X-API-Key", "")
    if ctx.settings.crm_bot_api_key and api_key != ctx.settings.crm_bot_api_key:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    if not provider_id:
        return JSONResponse({"error": "provider_id requerido"}, status_code=400)
    if _provider_mismatch(ctx, provider_id):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    try:
        # wa_identitys llega como lista separada por comas (el CRM filtra por
        # nombre/teléfono desde su tabla contact y pasa las identidades).
        ids = [x.strip() for x in wa_identitys.split(",") if x.strip()] if wa_identitys else None
        result = await ctx.store.chronic_patients(
            provider_id=provider_id,
            solo_consentidos=consentidos.lower() in ("1", "true", "si", "sí"),
            condicion=condicion or None,
            wa_identitys=ids,
            page=max(1, page),
            limit=max(1, min(limit, 100)),
        )
        return JSONResponse({"provider_id": provider_id, **result})
    except Exception as exc:
        logger.exception("analytics_chronic_patients: error")
        return JSONResponse({"error": str(exc)}, status_code=500)
