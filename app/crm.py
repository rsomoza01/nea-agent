"""Cliente httpx del API de servicio del CRM (bot gateway de vocero-crm).

Endpoints:
  GET  /api/bot/profile                               → agent profile + KB (404 = sin perfil)
  GET  /api/bot/context?waIdentity=...
  POST /api/bot/messages   {conversationId, text}   → 409 ai_paused|window_closed
  PUT  /api/bot/ficha      {conversationId, ficha}
  POST /api/bot/handoff    {conversationId, reason}
  GET  /api/bot/availability?limit=&perDay=&days=   → huecos repartidos por día
  POST /api/bot/bookings   {conversationId, startUtc} → 409 slot_taken + slots frescos
  PATCH /api/bot/bookings  {conversationId, startUtc} → mueve la próxima cita
  GET  /api/bot/media/{mediaId}                       → binario + content-type
  POST /api/bot/reset      {conversationId}           → reinicio de pruebas (002)
  GET  /api/bot/products?q=&providerId=              → catálogo de medicamentos (farma)
  GET  /api/bot/providers?providerId=                → info de la farmacia (farma)
"""
from __future__ import annotations

import logging
from typing import Any

import httpx

logger = logging.getLogger("nea.crm")


class CrmError(Exception):
    """Fallo de PROVEEDOR hablando con el CRM (red, 5xx, status inesperado).

    Taxonomía (Paso 10, punto 7): distinguir **fallo de proveedor** de **no
    encontrado** (los métodos devuelven `None` en 404, no lanzan) y de **no
    autorizado** (`CrmUnauthorized`). El 409 tipado es `CrmConflict`.
    """


class CrmUnauthorized(CrmError):
    """401/403 del CRM: credencial inválida o sin permiso. NO es fallo de red
    ni "no encontrado"; no se reintenta a ciegas. Subclase de `CrmError` para no
    romper los `except CrmError` existentes (retrocompatible)."""

    def __init__(self, status_code: int) -> None:
        super().__init__(f"CRM rechazó la credencial ({status_code})")
        self.status_code = status_code


class CrmConflict(CrmError):
    """409 tipado del CRM: ai_paused | window_closed | slot_taken."""

    def __init__(self, code: str, payload: dict[str, Any] | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.payload = payload or {}


class SlotTaken(CrmConflict):
    """El slot se ocupó entre oferta y confirmación; trae alternativas frescas."""

    def __init__(self, payload: dict[str, Any] | None = None) -> None:
        super().__init__("slot_taken", payload)
        self.slots: list[dict[str, Any]] = list((payload or {}).get("slots") or [])


def _payload(response: httpx.Response) -> dict[str, Any]:
    try:
        data = response.json()
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _conflict_code(response: httpx.Response) -> str:
    """Código tipado de un 409.

    El CRM anida `{"error": {"code": ...}}`; la forma plana `{"code": ...}`
    solo vivía en los mocks, así que en producción TODO 409 se leía como
    "conflict" genérico y el camino de `slot_taken` (re-ofrecer alternativas
    frescas) nunca se activaba. Se toleran las dos formas.
    """
    payload = _payload(response)
    nested = payload.get("error")
    if isinstance(nested, dict) and nested.get("code"):
        return str(nested["code"])
    return str(payload.get("code") or "conflict")


def _booking_conflict(response: httpx.Response) -> CrmConflict:
    """409 de agenda: `slot_taken` viene con alternativas frescas adjuntas."""
    payload = _payload(response)
    code = _conflict_code(response)
    if code == "slot_taken":
        return SlotTaken(payload)
    return CrmConflict(code, payload)


# Catálogo cerrado del CRM para handoff.reason (006). El LLM escribe motivos
# libres ("pidió humano", "duda técnica") — aquí se normalizan SIEMPRE:
# certificación 002 cazó en vivo que un reason fuera de catálogo era 422 y el
# handoff se perdía con la IA aún activa.
HANDOFF_REASONS = frozenset(
    {"cliente", "modelo", "error", "ventana", "hostilidad", "medicamento_no_disponible"}
)


def canonical_handoff_reason(reason: str | None) -> str:
    r = (reason or "").strip().lower()
    if r in HANDOFF_REASONS:
        return r
    # Derivación clínica (Paso 8, UC-08): el propietario decidió NO añadir `clinico`
    # al catálogo del CRM todavía (sería cambio de contrato; un reason fuera de
    # catálogo da 422 y pierde el handoff — cert. 002). Se mapea al bucket seguro
    # existente `cliente` (el cliente necesita a un humano). La CATEGORÍA clínica no
    # se envía al CRM: vive solo en el estado/auditoría interno de NEA.
    if "clinic" in r or "clínic" in r:
        return "cliente"
    if "hostil" in r or "groser" in r or "insult" in r:
        return "hostilidad"
    if any(k in r for k in ("humano", "persona", "pidi", "lead_request", "hablar")):
        return "cliente"
    if "error" in r:
        return "error"
    return "modelo"


class CrmClient:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        timeout: float = 15.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._http = client or httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            headers={"X-API-Key": api_key},
            timeout=timeout,
        )

    async def _request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        try:
            resp = await self._http.request(method, url, **kwargs)
        except httpx.HTTPError as exc:
            raise CrmError(f"error de red hacia el CRM: {exc}") from exc
        # 401/403 se tipan aquí (punto 7): no autorizado ≠ fallo de proveedor ≠
        # 404 "no encontrado". Centralizado para todos los endpoints; como
        # CrmUnauthorized es CrmError, los `except CrmError` siguen capturándolo.
        if resp.status_code in (401, 403):
            raise CrmUnauthorized(resp.status_code)
        return resp

    async def get_context(
        self, wa_identity: str, conversation_id: str | None = None
    ) -> dict[str, Any] | None:
        """Contexto conversacional; None si el CRM aún no conoce la identidad (404).

        Si se pasa `conversation_id` (multi-tenant), se resuelve el contexto de
        ESA conversación (org correcta) en vez de por identidad, que es ambigua
        cuando el mismo número existe en varias farmacias.
        """
        params: dict[str, str] = {}
        if conversation_id:
            params["conversationId"] = conversation_id
        else:
            params["waIdentity"] = wa_identity
        resp = await self._request("GET", "/api/bot/context", params=params)
        if resp.status_code == 404:
            return None
        if resp.status_code != 200:
            raise CrmError(f"context devolvió {resp.status_code}")
        data: dict[str, Any] = resp.json()
        return data

    async def get_profile(self, conversation_id: str | None = None) -> dict[str, Any] | None:
        """Agent profile + knowledge base del negocio; None si el CRM no lo
        expone todavía (404) — el bot cae al brief local (app/profile.py).

        MULTI-TENANT: si se pasa `conversation_id`, se resuelve el perfil de la
        ORGANIZACIÓN de esa conversación (cada farmacia tiene su propio saludo,
        tono e instrucciones). Sin él cae a la org global (legacy). El saludo de
        la farmacia correcta NO debe cruzar a otras.
        """
        params: dict[str, str] = {}
        if conversation_id:
            params["conversationId"] = conversation_id
        resp = await self._request(
            "GET", "/api/bot/profile", params=params or None
        )
        if resp.status_code == 404:
            return None
        if resp.status_code != 200:
            raise CrmError(f"profile devolvió {resp.status_code}")
        data: dict[str, Any] = resp.json()
        return data

    async def send_message(self, conversation_id: str, text: str) -> dict[str, Any]:
        resp = await self._request(
            "POST",
            "/api/bot/messages",
            json={"conversationId": conversation_id, "text": text},
        )
        if resp.status_code == 409:
            raise CrmConflict(_conflict_code(resp))
        if resp.status_code != 200:
            raise CrmError(f"messages devolvió {resp.status_code}")
        data: dict[str, Any] = resp.json()
        return data

    async def put_ficha(
        self, conversation_id: str, ficha: dict[str, Any]
    ) -> dict[str, Any]:
        resp = await self._request(
            "PUT",
            "/api/bot/ficha",
            json={"conversationId": conversation_id, "ficha": ficha},
        )
        if resp.status_code != 200:
            raise CrmError(f"ficha devolvió {resp.status_code}")
        data: dict[str, Any] = resp.json()
        return data

    async def post_handoff(self, conversation_id: str, reason: str | None = None) -> None:
        resp = await self._request(
            "POST",
            "/api/bot/handoff",
            json={
                "conversationId": conversation_id,
                "reason": canonical_handoff_reason(reason),
            },
        )
        if resp.status_code != 200:
            raise CrmError(f"handoff devolvió {resp.status_code}")

    async def get_availability(
        self,
        limit: int = 6,
        per_day: int | None = None,
        days: int | None = None,
    ) -> list[dict[str, Any]]:
        """Huecos libres. Con `per_day` el CRM los reparte entre días distintos
        (si no, los primeros N se los come el día de hoy) y los devuelve con el
        día desambiguado en `dayLabel`."""
        params: dict[str, Any] = {"limit": limit}
        if per_day:
            params["perDay"] = per_day
        if days:
            params["days"] = days
        resp = await self._request("GET", "/api/bot/availability", params=params)
        if resp.status_code != 200:
            raise CrmError(f"availability devolvió {resp.status_code}")
        slots = resp.json().get("slots") or []
        return list(slots)

    async def create_booking(
        self, conversation_id: str, start_utc: str
    ) -> dict[str, Any]:
        resp = await self._request(
            "POST",
            "/api/bot/bookings",
            json={"conversationId": conversation_id, "startUtc": start_utc},
        )
        if resp.status_code == 409:
            raise _booking_conflict(resp)
        # El CRM real responde 201 Created (REST); los mocks viejos daban 200.
        if resp.status_code not in (200, 201):
            raise CrmError(f"bookings devolvió {resp.status_code}")
        data: dict[str, Any] = resp.json()
        return data

    async def reschedule_booking(
        self, conversation_id: str, start_utc: str
    ) -> dict[str, Any]:
        """Mueve la PRÓXIMA cita activa del lead a otro horario ofrecido.

        Antes esto no existía y el agente tenía que hacer handoff: la IA se
        pausaba y el lead quedaba sin nadie del otro lado.
        """
        resp = await self._request(
            "PATCH",
            "/api/bot/bookings",
            json={"conversationId": conversation_id, "startUtc": start_utc},
        )
        if resp.status_code == 409:
            raise _booking_conflict(resp)
        if resp.status_code == 404:
            raise CrmConflict("no_booking", _payload(resp))
        if resp.status_code != 200:
            raise CrmError(f"reschedule devolvió {resp.status_code}")
        data: dict[str, Any] = resp.json()
        return data

    async def post_typing(self, conversation_id: str) -> None:
        """Marca leído + "escribiendo…" (007). Best-effort: sin reintentos."""
        resp = await self._request(
            "POST",
            "/api/bot/typing",
            json={"conversationId": conversation_id},
            timeout=8.0,
        )
        if resp.status_code != 200:
            raise CrmError("typing devolvió %s" % resp.status_code)

    async def post_paused(self, conversation_id: str) -> None:
        resp = await self._request(
            "POST", "/api/bot/typing",
            json={"conversationId": conversation_id, "state": "paused"},
            timeout=8.0,
        )
        if resp.status_code != 200:
            raise CrmError("typing/paused devolvió %s" % resp.status_code)

    async def post_typing_final(self, conversation_id: str) -> None:
        resp = await self._request(
            "POST", "/api/bot/typing",
            json={"conversationId": conversation_id, "delay": 0},
            timeout=8.0,
        )
        if resp.status_code != 200:
            raise CrmError("typing/final devolvió %s" % resp.status_code)

    async def post_reset(self, conversation_id: str) -> None:
        """Reinicio de pruebas (spec 002): ficha limpia + IA reactivada + etapa
        al inicio en el CRM. Solo lo dispara el comando /reset de la allowlist."""
        resp = await self._request(
            "POST", "/api/bot/reset", json={"conversationId": conversation_id}
        )
        if resp.status_code != 200:
            raise CrmError(f"reset devolvió {resp.status_code}")

    async def get_products(
        self,
        provider_id: str,
        q: str | None = None,
        limit: int = 8,
    ) -> dict[str, Any]:
        """Catálogo de medicamentos del tenant (farmacia).

        GET /api/bot/products?q=&providerId=&limit=
        Devuelve `{products, missing, provider}` o {} si el CRM no responde.
        """
        params: dict[str, Any] = {"providerId": provider_id, "limit": limit}
        if q:
            params["q"] = q
        resp = await self._request("GET", "/api/bot/products", params=params)
        if resp.status_code != 200:
            raise CrmError(f"products devolvió {resp.status_code}")
        data: dict[str, Any] = resp.json()
        # Normalizar el contrato del endpoint: el CRM devuelve {id, nombre,
        # precio, precioBs, disponible}, pero el resto del bot espera
        # {productId, producto, ...}. Sin este mapeo, _dedupe_por_nombre
        # descarta TODOS los productos (p.get("producto") == "") → "sin
        # resultados" aunque el catálogo sí tenga el medicamento.
        products = data.get("products") or []
        for p in products:
            if "productId" not in p and "id" in p:
                p["productId"] = p["id"]
            if "producto" not in p and "nombre" in p:
                p["producto"] = p["nombre"]
        return data

    async def get_equivalente(
        self, provider_id: str, termino: str, limit: int = 5
    ) -> dict[str, Any]:
        """Alternativas del MISMO principio activo dentro del catálogo del tenant.

        GET /api/bot/equivalente?providerId=&termino=&limit=

        El CRM resuelve el principio activo en el registro oficial del INHRR y cruza contra
        el catálogo ENRIQUECIDO (`principiosActivos`, `dosisValor`, `formaCanonica`). Es la
        pieza que faltaba para un caso como Fenitoína 100 mg: el catálogo no la tiene por
        nombre, pero sí puede tener la misma molécula, dosis y presentación con otra marca.

        Reglas del CRM (no se relajan aquí): dosis distinta NO es equivalente; el set de
        principios activos debe ser idéntico (diosmina ≠ diosmina + hesperidina).

        Devuelve `{principioActivo, dosis, forma, alternativas: [...], sin_equivalente}`
        o `{}` si el CRM falla — nunca rompe el turno.
        """
        if not provider_id or not termino:
            return {}
        try:
            resp = await self._request(
                "GET",
                "/api/bot/equivalente",
                params={"providerId": provider_id, "termino": termino, "limit": limit},
            )
        except Exception as exc:  # noqa: BLE001 — el turno no debe caerse por esto
            logger.warning("crm: equivalente de '%s' falló (%s)", termino, exc)
            return {}
        if resp.status_code != 200:
            logger.warning("crm: equivalente devolvió %s", resp.status_code)
            return {}
        data = resp.json() or {}
        for a in data.get("alternativas") or []:
            a.setdefault("producto", a.get("nombre"))
            a.setdefault("productId", a.get("id"))
        return data

    async def get_medicamento_oficial(self, nombre: str, limit: int = 5) -> dict[str, Any] | None:
        """Ficha oficial del INHRR (SISMED) para un nombre comercial.

        GET /api/bot/medicamento-oficial?nombre=&limit=
        Sirve para resolver el PRINCIPIO ACTIVO de un producto que la farmacia no tiene y
        así buscar el equivalente por componente — el cliente que dice "mismos componentes"
        no está nombrando otro fármaco, está describiendo el que quiere.

        Devuelve el primer registro `{ef, nombre, principioActivo, principiosActivos,
        indicaciones, posologia, vigente}` o None. Nunca rompe el turno.
        """
        if not nombre:
            return None
        try:
            resp = await self._request(
                "GET", "/api/bot/medicamento-oficial",
                params={"nombre": nombre, "limit": limit},
            )
        except CrmError as exc:
            logger.info("medicamento-oficial no disponible: %s", exc)
            return None
        if resp.status_code != 200:
            logger.info("medicamento-oficial devolvió %s", resp.status_code)
            return None
        try:
            data = resp.json()
        except Exception:  # noqa: BLE001
            return None
        meds = data.get("medicamentos") or []
        return meds[0] if meds else None

    async def get_providers(self, provider_id: str) -> dict[str, Any]:
        """Info de la farmacia del tenant (dirección, horario, ciudad)."""
        resp = await self._request(
            "GET", "/api/bot/providers", params={"providerId": provider_id}
        )
        if resp.status_code != 200:
            raise CrmError(f"providers devolvió {resp.status_code}")
        data: dict[str, Any] = resp.json()
        return data

    async def get_media(self, media_id: str) -> tuple[bytes, str]:
        """Descarga un binario de Meta A TRAVÉS del CRM (el token vive allá).

        Devuelve (bytes, mime). Timeout amplio: los adjuntos pueden pesar.
        """
        resp = await self._request(
            "GET", f"/api/bot/media/{media_id}", timeout=60.0
        )
        if resp.status_code != 200:
            raise CrmError(f"media devolvió {resp.status_code}")
        mime = resp.headers.get("content-type") or "application/octet-stream"
        return resp.content, mime

    async def aclose(self) -> None:
        await self._http.aclose()
