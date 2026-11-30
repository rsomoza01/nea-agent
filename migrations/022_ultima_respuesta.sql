-- Última respuesta del agente en la conversación.
--
-- Para no repetir el MISMO texto dos turnos seguidos. Medido en el replay del provider
-- 33 contra el 04 (2026-11-30), hilo de armado de carrito:
--
--     cliente: "Que estoy ubicada en la sambisente con 53"
--     agente : "Para no darte un precio equivocado, dime cuál de las opciones que te mostré…"
--     cliente: "Ok"
--     agente : "Para no darte un precio equivocado, dime cuál de las opciones que te mostré…"
--     cliente: "🙄🙄"
--
-- El cliente lee la repetición literal como que el agente no lo escucha. Se guarda aquí el
-- último texto enviado (normalizado) para detectarlo en el punto único de envío.
ALTER TABLE bot_conversation
    ADD COLUMN IF NOT EXISTS last_reply_text TEXT;
