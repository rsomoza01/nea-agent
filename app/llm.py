"""Capa LLM: OpenAI chat.completions con tool-calling y extracción tolerante.

Gotchas del brief que se honran aquí:
- `content` vacío con tool_calls es NORMAL (turno solo-herramientas).
- Respuesta vacía de verdad (sin content ni tool_calls) o excepción → reintento
  con backoff (2 reintentos). Agotado → `LlmExhausted` y el turno degrada en
  silencio + handoff error (Constitución IV).
- Los `arguments` de las tools pueden venir malformados: JSON inválido → {}.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from dataclasses import dataclass, field
from typing import Any, Protocol

from openai import AsyncOpenAI

logger = logging.getLogger("nea.llm")


class LlmExhausted(Exception):
    """El LLM falló todos los reintentos — el turno debe degradar en silencio."""


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]


@dataclass
class LlmReply:
    content: str | None
    tool_calls: list[ToolCall] = field(default_factory=list)

class Llm(Protocol):
    async def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
    ) -> LlmReply: ...

    async def transcribe(
        self, data: bytes, mime: str, filename: str = "audio.ogg"
    ) -> str: ...

    async def ocr_image(self, data: bytes, mime: str = "image/jpeg") -> str: ...


def _max_tokens_salida() -> int:
    """Tope de tokens de la respuesta (una lista de 8 productos ronda los 700)."""
    try:
        n = int(os.environ.get("NEA_MAX_TOKENS", "1400"))
    except ValueError:
        n = 1400
    return n if n >= 256 else 1400


class OpenAiLlm:
    RETRIES = 2  # además del intento inicial

    def __init__(
        self,
        api_key: str,
        model: str,
        transcribe_model: str = "whisper-1",
        base_url: str | None = None,
        transcribe_api_key: str | None = None,
        transcribe_base_url: str | None = None,
        vision_model: str | None = None,
        vision_api_key: str | None = None,
        vision_base_url: str | None = None,
        reasoning_effort: str | None = None,
        provider_sort: str | None = None,
    ) -> None:
        # base_url ≠ None → proveedor OpenAI-compatible (p. ej. OpenRouter,
        # para el bench de modelos del 002). La transcripción de audio es una
        # API de OpenAI — con OpenRouter degrada honesta (403, no existe
        # /audio/transcriptions). Si se pasa transcribe_api_key/base_url, se
        # usa un cliente SEPARADO (p. ej. Groq, gratis y compatible).
        self._client = AsyncOpenAI(api_key=api_key, base_url=base_url)
        self._model = model
        self._transcribe_model = transcribe_model
        self._reasoning_effort = (reasoning_effort or "").strip()
        self._provider_sort = (provider_sort or "").strip()
        self._extras_ok = bool(self._reasoning_effort or self._provider_sort)
        if transcribe_api_key:
            self._transcribe_client = AsyncOpenAI(
                api_key=transcribe_api_key,
                base_url=transcribe_base_url or "https://api.openai.com/v1",
            )
        else:
            self._transcribe_client = self._client
        # VISIÓN (OCR de fotos) puede vivir en OTRO proveedor que el chat: el modelo del
        # chat puede no ver imágenes (DeepSeek v4.1 Flash). Sin configurar, se comporta
        # como antes (mismo cliente y modelo).
        self._vision_model = vision_model or model
        if vision_api_key:
            self._vision_client = AsyncOpenAI(
                api_key=vision_api_key,
                base_url=vision_base_url or "https://api.openai.com/v1",
            )
        else:
            self._vision_client = self._client
        # Contadores de uso (para el bench de costos del 002): tokens reales
        # reportados por el proveedor, acumulados por instancia.
        self.usage = {"prompt": 0, "cached": 0, "completion": 0, "llamadas": 0}

    async def transcribe(
        self, data: bytes, mime: str, filename: str = "audio.ogg"
    ) -> str:
        """Audio → texto (API de transcripción). Vacío/fallo → LlmExhausted."""
        last_error: Exception | None = None
        content_type = (mime or "audio/ogg").split(";")[0].strip()
        for attempt in range(2):
            try:
                resp = await self._transcribe_client.audio.transcriptions.create(
                    model=self._transcribe_model,
                    file=(filename, data, content_type),
                    language="es",
                )
                text = (getattr(resp, "text", None) or "").strip()
                if text:
                    return text
                last_error = ValueError("transcripción vacía")
                logger.warning("transcribe: texto vacío, intento %d", attempt + 1)
            except Exception as exc:
                last_error = exc
                logger.warning("transcribe: fallo en intento %d: %s", attempt + 1, exc)
            if attempt == 0:
                await asyncio.sleep(1.0)
        raise LlmExhausted(str(last_error))

    # Marcas del VOCABULARIO DEL PROMPT de OCR: no describen un envase real, sino
    # la tarea pedida. Si el texto las repite, es una paráfrasis de la instrucción.
    _MARCAS_PROMPT_OCR = (
        "nombre del medicamento",
        "principio activo",
        "visible",
        "texto legible",
        "extrae solo",
        "devuelve:",
        "responde en texto plano",
        "si es una receta",
        "no inventes",
        "concentración especificada",
        "presentación visible",
    )

    # Señales de que el texto SÍ viene de un envase/receta real: una dosis con
    # unidad, un código de barras/registro, o un porcentaje. Si aparecen, NO es
    # una paráfrasis del prompt aunque repita alguna marca (una caja puede decir
    # "principio activo: X" y "presentación: 10 tabletas").
    _SENALES_MEDICAMENTO_OCR = (
        r"\d+(?:[.,]\d+)?\s*(?:mg|ml|mcg|g|ui|%)",  # dosis con unidad
        r"\bx\s*\d+\b",                             # presentación "X 30"
        r"\b\d{6,}\b",                              # código de barras / registro
        r"\b\d+\s*(?:tab|cap|caps|comp|ovul|óvul|amp|sobre|gotas)\b",
    )

    @classmethod
    def _parece_prompt_ocr(cls, text: str) -> bool:
        """True si el texto es una PARÁFRASIS del prompt de OCR, no de la imagen.

        Comparar frases literales no basta: el modelo reformula y se cuela. Caso
        real (provider 19, caja de ácido hialurónico):

            prompt   : "Devuelve: nombre del medicamento, principio activo y
                        concentración (mg/ml), y presentación si se ve."
            respuesta: "nombre del medicamento deraciv principio activo visible
                        concentración visible presentación visible"

        Se detecta por forma: >=2 marcas del vocabulario del prompt y NINGUNA
        señal de medicamento real (dosis con unidad, "X 30", código de barras).
        """
        if not text:
            return False
        import re as _re

        t = text.lower()
        marcas = sum(1 for m in cls._MARCAS_PROMPT_OCR if m in t)
        if marcas < 2:
            return False
        # Si trae señales reales de envase, se respeta (una caja puede mencionar
        # "principio activo" y aun así traer dosis/presentación).
        if any(_re.search(p, t) for p in cls._SENALES_MEDICAMENTO_OCR):
            return False
        return True

    PROMPT_DUDOSA = (
        "Mira la imagen: es una receta médica o la foto de un medicamento. Responde SOLO "
        "una palabra.\n"
        "LEGIBLE: puedes leer con seguridad el nombre de cada medicamento y su dosis.\n"
        "DUDOSA: hay letra escrita a mano, tachaduras, abreviaturas o mala calidad que "
        "hacen que algún nombre o dosis pueda leerse de otra manera.\n"
        "Si UNA sola palabra o dosis te deja en duda, responde DUDOSA.\n"
        "Responde únicamente LEGIBLE o DUDOSA."
    )

    PROMPT_MANUSCRITA = (
        "Mira la imagen y responde SOLO una palabra.\n"
        "MANUSCRITA: lo importante está escrito a mano por una persona — trazos de "
        "bolígrafo o lápiz, letra irregular, tinta. Típico de una receta en papel.\n"
        "IMPRESA: el texto es de imprenta o etiqueta de fábrica — caja, blíster o frasco "
        "de un medicamento, letras alineadas y uniformes, o una receta de computadora.\n"
        "Responde únicamente MANUSCRITA o IMPRESA."
    )

    async def _clasifica(self, data: bytes, mime: str, prompt: str) -> str:
        """Una palabra del modelo sobre la imagen ('' si falla)."""
        from app.media import MAX_IMAGE_BYTES  # import tardío, evita ciclo

        if len(data) > MAX_IMAGE_BYTES:
            return ""
        import base64

        uri = f"data:{mime};base64,{base64.b64encode(data).decode()}"
        try:
            resp = await self._vision_client.chat.completions.create(
                model=self._vision_model,
                temperature=0.0,
                # TOPE DE SALIDA OBLIGATORIO. OpenRouter pre-autoriza el coste del máximo de
                # tokens: sin `max_tokens` la petición con imagen se rechaza con 402 Payment
                # Required aunque la cuenta tenga saldo (medido 2026-12-22 con la foto de las
                # cuatro cajas: sin tope → 402; con `max_tokens=400` → lectura correcta). Sin
                # OCR el turno se queda CIEGO y el modelo inventa medicamentos.
                max_tokens=600,
                messages=[
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": prompt},
                            {"type": "image_url", "image_url": {"url": uri}},
                        ],
                    }
                ],
            )
            choices = getattr(resp, "choices", None) or []
            msg = getattr(choices[0], "message", None) if choices else None
            content = getattr(msg, "content", None) or ""
            if isinstance(content, list):
                content = " ".join(
                    p.get("text", "") for p in content if isinstance(p, dict)
                )
            return str(content).strip().upper()
        except Exception as exc:  # noqa: BLE001
            logger.warning("clasificación de imagen: fallo (%s)", exc)
            return ""

    async def lectura_dudosa(self, data: bytes, mime: str = "image/jpeg") -> bool:
        """¿La receta NO se puede leer con seguridad? Ante el fallo, DUDOSA (conservador)."""
        texto = await self._clasifica(data, mime, self.PROMPT_DUDOSA)
        logger.info("lectura_dudosa: el modelo dijo %r", texto[:40])
        if not texto:
            return True  # no se pudo comprobar → no se arriesga
        return "DUDOSA" in texto

    async def es_manuscrita(self, data: bytes, mime: str = "image/jpeg") -> bool:
        """¿El texto está escrito a mano? Solo elige el TEXTO del mensaje, no la puerta."""
        texto = await self._clasifica(data, mime, self.PROMPT_MANUSCRITA)
        logger.info("es_manuscrita: el modelo dijo %r", texto[:40])
        return "MANUSCRITA" in texto and "IMPRESA" not in texto

    async def ocr_image(
        self, data: bytes, mime: str = "image/jpeg", prompt: str | None = None
    ) -> str:
        """Extrae el texto de una imagen (medicamento/receta) con visión.

        `prompt` permite un SEGUNDO intento ENFOCADO cuando la primera lectura se dejó el
        nombre del medicamento (ver `media.py`): en vez de "extrae el texto", se le pide
        exactamente el nombre y la dosis.
        

        Usa el mismo modelo del chat (gpt-4o-mini tiene visión). Devuelve el
        texto extraído; vacío/fallo → LlmExhausted (media lo degrada honesto).
        """
        from app.media import MAX_IMAGE_BYTES  # import tardío, evita ciclo

        if len(data) > MAX_IMAGE_BYTES:
            raise LlmExhausted("imagen demasiado pesada para OCR")
        import base64

        uri = f"data:{mime};base64,{base64.b64encode(data).decode()}"
        last_error: Exception | None = None
        for attempt in range(2):
            try:
                resp = await self._vision_client.chat.completions.create(
                    model=self._vision_model,
                    # TOPE DE SALIDA: sin él OpenRouter responde 402 (pre-autoriza el máximo) y
                    # el OCR queda vacío → el agente contesta a una foto que no ha leído.
                    max_tokens=700,
                    # DETERMINISMO EN EL OCR. Sin fijar la temperatura el proveedor usa su
                    # valor por defecto (~1.0) y la MISMA foto devuelve lecturas distintas:
                    # medido con la caja de FEXOFENADINA CLORHIDRATO CALOX, dos pasadas
                    # dieron 'FEXOFENADINA CLORHIDRATO' y una tercera inventó
                    # 'LIMOLAX LIMONADA PURGANTE' (un producto que existe en el catálogo
                    # pero no está en la foto). Un OCR que varía convierte cualquier
                    # revisión en una lotería.
                    temperature=0.0,
                    messages=[
                        {
                            "role": "user",
                            "content": [
                                {
                                    "type": "text",
                                    "text": prompt if prompt else (
                                        "Extrae el texto legible de esta imagen, en "
                                        "texto plano.\n"
                                        "Si la imagen es de un MEDICAMENTO (caja, "
                                        "envase, blíster) o de una RECETA, extrae el "
                                        "nombre del medicamento, el principio activo "
                                        "y la concentración (mg/ml), y la "
                                        "presentación si se ve. Si la imagen trae "
                                        "VARIOS medicamentos (una receta con varios "
                                        "renglones, o varias cajas en la misma foto), "
                                        "escribe CADA medicamento en su PROPIA línea, "
                                        "con su concentración; nunca los juntes en una "
                                        "sola frase ni los numeres. "
                                        "Si la foto es de UNA caja, escribe UNA sola "
                                        "línea con el nombre comercial y, si se ve, "
                                        "el principio activo en esa MISMA línea. "
                                        "NO escribas como medicamentos aparte la "
                                        "composición ni el contenido del envase "
                                        "(\"vitaminas B1+B6+B12\", \"con lidocaína\", "
                                        "\"solución inyectable vía intramuscular\", "
                                        "\"contenido neto 3 ampollas\", "
                                        "\"comprimidos recubiertos\", \"compresas con "
                                        "alcohol\"): describen la fórmula, no son otro "
                                        "producto. "
                                        "Aunque el texto esté manuscrito, borroso o "
                                        "a medias, escribe lo que alcances a leer: "
                                        "NUNCA respondas NO_APLICA si ves un envase "
                                        "de medicamento, una receta, un papel con "
                                        "nombres de fármacos o una caja de farmacia.\n"
                                        "Responde NO_APLICA SOLO si la imagen no "
                                        "tiene nada que ver con medicamentos (un "
                                        "comprobante de pago, una factura, un "
                                        "utensilio de cocina, ropa, comida...).\n"
                                        "No inventes nada que no esté en la imagen."
                                    ),
                                },
                                {"type": "image_url", "image_url": {"url": uri}},
                            ],
                        }
                    ],
                )
                choices = getattr(resp, "choices", None) or []
                msg = getattr(choices[0], "message", None) if choices else None
                content = getattr(msg, "content", None) or ""
                if isinstance(content, list):
                    content = " ".join(p.get("text", "") for p in content if isinstance(p, dict))
                text = str(content).strip()
                # Blindaje anti-prompt: a veces el modelo responde describiendo la
                # TAREA en vez de leer la imagen (imagen ilegible, o el modelo se
                # confunde y parafrasea la instrucción). Descartamos y reintentamos;
                # si vuelve a fallar, OCR vacío → media degrada con honestidad.
                #
                # PITFALL (bug real, provider 19): comparar frases LITERALES del
                # prompt no basta, porque el modelo PARAFRASEA. Caso observado:
                #   prompt   : "Devuelve: nombre del medicamento, principio activo
                #               y concentración (mg/ml), y presentación si se ve."
                #   respuesta: "nombre del medicamento deraciv principio activo
                #               visible concentración visible presentación visible"
                # Ninguna frase literal coincide, así que la paráfrasis se colaba
                # como si fuera texto de la imagen: el agente consultaba el catálogo
                # con "nombre del medicamento deraciv principio activo visible..."
                # y devolvía productos que nada tenían que ver con la foto.
                #
                # Se detecta por FORMA: el texto repite >=2 marcas del vocabulario
                # del prompt (no de un envase) y NO contiene señales reales de
                # medicamento (dosis con unidad, número de registro, un nombre de
                # fármaco con mayúsculas/números).
                if text and self._parece_prompt_ocr(text):
                    last_error = ValueError("OCR devolvió el prompt (imagen no procesada)")
                    logger.warning("ocr_image: respuesta es el prompt (intento %d)", attempt + 1)
                    text = ""
                if text:
                    return text
                last_error = last_error or ValueError("OCR vacío")
                logger.warning("ocr_image: texto vacío, intento %d", attempt + 1)
            except Exception as exc:
                last_error = exc
                logger.warning("ocr_image: fallo en intento %d: %s", attempt + 1, exc)
            if attempt == 0:
                await asyncio.sleep(1.0)
        raise LlmExhausted(str(last_error))

    def _extras(self) -> dict[str, Any]:
        """Parámetros opcionales fuera del contrato OpenAI; vacíos = no enviar."""
        if not self._extras_ok:
            return {}
        extra: dict[str, Any] = {}
        if self._reasoning_effort:
            extra["reasoning"] = {"effort": self._reasoning_effort}
        if self._provider_sort:
            extra["provider"] = {"sort": self._provider_sort}
        return extra

    def _quiza_por_los_extras(self, exc: Exception) -> None:
        """Desactiva los hints si el proveedor los rechaza; nunca sacrifica respuesta."""
        if not self._extras_ok:
            return
        message = str(exc).lower()
        if "reasoning" in message or "provider" in message:
            self._extras_ok = False
            logger.warning(
                "llm: el proveedor rechazó los ajustes opcionales; se desactivan "
                "para este proceso y se reintenta sin ellos"
            )

    async def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
    ) -> LlmReply:
        last_error: Exception | None = None
        for attempt in range(self.RETRIES + 1):
            try:
                kwargs: dict[str, Any] = {}
                if tools:
                    kwargs["tools"] = tools
                    kwargs["tool_choice"] = "auto"
                extra = self._extras()
                if extra:
                    kwargs["extra_body"] = extra
                resp = await self._client.chat.completions.create(
                    model=self._model,
                    messages=messages,
                    # SIN ESTO LA LISTA SE CORTA A MEDIA LÍNEA DE PRECIO. El default del
                    # proveedor (~512 tokens) se agota justo cuando la respuesta lleva ocho
                    # productos: el cliente recibía «💊 7. CEFADROXILO 500MG X10TAB … $4,7» y
                    # ahí se acababa (provider 36, 2026-12-16 16:46).
                    max_tokens=_max_tokens_salida(),
                    **kwargs
                )
                u = getattr(resp, "usage", None)
                if u is not None:
                    det = getattr(u, "prompt_tokens_details", None)
                    self.usage["llamadas"] += 1
                    self.usage["prompt"] += getattr(u, "prompt_tokens", 0) or 0
                    self.usage["completion"] += getattr(u, "completion_tokens", 0) or 0
                    self.usage["cached"] += getattr(det, "cached_tokens", 0) or 0
                reply = self._parse(resp)
                # Observabilidad (Langfuse): registrar la generación en la traza
                # activa del turno. No-op si Langfuse está desactivado.
                self._record_generation(messages, reply, u)
                if reply.content or reply.tool_calls:
                    return reply
                last_error = ValueError("respuesta vacía del LLM (sin content ni tools)")
                logger.warning("llm: respuesta vacía, intento %d", attempt + 1)
            except Exception as exc:  # red, API, parseo — todo reintenta
                last_error = exc
                self._quiza_por_los_extras(exc)
                logger.warning("llm: fallo en intento %d: %s", attempt + 1, exc)
            if attempt < self.RETRIES:
                await asyncio.sleep(2**attempt)  # 1 s, 2 s
        raise LlmExhausted(str(last_error))

    def _record_generation(
        self, messages: list[dict[str, Any]], reply: LlmReply, usage: Any
    ) -> None:
        """Registra la generación en la traza Langfuse activa (no-op si no hay)."""
        try:
            from app.observability import current_trace

            trace = current_trace()
            if trace is None:
                return
            gen = trace.generation(
                name="llm.complete",
                model=self._model,
                input=messages,
                output={
                    "content": reply.content,
                    "tool_calls": [
                        {"name": tc.name, "arguments": tc.arguments}
                        for tc in reply.tool_calls
                    ],
                },
            )
            if usage is not None:
                gen.end(
                    usage={
                        "input": getattr(usage, "prompt_tokens", 0) or 0,
                        "output": getattr(usage, "completion_tokens", 0) or 0,
                        "total": getattr(usage, "total_tokens", 0) or 0,
                    }
                )
            else:
                gen.end()
        except Exception as exc:  # observabilidad jamás rompe el turno
            logger.debug("record_generation falló (%s)", exc)

    @staticmethod
    def _parse(resp: Any) -> LlmReply:
        """Extracción tolerante: nunca truena por formato inesperado."""
        choices = getattr(resp, "choices", None) or []
        if not choices:
            return LlmReply(content=None)
        message = getattr(choices[0], "message", None)
        if message is None:
            return LlmReply(content=None)
        content = getattr(message, "content", None)
        if isinstance(content, str):
            content = content.strip() or None
        else:
            content = None
        tool_calls: list[ToolCall] = []
        for tc in getattr(message, "tool_calls", None) or []:
            fn = getattr(tc, "function", None)
            name = getattr(fn, "name", None)
            if not name:
                continue
            raw_args = getattr(fn, "arguments", None) or "{}"
            args = _parse_tool_arguments(name, raw_args)
            tool_calls.append(
                ToolCall(id=getattr(tc, "id", "") or "", name=name, arguments=args)
            )
        return LlmReply(content=content, tool_calls=tool_calls)


def _parse_tool_arguments(name: str, raw: str) -> dict[str, Any]:
    """Parsea los `arguments` de una tool-call de forma tolerante.

    El LLM a veces devuelve JSON inválido (comillas rotas, texto alrededor,
    llaves duplicadas). Intentamos extraer el primer objeto JSON válido;
    si no se puede, volvemos a `{}` (con aviso, no silencioso).
    """
    if not raw or not isinstance(raw, str):
        return {}
    s = raw.strip()
    # Caso común: el JSON puro parsea directo.
    try:
        obj = json.loads(s)
        if isinstance(obj, dict):
            return obj
    except (TypeError, ValueError):
        pass
    # Tolera: texto antes/después del JSON, o JSON con comillas simples.
    start = s.find("{")
    end = s.rfind("}")
    if start != -1 and end != -1 and end > start:
        try:
            obj = json.loads(s[start : end + 1])
            if isinstance(obj, dict):
                return obj
        except (TypeError, ValueError):
            pass
        # comillas simples → convertir a dobles y reintentar
        try:
            candidate = s[start : end + 1].replace("'", '"')
            obj = json.loads(candidate)
            if isinstance(obj, dict):
                return obj
        except (TypeError, ValueError):
            pass
    logger.warning("llm: arguments malformados en %s — uso {}", name)
    return {}
