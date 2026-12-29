"""Persistencia real del bot: pool asyncpg + migraciones SQL idempotentes.

Implementa el protocolo `Store` de app/state.py contra Postgres.
"""
from __future__ import annotations

import logging
import json
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

import asyncpg

from app.application.clinical_handoff import (
    ClinicalCategory,
    ClinicalHandoff,
    ClinicalHandoffState,
    transicion_permitida as _clin_transicion_permitida,
)
from app.application.order_workflow import OrderAttempt, OrderPhase
from app.state import (
    BotMessage,
    CartItem,
    Conversation,
    OfferedSlot,
    PendingSend,
    RelayItem,
)

logger = logging.getLogger("nea.db")

_CONV_COLUMNS = frozenset(
    {
        "crm_conversation_id",
        "phase",
        "greeted",
        "media_notice_sent",
        "followup_due_at",
        "followup_sent",
        "last_inbound_at",
        "stalled_at",
        "last_product",
        "last_term",
        "last_options",
        "last_options_at",
        "contexto_at",
        "last_ocr_term",
        "cart_summary_shown",
        "cart_closed",
        "delivery_method",
        "delivery_address",
        "delivery_pending",
        "confirmacion_pendiente",
        "avance_at",
        "handoff_ofrecido_at",
        "last_reply_text",
    }
)


def _conv_from_row(row: asyncpg.Record) -> Conversation:
    return Conversation(
        id=row["id"],
        wa_identity=row["wa_identity"],
        crm_conversation_id=row["crm_conversation_id"],
        phase=row["phase"],
        greeted=row["greeted"],
        media_notice_sent=row["media_notice_sent"],
        followup_due_at=row["followup_due_at"],
        followup_sent=row["followup_sent"],
        last_inbound_at=row["last_inbound_at"],
        stalled_at=row["stalled_at"],
        last_product=row.get("last_product"),
        last_term=row.get("last_term"),
        last_options=row.get("last_options"),
        last_options_at=row.get("last_options_at"),
        contexto_at=row.get("contexto_at"),
        last_ocr_term=row.get("last_ocr_term"),
        cart_summary_shown=row.get("cart_summary_shown", False),
        cart_closed=row.get("cart_closed", False),
        delivery_method=row.get("delivery_method"),
        delivery_address=row.get("delivery_address"),
        delivery_pending=row.get("delivery_pending") or "",
        confirmacion_pendiente=bool(row.get("confirmacion_pendiente")),
        avance_at=row.get("avance_at"),
        handoff_ofrecido_at=row.get("handoff_ofrecido_at"),
        last_reply_text=row.get("last_reply_text") or "",
    )


class PgStore:
    """Store respaldado por Postgres (asyncpg)."""

    def __init__(self, dsn: str) -> None:
        self._dsn = dsn
        self._pool: asyncpg.Pool | None = None

    @property
    def pool(self) -> asyncpg.Pool:
        if self._pool is None:
            raise RuntimeError("PgStore sin conectar — llama connect() primero")
        return self._pool

    async def connect(self) -> None:
        self._pool = await asyncpg.create_pool(self._dsn, min_size=1, max_size=5)

    async def migrate(self, migrations_dir: Path) -> None:
        """Aplica todas las migraciones en orden. Son idempotentes: re-correr es seguro."""
        files = sorted(migrations_dir.glob("*.sql"))
        async with self.pool.acquire() as conn:
            for path in files:
                logger.info("migración: aplicando %s", path.name)
                await conn.execute(path.read_text(encoding="utf-8"))

    async def count_lead_messages_since(
        self, conversation_id: int, since: Any | None
    ) -> int:
        """Mensajes del LEAD desde el último avance real (0 si no hay sello).

        Es la medida que usa el candado de cierre: "¿cuántos mensajes lleva el
        cliente sin que la conversación produzca nada?", no "¿cuánto mide el hilo?".
        """
        if since is None:
            return 0
        row = await self.pool.fetchrow(
            """
            SELECT count(*) AS n FROM bot_message
            WHERE conversation_id = $1 AND role = 'user'
              AND created_at > $2::timestamptz
            """,
            conversation_id,
            since,
        )
        return int((row or {}).get("n") or 0)

    # -------------------------------------------------------------- dedup ---

    async def mark_processed(self, wa_message_id: str) -> bool:
        row = await self.pool.fetchrow(
            """
            INSERT INTO processed_message (wa_message_id) VALUES ($1)
            ON CONFLICT DO NOTHING
            RETURNING wa_message_id
            """,
            wa_message_id,
        )
        return row is not None

    # -------------------------------------------------------------- relay ---

    async def enqueue_relay(self, body: bytes, signature: str | None) -> int:
        row = await self.pool.fetchrow(
            "INSERT INTO relay_queue (body, signature) VALUES ($1, $2) RETURNING id",
            body,
            signature,
        )
        assert row is not None
        return row["id"]

    async def due_relays(self, now: datetime) -> list[RelayItem]:
        rows = await self.pool.fetch(
            """
            SELECT * FROM relay_queue
            WHERE delivered_at IS NULL AND abandoned_at IS NULL AND next_retry_at <= $1
            ORDER BY id
            LIMIT 50
            """,
            now,
        )
        return [
            RelayItem(
                id=r["id"],
                body=bytes(r["body"]),
                signature=r["signature"],
                attempts=r["attempts"],
                created_at=r["created_at"],
                next_retry_at=r["next_retry_at"],
                delivered_at=r["delivered_at"],
                abandoned_at=r["abandoned_at"],
            )
            for r in rows
        ]

    async def mark_relay_delivered(self, relay_id: int) -> None:
        await self.pool.execute(
            "UPDATE relay_queue SET delivered_at = now() WHERE id = $1", relay_id
        )

    async def mark_relay_abandoned(self, relay_id: int) -> None:
        await self.pool.execute(
            "UPDATE relay_queue SET abandoned_at = now() WHERE id = $1", relay_id
        )

    async def reschedule_relay(
        self, relay_id: int, attempts: int, next_retry_at: datetime
    ) -> None:
        await self.pool.execute(
            "UPDATE relay_queue SET attempts = $2, next_retry_at = $3 WHERE id = $1",
            relay_id,
            attempts,
            next_retry_at,
        )

    # ----------------------------------------------------- conversaciones ---

    async def get_or_create_conversation(self, wa_identity: str) -> Conversation:
        row = await self.pool.fetchrow(
            """
            INSERT INTO bot_conversation (wa_identity) VALUES ($1)
            ON CONFLICT (wa_identity) DO UPDATE SET updated_at = now()
            RETURNING *
            """,
            wa_identity,
        )
        assert row is not None
        return _conv_from_row(row)

    async def update_conversation(self, conversation_id: int, **fields: Any) -> None:
        unknown = set(fields) - _CONV_COLUMNS
        if unknown:
            raise ValueError(f"columnas desconocidas en update_conversation: {unknown}")
        if not fields:
            return
        # last_product / last_options se guardan como JSON string en columnas text.
        for col in ("last_product", "last_options"):
            if col in fields and not isinstance(fields[col], str):
                fields[col] = json.dumps(fields[col], ensure_ascii=False)
        # La lista de opciones se sella al guardarse: es lo que permite caducarla. Se hace
        # AQUÍ, en el punto único de escritura, para que ningún camino se olvide de ponerla.
        if "last_options" in fields:
            fields["last_options_at"] = datetime.now(timezone.utc)
        # El contexto de producto se sella igual: es lo que permite no presentar como
        # "actual" un producto o una búsqueda de hace semanas.
        if {"last_product", "last_term", "last_options"} & set(fields):
            fields["contexto_at"] = datetime.now(timezone.utc)
        sets = ", ".join(f"{col} = ${i + 2}" for i, col in enumerate(fields))
        await self.pool.execute(
            f"UPDATE bot_conversation SET {sets}, updated_at = now() WHERE id = $1",
            conversation_id,
            *fields.values(),
        )

    async def reset_conversation_por_crm(self, crm_conversation_id: str) -> int:
        """Reinicia TODAS las conversaciones locales de una del CRM, en UNA sola transacción.

        La línea de pruebas acumula cientos de identidades sintéticas en la misma conversación
        del CRM: hacerlo una por una tardaba 20 s y el reset del CRM cortaba la conexión
        (2026-12-29).
        """
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                filas = await conn.fetch(
                    "SELECT id FROM bot_conversation WHERE crm_conversation_id = $1",
                    str(crm_conversation_id),
                )
                ids = [int(f["id"]) for f in filas]
                if not ids:
                    return 0
                for tabla in ("bot_message", "offered_slots", "bot_cart"):
                    await conn.execute(
                        f"DELETE FROM {tabla} WHERE conversation_id = ANY($1::bigint[])", ids
                    )
                await conn.execute(
                    """
                    UPDATE bot_conversation
                    SET phase = 'descubrimiento', greeted = FALSE,
                        media_notice_sent = FALSE, followup_due_at = NULL,
                        followup_sent = FALSE, stalled_at = NULL,
                        avance_at = NULL,
                        cart_summary_shown = FALSE, cart_closed = FALSE,
                        confirmacion_pendiente = FALSE,
                        delivery_method = NULL, delivery_address = NULL,
                        delivery_pending = '',
                        last_product = NULL, last_options = NULL,
                        last_options_at = NULL, last_term = NULL,
                        last_ocr_term = NULL, contexto_at = NULL,
                        updated_at = now()
                    WHERE id = ANY($1::bigint[])
                    """,
                    ids,
                )
                return len(ids)

    async def reset_conversation(self, conversation_id: int) -> None:
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    "DELETE FROM bot_message WHERE conversation_id = $1",
                    conversation_id,
                )
                await conn.execute(
                    "DELETE FROM offered_slots WHERE conversation_id = $1",
                    conversation_id,
                )
                # EL CARRITO TAMBIÉN: tras el «reinicio» el agente agregaba una caja de un
                # medicamento de la prueba anterior («✅ Agregado al carrito: ACETAMINOFEN…»
                # en la línea de laboratorio, 2026-12-29).
                await conn.execute(
                    "DELETE FROM bot_cart WHERE conversation_id = $1",
                    conversation_id,
                )
                await conn.execute(
                    """
                    UPDATE bot_conversation
                    SET phase = 'descubrimiento', greeted = FALSE,
                        media_notice_sent = FALSE, followup_due_at = NULL,
                        followup_sent = FALSE, stalled_at = NULL,
                        avance_at = NULL,
                        cart_summary_shown = FALSE, cart_closed = FALSE,
                        confirmacion_pendiente = FALSE,
                        delivery_method = NULL, delivery_address = NULL,
                        delivery_pending = '',
                        -- LA MEMORIA DE PRODUCTO TAMBIÉN SE BORRA. Sin esto el «reinicio»
                        -- dejaba last_options / last_term / last_ocr_term: el agente seguía
                        -- hablando del medicamento de la prueba anterior y ofrecía opciones
                        -- con numeración vieja (visto en la línea de laboratorio,
                        -- 2026-12-29: un bloque de PREGABALINA se colaba antes de la
                        -- respuesta).
                        last_product = NULL, last_options = NULL,
                        last_options_at = NULL, last_term = NULL,
                        last_ocr_term = NULL, contexto_at = NULL,
                        updated_at = now()
                    WHERE id = $1
                    """,
                    conversation_id,
                )

    # ----------------------------------------------------------- mensajes ---

    async def add_message(
        self,
        conversation_id: int,
        role: str,
        content: str,
        wa_message_id: str | None = None,
    ) -> None:
        await self.pool.execute(
            """
            INSERT INTO bot_message (conversation_id, role, content, wa_message_id)
            VALUES ($1, $2, $3, $4)
            """,
            conversation_id,
            role,
            content,
            wa_message_id,
        )

    async def recent_messages(
        self, conversation_id: int, limit: int
    ) -> list[BotMessage]:
        rows = await self.pool.fetch(
            """
            SELECT * FROM bot_message WHERE conversation_id = $1
            ORDER BY id DESC LIMIT $2
            """,
            conversation_id,
            limit,
        )
        return [
            BotMessage(
                id=r["id"],
                conversation_id=r["conversation_id"],
                role=r["role"],
                content=r["content"],
                wa_message_id=r["wa_message_id"],
                created_at=r["created_at"],
            )
            for r in reversed(rows)
        ]

    # -------------------------------------------------------------- slots ---

    async def replace_offered_slots(
        self, conversation_id: int, slots: list[OfferedSlot]
    ) -> None:
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    "DELETE FROM offered_slots WHERE conversation_id = $1",
                    conversation_id,
                )
                for slot in slots:
                    await conn.execute(
                        """
                        INSERT INTO offered_slots (conversation_id, start_utc, end_utc, label)
                        VALUES ($1, $2, $3, $4)
                        """,
                        conversation_id,
                        slot.start_utc,
                        slot.end_utc,
                        slot.label,
                    )

    async def get_offered_slots(self, conversation_id: int) -> list[OfferedSlot]:
        rows = await self.pool.fetch(
            "SELECT * FROM offered_slots WHERE conversation_id = $1 ORDER BY start_utc",
            conversation_id,
        )
        return [
            OfferedSlot(
                conversation_id=r["conversation_id"],
                start_utc=r["start_utc"],
                end_utc=r["end_utc"],
                label=r["label"],
                offered_at=r["offered_at"],
            )
            for r in rows
        ]

    async def clear_offered_slots(self, conversation_id: int) -> None:
        await self.pool.execute(
            "DELETE FROM offered_slots WHERE conversation_id = $1", conversation_id
        )

    # ------------------------------------------------- envíos pendientes ---

    async def enqueue_pending_send(
        self, conversation_id: int, crm_conversation_id: str, content: str
    ) -> int:
        row = await self.pool.fetchrow(
            """
            INSERT INTO pending_send (conversation_id, crm_conversation_id, content)
            VALUES ($1, $2, $3) RETURNING id
            """,
            conversation_id,
            crm_conversation_id,
            content,
        )
        assert row is not None
        return row["id"]

    async def due_pending_sends(self, now: datetime) -> list[PendingSend]:
        rows = await self.pool.fetch(
            """
            SELECT * FROM pending_send
            WHERE delivered_at IS NULL AND abandoned_at IS NULL AND next_retry_at <= $1
            ORDER BY id
            LIMIT 50
            """,
            now,
        )
        return [
            PendingSend(
                id=r["id"],
                conversation_id=r["conversation_id"],
                crm_conversation_id=r["crm_conversation_id"],
                content=r["content"],
                attempts=r["attempts"],
                created_at=r["created_at"],
                next_retry_at=r["next_retry_at"],
                delivered_at=r["delivered_at"],
                abandoned_at=r["abandoned_at"],
            )
            for r in rows
        ]

    async def mark_pending_send_delivered(self, pending_id: int) -> None:
        await self.pool.execute(
            "UPDATE pending_send SET delivered_at = now() WHERE id = $1", pending_id
        )

    async def mark_pending_send_abandoned(self, pending_id: int) -> None:
        await self.pool.execute(
            "UPDATE pending_send SET abandoned_at = now() WHERE id = $1", pending_id
        )

    async def reschedule_pending_send(
        self, pending_id: int, attempts: int, next_retry_at: datetime
    ) -> None:
        await self.pool.execute(
            "UPDATE pending_send SET attempts = $2, next_retry_at = $3 WHERE id = $1",
            pending_id,
            attempts,
            next_retry_at,
        )

    # ------------------------------------------------- carrito + analytics ---

    async def cart_add(
        self,
        conversation_id: int,
        product_id: str,
        producto: str,
        presentacion: str,
        laboratorio: str,
        cantidad: int,
        precio_usd: float | None,
        precio_bs: float | None,
    ) -> CartItem:
        row = await self.pool.fetchrow(
            """
            INSERT INTO bot_cart
              (conversation_id, product_id, producto, presentacion, laboratorio,
               cantidad, precio_usd, precio_bs)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
            ON CONFLICT (conversation_id, product_id)
            DO UPDATE SET cantidad = bot_cart.cantidad + EXCLUDED.cantidad,
                          precio_usd = EXCLUDED.precio_usd,
                          precio_bs = EXCLUDED.precio_bs,
                          updated_at = now()
            RETURNING *
            """,
            conversation_id, product_id, producto, presentacion, laboratorio,
            cantidad, precio_usd, precio_bs,
        )
        assert row is not None
        return CartItem(
            id=row["id"], conversation_id=row["conversation_id"],
            product_id=row["product_id"], producto=row["producto"],
            presentacion=row["presentacion"] or "", laboratorio=row["laboratorio"] or "",
            cantidad=row["cantidad"], precio_usd=row["precio_usd"], precio_bs=row["precio_bs"],
            created_at=row["created_at"], updated_at=row["updated_at"],
        )

    async def cart_items(
        self, conversation_id: int, session_hours: float | None = None
    ) -> list[CartItem]:
        if session_hours is not None:
            rows = await self.pool.fetch(
                """
                SELECT * FROM bot_cart
                WHERE conversation_id = $1 AND updated_at >= now() - make_interval(secs => $2)
                ORDER BY created_at
                """,
                conversation_id, session_hours * 3600,
            )
        else:
            rows = await self.pool.fetch(
                "SELECT * FROM bot_cart WHERE conversation_id = $1 ORDER BY created_at",
                conversation_id,
            )
        return [
            CartItem(
                id=r["id"], conversation_id=r["conversation_id"],
                product_id=r["product_id"], producto=r["producto"],
                presentacion=r["presentacion"] or "", laboratorio=r["laboratorio"] or "",
                cantidad=r["cantidad"], precio_usd=r["precio_usd"], precio_bs=r["precio_bs"],
                created_at=r["created_at"], updated_at=r["updated_at"],
            )
            for r in rows
        ]

    async def cart_clear(self, conversation_id: int) -> None:
        await self.pool.execute("DELETE FROM bot_cart WHERE conversation_id = $1", conversation_id)

    async def cart_set(
        self, conversation_id: int, product_id: str, cantidad: int
    ) -> CartItem | None:
        row = await self.pool.fetchrow(
            """
            UPDATE bot_cart SET cantidad = $3, updated_at = now()
            WHERE conversation_id = $1 AND product_id = $2
            RETURNING *
            """,
            conversation_id, product_id, cantidad,
        )
        if row is None:
            return None
        return CartItem(
            id=row["id"], conversation_id=row["conversation_id"],
            product_id=row["product_id"], producto=row["producto"],
            presentacion=row["presentacion"] or "", laboratorio=row["laboratorio"] or "",
            cantidad=row["cantidad"], precio_usd=row["precio_usd"], precio_bs=row["precio_bs"],
            created_at=row["created_at"], updated_at=row["updated_at"],
        )

    # intento de pedido (Paso 7, ADR-0007) — reserva atómica e idempotente.
    @staticmethod
    def _fila_a_intento(row: asyncpg.Record) -> OrderAttempt:
        return OrderAttempt(
            order_attempt_id=row["order_attempt_id"],
            cart_fingerprint=row["cart_fingerprint"],
            phase=OrderPhase(row["phase"]),
        )

    async def reservar_intento(
        self, *, order_attempt_id: str, conversation_id: int, cart_fingerprint: str
    ) -> OrderAttempt:
        # Mismo idioma que mark_processed: el INSERT … ON CONFLICT DO NOTHING es
        # atómico; si gana, RETURNING trae la fila; si otro ya reservó ese id, viene
        # vacío y se recupera el intento existente (no se duplica ni se sobrescribe).
        row = await self.pool.fetchrow(
            """
            INSERT INTO order_attempt (order_attempt_id, conversation_id, cart_fingerprint)
            VALUES ($1, $2, $3)
            ON CONFLICT (order_attempt_id) DO NOTHING
            RETURNING order_attempt_id, conversation_id, cart_fingerprint, phase
            """,
            order_attempt_id, conversation_id, cart_fingerprint,
        )
        if row is None:
            row = await self.pool.fetchrow(
                """
                SELECT order_attempt_id, conversation_id, cart_fingerprint, phase
                FROM order_attempt WHERE order_attempt_id = $1
                """,
                order_attempt_id,
            )
        assert row is not None
        return self._fila_a_intento(row)

    async def obtener_intento(self, order_attempt_id: str) -> OrderAttempt | None:
        row = await self.pool.fetchrow(
            """
            SELECT order_attempt_id, conversation_id, cart_fingerprint, phase
            FROM order_attempt WHERE order_attempt_id = $1
            """,
            order_attempt_id,
        )
        return self._fila_a_intento(row) if row is not None else None

    # derivación clínica (Paso 8, UC-08) — reserva atómica e idempotente de UNA
    # derivación ABIERTA por conversación (anti-duplicado).
    @staticmethod
    def _fila_a_derivacion(row: asyncpg.Record) -> ClinicalHandoff:
        return ClinicalHandoff(
            clinical_handoff_id=row["clinical_handoff_id"],
            conversation_id=row["conversation_id"],
            category=ClinicalCategory(row["category"]),
            state=ClinicalHandoffState(row["state"]),
        )

    async def reservar_derivacion(
        self,
        *,
        clinical_handoff_id: str,
        conversation_id: int,
        category: ClinicalCategory,
    ) -> ClinicalHandoff:
        # El índice único parcial `uq_clinical_handoff_abierto (conversation_id)
        # WHERE state IN (abiertos)` hace que el INSERT sea atómico: si ya hay una
        # derivación abierta para la conversación, ON CONFLICT DO NOTHING no crea
        # otra y se recupera la existente (no se duplica el handoff).
        row = await self.pool.fetchrow(
            """
            INSERT INTO clinical_handoff
                (clinical_handoff_id, conversation_id, category, state)
            VALUES ($1, $2, $3, 'solicitado')
            ON CONFLICT (conversation_id) WHERE state IN
                ('detectado','solicitado','asignado','atendido')
            DO NOTHING
            RETURNING clinical_handoff_id, conversation_id, category, state
            """,
            clinical_handoff_id, conversation_id, category.value,
        )
        if row is None:
            abierto = await self.derivacion_abierta(conversation_id)
            assert abierto is not None  # el conflicto implica que existe la abierta
            return abierto
        return self._fila_a_derivacion(row)

    async def derivacion_abierta(
        self, conversation_id: int
    ) -> ClinicalHandoff | None:
        row = await self.pool.fetchrow(
            """
            SELECT clinical_handoff_id, conversation_id, category, state
            FROM clinical_handoff
            WHERE conversation_id = $1
              AND state IN ('detectado','solicitado','asignado','atendido')
            ORDER BY created_at DESC LIMIT 1
            """,
            conversation_id,
        )
        return self._fila_a_derivacion(row) if row is not None else None

    async def avanzar_estado_derivacion(
        self, clinical_handoff_id: str, destino: ClinicalHandoffState
    ) -> ClinicalHandoff | None:
        row = await self.pool.fetchrow(
            """
            SELECT clinical_handoff_id, conversation_id, category, state
            FROM clinical_handoff WHERE clinical_handoff_id = $1
            """,
            clinical_handoff_id,
        )
        if row is None:
            return None
        actual = self._fila_a_derivacion(row)
        if not _clin_transicion_permitida(actual.state, destino):
            raise ValueError(
                f"transición no permitida: {actual.state.value} → {destino.value}"
            )
        upd = await self.pool.fetchrow(
            """
            UPDATE clinical_handoff SET state = $2
            WHERE clinical_handoff_id = $1
            RETURNING clinical_handoff_id, conversation_id, category, state
            """,
            clinical_handoff_id, destino.value,
        )
        return self._fila_a_derivacion(upd) if upd is not None else None

    # analytics (Fase 1: dashboard de medicamentos más buscados)
    @staticmethod
    def _parse_fecha(s: str | None) -> date | None:
        """Convierte 'YYYY-MM-DD' a date para el filtro de fechas.

        asyncpg NO acepta strings en placeholders con cast `::date` (lanza
        DataError: 'str' object has no attribute 'toordinal'). Hay que pasar
        un objeto date real. Devuelve None si el string no es una fecha válida.
        """
        if not s:
            return None
        try:
            return date.fromisoformat(s[:10])
        except ValueError:
            return None

    async def log_med_query(
        self,
        conversation_id: int,
        provider_id: str,
        term: str,
        product_id: str | None,
        product_name: str | None,
        result_count: int,
        added_to_cart: bool = False,
        intent: dict[str, Any] | None = None,
    ) -> None:
        intent = intent or {}
        await self.pool.execute(
            """
            INSERT INTO med_queries
              (conversation_id, provider_id, term, product_id, product_name,
               result_count, added_to_cart,
               intent_fuente, intent_acto, intent_motivo, intent_confianza)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11)
            """,
            conversation_id, provider_id, term, product_id, product_name,
            result_count, added_to_cart,
            intent.get("fuente"), intent.get("acto"), intent.get("motivo"),
            intent.get("confianza"),
        )

    async def log_intent_decision(
        self,
        conversation_id: int,
        provider_id: str,
        fuente: str,
        acto: str | None,
        hay_consulta: bool | None,
        termino: str | None,
        candidato: str | None,
        motivo: str | None,
        confianza: float | None,
    ) -> None:
        await self.pool.execute(
            """
            INSERT INTO intent_decisions
              (conversation_id, provider_id, fuente, acto, hay_consulta, termino,
               candidato, motivo, confianza)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
            """,
            conversation_id, provider_id, fuente, acto, hay_consulta, termino,
            candidato, motivo, confianza,
        )

    # ----------------------------------------------------------- alias (F14.4) ---

    async def list_marcas_pa(self) -> list[dict[str, Any]]:
        """Marcas comerciales → principio activo (tabla `marcas_pa`, migración 023).

        Solo se usa cuando el registro del INHRR no resuelve la marca: en él el `nombre` es la
        marca en unos productos y el genérico en otros, así que marcas como EUTIROX o AMOXIDAL
        no aparecen por ningún prefijo.
        """
        try:
            rows = await self.pool.fetch(
                "SELECT marca, principio_activo FROM marcas_pa"
            )
        except Exception:  # noqa: BLE001 — si la tabla no está, se sigue sin marcas
            return []
        return [dict(r) for r in rows]

    async def list_med_aliases(self) -> list[dict[str, Any]]:
        """Todos los alias de escritura (tabla `med_aliases`, migración 012)."""
        rows = await self.pool.fetch(
            """
            SELECT alias, canonico, origen FROM med_aliases
            ORDER BY length(alias) DESC
            """
        )
        return [dict(r) for r in rows]

    async def derivar_aliases(
        self, ventana_minutos: int = 30, min_largo: int = 5
    ) -> list[dict[str, Any]]:
        """Candidatos alias→canónico derivados del log `med_queries` (F14.4).

        Regla: una consulta SIN resultados que, en la MISMA conversación y
        dentro de la ventana, se resolvió después con otra grafía (con
        resultados o agregada al carrito). Devuelve los candidatos para
        REVISIÓN HUMANA — no inserta nada por su cuenta: un alias desactiva el
        fuzzy, así que un canónico errado devuelve cero resultados.

        Con `med_queries` del entorno de QA (2026-09-29) devuelve 0 filas: en
        ese log ninguna consulta fallida se resolvió después. El par
        'fexofenasina'→'fexofenadina' se sembró a mano desde ahí (misma
        conversación, dos grafías) y queda documentado en la migración.
        """
        rows = await self.pool.fetch(
            """
            SELECT f.term AS alias, o.term AS canonico, count(*) AS veces,
                   min(o.product_name) AS producto
            FROM med_queries f
            JOIN med_queries o
              ON o.conversation_id = f.conversation_id
             AND o.created_at > f.created_at
             AND o.created_at < f.created_at + ($1 || ' minutes')::interval
             AND (o.result_count > 0 OR o.added_to_cart)
            WHERE f.result_count = 0
              AND length(f.term) BETWEEN $2 AND 30
              AND lower(f.term) <> lower(o.term)
            GROUP BY f.term, o.term
            ORDER BY veces DESC
            """,
            str(int(ventana_minutos)), int(min_largo),
        )
        return [dict(r) for r in rows]

    async def top_med_summary(
        self,
        provider_id: str,
        desde: str | None = None,
        hasta: str | None = None,
        q: str | None = None,
    ) -> dict[str, int]:
        # Total de consultas, disponibles y fallas GLOBALES (sin paginar), para
        # el encabezado del dashboard de Analítica.
        where = ["provider_id = $1"]
        params: list[Any] = [provider_id]
        desde_d = self._parse_fecha(desde)
        hasta_d = self._parse_fecha(hasta)
        if desde_d:
            params.append(desde_d)
            where.append(f"created_at >= ${len(params)}::date")
        if hasta_d:
            params.append(hasta_d)
            where.append(f"created_at <= (${len(params)}::date + interval '1 day')")
        if q:
            params.append(f"%{q.lower().strip()}%")
            where.append(f"term ILIKE ${len(params)}")
        where_sql = " AND ".join(where)
        row = await self.pool.fetchrow(
            f"""
            SELECT COUNT(*) AS consultas,
                   COUNT(*) FILTER (WHERE result_count > 0) AS disponibles,
                   COUNT(*) FILTER (WHERE result_count = 0) AS fallas
            FROM med_queries WHERE {where_sql}
            """,
            *params,
        )
        return {
            "consultas": int(row["consultas"]),
            "disponibles": int(row["disponibles"]),
            "fallas": int(row["fallas"]),
        }

    async def top_med_queries(
        self,
        provider_id: str,
        desde: str | None = None,
        hasta: str | None = None,
        q: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> dict[str, list[dict[str, Any]]]:
        # Filtros dinámicos con placeholders.
        where = ["provider_id = $1"]
        params: list[Any] = [provider_id]
        desde_d = self._parse_fecha(desde)
        hasta_d = self._parse_fecha(hasta)
        if desde_d:
            params.append(desde_d)
            where.append(f"created_at >= ${len(params)}::date")
        if hasta_d:
            params.append(hasta_d)
            where.append(f"created_at <= (${len(params)}::date + interval '1 day')")
        if q:
            params.append(f"%{q.lower().strip()}%")
            where.append(f"term ILIKE ${len(params)}")
        where_sql = " AND ".join(where)

        # Total (para paginación infinita).
        total = await self.pool.fetchval(
            f"SELECT COUNT(*) FROM med_queries WHERE {where_sql}", *params
        )

        # Fila por término normalizado (minúsculas y sin tildes): unifica
        # 'daflon 500 mg' / 'DAFLON 500 MG' / 'Daflón' en una sola fila.
        params.append(limit)
        params.append(offset)
        rows = await self.pool.fetch(
            f"""
            SELECT LOWER(term) AS term,
                   COUNT(*) AS consultas,
                   COUNT(*) FILTER (WHERE result_count > 0) AS disponibles,
                   COUNT(*) FILTER (WHERE result_count = 0) AS fallas,
                   COUNT(*) FILTER (WHERE added_to_cart) AS agregados
            FROM med_queries
            WHERE {where_sql}
            GROUP BY LOWER(term)
            ORDER BY consultas DESC, term ASC
            LIMIT ${len(params) - 1} OFFSET ${len(params)}
            """,
            *params,
        )
        return {
            "total": int(total),
            "top": [
                {
                    "term": r["term"],
                    "consultas": int(r["consultas"]),
                    "disponibles": int(r["disponibles"]),
                    "fallas": int(r["fallas"]),
                    "agregados": int(r["agregados"]),
                }
                for r in rows
            ],
        }

    # pacientes crónicos (Fase 2: clasificación automática)
    async def condiciones_para_termino(self, term: str) -> list[str]:
        t = (term or "").strip().lower()
        rows = await self.pool.fetch(
            "SELECT condicion FROM condiciones_cronicas WHERE activo = TRUE"
        )
        vistos: set[str] = set()
        out: list[str] = []
        for r in rows:
            if r["condicion"] in t and r["condicion"] not in vistos:
                vistos.add(r["condicion"])
                out.append(r["condicion"])
        # Coincidencia por substring del patrón (los seeds son 'losartan', etc.)
        if not out and t:
            pat_rows = await self.pool.fetch(
                "SELECT pattern, condicion FROM condiciones_cronicas WHERE activo = TRUE"
            )
            for r in pat_rows:
                if r["pattern"] in t and r["condicion"] not in vistos:
                    vistos.add(r["condicion"])
                    out.append(r["condicion"])
        return out

    async def registrar_consulta_cronica(
        self,
        provider_id: str,
        wa_identity: str,
        condiciones: list[str],
    ) -> None:
        for cond in condiciones:
            await self.pool.execute(
                """
                INSERT INTO patient_profiles (provider_id, wa_identity, condicion, confianza, nivel)
                VALUES ($1, $2, $3, 1, 'bajo')
                ON CONFLICT (provider_id, wa_identity, condicion)
                DO UPDATE SET confianza = patient_profiles.confianza + 1,
                              nivel = CASE
                                WHEN patient_profiles.confianza + 1 >= 2 THEN 'alto'
                                ELSE 'medio'
                              END,
                              updated_at = now()
                """,
                provider_id, wa_identity, cond,
            )

    async def _medicamentos_condicion(
        self,
        provider_id: str,
        wa_identity: str,
        condicion: str,
    ) -> list[dict[str, Any]]:
        """Medicamentos que el paciente consultó y que sustentan la condición.

        Une med_queries (términos consultados) con bot_conversation (para
        resolver wa_identity) y matchea cada término contra los patrones de la
        condición en condiciones_cronicas (substring, igual que la detección).
        """
        pat_rows = await self.pool.fetch(
            "SELECT pattern FROM condiciones_cronicas WHERE activo = TRUE AND condicion = $1",
            condicion,
        )
        if not pat_rows:
            return []
        patterns = [r["pattern"] for r in pat_rows]
        # OR de ILIKE por patrón (substring). Los términos se guardan tal cual
        # los escribió el usuario, así que comparamos en minúsculas.
        # $1 = provider_id, $2 = wa_identity, patrones desde $3.
        like_clause = " OR ".join(
            f"LOWER(mq.term) LIKE '%' || ${i} || '%'" for i in range(3, 3 + len(patterns))
        )
        params: list[Any] = [provider_id, wa_identity, *patterns]
        rows = await self.pool.fetch(
            f"""
            SELECT mq.term, COUNT(*) AS veces, MAX(mq.created_at) AS ultima
            FROM med_queries mq
            JOIN bot_conversation bc ON bc.id = mq.conversation_id
            WHERE mq.provider_id = $1
              AND bc.wa_identity = $2
              AND ({like_clause})
            GROUP BY mq.term
            ORDER BY veces DESC, ultima DESC
            """,
            *params,
        )
        return [
            {
                "term": r["term"],
                "veces": r["veces"],
                "ultima": r["ultima"].isoformat() if r["ultima"] else None,
            }
            for r in rows
        ]

    async def chronic_patients(
        self,
        provider_id: str,
        solo_consentidos: bool = False,
        condicion: str | None = None,
        wa_identitys: list[str] | None = None,
        page: int = 1,
        limit: int = 20,
    ) -> dict[str, Any]:
        """Pacientes crónicos con paginación y filtros opcionales.

        Devuelve {pacientes, total}. Filtros: condicion (exacto) y
        wa_identitys (lista de identidades a incluir, para que el CRM filtre
        por nombre/teléfono desde su propia tabla contact).
        """
        where = ["provider_id = $1"]
        params: list[Any] = [provider_id]
        if solo_consentidos:
            where.append("consent = TRUE")
        if condicion:
            params.append(condicion)
            where.append(f"condicion = ${len(params)}")
        if wa_identitys:
            # IN con placeholders dinámicos
            placeholders = ", ".join(f"${len(params) + i}" for i in range(1, len(wa_identitys) + 1))
            params.extend(wa_identitys)
            where.append(f"wa_identity IN ({placeholders})")
        where_sql = " AND ".join(where)

        total = await self.pool.fetchval(
            f"SELECT COUNT(*) FROM patient_profiles WHERE {where_sql}",
            *params,
        )
        # Paginación: offset/limit
        params.append(limit)
        params.append((page - 1) * limit)
        rows = await self.pool.fetch(
            f"""
            SELECT wa_identity, condicion, confianza, nivel, consent,
                   first_seen_at, updated_at
            FROM patient_profiles WHERE {where_sql}
            ORDER BY updated_at DESC
            LIMIT ${len(params) - 1} OFFSET ${len(params)}
            """,
            *params,
        )
        out: list[dict[str, Any]] = []
        for r in rows:
            medicamentos = await self._medicamentos_condicion(
                provider_id, r["wa_identity"], r["condicion"]
            )
            out.append(
                {
                    "wa_identity": r["wa_identity"],
                    "condicion": r["condicion"],
                    "confianza": r["confianza"],
                    "nivel": r["nivel"],
                    "consent": r["consent"],
                    "first_seen_at": r["first_seen_at"].isoformat() if r["first_seen_at"] else None,
                    "updated_at": r["updated_at"].isoformat() if r["updated_at"] else None,
                    "medicamentos": medicamentos,
                }
            )
        return {"pacientes": out, "total": total}

    async def marcar_consent(
        self, provider_id: str, wa_identity: str, consent: bool = True
    ) -> None:
        await self.pool.execute(
            """
            UPDATE patient_profiles SET consent = $3, consent_at = now()
            WHERE provider_id = $1 AND wa_identity = $2
            """,
            provider_id, wa_identity, consent,
        )

    # -------------------------------------------------------- seguimiento ---

    async def due_followups(self, now: datetime) -> list[Conversation]:
        rows = await self.pool.fetch(
            """
            SELECT * FROM bot_conversation
            WHERE followup_due_at IS NOT NULL
              AND followup_due_at <= $1
              AND followup_sent = FALSE
              AND phase <> 'cerrada'
            ORDER BY followup_due_at
            LIMIT 20
            """,
            now,
        )
        return [_conv_from_row(r) for r in rows]

    async def claim_followup(self, conversation_id: int) -> bool:
        # Se marca ANTES de enviar: a lo sumo un empujón, incluso con crash.
        row = await self.pool.fetchrow(
            """
            UPDATE bot_conversation SET followup_sent = TRUE, updated_at = now()
            WHERE id = $1 AND followup_sent = FALSE
            RETURNING id
            """,
            conversation_id,
        )
        return row is not None

    # --------------------------------------------------------------- misc ---

    async def ping(self) -> None:
        await self.pool.fetchval("SELECT 1")

    async def aclose(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None
