-- Sello de la OFERTA DE HANDOFF ("¿te comunico con un asistente?").
--
-- Cuando el agente no tiene un dato y ofrece pasar la conversación a un humano, el
-- cliente contesta "Sí" — y ese "Sí" caía en el guard de "carrito vacío + confirmación",
-- que respondía:
--     "Todavía no tienes nada en el pedido 🙂 Dime qué medicamento buscas…"
-- al cliente que acababa de aceptar el pase. Caso real (provider 36, 2026-11-28 12:53):
--     agente: "… Te puedo comunicar con un asistente de la farmacia… ¿Lo deseas?"
--     cliente: "Si"
--     agente: "Todavía no tienes nada en el pedido 🙂"
--
-- Se enciende cuando la respuesta del agente ofrece el pase y se apaga al confirmarlo
-- (se deriva de verdad) o al caducar (45 min).
ALTER TABLE bot_conversation
    ADD COLUMN IF NOT EXISTS handoff_ofrecido_at TIMESTAMPTZ;
