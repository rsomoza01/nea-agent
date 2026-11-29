"""Una consulta = UNA respuesta, aunque el cliente mande la ráfaga en varios mensajes.

Caso real (providerId 36, 2026-11-29 12:06): "Buenas tardes" + "¿tienen ese medicamento en
esa presentación?" + foto de la caja de Fenitoína. El agente contestó DOS veces:

  1) "Gracias, Miriam 🙏 Ya vi la caja: Fenitoína 100 mg, 50 tabletas… no está en nuestro
     catálogo. ¿Es para un tratamiento de alguien de la casa…?"
  2) "No lo tengo en el catálogo, Miriam… ¿Te aviso por aquí cuando tenga respuesta?"

La segunda llegó porque el mensaje entró mientras el primer turno estaba en vuelo y el lock
lo dejó esperando como turno aparte.
"""
import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import turn as T  # noqa: E402


class FakeCoalescer:
    def __init__(self) -> None:
        self.recibidos: list[tuple[str, object]] = []

    def add(self, identity: str, item: object) -> None:
        self.recibidos.append((identity, item))


def test_si_hay_turno_en_vuelo_los_mensajes_se_reagrupan():
    async def escenario():
        ctx = SimpleNamespace(turn_locks={}, turn_lock_users={}, coalescer=FakeCoalescer())
        lock = asyncio.Lock()
        await lock.acquire()          # turno en vuelo
        ctx.turn_locks["lead-1"] = lock

        await T.handle_flush(ctx, "lead-1", ["m2", "m3"])

        assert ctx.coalescer.recibidos == [("lead-1", "m2"), ("lead-1", "m3")], \
            "los mensajes deben volver a la ráfaga, no abrir un turno nuevo"

    asyncio.run(escenario())


def test_sin_turno_en_vuelo_se_procesa_normal(monkeypatch):
    llamados = []

    async def fake_run_turn(ctx, identity, items):
        llamados.append((identity, list(items)))

    monkeypatch.setattr(T, "run_turn", fake_run_turn)

    async def escenario():
        ctx = SimpleNamespace(turn_locks={}, turn_lock_users={}, coalescer=FakeCoalescer())
        await T.handle_flush(ctx, "lead-2", ["m1"])
        assert llamados == [("lead-2", ["m1"])]
        assert ctx.coalescer.recibidos == []

    asyncio.run(escenario())
