"""Coalescencia de ráfagas: debounce por identidad.

La gente manda 3 mensajitos seguidos — se agrupan en UN turno. Cada mensaje
nuevo reinicia el timer (`COALESCE_SECONDS`, default 6 s). Al vencer, se
dispara `on_flush(identity, items)` con la ráfaga completa.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Awaitable, Callable

logger = logging.getLogger("nea.coalesce")

FlushCallback = Callable[[str, list[Any]], Awaitable[None]]


class Coalescer:
    def __init__(self, seconds: float, on_flush: FlushCallback) -> None:
        self._seconds = seconds
        self._on_flush = on_flush
        self._buffers: dict[str, list[Any]] = {}
        self._timers: dict[str, asyncio.Task[None]] = {}
        # UN TURNO A LA VEZ POR IDENTIDAD. El debounce agrupa los mensajes que llegan dentro de
        # la ventana, pero un mensaje que llega MIENTRAS el turno anterior está corriendo (un
        # turno tarda 5-20 s y la ventana es de 6 s) abría un segundo turno en paralelo con el
        # mismo historial: los dos redactaban lo mismo y el cliente recibía la respuesta
        # DUPLICADA. Visto con Famifarma el 2026-12-26 15:33: «La bolsa tampoco la tengo en
        # catálogo… ¿Lo anoto así?» llegó dos veces idéntico.
        self._locks: dict[str, asyncio.Lock] = {}

    def add(self, identity: str, item: Any) -> None:
        """Acumula un mensaje y (re)inicia el timer de la identidad."""
        self._buffers.setdefault(identity, []).append(item)
        timer = self._timers.get(identity)
        if timer is not None and not timer.done():
            timer.cancel()  # mensaje nuevo → el reloj vuelve a empezar
        self._timers[identity] = asyncio.create_task(self._fire(identity))

    async def _fire(self, identity: str) -> None:
        try:
            await asyncio.sleep(self._seconds)
        except asyncio.CancelledError:
            return  # reiniciado por un mensaje nuevo
        items = self._buffers.pop(identity, [])
        self._timers.pop(identity, None)
        if not items:
            return
        lock = self._locks.setdefault(identity, asyncio.Lock())
        if lock.locked():
            logger.info("coalesce: %s ya tiene un turno en curso — este espera su turno",
                        identity)
        try:
            async with lock:
                await self._on_flush(identity, items)
        except Exception:
            # El turno jamás debe tumbar el loop (Constitución IV).
            logger.exception("coalesce: el turno de %s falló", identity)

    async def aclose(self) -> None:
        for timer in self._timers.values():
            timer.cancel()
        if self._timers:
            await asyncio.gather(*self._timers.values(), return_exceptions=True)
        self._timers.clear()
        self._buffers.clear()
