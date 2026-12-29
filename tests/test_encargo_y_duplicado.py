"""El «Sí» a un encargo al equipo, y un turno a la vez por identidad.

Caso real (Famifarma, 2026-12-26 15:32-15:34):

    cliente: «Tienen válvula de heimlich?» / «Y su bolsa?»
    IA: «La bolsa tampoco la tengo en catálogo… Le dejo el encargo al equipo… ¿Lo anoto así?»
    IA: (lo mismo, OTRA VEZ)                       ← el debounce no serializa los turnos
    cliente: «Sí»
    IA: «Todavía no tienes nada en el pedido 🙂»   ← el «sí» al encargo caía en carrito vacío
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.coalesce import Coalescer  # noqa: E402
from app.turn import _ofrece_encargo  # noqa: E402

ENCARGO = [{"role": "assistant", "content": (
    "La bolsa tampoco la tengo en catálogo, y no quiero darte un dato equivocado.\n\n"
    "Le dejo el encargo al equipo por la válvula con su bolsa y ellos te confirman qué se "
    "consigue. ¿Lo anoto así?"
)}]
CIERRE = [{"role": "assistant", "content": "🛒 ¿Otro medicamento? Escríbeme el nombre y lo busco."}]


def test_la_oferta_de_encargo_se_reconoce():
    assert _ofrece_encargo(ENCARGO)
    assert not _ofrece_encargo(CIERRE)


def test_una_negativa_de_disponibilidad_tambien_cuenta():
    """El «Sí» a un «⚠️ No tengo VÁLVULA HEIMLICH» no confirma un pedido: pide que se busque."""
    for texto in (
        "⚠️ No tengo VÁLVULA HEIMLICH?. Lo que aparece con el mismo nombre genérico no es el "
        "mismo producto, así que no te lo ofrezco.",
        "⚠️ No disponibles en el catálogo: ISORGAN, DECOMED",
    ):
        assert _ofrece_encargo([{"role": "assistant", "content": texto}]), texto
    # una lista de opciones NO es una negativa
    assert not _ofrece_encargo([{"role": "assistant", "content": "Listo, aquí tienes las opciones de omeprazol 👇"}])


def test_dos_mensajes_seguidos_no_abren_dos_turnos_a_la_vez():
    """El segundo flush espera a que termine el primero (no se duplica la respuesta)."""
    orden: list[str] = []
    en_curso = {"n": 0, "max": 0}

    async def on_flush(identity: str, items: list) -> None:
        en_curso["n"] += 1
        en_curso["max"] = max(en_curso["max"], en_curso["n"])
        orden.append(f"inicio:{[i for i in items]}")
        await asyncio.sleep(0.05)
        orden.append(f"fin:{[i for i in items]}")
        en_curso["n"] -= 1

    async def correr() -> None:
        c = Coalescer(0.01, on_flush)
        # dos ráfagas: la 2ª llega mientras la 1ª está corriendo
        c.add("wa:1", "a")
        await asyncio.sleep(0.03)   # ya venció el debounce → turno 1 en curso
        c.add("wa:1", "b")
        await asyncio.sleep(0.2)
        await c.aclose()

    asyncio.run(correr())
    assert en_curso["max"] == 1, f"dos turnos solapados: {orden}"
    assert orden == ["inicio:['a']", "fin:['a']", "inicio:['b']", "fin:['b']"], orden


def test_la_opcion_de_una_lista_que_ya_no_esta_no_se_busca():
    """Tras un reinicio, «¿cuánto cuesta la opción 1?» buscaba «opcion 1» en el catálogo,
    traía ACETAMINOFEN y el backstop lo metía al carrito (laboratorio, 2026-12-29)."""
    import asyncio

    from tests.test_comprension_termino import _runtime

    rt, _crm = _runtime([])  # catálogo vacío: si buscara, no habría nada que devolver
    rt.texto_cliente = "cuanto cuesta la opcion 1?"
    out = asyncio.run(rt._buscar_medicamento({"nombre": "opcion 1"}))
    assert (out or {}).get("error") == "referencia_a_lista", out
