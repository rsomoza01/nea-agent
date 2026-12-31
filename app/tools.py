"""Herramientas del LLM: update_ficha, propose_slots, book_session, route_out, handoff.

La validación es server-side: `book_session` SOLO acepta slots previamente
ofrecidos (tabla offered_slots, comparación por epoch exacto). Un fallo del
CRM dentro de una tool regresa `{"ok": false, ...}` al LLM — nunca tumba el
turno.
"""
from __future__ import annotations

import asyncio
import difflib
import unicodedata
import logging
import os
import re
import time
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from app.crm import CrmConflict, CrmError, SlotTaken
from app.relevancia import (
    _SALES_FARMACEUTICAS,
    _es_letra_de_vitamina,
    _norm,
    _token_cabeza_farmaco,
    correccion_creible,
    es_relevante,
    es_relevante_estricto,
    filtrar_relevantes,
    hay_senal_de_farmaco,
    parece_presentacion_personal,
    tokens_farmaco,
)
from app.aliases import reescribir as _reescribir_alias
from app.application.adapters import ToolRuntimeEngineCatalogAdapter
from app.application.catalog_search import BuscarCatalogoUseCase
from app.application.contracts import CatalogSearchRequest
from app.application.order_workflow import (
    ConfirmarPedidoUseCase,
    nuevo_order_attempt_id,
)

# Palabras que revelan que el LLM alucinó una frase como término de búsqueda
# (backstops del prompt, mensajes de "unsupported", instrucciones, etc.).
_RUIDO_BUSQUEDA = re.compile(
    r"\b(unsupported|contenido|honesta|pidele|pídele|nota\s+de\s+voz|"
    r"lead\s+mando|mand[oó]\s+una\s+imagen|imagen\s+adjunta|puedes\s+ver|"
    r"tipo\s+de\s+contenido|consultan|solicitud|transcripci[oó]n|"
    r"disponibilidad|invent|cat[aá]logo\s+de\s+medicamento)\b",
    re.I,
)


def _termino_busqueda_plausible(term: str) -> bool:
    """Filtra términos basura que NO deben registrarse en med_queries.

    Un término plausible de medicamento es corto y sin palabras de ruido:
    'losartan 50', 'nifedipina 10 mg'. Un término basura suele ser una frase
    alucinada del LLM (backstop/OCR-instrucciones): 'lead mando contenido
    puedes ver tipo unsupported honesta pidele texto nota voz'.
    """
    t = (term or "").strip().lower()
    if not t:
        return False
    # Ruido explícito de alucinación / instrucciones del prompt.
    if _RUIDO_BUSQUEDA.search(t):
        return False
    # Un medicamento plausible tiene pocas palabras (marca + dosis + forma).
    tokens = re.findall(r"[a-záéíóúñü0-9.,]+(?:/[a-záéíóúñü0-9.,]+)?", t)
    if len(tokens) > 6:
        return False
    return True


# Muletillas del HABLA que nunca identifican un medicamento por sí solas. Una nota de voz
# trae cortesía y coletillas que el cliente jamás escribe como consulta ("buenos días mi
# amor... verdad?"), y el LLM las extrae como si fueran fármacos.
#
# NO se usa `_MULETILLAS_HABLA` de turn.py: tools.py no puede importarlo (import circular).
#
# LISTA MEDIDA CONTRA EL CATÁLOGO REAL: contiene solo las palabras que NO son token de
# ningún producto del catálogo (33 de 35 verificadas). Se EXCLUYERON deliberadamente:
#   'mi'   → token real de 'PAÑAL MI BEBE'
#   'dias' → token real de 'DYMAZOL 6 DIAS'
#   'sol'  → token real de 11 productos ('ACETAMINOFEN SOL GOTAS')
# Un cliente que busque 'dias' o 'sol' solo no debe perder su producto.
#
# El gate exige que TODOS los tokens del término sean muletillas, así que 'venda sol' y
# 'dymazol 6 dias' siguen pasando (tienen un token con cuerpo de fármaco).
_MULETILLAS_HABLA_GATE = {
    "amor", "verdad", "cierto", "buenas", "buenos", "tardes", "noches",
    "saludos", "hola", "mijo", "mija", "linda", "lindo", "corazon",
    "disculpe", "disculpa", "permiso", "mire", "mira", "vea", "oiga",
    "favor", "porfa", "gracias", "agradezco", "amable", "regalame", "deme",
    "entonces", "pues", "bueno", "okey", "okay",
}

# Muletillas que TAMBIÉN son token de algún producto real ('mi' en 'PAÑAL MI BEBE', 'dias'
# en 'DYMAZOL 6 DIAS'). Cuentan para rechazar un término MULTIPALABRA ('buenos dias', 'mi
# amor' — el saludo completo), pero NUNCA por sí solas: si el cliente escribe 'dias' o 'mi'
# a secas, su producto existe y hay que buscarlo.
_MULETILLAS_DEBILES = {"mi", "dias"}


def _es_solo_muletilla_habla(term: str) -> bool:
    """True si el término es SOLO cortesía/coletilla del habla, no un medicamento.

    Caso real (conv 2834, provider 27): el cliente mandó una nota de voz —
    "Buenos días mi amor, en qué precio tienen la venda sol? La caja trae dos, verdad?" —
    y el LLM extrajo dos "medicamentos" que son el saludo y la coletilla. Se consultaron y
    el cliente recibió:
        ⚠️ No disponibles en el catálogo: DÍAS AMOR, VERDAD
    Ni 'amor' ni 'verdad' son productos: medido contra el catálogo, no son token de NINGÚN
    nombre de producto.

    REGLA: todos los tokens son muletillas, con DOS salvedades medidas:
      - un token FUERTE solo ('amor', 'gracias') → rechaza;
      - un token DÉBIL solo ('dias', 'mi') → NO rechaza, porque 'DYMAZOL 6 DIAS' y
        'PAÑAL MI BEBE' existen y el cliente escribiría eso literal;
      - varios tokens, todos muletillas ('buenos dias', 'mi amor') → rechaza (es el saludo
        completo; ninguno de sus tokens identifica un fármaco por separado).

    Se exige que TODOS sean muletillas: 'venda sol' y 'dymazol 6 dias' siguen pasando
    porque tienen un token con cuerpo de fármaco.
    """
    palabras = re.findall(r"[a-z0-9]+", _normalizar_tildes((term or "").lower()))
    if not palabras:
        return False
    todas = _MULETILLAS_HABLA_GATE | _MULETILLAS_DEBILES
    if not all(w in todas for w in palabras):
        return False
    # Un token DÉBIL solo no basta para rechazar: su producto existe en el catálogo.
    if len(palabras) == 1 and palabras[0] in _MULETILLAS_DEBILES:
        return False
    return True


# Saludos y cortesía que NUNCA son un medicamento. Si el LLM llama
# buscar_medicamento con un término que es SOLO esto (p. ej. "saludos",
# "buen día"), es un error del modelo: no hay que buscar en el catálogo ni
# devolver una lista de productos irrelevantes. Se responde con un saludo.
_SALUDOS = {
    "hola", "buenas", "buen", "buenos", "buena", "buen dia", "buenos dias",
    "buenas tardes", "buenas noches", "saludos", "saludo", "que tal", "que tal",
    "como estas", "como esta", "como estas", "como va", "epa", "hey", "ey",
    "holi", "holis", "buen dia", "buenas", "saludos cordiales", "cordial",
    "gracias", "por favor", "favor", "ok", "okey", "okay", "vale", "listo",
    "perfecto", "genial", "excelente", "bien", "bueno", "buena", "si", "no",
    "hola buenas", "hola buenos dias", "hola buenas tardes", "buen dia saludos",
}


def _es_solo_saludo(term: str) -> bool:
    """True si el término es SOLO saludos/cortesía (no un medicamento).

    'saludos' → True. 'losartan 50' → False. 'buen dia, saludos' → True.
    Normaliza a minúsculas, quita tildes y puntuación; compara contra _SALUDOS.
    """
    t = (term or "").strip().lower()
    if not t:
        return False
    # Quitar tildes (el set _SALUDOS está sin tildes: 'dia', 'como estas').
    t = t.replace("á", "a").replace("é", "e").replace("í", "i").replace("ó", "o").replace("ú", "u")
    # Quitar puntuación y normalizar espacios.
    t = re.sub(r"[^a-z0-9\s]", " ", t)
    t = re.sub(r"\s+", " ", t).strip()
    if not t:
        return False
    # El término completo es un saludo conocido.
    if t in _SALUDOS:
        return True
    # Todas las palabras son saludos/cortesía (p. ej. "buen dia saludos").
    palabras = set(t.split())
    return bool(palabras) and palabras <= _SALUDOS


# Palabras funcionales del español que NO son parte de un medicamento. Usadas
# por _termino_es_medicamento_plausible para rechazar frases enteras del
# cliente que el backstop intenta buscar como si fueran medicamentos (p. ej.
# 'caja cada uno', 'medicamento llega vencido cambian', 'van responder').
# VOCATIVO / CARIÑO: el cliente saluda y llama al agente "mi amor", "corazón", "cariño".
# Caso real (provider 32, 2026-10-29): "Buenas tardes!! Mi amor que precio tiene la
# nitrofurantoina de 50mg y la vitamina C" → el agente buscó 'AMOR NITROFURANTOINA 50MG',
# avisó "No tengo NITROFURANTOINA. De AMOR 50MG hay esto" y cotizó TE AMO PRESERV. 3PCS.
VOCATIVOS = {
    "amor", "cariño", "carino", "corazon", "corazón", "bebe", "bebé", "preciosa",
    "precioso", "linda", "lindo", "hermosa", "hermoso", "bonita", "bonito",
    "principe", "príncipe", "reina", "rey", "amiga", "amigo", "senora", "señora",
    "senor", "señor", "doctor", "doctora", "licenciada", "licenciado", "jefe", "jefa",
    "vecina", "vecino", "pana", "panita", "compatriota",
}
# INTENCIÓN DE COMPRA: no es un medicamento.
INTENCION_COMPRA = {
    "quiero", "queria", "quería", "quisiera", "querer", "querría", "querria",
    "deseo", "deseamos", "llevo", "llevare", "llevaré", "llevaria", "llevaría",
    "apartame", "apártame", "separame", "sepárame", "encargame", "encárgame",
}
# REFERENCIA A LA LISTA ANTERIOR: 'de la opción 9', 'la número 3'.
REFERENCIA_LISTA = {
    "opcion", "opción", "opciones", "opcioncita", "numerito",
}

# «¿PODRÍAS MOSTRARME MÁS OPCIONES?»: PETICIÓN sobre la respuesta anterior, no un
# medicamento. Gemelo de turn._FILLER (ver el comentario largo allí): sin estos verbos,
# 'mostrame' / 'otras' / 'alternativas' se buscan como si fueran un fármaco.
PETICION_OPCIONES = {
    "mostrar", "mostrarme", "mostrame", "muestrame", "muéstrame", "mostrarte",
    "muestre", "muestren", "muestrenme", "muestrame", "muestras",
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
POR_SEPARADO = {
    "separado", "separada", "separados", "separadas", "suelto", "suelta", "sueltos",
    "sueltas", "individual", "individuales", "independiente", "independientes", "aparte",
}

# «NO ENTENDÍ» — el cliente pide una ACLARACIÓN, no un medicamento. Sin esto, "No entendí??
# Solo lo tienes por separado?" se buscaba como 'ENTENDI SEPARADO' (provider 32, 2026-10-29).
COMPRENSION = {
    "entendi", "entiendo", "entender", "entendido", "entendiste", "entendieron",
    "comprendi", "comprendo", "comprender", "comprendido", "comprende",
    "repite", "repites", "repetir", "repitas", "reitero", "reiteras",
    "explicame", "explicar", "explicas", "explicacion", "aclarame", "aclarar", "aclaracion",
    "confundi", "confundido", "confundida", "duda", "dudas",
}

# FELICITACIONES / DESPEDIDA DE BUENAS NOCHES: "Feliz noche, ¿el precio de la buscapina?"
# no es un medicamento llamado "FELIZ NOCHE BUSCAPINA" (provider 32, 2026-10-29).
FELICITACION = {
    "feliz", "felicidad", "felices", "abrazo", "abrazos", "beso", "besitos", "besos",
    "bendiciones", "bendicion", "próspero", "prospero", "prospera", "éxito", "exito",
    "exitos", "excelente", "excelentes", "lindas", "hermosos", "bonita", "bonito",
}

# SALUDOS DE TIEMPO EN SINGULAR: "buenas noches" ya estaba, el 'noche' suelto y
# 'feliz noche' no. Son la misma muletilla (provider 32, 2026-10-29).
SALUDO_TIEMPO = {
    "noche", "tarde", "dia", "día", "manana", "mañana", "madrugada",
    "nochecita", "medio dia", "medio dia",
}

# BENDICIONES AL SALUDAR: "Hola buen día, Dios le bendiga" no es una línea de productos
# (provider 32, 2026-10-30: el agente cotizó COLLAR DIOS / COLLAR PERLA FE CORAZON DIOS
# para una receta de 5 medicamentos que venía en la foto).
BENDICIONES = {
    "dios", "diosito", "bendiga", "bendice", "bendecir", "bendecida", "bendecido",
    "bendecidos", "jesus", "jesús", "cristo", "virgen", "amen", "amén", "salmo",
    "oracion", "oración", "bendicion", "bendiciones",
}

# «ME DAN EL PRESUPUESTO DE ESTOS MEDICAMENTOS»: el verbo de la petición y el
# demostrativo no son el nombre de nada. Sin esto quedaba 'dad estos' como término
# (provider 32, 2026-10-30).
DEMOSTRATIVOS = {
    "dad", "dan", "dame", "danos", "da", "den", "denme", "deme", "darme", "darnos",
    "estos", "estas", "este", "esta", "esto", "esos", "esas", "eso", "aquel",
    "aquellos", "aquellas", "aquella", "dichos", "dichas", "mencionados",
    "mencionadas", "indicados", "indicadas", "referidos", "referidas", "antelacion",
    "antelación", "sus", "mis",
}

# PETICIÓN DE ENVÍO: "quiero que me lo envíen" no es el nombre de un medicamento. Sin esto,
# el término quedaba en 'envien' y el agente buscaba en el catálogo (provider 19, 2026-10-31).
ENVIO = {
    "envio", "envios", "enviar", "enviarlo", "enviarla", "envien", "envienme", "enviame",
    "envian", "envias", "envia", "envie", "mandar", "mandarlo", "mandarla", "manden",
    "mandenme", "mandame", "mandan", "mandas", "manda", "despacho", "despachar",
    "despachenme", "motorizado", "delivery", "domicilio",
}

# PRISA Y MODO DE LA COTIZACIÓN: el cliente dice CÓMO o CON QUÉ APURO quiere el producto,
# no cuál es. Misma familia que ENVIO/POR_SEPARADO: si no están, el matcher difuso los
# busca en el catálogo y el cliente lee «⚠️ No disponibles: URGENCIA» o «TANTO JUNTOS».
PRISA_MODO = {
    "urgencia", "urgente", "urgentes", "urgentemente", "urge", "prisa", "apuro",
    "apuros", "antemano", "tanto", "juntos", "juntas", "conjunto", "combinado",
    "combinada", "combinados", "combinadas", "ambos", "ambas",
}

_PALABRAS_FUNCIONALES = {
    # LA FRASE CON LA QUE EL CLIENTE HABLA DEL ENVASE Y DEL LABORATORIO no es el nombre del
    # medicamento: «…EN LA CAJA DICE ALPRAN QUE ES EL NOMBRE QUE LE PONE EL LABORATORIO»
    # terminaba cotizando «⚠️ No disponibles en el catálogo: PONE LABORATORIO» y, en el turno
    # anterior, «creo haber leído …» se buscaba como «creo haber clonazepam» (provider 36,
    # 2026-12-18 08:20-08:24).
    "creo", "creemos", "haber", "leido", "leído", "lei", "leí", "dice", "dicen",
    "pone", "ponen", "nombre", "nombres", "caja", "cajas", "laboratorio", "labs",
    "fabricante", "aclara", "aclarar", "aclare", "aclaro", "aclaran",
    "interesada", "interesado", "interesa", "interesante",
    "principio", "activo", "generico", "comercial",
    # LA DESCRIPCIÓN DEL EMPAQUE NO ES EL NOMBRE: «la que trae 10 pastillas» dejaba el término
    # «trae» y «cripsomet 50/500mg caja blanca con verde» dejaba «blanca verde»; el aviso salía
    # «⚠️ No disponibles en el catálogo: TRAE, BLANCA» (provider 36, 2026-12-30 18:57).
    "trae", "traen", "viene", "vienen", "color", "colores", "cajita",
    "blanco", "blanca", "blancos", "blancas",
    "negro", "negra", "negros", "negras",
    "rojo", "roja", "rojos", "rojas",
    "verde", "verdes", "azul", "azules", "amarillo", "amarilla", "amarillos",
    "rosado", "rosada", "morado", "morada", "gris", "grises", "celeste", "beige",
    "transparente", "transparentes", "dorado", "dorada", "plateado", "plateada",
    # «No tienen ningún omega?» se buscaba como «ningun omega» → 0 resultados y el agente
    # contestaba «⚠️ No tengo NINGÚN OMEGA?» cuando el catálogo SÍ tiene
    # OMEGA 3,6,9 1000 MG X 60CAPS HERBAPLANT (provider 36, 2026-12-29 11:51).
    # «Es granulada esa Diclofenac es igual?» → el término salía «DICLOFENAC IGUAL» y el aviso
    # «⚠️ No tengo DICLOFENAC IGUAL en polvo» (provider 36, 2026-12-29 17:53).
    "igual", "iguales", "igualito", "mismo", "misma", "mismos", "mismas", "parecido",
    "parecida", "equivalente", "equivalentes",
    # «PARA NEBULIZAR» es el rótulo del grupo de las soluciones para inhalación: no está en
    # los títulos («SOL. INH») y el guard de encabezados borraba la lista entera (2026-12-30).
    "nebulizar", "nebuliza", "nebular", "nebulizacion", "nebulización", "nebulizador",
    "ningun", "ningún", "ninguna", "ninguno", "ningunos", "ningunas", "nada", "algun",
    "algún", "alguna", "alguno", "algunos", "algunas",
    # «Favor cotizar los siguientes medicamentos» / «requiere medicinas»: el aviso salió como
    # «⚠️ No tengo REQUIERE MEDICINAS» en una cotización de ocho (provider 36, 2026-12-19 14:04).
    "requiere", "requieren", "requerimos", "necesita", "necesitan", "medicinas", "medicamentos",
    # CORTESÍA MAL ESCRITA: «Disculoa ese tambien lo tendras??» cotizó «⚠️ No tengo DISCULOA»
    # (provider 36, 2026-12-19 09:32).
    # MARCADORES DE AÑADIDO: «Dime el precio y ANEXO vitamina B12» encabezaba el grupo como
    # «ANEXO VITAMINA B12» (provider 36, 2026-12-23 14:22).
    "anexo", "anexa", "anexar", "anado", "añado", "anadir", "añadir", "agrego", "agregar",
    "agregame", "agrégame", "ademas", "además", "aparte", "tambien", "también",
    "disculoa", "disculpa", "disculpas", "disculpe", "disculpen", "disculpo", "disculparme",
    "perdon", "perdón", "perdone", "perdona", "tendras", "tendrás", "tendre", "tendré",
    # REFERENCIAS DE LUGAR: no son fármacos. «En l antigua saas» / «De ka esquina» / «De unare» /
    # «Por el puentesito» se buscaron en el catálogo y el agente llegó a cotizar una faja
    # abdominal (provider 36, 2026-12-19 09:37).
    "antigua", "saas", "esquina", "esquinas", "unare", "puentesito", "puente", "exacto",
    "aja", "sector", "avenida", "calle", "callejon", "carrera", "cruce", "frente", "cerca",
    "zona", "municipio", "ciudad", "local", "edificio", "torre", "centro", "comercial",
    "redoma", "semáforo", "semaforo", "bajada", "subida", "cuadra", "manzana", "al lado",
    "cotizar", "cotizacion", "cotización", "siguientes", "favor", "favorcito", "lista",
    # NOTA DE VOZ MAL TRANSCRITA. «Buenos días, una, un formación, tendrá estás pastillas, y,
    # cuánto cuestan, caricel» se contestó «⚠️ No disponibles en el catálogo: FORMACION» y el
    # medicamento real (CARICEL) ni se buscó (provider 36, 2026-12-18 11:32).
    "formacion", "formación", "informacion", "información", "informe",
    # INSTRUCCIONES DEL MARCADOR DE MULTIMEDIA que se colaban al término:
    # «⚠️ No tengo CLIENTE. ¿Me confirmas el nombre…?» (provider 36, 2026-12-18 12:27).
    "cliente", "clienta", "lead", "adjunta", "adjunto", "consultalo", "consultelo",
    "inventes", "disponibilidad", "buscar_medicamento", "catalogo", "imagen",
    "tendra", "tendrá", "tendran", "tendrán", "tendre", "tendré",
    "estas", "estás", "estos", "estas", "cuanto", "cuánto", "cuanta", "cuánta",
    "cuesta", "cuestan", "costar", "costo", "cuesta", "precios", "pastilla", "pastillas",
    # PRISA Y MODO DE COTIZAR: no son el nombre de nada. «Estoy buscando este medicamento
    # con urgencia» dejaba 'urgencia' como término buscable (provider 36, 2026-12-12) y
    # «— tanto por separado como juntos —» producía «No disponibles: TANTO JUNTOS».
    *PRISA_MODO,
    # FRASE DE CONSULTA: el cliente anuncia la lista antes de enumerarla. No es un
    # medicamento y no puede encabezar el título ni la búsqueda (el cliente vería
    # "⚠️ No disponibles: COTIZAR SIGUIENTES MEDICAMENTOS"). MEDIDO: 0 productos reales
    # en los 7 providers activos; los aciertos de 'cotizar' (CORTAUÑA) y 'presupuesto'
    # (PRESTOBARBA) eran falsos positivos del matcher difuso.
    "cotizar", "cotizame", "cotizacion", "cotizaciones", "cotizarlos",
    "siguiente", "siguientes", "presupuesto",
    # Vocativo, intención de compra y referencia a la lista: NO son el nombre de nada.
    *VOCATIVOS, *INTENCION_COMPRA, *REFERENCIA_LISTA,
    *PETICION_OPCIONES,
    *POR_SEPARADO,
    *COMPRENSION,
    *FELICITACION,
    *SALUDO_TIEMPO,
    *BENDICIONES,
    *DEMOSTRATIVOS,
    *ENVIO,
    "agregame", "agrégame", "agrega", "agregas", "agregar", "agregale", "añademe",
    "anademe", "añade", "anade", "añadir", "ponme", "meteme", "sumame", "súmame",
    "incluyeme", "adiciona", "apuntame", "apúntame",
    "pedido", "pedidos",
    # 'resumen' no es un medicamento (ver el gemelo en turn.py::_FILLER).
    "resumen", "resumenes", "resúmenes",
    # 'costo'/'porf' tampoco: 'porf' casa con el "POR" de AMPICILINA "POR 1 AMPOLLA" y
    # ANTILAX "POR 10 TABLETAS" (ver el gemelo en turn.py::_FILLER).
    "porf", "porfa", "porfavor", "porfis", "favorcito",
    "costo", "costos", "costar", "costaria", "costarían", "costaban",
    "van", "vamos", "respondo", "responder", "respuesta", "necesito",
    "quiero", "quieres", "quiere", "busco", "busca", "buscan", "buscar",
    "tienes", "tiene", "tienen", "tener", "hay", "es", "son", "estan", "esta",
    "estoy", "del", "dela", "al", "que", "cual", "como", "cuando", "donde",
    "me", "mi", "tu", "te", "se", "lo", "la", "los", "las", "le", "les", "nos",
    "uno", "una", "unos", "unas", "para", "por", "con", "sin", "sobre", "hasta",
    "cada", "todo", "toda", "todos", "todas", "algo", "alguien", "nada", "nadie",
    "ello", "este", "esta", "esto", "estos", "estas", "ese", "esa", "eso",
    "caja", "cajas", "unidad", "unidades", "blister", "paquete", "compra",
    "comprar", "venden", "precio", "precios", "cuanto", "cuesta", "cuestan",
    "disponible", "disponibles", "tengo", "tienen", "traen", "mande", "dime",
    "diga", "dian", "digas", "puedes", "puede", "podrias", "podria", "favor",
    "gracias", "solo", "sola", "solamente", "mas", "menos", "mucho", "mucha",
    "bueno", "buena", "bien", "porfavor", "okey", "ok", "vale", "listo",
    # RÓTULOS DEL CAMPO: el OCR devuelve la etiqueta pegada al contenido
    # ('nombre del medicamento fexofenadina clorhidrato calox'). Sin 'nombre' aquí, el
    # término que llega al catálogo lleva la etiqueta y el filtro de laboratorio no
    # reconoce la marca. Caso real (provider 32, 2026-10-27).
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
    # ADVERBIOS/CUANTIFICADORES del habla: 'gracias, muy amable' dejaba el término 'muy'
    # y el matcher difuso lo apoyaba en cualquier cosa.
    # EL EQUIPO / EL PERSONAL: pedir el pase no nombra un producto. 'derivalo al equipo'
    # dejaba 'equipo' como término de búsqueda.
    "equipo", "staff", "asesor", "asesora", "supervisor", "encargado", "encargada",
    "muy", "tan", "bastante", "demasiado", "algo", "mucho", "mucha", "muchos", "muchas",
    "poco", "poca", "pocos", "pocas", "tambien", "también", "solo", "solamente",
    "plaquita", "plaquitas", "tirita", "tiritas",
    "aparato", "aparatos", "equipo", "maquina", "maquinita",
    "estuche", "maletin", "cargador", "cable", "bateria", "baterias",
    "adaptador", "funda", "repuesto", "repuestos",

    "medicamento", "medicamentos", "consulta", "consultar", "opcion", "opciones",
    "economico", "economica", "barato", "barata", "costo", "oferta",
    # Verbos/nombres de FRASE del cliente (reclamos, garantías, entregas).
    "van", "responda", "responden", "respondan", "solucion", "solucionar",
    "arreglar", "llega", "llegar", "llegue", "vencio", "vencido", "vencida",
    "cambio", "cambian", "cambien", "cambiar", "controlado", "controlada",
    "manejan", "maneja", "manejar", "receta", "recetas", "abuela", "domicilio",
    "entrega", "entregar", "domingo", "domingos", "hacen", "hacer", "hace",
    "quieren", "pienso", "espero", "problema", "problemas", "pasar",
    "generico", "generica", "marca", "presentacion", "mas", "mejor",
    # Muletillas venezolanas/mexicanas de arranque que NO son fármaco.
    "oiga", "oigan", "epa", "hey", "ey", "mira", "miren", "che", "wey", "vale",
    "epa", "eh", "ah", "uy",
    # Conceptos que NO son medicamentos (preguntas generales de precios,
    # comparadores, catálogos, servicios). Si el término se reduce a esto, no
    # es una consulta de medicamento.
    "comparador", "comparadores", "catalogo", "catalogos", "listado", "lista",
    "precios", "precio", "tarifa", "tarifas", "servicio", "servicios", "info",
    "informacion", "ayuda", "ayudar", "atencion", "atender", "contacto",
    "contactar", "horario", "horarios", "ubicacion", "direccion", "telefono",
    "whatsapp", "web", "pagina", "tienda", "farmacia", "negocio", "producto",
    "productos", "stock", "inventario", "disponibilidad", "existencias",
    # Referencias a la IMAGEN que mandó el cliente. NO son fármacos, y buscarlas
    # en el catálogo devuelve basura por SUBSTRING: 'foto' matchea 'FOTORRETIN'
    # (un oftálmico), y el agente respondía "sí, tengo el producto de la foto"
    # mostrando ese oftálmico ante la foto de unos óvulos vaginales. Caso real
    # provider 19 (2026-10). El producto de la imagen se busca con el OCR, nunca
    # con estas palabras.
    "foto", "fotos", "imagen", "imagenes", "adjunto", "adjuntos", "captura",
    "pantallazo", "envie", "envio", "enviaste", "mande", "mandaste", "muestro",
    "muestra", "aparece", "figura", "ve", "ven", "ahi", "arriba", "anexo",
    "anexa", "mandado", "mandada", "enviado", "enviada",
    # Cortesía/negación/despedida: NUNCA son fármacos, y buscarlas devuelve basura
    # (el splitter de listas partía "no las voy a comprar y disculpe" y buscaba
    # 'voy comprar' y 'disculpe' como medicamentos). El guard
    # `_es_negativa_o_despedida` corta ese camino; esta lista protege además el
    # camino en que el LLM decide buscar por su cuenta.
    "voy", "vas", "vamos", "disculpe", "disculpa", "disculpen", "perdone",
    "perdon", "molestia", "siento", "lamento", "interesa", "interesada",
    "interesado", "comprar", "compro", "comprare", "olvidalo", "dejalo",
    # Conceptos de negocio/contrato/chat que NO son medicamentos. Un mensaje
    # como "mañana conversamos para dar inicio formal del contrato de la
    # página y el chat y el comparador" NO es una receta.
    "chat", "contrato", "contratos", "conversamos", "conversar", "inicio",
    "formal", "pagina", "paginas", "mañana", "manana", "dar", "damos",
    # Verbos/estados de consulta general que no son fármaco.
    "interesada", "interesado", "interes", "indicar", "indica", "indicame",
    "saber", "sabes", "conocer", "conozco", "averiguar", "consultar", "preguntar",
    "pregunta", "quiero", "quisiera", "necesito", "buscar", "buscando",
    # FORMAS VERBALES CON LAS QUE EL CLIENTE PREGUNTA, no filtradas antes.
    #
    # MEDIDO contra el catálogo real (provider 19): NINGUNA de estas 48 formas aparece como
    # palabra completa dentro de un nombre de producto, así que rechazarlas no borra ningún
    # término legítimo. (Mismo método que con las muletillas: 'sol', 'pedi', 'dias', 'mi' se
    # quedaron FUERA del gate precisamente por ser tokens reales.)
    #
    # Caso real (conv 2109, provider 19, 17:24:38):
    #     cliente: "Ya me diste el precio, gracias"     (una CORTESÍA: ya tenía el precio)
    #     LLM    : buscar_medicamento('diste')  -> 1 resultado
    #     agente : "Asumí que buscas DISCOLAYTE 👍" + COLAYTE SOBRE X 69,7 GR DISCOLAYTE
    # 'diste' pasó el gate porque NO estaba aquí, así que contaba como palabra "sustantiva";
    # el matcher difuso lo llevó a DISCOLAYTE (la marca dentro de 'COLAYTE ... DISCOLAYTE'),
    # una marca que el CLIENTE NUNCA ESCRIBIÓ. Otro tanto con 'sale' (11:11:03, 3 resultados).
    #
    # dar
    "diste", "distes", "dio", "dieron", "das", "dan", "denme", "darme", "darte",
    # salir / costar / valer
    "sale", "salen", "salio", "salió", "costaba", "cuesta", "cuestan",
    "valia", "valía", "valen", "costaria", "costaría",
    # tener / haber / poder
    "tenia", "tenía", "tuviera", "habia", "había", "podría",
    # decir / querer / necesitar
    "dice", "dijo", "dame", "queria", "quería", "necesitaba",
    # cortesía
    "porfa", "cuánto",
}

# Palabras que delatan un ACCESORIO/insumo médico, NO un medicamento. El
# fallback por principio activo (p. ej. 'lantus' → 'insulina') puede devolver
# accesorios (jeringas, agujas, tiras) que NO son el fármaco que el cliente
# pidió. Si tras filtrar solo quedan accesorios, el agente debe decir
# honestamente que el medicamento no está disponible y escalar, en vez de
# ofrecer una jeringa como si fuera la respuesta a 'Lantus'.
_ACCESORIOS_MEDICOS = {
    "jeringa", "jeringas", "aguja", "agujas", "tira", "tiras", "glucotest",
    "glucómetro", "glucometro", "lanceta", "lancetas", "tirilla",
    "tirillas", "test", "prueba", "pruebas",
}


# Tokens de DOSIS y ENVASE: no aportan nombre de fármaco, pero tampoco convierten un
# medicamento en una frase. Se usan para no descartar términos largos LEGÍTIMOS como
# 'glimepiride 4 mg 30 tab' (ver _termino_es_medicamento_plausible).
_TOKENS_DE_DOSIS = {
    "mg", "ml", "mcg", "g", "gr", "gramos", "cc", "ui", "kg", "meq",
    "tab", "tabs", "tableta", "tabletas", "comp", "comprimido", "comprimidos",
    "cap", "caps", "capsula", "capsulas", "jbe", "jarabe", "susp", "sol", "sob",
    "unid", "unidad", "unidades", "amp", "ampolla", "fco", "cja",
}


# F15 — evidencia FUERTE de que un término es un producto (no paga llamada a la capa).
_FORMAS_EVIDENCIA = {
    "jarabe", "crema", "gotas", "tabletas", "tableta", "capsulas", "capsula", "cap",
    "tab", "suspension", "solucion", "inyectable", "ampolla", "ampollas", "supositorio",
    "ovulos", "ovulo", "pomada", "gel", "spray", "polvo", "sobre", "sobres", "locion",
    "shampoo", "champu", "jabon", "unguento", "colirio", "grageas", "comprimidos",
}
_UNIDADES_EVIDENCIA = {"mg", "ml", "mcg", "gr", "g", "ui", "iu", "cc", "%"}


def _tiene_evidencia_de_producto(nombre: str) -> bool:
    """¿El término trae dosis o una forma farmacéutica?

    Es el atajo de la autorización central (F15): con esta evidencia el término es un
    producto en la práctica totalidad de los casos y no se gasta una llamada a la capa.
    Cubre la dosis pegada («losartan 50mg») y el número de dosis suelto («vitamina c 500»).

    F15.1 — el número suelto SOLO cuenta como dosis si el término es corto (≤3 tokens) y
    la cifra es de presentación (2-4 dígitos). Antes cualquier número de 2+ cifras valía:
    «maria fernandez cmp 45231» (nombre + colegiatura — el texto que el OCR de una receta
    pone delante del modelo) se autorizaba sin pasar por la capa y llegaba al catálogo.
    Una cédula, un colegiado o un código tienen 5+ cifras y no son dosis.
    """
    tokens = re.findall(r"[a-z0-9%.]+", (nombre or "").lower())
    if any(t in _FORMAS_EVIDENCIA for t in tokens):
        return True
    for i, t in enumerate(tokens):
        # Dosis pegada: '50mg', '500ui', '10ml'…
        if re.fullmatch(r"\d+(mg|ml|mcg|gr|g|ui|iu|cc)", t):
            return True
        # Dosis con unidad separada: '50 mg'
        if t.isdigit() and i + 1 < len(tokens) and tokens[i + 1] in _UNIDADES_EVIDENCIA:
            return True
        # Número de presentación/dosis ('500', '850') en un término corto.
        if t.isdigit() and 2 <= len(t) <= 4 and len(tokens) <= 3:
            return True
    return False


def _clave_termino(nombre: str) -> str:
    """Clave de comparación de términos de búsqueda (F15.1).

    Normaliza mayúsculas, tildes y espacios: `'LOSARTAN  50'` == `'losartan 50'`. Los
    dos casos que importan son el MISMO término (reutiliza la autorización del turno,
    sin volver a pagar una llamada) y un término DISTINTO (decisión nueva).
    """
    limpio = _normalizar_tildes((nombre or "").strip().lower())
    return re.sub(r"\s+", " ", limpio).strip()


def _tokens_termino(nombre: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", _clave_termino(nombre)))


def _mismo_producto(a: str, b: str) -> bool:
    """¿Los dos términos hablan del MISMO producto? (F15.1)

    Iguales, o uno contenido en el otro por tokens («losartan 50 mg» ⊃ «losartan 50»,
    «macrodantina 100» ⊂ «macrodantina 100 mg»). Evita pagar una llamada de la capa
    cuando el modelo solo cambió el formato del término que la comprensión ya aprobó,
    y deja FUERA lo que no está en el mensaje del cliente («vitamina» tras aprobar
    «vivacina»): eso lo vuelve a decidir la capa.
    """
    ta, tb = _tokens_termino(a), _tokens_termino(b)
    if not ta or not tb:
        return False
    return ta == tb or ta <= tb or tb <= ta


# Muletillas y verbos de la CONVERSACIÓN: no son parte del nombre de nada.
#
# Caso real (provider 36, 2026-12-11 18:26). El cliente aclaraba la forma del cefadroxilo que
# acababa de ver:
#
#     "Está pastilla amiga, Pero la necesito es en pastilla osea tabletas, (no puede ser capsulas)"
#
# y el agente troceó esa frase en DOS «medicamentos»:
#
#     ⚠️ No disponibles en el catálogo: PASTILLA OSEA
#     SER  ⚠️ No tengo SER en cápsulas. Lo tengo en: tabletas.
#     💊 1. SERVILLETAS MIMLOT X160UND … (13 productos ajenos bajo el título SER)
#
# «osea» (o sea), «ser», «aver» (a ver), «ver», «necesito»… son ruido conversacional: si un
# término se queda SOLO con esto, no es un medicamento y no se busca.
# Sustantivos corrientes que NO son medicamento (para no buscarlos como fármaco).
_NO_PRODUCTO_COMUN = {
    "farmacia", "medicamento", "medicamentos", "medicina", "medicinas", "producto",
    "productos", "manana", "tarde", "noche", "noche", "dia", "dias", "semana", "hoy",
    "precio", "precios", "costo", "disponibilidad", "atencion", "gentil", "equivocado",
    "equivocada", "realmente", "favor", "gracias", "saludo", "saludos", "señora",
}

_MULETILLAS_CONVERSACION = {
    # «tendrá disponible Benutrex ampolla» → el aviso decía «No tengo DISPONIBLE BENUTREX».
    # No es parte del nombre del medicamento (provider 36, 2026-12-26).
    "disponible", "disponibles", "disponibilidad", "tendra", "tendran", "tendras",
    # o sea / es decir
    "osea", "sea", "decir", "digo", "digamos",
    # verbos copulativos y de necesidad
    "ser", "es", "son", "era", "sera", "seria", "necesito", "necesita", "necesitaba",
    # Grafías reales de WhatsApp: 'nececito' se buscaba como fármaco.
    "nececito", "nesesito", "nesecito", "nesecitaria", "ocupo", "requiero",
    "busco", "busca", "buscando", "buscamos", "queria", "quería", "quisiera",
    # «no la HEMOS CONSEGUIDO»: la frase de seguimiento del cliente se cotizaba como
    # medicamento ausente (provider 36, 2026-12-17 15:21).
    # «…EN LA CAJA DICE ALPRAN QUE ES EL NOMBRE QUE LE PONE EL LABORATORIO» terminó cotizando
    # «⚠️ No disponibles: PONE LABORATORIO» (provider 36, 2026-12-18 08:24).
    "creo", "creemos", "haber", "leido", "leído", "lei", "leí", "dice", "dicen", "decir",
    "pone", "ponen", "nombre", "caja", "cajas", "laboratorio", "fabricante", "aclara",
    "aclarar", "aclare", "aclaro", "interesada", "interesado", "interesa", "interesante",
    "hemos", "conseguido", "conseguir", "conseguimos", "encontrado", "encontramos",
    "hallado", "urgente", "urgencia", "partes", "lados", "todos", "todas",
    "quiero", "quiere", "quisiera", "puede", "puedes", "podria", "podrias", "debe",
    # mira / ver
    "ver", "aver", "ve", "vea", "veamos", "mira", "mire", "fijate", "revisa", "si",
    # trato y relleno
    "amiga", "amigo", "senor", "senora", "porfa", "favor", "solo", "solamente",
    # SALUDO Y CORTESÍA: no son medicamentos. Caso real (provider 36, 2026-12-16 07:18):
    # «Bendición mis señores 🙏 necesito precio de…» contestado con
    #     ⚠️ No disponibles en el catálogo: SEÑORES, …, AGRADECIDA
    # El cliente lee que la farmacia «no tiene» un señor y una agradecida.
    "senores", "señores", "senoras", "señoras", "bendicion", "bendición", "bendiciones",
    # Grafías de WhatsApp de «buenas»: «Hola BURNAS tardes» llegó a la respuesta como parte
    # del nombre del medicamento (provider 36, 2026-12-16 16:13).
    "burnas", "bunas", "buens", "bnas", "bnaas", "bueans", "dias", "días",
    "agradecida", "agradecido", "agradecidas", "agradecidos", "gracias", "dios",
    "doctor", "doctora", "doctores", "licenciada", "licenciado", "hermano", "hermana",
    "familia", "mis", "muchas", "mucho", "gusto", "saludos", "saludo", "buenas", "buenos",
    "tardes", "noches", "estimada", "estimado", "apreciada", "apreciado", "cordial",
    # «¿TIENEN Tiroxin 100?»: el verbo de la consulta no puede contar como parte del nombre,
    # o el agente contesta «No tengo TIROXIN» teniéndolo (provider 36, 2026-12-16 09:16).
    "tienen", "tiene", "tenemos", "tendran", "tendrán", "manejan", "venden", "vende",
    "consigo", "consiguen", "encuentro", "encuentran", "habra", "habrá", "sera", "será",
    # «ME PUEDEN DECIR precio» → el agente anunciaba «⚠️ No disponibles: PUEDEN DECIR»
    # (provider 36, 2026-12-16 16:45).
    # «OCR de la imagen: …» se colaba como parte del término («ocr ibecar 150mg»).
    "ocr", "imagen", "foto", "captura", "adjunto",
    # «yelco NÚMERO 24»: el número es parte de la pregunta, no del nombre.
    "numero", "número", "num", "nro", "n", "no",
    "pueden", "puede", "podrian", "podrían", "podemos", "pudieran", "sabran", "sabrán",
    "informan", "informarme", "indicar", "indicarme", "facilitan", "facilitarme",
    "colaboran", "colaborarme", "ayudan", "ayudarme",
    "pregunte", "preguntaba", "consulta", "consultita", "duda", "dime",
    # unidades de empaque (una cantidad no es un producto)
    "caja", "cajas", "unidad", "unidades", "blister", "blisters", "blíster", "blísters",
    # DINERO Y PEDIDO: «cuánto es el MONTO TOTAL» no es un medicamento. Caso real
    # (provider 36, 2026-12-12 09:08): el cliente preguntó por el monto total de los tres
    # medicamentos y el agente contestó «⚠️ No tengo MONTO TOTAL. No te ofrezco otro
    # medicamento parecido para no confundirte: son cosas distintas.»
    "monto", "total", "subtotal", "importe", "suma", "saldo", "factura", "comprobante",
    "pago", "pagar", "pagado", "vuelto", "cambio", "pedido", "orden", "resumen",
    # preposiciones y conjunciones de una letra («a ver si», «o sea»)
    "a", "al", "y", "o", "u", "e", "por", "para", "con", "de", "del",
    # Grafías de WhatsApp de «por (favor)»: «azitromicina jarabe PPR favor» se buscó como
    # «AZITROMICINA PPR» y el cliente leyó «No tengo AZITROMICINA PPR» (provider 36, 2026-12-16).
    "ppr", "xfa", "xfavor", "x", "prfavor", "porfa", "porfis", "fvr", "sí",
    # muletillas de la frase
    "bueno", "buena", "entonces",
    # OJO: NO van aquí "despues"/"antes"/"ahora": «pastillas del día después» tiene que
    # seguir siendo un término plausible (lo traduce el vocabulario de producto).
}


# ── ¿El mensaje es SOLO la dosis? ────────────────────────────────────────────────────
#
# El agente preguntó «¿de cuántos mg lo necesitas?» y el cliente contestó «de 5mg». Ese
# mensaje no nombra ningún medicamento: REFINA el que se acaba de buscar. Sin esta
# comprobación se buscaba «5mg» a secas (y el guard de «otro fármaco» contestaba «⚠️ No
# tengo 5MG») justo después de haber mostrado la PREDNISONA (provider 36, 2026-12-12).
#
# No se usa `_es_solo_dosis_y_forma`: ese helper es para las LÍNEAS de una receta
# («500 mg / 30 tabletas recubiertas») y devuelve False con un mensaje de chat.
_UNIDADES_DOSIS: frozenset[str] = frozenset(
    {
        "mg", "mgs", "miligramo", "miligramos", "gr", "grs", "g", "gramo", "gramos",
        "mcg", "ug", "microgramo", "microgramos", "ml", "cc", "ui", "iu", "unidades",
        "internacionales", "por", "ciento", "pct",
    }
)
_RELLENO_DOSIS: frozenset[str] = frozenset(
    {
        "de", "del", "la", "el", "lo", "los", "las", "un", "una", "uno", "son", "es", "y",
        "con", "en", "d", "por", "para", "favor", "dame", "quiero", "necesito", "aparta",
        "apartame", "seria", "serian", "esa", "ese", "esa", "esas", "esos", "mg",
    }
)


# Variantes comerciales que el buscador difuso ignora pero el cliente SÍ distingue.
_VARIANTES_DE_MARCA: frozenset[str] = frozenset(
    {
        "forte", "fuerte", "plus", "max", "ultra", "junior", "kids", "pediatrico",
        "retard", "sr", "mr", "xr", "noche", "dia", "gripa", "día", "extra",
    }
)


def _dosis_valor(dosis: str) -> float:
    """El número de «12.5 mg» → 12.5 (0.0 si no hay)."""
    m = re.search(r"(\d+(?:[.,]\d+)?)", dosis or "")
    if not m:
        return 0.0
    try:
        return float(m.group(1).replace(",", "."))
    except ValueError:
        return 0.0


def _normalizar_dosis_pedida(dosis: str) -> str:
    """«12.5MG» → «12.5 mg»: la MISMA clave que usa el CRM (`${dosisValor} ${dosisUnidad}`)."""
    m = re.search(r"(\d+(?:[.,]\d+)?)\s*(mgs?|gr|g|ml|mcg|ui|%)", (dosis or "").lower())
    if not m:
        return ""
    valor = m.group(1).replace(",", ".")
    try:
        valor = f"{float(valor):g}"
    except ValueError:
        pass
    unidad = m.group(2)
    unidad = "mg" if unidad in {"mg", "mgs"} else "g" if unidad in {"gr", "g"} else unidad
    return f"{valor} {unidad}"


def _es_solo_dosis(termino: str) -> bool:
    """True si el término no nombra NADA más que una dosis («de 5mg», «500 mg», «de 10 mg»)."""
    if not re.search(r"\d", termino or ""):
        return False  # sin cifra no hay dosis: «una», «de», «quiero» no refinan nada
    t = _normalizar_tildes((termino or "").lower())
    t = re.sub(r"[\d.,/]+", " ", t)
    palabras = [
        w
        for w in re.findall(r"[a-zñ]+", t)
        if len(w) > 1 and w not in _UNIDADES_DOSIS and w not in _RELLENO_DOSIS
    ]
    return not palabras


def _termino_es_medicamento_plausible(term: str) -> bool:
    """True si el término parece un medicamento, no una frase del cliente.

    Es un filtro conservador para NO disparar el fallback por principio activo
    (que adivina con el LLM) ni consultar el catálogo con basura. Un término
    plausible de medicamento: corto (≤4 palabras), sin verbos funcionales que
    lo llenen de contexto ('caja cada uno'), con al menos una palabra de ≥3
    letras que NO sea funcional. 'losartan 50' → True. 'caja cada uno' → False.
    'medicamento llega vencido cambian' → False. 'van responder que solucion' →
    False. 'panadol' → True.
    """
    t = (term or "").strip().lower()
    if not t:
        return False
    # Saludos solos no son medicamentos.
    if _es_solo_saludo(t):
        return False
    # Quitar tildes para comparar contra las funcionales (sin tildes).
    t_sin = t.replace("á", "a").replace("é", "e").replace("í", "i").replace("ó", "o").replace("ú", "u")
    # Una META-FRASE sobre composición ('principio activo del daflon', 'ingrediente
    # activo de...') NO es un nombre de medicamento para buscar: forzar esa frase al
    # catálogo devuelve basura. El medicamento (si lo hay) lo extrae la comprensión
    # (`_termino_inferido_si_mejora`) o lo maneja G5; aquí no se fuerza la búsqueda.
    if re.search(r"\b(principio|ingrediente)\s+activo\b", t_sin):
        return False
    palabras = _tokens_con_decimal(t_sin)
    if not palabras:
        return False
    # Una VÍA DE ADMINISTRACIÓN no es un medicamento: 'intraarticular' describe cómo se usa
    # lo ya nombrado. Sin esto, "Es intraarticular" se cotizaba como producto (KENACORT).
    #
    # Una SAL tampoco: 'clorhidrato' lo comparten decenas de fármacos (betahistina,
    # metformina, bromexina, loperamida…). Cotizarla devuelve un catálogo al azar.
    if all(
        w in _VIAS_ADMINISTRACION
        or w in _CATEGORIAS_TERAPEUTICAS
        or w in _SALES_FARMACEUTICAS
        or w in _ENFERMEDADES
        or w in _ATRIBUTOS_NO_PRODUCTO
        or w in _PALABRAS_FUNCIONALES
        or w in _MULETILLAS_CONVERSACION
        # Una FORMA farmacéutica sola tampoco: 'cápsulas', 'tabletas', 'ampollas' dicen
        # cómo viene el producto, no cuál es. Sin esto, la cabecera «…costo de las
        # siguientes cápsulas porfa» se cotizaba como «No disponible: CAPSULAS».
        or w in _PRESENTACION
        for w in palabras
    ):
        return False
    # Más de 4 palabras → probablemente una frase, no un medicamento.
    #
    # EXCEPCIÓN: cuando las palabras QUE SOBRAN son dosis/envase, el término es un
    # medicamento perfectamente normal con concentración y tamaño de caja. Medido:
    #     'glimepiride 4 mg 30 tab'   (5 palabras) -> se DESCARTAba
    #     'acido folico 10 mg 30 tab' (6 palabras) -> se DESCARTAba
    #     'amlodipina 5 mg 30 tab'    (5 palabras) -> se DESCARTAba
    # Caso real (conv 2109, provider 19): el cliente pidió 8 medicamentos
    #     "Glimepiride de. 4 MG x 30 Tab, candesatan 16 x 30 Tab, ..."
    # y GLIMEPIRIDE se perdió aquí — el trozo se descartó entero y el cliente nunca vio
    # ese medicamento.
    if len(palabras) > 4:
        # Las que no son número ni dosis/envase: si son pocas, sigue siendo un fármaco.
        # La DOSIS PEGADA a la unidad ('25mg', '5ml') cuenta como dosis, no como palabra:
        # sin esto, 'acido hialuronico 25mg 2 5ml' se descartaba como «no parece
        # medicamento» y el agente no buscaba nada. Caso real (conv 3132, provider 05):
        # el cliente escribió justo así y el turno se quedó sin consultar el catálogo.
        sobrantes = [
            w for w in palabras
            if not w.isdigit()
            and w not in _TOKENS_DE_DOSIS
            and not re.fullmatch(r"\d+(?:[.,]\d+)?(?:mg|ml|mcg|gr|g|ui|cc|kg|tab|caps?)", w)
        ]
        if len(sobrantes) > 3:
            return False
        # Si son pocas, NO se acepta sin más: sigue el resto del filtro (sustantivas).
    # Contar palabras "sustantivas" (no funcionales).
    sustantivas = [w for w in palabras if w not in _PALABRAS_FUNCIONALES and len(w) >= 3]
    if not sustantivas:
        return False
    return True


UNIDADES_HABLADAS: dict[str, str] = {
    "miligramo": "mg", "miligramos": "mg",
    "mililitro": "ml", "mililitros": "ml",
    "microgramo": "mcg", "microgramos": "mcg",
    "gramo": "g", "gramos": "g",
}
# Unidades de dosis DICHAS EN PALABRAS, con su abreviatura.
#
# Un cliente por nota de voz (o al escribir con naturalidad) dice "nifedipina de 30
# MILIGRAMOS", no "nifedipina 30 mg". Si la unidad hablada no se reconoce:
#   (1) el NÚMERO que la precede se descarta por corto -> 'nifedipina miligramos', y
#       el 30 se pierde;
#   (2) el catálogo no puede filtrar la dosis -> devuelve 10, 20 y 30 mg mezcladas.
# Medido contra el catálogo real: 'nifedipina 30 miligramos' -> 9 productos con
# 10/20/30 mezclados; 'nifedipina 30 mg' -> 2, ambos de 30.
# Es el MISMO patrón que ya mordió cuatro veces en este proyecto: filtrar por
# longitud, o no conocer una forma del dato, rompe la DOSIS. Los números y sus
# unidades —escritas como sea— son la excepción a cualquier regla de limpieza.


def _normalizar_unidad(palabra: str) -> str:
    """Traduce la unidad HABLADA ('miligramos') a su abreviatura ('mg').

    Devuelve la palabra intacta si no es una unidad hablada.
    """
    return UNIDADES_HABLADAS.get(palabra, palabra) or palabra


# Tokens de PRESENTACIÓN / concentración de ENVASE: no identifican el fármaco, solo lo
# describen. El matcher del catálogo hace AND, así que escribirlos EXIGE que el nombre
# los contenga — y como casi ningún nombre los trae, la búsqueda cae a la fase difusa y
# el producto exacto se sale de la ventana de resultados.
#
# Medido sobre 6.148 nombres reales: 'tab' aparece en 776, 'cap' en 113, 'comp' en 91 —
# no discriminan nada. 'meq' aparece en UNO solo (un rehidrosol), así que no puede
# encontrar ningún citrato de potasio: solo estorba.
#
# NO están aquí mg/ml/mcg/g/ui/cc (unidades de DOSIS) ni ningún número: esos SÍ filtran
# y perderlos devuelve todas las concentraciones mezcladas. Es la regla que más veces ha
# mordido en este proyecto.
_PRESENTACION = {
    "tab", "tabs", "tableta", "tabletas", "comp", "comprimido", "comprimidos",
    "cap", "caps", "capsula", "capsulas", "gragea", "grageas",
    # «10 Comprimidos recubiertos» dejaba «RECUBIERTOS» como medicamento y el aviso salía
    # «⚠️ No disponibles en el catálogo: RECUBIERTOS» (además de 11 s de búsqueda inútil).
    "recubierto", "recubiertos", "pelliculado", "pelliculados", "masticable", "masticables",
    # «OMEXIL … 60 Cápsulas Blandas» dejaba «BLANDAS» como término y el agente cotizaba cinco
    # cápsulas blandas de otra cosa (DEROVIT, CALCITROL, ANGIOFLUX) bajo el encabezado
    # «BLANDAS» (provider 36, 2026-12-29 11:49).
    "blanda", "blandas",
    "efervescente", "efervescentes", "liberacion", "prolongada", "prolongado", "oral",
    "jab", "sob", "sobre", "sobres", "meq", "lp", "retard",
    # Formas que el cliente añade a la MARCA y que NO identifican el fármaco.
    # Caso real: 'Depofem ampolla' → el catálogo devolvía su grupo difuso de ampollas
    # (Dexametasona, Furosemida, Ranitidina...) y bastaba que el filtro aceptara UNA de
    # esas para llenar la lista con 20 medicamentos ajenos. Con la marca sola
    # ('depofem') el catálogo devuelve 0: el producto no está, y el agente debe decirlo.
    "ampolla", "ampollas", "amp", "vial", "viales",
    "inyectable", "inyectables", "inyeccion", "inyecciones",
    "frasco", "frascos", "tubo", "tubos", "pote", "potes",
    "pastilla", "pastillas", "pildora", "pildoras",
}


# FRASES DE INDICACIÓN: describen PARA QUÉ es el medicamento, no CUÁL es.
#
# Caso real (conv 7, provider 19): "Broxol tos seca"
#     term='broxol'          -> 11 productos   (BROXOL EXISTE: BROXOL TOS JAB ADUL/PED…)
#     term='broxol tos seca' ->  3 productos   (toalla "MALLA SECA", protector "ACTIVA SEC",
#                                               jabón "PIEL SECA")
# La ENFERMEDAD degradaba la búsqueda: 'tos' casa con la abreviatura T/S de otros productos y
# 'seca' con toallas/jabones. El mismo patrón ya había pasado con 'beusan tos seca' (conv 2560).
#
# REGLA: se quita la FRASE, nunca la palabra suelta. Medido contra el catálogo real:
#     'tos'  solo -> 3 productos REALES (BROXOL TOS JAB ADUL, BROXOL TOS JAB PED, BEUSAN … TOS)
#     'seca' solo -> 2 productos REALES (TOALLA … MALLA SECA, JABON BIOS PIEL SECA)
#     'tos seca'  como frase -> 0 productos  -> quitarla es seguro
# Quitar 'tos' o 'seca' sueltas borraría productos legítimos.
#
# Las 32 frases de abajo se midieron una a una contra el catálogo: NINGUNA aparece como frase
# dentro de un nombre de producto. La única descartada fue 'piel seca' — ESA SÍ existe
# ('JABON BIOS PIEL SECA X 90 GR BARRA'), así que no se toca.
# (Sin tildes: se aplican sobre el texto ya normalizado.)
_FRASES_INDICACION = (
    "tos seca", "tos productiva", "tos con flema", "tos con moco", "tos con catarro",
    "dolor de cabeza", "dolor de garganta", "dolor de estomago", "dolor de barriga",
    "dolor de espalda", "dolor muscular", "dolor de oidos", "dolor de muela",
    "presion alta", "presion arterial", "azucar alta", "colesterol alto",
    "falta de aire", "congestion nasal", "nariz tapada", "malestar estomacal",
    "ardor de estomago", "falta de apetito", "garganta irritada",
    "mucha sed", "orina frecuente", "resfriado comun", "gripe", "fiebre",
    "infeccion urinaria", "hongos en los pies",
)

# ENFERMEDADES / INDICACIONES de UNA palabra — NO SON EL MEDICAMENTO.
# La enfermedad dice PARA QUÉ SIRVE. Sin esta lista, "tratamiento para toxoplasmosis" se
# buscaba como producto y el catálogo devolvía 20 tratamientos capilares (DOVE, ELVIVE).
# Caso real (provider 32, 2026-10-28 21:03).
_ENFERMEDADES = frozenset({
    "toxoplasmosis", "toxo", "gripe", "gripa", "resfriado", "catarro", "fiebre", "tos",
    "dolor", "dolores", "cefalea", "migrana", "migraña", "jaqueca", "infeccion",
    "infecciones", "hongos", "diarrea", "estrenimiento", "estreñimiento", "alergia",
    "alergias", "rinitis", "hipertension", "hipertensión", "tension", "tensión",
    "diabetes", "colesterol", "trigliceridos", "triglicéridos", "anemia", "vomito",
    "vómito", "nauseas", "náuseas", "mareo", "mareos", "ansiedad", "insomnio", "acne",
    "acné", "caspa", "psoriasis", "gastritis", "colon", "artritis", "artrosis",
    "embarazo", "lactancia", "covid", "neumonia", "neumonía", "bronquitis", "asma",
    "varicela", "sarampion", "sarampión", "herpes", "candidiasis", "parasitosis",
    "lombrices", "piojos", "hemorroides", "ulcera", "úlcera", "reflujo", "depresion",
    "depresión", "epilepsia", "tiroides", "hipotiroidismo", "hipertiroidismo", "prostata",
    "próstata", "menopausia", "menstruacion", "menstruación", "resaca", "quemadura",
    "quemaduras", "herida", "heridas", "cicatriz", "cicatrices", "deshidratacion",
    "deshidratación", "desmayo", "convulsion", "convulsión", "tumor", "cancer", "cáncer",
    # Adjetivos que acompañan a la indicación y quedan colgando al quitarla
    # ('infeccion urinaria', 'infeccion respiratoria', 'dolor lumbar').
    # NO se incluyen 'dental', 'vaginal', 'nasal', 'muscular' ni 'articular': son también
    # palabras de PRODUCTO ('crema dental', 'óvulos vaginales', 'spray nasal') y quitarlas
    # rompía 'crema dental sensodyne' → 'crema sensodyne' (valida_cortesia).
    "urinaria", "urinarias", "respiratoria", "respiratorias", "lumbar", "menstrual",
    "estomacal", "intestinal",
})

# Ordenadas de MÁS LARGA a más corta para que la frase específica gane a una más general.
_RE_FRASE_INDICACION = re.compile(
    r"\b(?:"
    + "|".join(re.escape(p).replace(r"\ ", r"\s+")
               for p in sorted(_FRASES_INDICACION, key=len, reverse=True))
    + r")\b"
)


def _sin_frase_de_indicacion(t_sin: str) -> str:
    """Quita las frases de indicación ('tos seca', 'dolor de cabeza') del término.

    Espera el texto YA normalizado (minúsculas y sin tildes), que es como se tokeniza.
    """
    return _RE_FRASE_INDICACION.sub(" ", t_sin or "")


# CATEGORÍA TERAPÉUTICA / INDICACIÓN IMPRESA EN LA CAJA — NO ES EL MEDICAMENTO.
#
# Caso real (2026-10-19): el cliente mandó la FOTO de una caja de
#     Fexofenadina Clorhidrato CALOX · Medicamento Genérico
#     Antialérgico · Antihistamínico · Via Oral · 10 Tabletas Recubiertas · 120 mg
# y el agente cotizó CUATRO "medicamentos": ANTIHISTAMINICO, FEXOFENADINA CLORHIDRATO,
# CALOX (21 productos de ese laboratorio) y ANTISEPTICO. Solo el segundo lo es.
#
# La caja trae, además del fármaco: la marca, el laboratorio, la CATEGORÍA («Antialérgico
# Antihistamínico») y la forma. Lo único que se busca es el fármaco.
# Es la misma regla que ya vale para la indicación en el texto («broxol tos seca» → broxol):
# PARA QUÉ SIRVE no es CUÁL ES.
_CATEGORIAS_TERAPEUTICAS = {
    "antihistaminico", "antihistaminica", "antihistaminicos", "antialergico",
    "antialergica", "antialergicos", "antiseptico", "antiseptica", "antisepticos",
    "analgesico", "analgesica", "analgesicos", "antibiotico", "antibiotica",
    "antibioticos", "antiinflamatorio", "antiinflamatoria", "antiinflamatorios",
    "antiflamatorio", "antipiretico", "antipiretica", "antiacido", "antiacida",
    "antifungico", "antifungica", "antimicotico", "antimicotica", "antiviral",
    "antivirales", "antitusivo", "antitusigena", "antitusigeno", "antiespasmodico",
    "antiespasmotico", "expectorante", "mucolitico", "descongestionante", "laxante",
    "antidiarreico", "antihemorroidal", "antihipertensivo", "antihipertensiva",
    "antidiabetico", "antidiabetica", "hipoglucemiante", "diuretico", "diuretica",
    "vasodilatador", "vasoconstrictor", "antiarritmico", "anticoagulante",
    "antiagregante", "antiagregantes", "corticoide", "corticosteroide", "esteroide",
    "broncodilatador", "antiemetico", "antiulceroso", "antiacne", "antimicotico",
    "multivitaminico", "vitaminico", "suplemento", "suplementos", "generico",
    "generica", "genericos", "genericas",
    # ANTICONCEPTIVOS: categoría completa. Caso real (provider 32, 2026-10-28): el cliente
    # escribió "anticonceptivas" y el agente lo buscó en el catálogo; el matcher difuso lo
    # apoyó en cualquier cosa y la respuesta acabó en "⚠️ No disponibles: ANTICONCEPTIVAS".
    "anticonceptivo", "anticonceptiva", "anticonceptivos", "anticonceptivas",
    "anticoncepcion", "anticoncepción",
    # «PROTECTORES» no es un producto: es un descriptor. Buscarlo devuelve cualquier cosa
    # con «PROTECTORA» en el título. Caso real (receta, 2026-11-24 18:12): el cliente pidió
    # «Protectores securezza» y el agente cotizó un CEPILLO DENTAL «c/ tapa protectora» y
    # una loción «dermo protectora». Con la palabra fuera, el término es la marca
    # ('securezza') y, si no existe, se dice que no está.
    "protector", "protectores", "protectora", "protectoras", "proteccion", "protección",
}


# ATRIBUTOS Y SEGMENTOS — NO SON UN PRODUCTO.
#
# Describen PARA QUÉ o PARA QUIÉN es lo que el cliente busca, pero no lo nombran. En el
# catálogo están en cientos de títulos (cintas, ganchos, gorros, pañales, cánulas), así que
# buscar por ellos devuelve basura con total seguridad.
#
# Caso real (provider 32, 2026-10-29 09:46):
#   "Una crema para cabello rizado" → 20 artículos de peluquería (cepillos, rociadores)
#   "Para adultos"                  → pañales, cánulas nasales, preservativos, relojes
# ORIGEN Y PROCEDENCIA NO SON EL PRODUCTO.
#
# «Losartan de 100 no india»: el cliente ponía una CONDICIÓN («no de la India») y el guard
# contestó «⚠️ No tengo LOSARTAN DE 100 NO INDIA… no te lo ofrezco», dejándolo sin nada. Un país
# no es el nombre del fármaco, y el catálogo ni siquiera trae el país de origen.
# BIOLÓGICOS Y ANÁLOGOS: cambiar de marca NO es un cambio de genérico.
#
# Caso real (provider 36, 2026-12-16): el cliente trae SEMAVIC (semaglutida de Geropharm) y
# pregunta si es «equivalente a Ozempic». Mismo principio activo, sí; intercambiables, solo si
# la agencia reguladora lo declara (biosimilaridad). El agente no puede prometerlo.
_BIOLOGICOS_SENSIBLES = frozenset({
    "insulina", "glargina", "detemir", "degludec", "aspart", "lispro", "glulisina",
    "semaglutida", "liraglutida", "tirzepatida", "dulaglutida", "exenatida",
    "heparina", "enoxaparina", "dalteparina", "fondaparinux",
    "epoetina", "epoetin", "filgrastim", "pegfilgrastim", "somatropina",
    "interferon", "interferón", "adalimumab", "etanercept", "infliximab",
    "trastuzumab", "rituximab", "bevacizumab", "tocilizumab", "ustekinumab",
    "inmunoglobulina", "vacuna", "toxoide", "alguno",
})


def _es_biologico_sensible(principio_activo: str) -> bool:
    """¿Cambiar de marca aquí exige confirmación médica (biológico o análogo)?"""
    t = _normalizar_tildes((principio_activo or "").lower())
    return any(b in t for b in _BIOLOGICOS_SENSIBLES if len(b) >= 5)


_ORIGEN_NO_PRODUCTO = frozenset({
    "india", "indio", "indios", "indias", "china", "chino", "chinos", "china",
    "nacional", "nacionales", "importado", "importada", "importados", "importadas",
    "americano", "americana", "europeo", "europea", "colombiano", "colombiana",
    "brasilero", "brasileño", "brasilena", "alemán", "aleman", "alemana", "coreano",
    "coreana", "origen", "procedencia", "pais", "país", "extranjero", "extranjera",
})

_ATRIBUTOS_NO_PRODUCTO = frozenset({
    # partes del cuerpo / del cabello
    "cabello", "pelo", "piel", "cara", "rostro", "manos", "pies", "unas", "uñas", "dientes",
    "boca", "ojos", "labios", "barba", "cuerpo", "cejas", "pestanas", "pestañas", "axilas",
    "cuero", "cabelludo", "encías", "encias", "nuca", "espalda",
    # segmento / a quién va dirigido
    "adulto", "adulta", "adultos", "adultas", "nino", "nina", "ninos", "niñas", "niño",
    "niña", "niños", "bebe", "bebes", "bebé", "bebés", "infantil", "pediatrico",
    "pediátrico", "pediatrica", "pediátrica", "mujer", "mujeres", "hombre", "hombres",
    "senora", "señora", "dama", "caballero", "unisex", "familiar", "junior", "senior",
    # descriptores del tipo de cabello/piel/producto
    "rizado", "rizada", "liso", "lisa", "ondulado", "ondulada", "graso", "grasa", "seco",
    "seca", "mixto", "mixta", "sensible", "sensibles", "delicado", "delicada", "natural",
    "normal", "extra", "fuerte", "suave", "humectante", "hidratante", "nutritivo",
    "anticaspa", "antifrizz", "frizz", "brillo", "suavidad", "crecimiento",
    # SITIO DEL CUERPO Y MEDIDA: son ESPECIFICACIÓN, no el nombre. «tensiometro de BRAZO» /
    # «de MUÑECA» no existe como tal en el catálogo, pero TENSIOMETRO DIGITAL sí: el guard de
    # «otro fármaco» exigía «muñeca» en el título y borraba la lista, dejando «No tengo
    # TENSIOMETRO MUÑECA» con el tensiómetro en catálogo (provider 36, 2026-12-19 12:57).
    "brazo", "brazos", "muneca", "muñeca", "munecas", "muñecas", "dedo", "dedos",
    "pierna", "piernas", "rodilla", "rodillas", "tobillo", "cintura", "talla", "tallas",
    "tamano", "tamaño", "grande", "grandes", "mediano", "mediana", "pequeno", "pequeño",
    "pequena", "pequeña", "chico", "chica", "litro", "litros", "pulgada", "pulgadas",
})


# PALABRAS HACIA LAS QUE NUNCA SE «CORRIGE»: una careta no es un medicamento, pero sí puede
# venderse en la farmacia, así que sigue siendo buscable. Lo que NO puede pasar es que el
# corrector de typos convierta un fármaco en una careta («gotas carmen» → «gotas CARETA»,
# provider 36, Blanca Obando, 2026-12-13).
_NUNCA_CORREGIR_A = frozenset(
    {"careta", "caretas", "visera", "viseras", "protector", "facial", "juguete",
     "juguetes", "pilas", "pañal", "panal", "panales", "pañales",
     # BENFOTIAMINA ≠ BENCIDAMINA. El corrector las emparejó por ratio 0.783 y el cliente que
     # pidió el precio de la benfotiamina recibió un enjuague bucal (provider 36, 2026-12-16).
     # Si no está en el catálogo, se dice; el cruce por principio activo ofrece la B1 real.
     "benfotiamina", "benfotiamine", "bencidamina", "bencidamina"}
)

# VÍA DE ADMINISTRACIÓN — NO ES UN MEDICAMENTO.
#
# Caso real (conv 3132, provider 05, 2026-10-19 13:23): el cliente venía preguntando por
# ácido hialurónico y escribió "Es intraarticular". El agente le cotizó
#     INTRAARTICULAR
#     💊 1. KENACORT -A X 10 MG AMPOLLAS INTRAARTICULAR   $40,56
# o sea: trató la FORMA DE ADMINISTRAR como si fuera el producto que pedía — un corticoide
# en vez del ácido hialurónico. La vía dice CÓMO se usa lo ya nombrado; nunca es la petición.
# Se filtra del TÉRMINO (el nombre real del producto sigue intacto en el catálogo).
# Su gemelo en turn.py::_FILLER NO basta: hay dos caminos de limpieza (ver el historial de
# 'd3/k2' y de `dar`), así que la regla vive aquí y la usan los dos.
_VIAS_ADMINISTRACION = {
    "intraarticular", "intramuscular", "endovenoso", "endovenosa", "intravenoso",
    "intravenosa", "subcutaneo", "subcutanea", "subcutáneo", "subcutánea",
    "parenteral", "intradermico", "intradérmico", "intratecal",
    "oftalmico", "oftálmico", "oftalmica", "oftálmica", "otico", "ótico", "otica",
    "topico", "tópico", "topica", "tópica", "transdermico", "transdérmico",
    "inhalado", "inhalada", "inhalatorio", "nebulizacion", "nebulización",
    "rectal", "vaginal", "nasal", "sublingual", "intranasal",
    "intraoperatorio", "intralesional", "periarticular", "via", "vía",
    "oral", "orales", "parenterales",
}


# TOKEN CON DECIMAL: '12,5' y '12.5' son UNA concentración. Con `[a-z0-9]+` se partían en
# '12' y '5', la dosis se leía como '5 mg' y el mensaje avisaba "No tengo de 5 mg. Lo tengo en:
# 12.5 mg" sobre un producto de 12,5 mg (provider 32, 2026-10-30).
# La dosis COMPUESTA («crisomet 50/500») es un solo token: al partirla en «50» y «500» el
# término se quedaba en «crisomet 50» y el aviso contestaba «No tengo de 500 mg. Lo tengo en:
# 50 mg» sobre un producto que es 50/850.
_RE_TOKEN_CON_DECIMAL = re.compile(
    # CADENA DE CIFRAS: «3,6,9» tiene que salir como UN token. Con un solo grupo decimal se partía
    # en «3.6» + «9», el término quedaba «omega 3.6 9» y el modelo leía «3.6 mg» como dosis
    # («No tengo de 3.6 mg. Lo tengo en: 1000 mg» sobre el OMEGA 3,6,9 que sí está).
    r"[a-záéíóúüñ0-9]+(?:[.,]\d+)*(?:/\d+(?:[.,]\d+)*)?"
)


def _tokens_con_decimal(texto: str) -> list[str]:
    salida: list[str] = []
    for w in _RE_TOKEN_CON_DECIMAL.findall((texto or "").lower()):
        limpio = w.replace(",", ".")
        # Tres o más grupos («3.6.9») NO es un decimal: se devuelve con comas, como lo titula el
        # catálogo («OMEGA 3,6,9»).
        if limpio.count(".") >= 2:
            limpio = limpio.replace(".", ",")
        salida.append(limpio)
    return salida


def _es_otra_molecula(termino: str, titulo: str) -> bool:
    """¿El producto es OTRO fármaco que se parece por el final de la palabra?

    El catálogo, buscando «empaglifozina» (typo del cliente), devuelve **DAPAGLIFLOZINA**
    mezclada con la empagliflozina real: comparten `–gliflozina` y el fuzzy las da por buenas.
    Pero son fármacos distintos (una es empagliflozina, la otra dapagliflozina) y ofrecerlas bajo
    el mismo encabezado es un error de los caros.

    Regla: mismo FINAL (5 letras) y ARRANQUE distinto (3 letras) = otra molécula. Los casos
    legítimos no caen: «tadalafilo»/«tadalafil» no comparten final, y «losartan»/«losartana»
    puntúa 0.941 (por encima del umbral de parecido).
    """
    nucleos = [
        w for w in _normalizar_tildes((termino or "").lower()).split()
        if len(w) >= 6 and not any(c.isdigit() for c in w)
    ]
    if not nucleos:
        return False
    for w in _normalizar_tildes((titulo or "").lower()).replace("-", " ").split():
        if len(w) < 6 or any(c.isdigit() for c in w):
            continue
        for n in nucleos:
            if n[-5:] == w[-5:] and n[:3] != w[:3]:
                if difflib.SequenceMatcher(None, n, w).ratio() < 0.9:
                    return True
    return False


_RE_POSOLOGIA = re.compile(
    r"\b(?:"
    # «una cápsula cada 12 horas», «1 tableta cada 8 h»
    r"(?:(?:una?|1|dos|tres|media)\s*)?"
    r"(?:c[aá]psulas?|tabletas?|comprimidos?|pastillas?|gotas?|"
    r"sobres?|ampollas?|unidad(?:es)?|aplicaciones?)\s*(?:cada|por|al)\s*"
    r"(?:\d+\s*(?:horas?|hrs?|h|d[ií]as?|semanas?|meses?)|d[ií]a|noche|ma[nñ]ana)"
    r"|cada\s*\d+\s*(?:horas?|hrs?|h)\b"
    # La preposición es opcional: «capsula cada 12 horas 3 meses» (sin «por») dejaba «3 meses»
    # suelto y el agente lo cotizaba como medicamento.
    r"|(?:por|durante|en)?\s*\d+\s*(?:d[ií]as?|semanas?|mes(?:es)?|a[nñ]os?)\b"
    r"|\d+\s*(?:veces?)\s*(?:al|por)\s*d[ií]a"
    r")\b",
    re.IGNORECASE,
)


def _sin_posologia(texto: str) -> str:
    """Quita la POSOLOGÍA de la receta: «una cápsula cada 12 horas por 3 meses».

    Caso real (provider 36, 2026-12-19 09:32): «Progyn v capsula, una capsula cada 12 horas por
    3 meses» → el aviso salió con «No disponibles en el catálogo: CAPSULA CADA 12 HORAS, 3 MESES»
    además de cotizar PROGIN-V. La indicación de cómo tomarlo no es un medicamento.
    """
    if not texto:
        return texto
    limpio = _RE_POSOLOGIA.sub(" ", texto)
    return re.sub(r"[ \t]{2,}", " ", limpio)


def _sin_envase(texto: str) -> str:
    """Quita «6 Blíster», «1 caja 30 pastillas», «100 unidades» del texto del cliente.

    Se aplica al MENSAJE COMPLETO, antes de trocearlo en medicamentos: así no quedan números
    huérfanos («omeprazol 6») que el agente leía como DOSIS («No tengo de 6 mg. Lo tengo en: 20
    mg») ni envases («No tengo envase de 30 unidades»), y una dosis sin unidad
    («amoxicilina 500») se conserva tal cual.
    """
    if not texto:
        return texto
    # Solo ENVASES: «caps»/«tabs» se quedan porque en «Omega 3 caps» el 3 es la concentración
    # y quitarlo dejaría «omega» (lo cazó test_lista_en_una_linea).
    limpio = re.sub(
        r"\b\d+\s*x?\s*(?:bl[ií]ster(?:es)?|cajas?|pastillas?|tabletas?|comprimidos?|"
        r"c[aá]psulas?|unidades?|frascos?|sobres?|ampollas?|tubos?|viales?|tiras?)\b",
        " ",
        texto,
        flags=re.IGNORECASE,
    )
    limpio = re.sub(
        r"\b(?:bl[ií]ster(?:es)?|cajas?|pastillas?|unidades?|frascos?|sobres?|viales?)\b",
        " ",
        limpio,
        flags=re.IGNORECASE,
    )
    return re.sub(r"[ \t]{2,}", " ", limpio)


def _limpiar_termino_medicamento(term: str) -> str:
    """Deja SOLO las palabras "sustantivas" (posible fármaco) del término.

    Quita TODAS las palabras funcionales/relleno en cualquier posición (no solo
    al inicio como _quitar_saludos): 'genérico del daflon económico' →
    'daflon'; 'cajas opción económica 50 mg' → '' (sin sustantivo). Devuelve
    '' si no queda ninguna palabra sustantiva.

    OJO — umbral de longitud: las palabras de relleno se descartan por ser
    cortas (≤2 letras: 'de', 'la', 'x'), pero un NÚMERO de 1-2 cifras es una
    DOSIS y hay que conservarlo. Con un `len(w) >= 3` parejo, 'ATORVASTATINA 80
    MG' se reducía a 'atorvastatina' y el agente perdía la concentración: el
    catálogo devolvía TODAS las presentaciones (20, 40, 80 mg) cuando el cliente
    pidió 80. Se detectó justo así en producción (los '100' y '850' sí
    sobrevivían por tener 3 cifras, y los '40'/'50'/'80' no).
    """
    t = (term or "").strip().lower()
    if not t:
        return ""
    # CADENA DE CIFRAS PROTEGIDA ANTES DE LIMPIAR: «omega 3.6.9» es el NOMBRE del producto (el
    # catálogo lo titula «OMEGA 3,6,9 1000 MG»). Al limpiar quedaba «omega 3.6 9» y el modelo
    # leía «3.6 mg» como dosis: «No tengo de 3.6 mg. Lo tengo en: 1000 mg» sobre el producto que
    # sí es (provider 36, 2026-12-21 08:19).
    t = re.sub(r"\b(\d)[.,\-](\d)[.,\-](\d)\b", r"\1,\2,\3", t)
    # La NUMERACIÓN de una lista («1. Ácido Fólico», «2) Biotalol») no es parte del nombre: el
    # OCR de una foto con varias cajas numera los renglones y el término llegaba como
    # «1 acido folico 10 mg», que el catálogo no encuentra.
    t = re.sub(r"^\s*\d{1,2}\s*[.)\-]\s*", "", t)
    t_sin = t.replace("á", "a").replace("é", "e").replace("í", "i").replace("ó", "o").replace("ú", "u")
    # La FRASE de indicación se quita ANTES de tokenizar: describe PARA QUÉ sirve el
    # medicamento, no CUÁL es. 'broxol tos seca' → 'broxol' (11 productos en vez de 3 basura).
    t_sin = _sin_frase_de_indicacion(t_sin)
    t_sin = _sin_posologia(t_sin)
    # EL ENVASE Y LA CANTIDAD QUE PIDE EL CLIENTE NO SON EL NOMBRE. «Omeprazol 6 Blíster»,
    # «Tadalafilo 5mg 1 caja 30 pastillas», «Olmesartan 40mg 1 Caja de 100 Pastillas»: el
    # matcher hace AND y exigía «6», «1», «100 pastillas» en el título, así que devolvía cero.
    # En una cotización de ocho medicamentos el agente declaró NO DISPONIBLES siete, con los
    # siete en catálogo (provider 36, 2026-12-19 09:31).
    t_sin = re.sub(
        r"\b\d+\s*(?:bl[ií]ster(?:es)?|cajas?|pastillas?|tabletas?|comprimidos?|c[aá]psulas?|"
        r"unidades?|frascos?|sobres?|ampollas?|tubos?|viales?|tiras?|"
        r"caps?|tabs?|comp(?:rimidos?)?|grageas|ovulos|óvulos)\b",
        " ",
        t_sin,
    )
    t_sin = re.sub(
        r"\b(?:bl[ií]ster(?:es)?|cajas?|pastillas?|unidades?|frascos?|sobres?|viales?)\b",
        " ",
        t_sin,
    )
    # 'de la opción 9' / 'la número 3' son una REFERENCIA A LA LISTA, no una dosis: si el
    # '9' sobrevive, el catálogo recibe 'macrodantina vitamina c 9' y no encuentra nada.
    t_sin = re.sub(r"\b(?:opci[oó]n|opciones|n[uú]mero)\s+\d+", " ", t_sin)
    palabras = _tokens_con_decimal(t_sin)
    # La forma HABLADA de la unidad ("miligramos") se traduce a su abreviatura
    # ("mg") ANTES de decidir. Sin esto el número que la precede se descarta por
    # corto (len < 3) y la dosis se pierde: 'nifedipina 30 miligramos' →
    # 'nifedipina miligramos' → el catálogo devuelve 10/20/30 mg mezcladas.
    # Medido: con `mg` → 2 productos, ambos de 30.
    palabras = [_normalizar_unidad(w) for w in palabras]
    # UNIDADES de dosis/presentación: son cortas (2-3 letras) pero NO son relleno.
    # Descartarlas por longitud rompe la búsqueda por concentración: 'esoz 40 mg'
    # se reducía a 'esoz 40' — sin unidad, el catálogo no puede filtrar la dosis y
    # devuelve todas las presentaciones mezcladas (20 y 40 mg), que es justo el
    # bug reportado. Se conservan siempre.
    unidades = {
        "mg", "ml", "mcg", "gr", "g", "cc", "ui", "kg",
        "tab", "tabs", "cap", "caps", "jab", "sob",
    }
    # LA LETRA DE LA VITAMINA DELANTE DE UNA DOSIS NO ES RELLENO: «farma d 2000 ui» se reducía a
    # «farma» (que es un LABORATORIO) y el producto FARMA D3 se declaraba no disponible. Se
    # conserva una letra suelta cuando la sigue un número con unidad.
    _letras_antes_de_dosis = {
        palabras[i]
        for i in range(len(palabras) - 1)
        if len(palabras[i]) == 1
        and palabras[i].isalpha()
        and re.match(r"\d", palabras[i + 1] or "")
    }
    sustantivas = [
        w for w in palabras
        if (w in unidades or w in _letras_antes_de_dosis)
        # Los CÓDIGOS del nombre ('d3', 'k2', 'b12') tienen 2-3 caracteres pero
        # identifican el producto: sin ellos, 'vitamina d3/k2' se reducía a 'vitamina'
        # y el cliente recibía multivitaminas, B12 y hasta jabón con provitamina.
        # Cualquier token CON dígito cuenta: el relleno nunca lleva números.
        or (w not in _PALABRAS_FUNCIONALES
            and w not in _VIAS_ADMINISTRACION
            and w not in _CATEGORIAS_TERAPEUTICAS
            and w not in _ENFERMEDADES
            and (len(w) >= 3 or w.isdigit() or any(c.isdigit() for c in w)
                 # LA LETRA DE LA VITAMINA: 'vitamina c' no puede quedarse en
                 # 'vitamina' (el cliente recibiría E, K, B12 y colágeno).
                 or _es_letra_de_vitamina(w, t_sin)))
    ]
    if not sustantivas:
        return ""
    # Un número SOLO no es un medicamento: 'cajas opción económica 50 mg' no debe
    # reducirse a '50' y pasar el guard de "no es medicamento" (consultaría el
    # catálogo con basura). Se exige al menos una palabra con letras.
    if not any(not w.isdigit() for w in sustantivas):
        return ""
    # TOKENS DE PRESENTACIÓN FUERA DE LA CONSULTA. El matcher del catálogo hace AND
    # sobre los tokens: si el cliente escribe la presentación, el catálogo la EXIGE
    # como si fuera parte del nombre.
    #
    # Medido contra el catálogo real (provider 27):
    #   'CITRATO POTASIO TAB MEQ' -> 16 productos, 1 con citrato de potasio
    #   'CITRATO POTASIO'         -> 20 productos, 2 con citrato de potasio
    #   'citrato potasio 10 meq'  -> 20 productos, 0 con citrato de potasio
    # Es decir: 'tab'/'meq' EMPUJAN al matcher a la fase difusa y sacan al producto
    # EXACTO de la ventana. 'meq' aparece en 1 solo producto del catálogo (un
    # rehidrosol), así que no puede encontrar nada: solo estorba.
    #
    # NO se tocan los NÚMEROS ni las UNIDADES DE DOSIS (mg, ml, mcg, g, ui, cc): esas
    # SÍ filtran y perderlas devuelve todas las concentraciones mezcladas (la DOSIS
    # es la excepción permanente a cualquier limpieza de este proyecto).
    sin_presentacion = [w for w in sustantivas if w not in _PRESENTACION]
    if sin_presentacion and any(not w.isdigit() for w in sin_presentacion):
        sustantivas = sin_presentacion
    return " ".join(sustantivas)


def _quitar_saludos(term: str) -> str:
    """Quita los saludos/cortesía del INICIO de un término de búsqueda.

    El LLM a veces deja el saludo pegado al medicamento ('epa panadol',
    'hola losartan'), y ese saludo falsea la búsqueda (epa → EPAX, hola →
    ...). Quita las palabras iniciales que sean saludos/cortesía O verbos de
    consulta, devolviendo el resto. 'epa panadol' → 'panadol'.
    'buenos dias, quiero daflon' → 'daflon'. Devuelve '' si todo era ruido.

    NOTA: opera sobre los TOKENS ORIGINALES (con tildes) y compara cada uno
    contra el ruido en su forma sin tilde. Un `t.find(w)` previo buscaba el
    token sin tilde dentro del `t` original acentuado → devolvía -1 para
    palabras con tilde ('óvulos' → find('ovulos') = -1) y `t[-1:]` escupía la
    última letra ('u'), así que cualquier consulta con tilde terminaba
    buscando una letra suelta y el agente decía "no encontré información".
    """
    t = (term or "").strip().lower()
    if not t:
        return ""
    # Tokens originales (preservan tildes); se comparan sin tilde contra el ruido.
    tokens = re.findall(r"[\wáéíóúñü]+", t, re.UNICODE)
    ruido = _SALUDOS | {
        "dia", "dias", "tardes", "noches", "mañana", "tarde", "buenos", "buenas",
        "tienes", "tiene", "tengan", "tienen", "hay", "venden", "vendes",
        "quiero", "quiere", "quieres", "quisiera", "necesito", "busco",
        "buscando", "buscar", "busca", "buscan", "consiguen", "consigues",
        "conseguir", "me", "dan", "dame", "da", "saber", "cuanto", "cuesta",
        "cuestan", "precio", "disponible", "disponibles", "traen", "mande",
    }
    sin_tilde = lambda w: (
        w.replace("á", "a").replace("é", "e").replace("í", "i")
         .replace("ó", "o").replace("ú", "u")
    )
    # Se devuelve el RESTO DEL TEXTO ORIGINAL, no los tokens re-unidos: al re-unir se
    # perdía la puntuación y 'bisoprolol 2.5 mg' salía como 'bisoprolol 2 5 mg' —o sea, el
    # buscador perdía la concentración y la dosis quedaba en '2'. Medido: provider 36,
    # 2026-12-01, «bisoprolor 2,5 mg» → «No tengo de 2 mg».
    for m in re.finditer(r"[\wáéíóúñü]+", t, re.UNICODE):
        if sin_tilde(m.group(0)) not in ruido:
            return t[m.start():].strip()
    return ""
from app.profile import BusinessProfile
from app.state import AppContext, Conversation, OfferedSlot

logger = logging.getLogger("nea.tools")

# Tools de AGENDA (rol original de Nea). En el rol farmacéutico (spec 001) se
# retiran: el agente consulta disponibilidad/precio, no agenda citas. Se
# mantienen en el schema por compatibilidad, pero `active_tool_schemas()`
# filtra cuáles se exponen al LLM según el rol.
AGENDA_TOOLS = frozenset({"propose_slots", "book_session", "reschedule_session", "route_out"})

# Tools que se exponen SIEMPRE (transversales).
CORE_TOOLS = frozenset({"update_ficha", "handoff"})

# Tools del rol farmacéutico (spec 001).
FARMACIA_TOOLS = frozenset(
    {
        "buscar_medicamento",
        "sugerir_generico",
        "info_provider",
        "agregar_al_carrito",
        "ver_carrito",
        "finalizar_pedido",
    }
)


def active_tool_schemas(*, farmacia: bool = False) -> list[dict[str, Any]]:
    """Schemas de tools que se exponen al LLM en este turno.

    - Rol farmacia: se quitan las de agenda (propose/book/reschedule/route_out),
      se mantienen las transversales (update_ficha, handoff) y se añaden las de
      catálogo (buscar_medicamento, sugerir_generico, info_provider).
    - Rol agenda (default): schema completo (compatibilidad con el rol original).
    """
    if not farmacia:
        return list(TOOL_SCHEMAS)
    return [
        t
        for t in TOOL_SCHEMAS
        if t["function"]["name"] in CORE_TOOLS or t["function"]["name"] in FARMACIA_TOOLS
    ]

# Cuántos huecos quedan RESERVABLES tras un propose_slots. El agente muestra 3
# a la vez (regla del prompt), pero guardar solo 3 lo dejaba sin nada que
# ofrecer cuando el lead pedía otro día: el catálogo reservable es más ancho
# que el menú que se enseña.
MAX_OFFERED = 12
# Reparto pedido al CRM: hasta 3 huecos por día, en 5 días distintos.
OFFER_PER_DAY = 3
OFFER_DAYS = 5

TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "update_ficha",
            "description": (
                "Guarda o actualiza la ficha del lead en el CRM (merge: solo los "
                "campos que mandes). Llámala en cuanto descubras un dato nuevo."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "rubro": {"type": "string"},
                    "rol": {
                        "type": "string",
                        "description": "dueno | hijo_del_dueno | empleado | otro",
                    },
                    "tamano_aprox": {"type": "string"},
                    "sistemas": {"type": "string"},
                    "dolor_principal": {"type": "string"},
                    "geo": {"type": "string"},
                    "calificado": {"type": "boolean"},
                    "resultado": {
                        "type": "string",
                        "description": "agendo | dio_diy | handoff | sin_respuesta",
                    },
                    "notas": {"type": "string"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "propose_slots",
            "description": (
                "Consulta la disponibilidad real de la agenda del negocio. Te "
                "regresa los huecos libres REPARTIDOS entre los próximos días, "
                "cada uno con su día en palabras (hoy/mañana/nombre del día). "
                "Ofrece al lead máximo 3, los que embonen con lo que pidió. Si "
                "el día que pidió no aparece, es que no hay agenda ese día: "
                "dilo. SOLO estos horarios serán reservables después."
            ),
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "book_session",
            "description": (
                "Reserva la cita en uno de los horarios previamente ofrecidos. "
                "start_utc debe ser EXACTAMENTE el start_utc de un slot ofrecido "
                "en esta conversación. Llámala SOLO después de haber nombrado el "
                "día completo y de que el lead lo aceptara sin ambigüedad."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "start_utc": {
                        "type": "string",
                        "description": "ISO 8601 UTC del slot elegido, tal cual se ofreció",
                    },
                    "dia_confirmado": {
                        "type": "string",
                        "description": (
                            "Lo que el lead escribió para aceptar ESE día concreto. "
                            "Si no puedes citarlo, todavía no confirmó: pregunta "
                            "en vez de reservar."
                        ),
                    },
                },
                "required": ["start_utc", "dia_confirmado"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "reschedule_session",
            "description": (
                "Mueve la cita YA agendada del lead a otro horario ofrecido. "
                "Mismo protocolo que book_session: primero propose_slots, luego "
                "confirmas el día completo, y hasta entonces mueves."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "start_utc": {
                        "type": "string",
                        "description": "ISO 8601 UTC del nuevo slot, tal cual se ofreció",
                    },
                    "dia_confirmado": {
                        "type": "string",
                        "description": "Lo que el lead escribió para aceptar ESE día",
                    },
                },
                "required": ["start_utc", "dia_confirmado"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "route_out",
            "description": (
                "Marca al lead como no calificado (hoy). Después despídete con "
                "honestidad, compartiendo los recursos alternativos del negocio "
                "si existen, puerta abierta."
            ),
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "handoff",
            "description": (
                "Pasa la conversación a un humano del negocio y pausa la IA. Tu "
                "mensaje de despedida se envía ANTES de la pausa — salvo en el "
                "handoff por hostilidad, donde cierras sobrio sin anunciarlo."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "reason": {
                        "type": "string",
                        "description": "Motivo breve (p.ej. 'pidió humano', 'duda fuera del conocimiento')",
                    }
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "buscar_medicamento",
            "description": (
                "Consulta la disponibilidad y el precio de un medicamento en el "
                "catálogo de la farmacia. Devuelve el producto con su precio y si "
                "está disponible. Llámala SOLO cuando el cliente pida un "
                "medicamento CONCRETO por su nombre (p. ej. 'losartán', 'daflon "
                "500', 'paracetamol'). NO la llames para preguntas generales de "
                "precios, comparadores, catálogos completos, saludos, reclamos u "
                "off-topic: si el cliente no nombra un medicamento específico, "
                "responde directamente sin usar esta herramienta. NUNCA inventes "
                "precios: si no aparece aquí, no está en el catálogo."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "nombre": {
                        "type": "string",
                        "description": "Nombre del medicamento a buscar (p. ej. 'losartán 50 mg')",
                    },
                },
                "required": ["nombre"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "sugerir_generico",
            "description": (
                "Busca alternativas genéricas de un medicamento en el catálogo de "
                "la farmacia. Úsala para ofrecer la opción más económica cuando el "
                "cliente lo pida o cuando tenga sentido."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "nombre": {
                        "type": "string",
                        "description": "Nombre del medicamento del que se buscan genéricos",
                    },
                },
                "required": ["nombre"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "info_provider",
            "description": (
                "Devuelve la información de la farmacia: dirección, horario y "
                "ciudad. Úsala cuando el cliente pregunte dónde está la farmacia, "
                "su horario o su ubicación."
            ),
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "agregar_al_carrito",
            "description": (
                "Añade (o incrementa) un medicamento al pedido del cliente, con "
                "su cantidad. Producto y precios deben venir EXACTAMENTE de un "
                "resultado previo de buscar_medicamento (productId/precio/..."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "productId": {
                        "type": "string",
                        "description": "productId del producto del catálogo (de buscar_medicamento)",
                    },
                    "producto": {
                        "type": "string",
                        "description": "Nombre del medicamento (producto del catálogo)",
                    },
                    "presentacion": {"type": "string", "description": "Presentación (opcional)"},
                    "laboratorio": {"type": "string", "description": "Laboratorio/marca (opcional)"},
                    "cantidad": {
                        "type": "integer",
                        "description": "Cuántas cajas/unidades quiere (mínimo 1)",
                    },
                    "precioUsd": {"type": "number", "description": "Precio unitario en USD"},
                    "precioBs": {"type": "number", "description": "Precio unitario en Bs"},
                },
                "required": ["productId", "producto", "cantidad", "precioUsd"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "ver_carrito",
            "description": (
                "Devuelve el resumen del pedido actual del cliente: productos, "
                "cantidades, precios y total (USD y Bs). Úsala cuando el cliente "
                "quiera ver su pedido o al cerrar la compra."
            ),
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "actualizar_cantidad",
            "description": (
                "Corrige la cantidad EXACTA de un medicamento ya agregado al "
                "pedido cuando el cliente la cambia (p. ej. 'solo quiero 3 "
                "cajas'). NO suma: reemplaza la cantidad del producto por la "
                "nueva. Producto y precios deben venir del resultado previo de "
                "buscar_medicamento (productId)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "productId": {
                        "type": "string",
                        "description": "productId del producto del catálogo (de buscar_medicamento)",
                    },
                    "cantidad": {
                        "type": "integer",
                        "description": "Nueva cantidad exacta de cajas/unidades (mínimo 1)",
                    },
                },
                "required": ["productId", "cantidad"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "finalizar_pedido",
            "description": (
                "Registra el pedido del carrito en el CRM como nota de la "
                "conversación y lo marca como listo para que un humano lo "
                "procese. Después limpia el carrito. Úsala SOLO cuando el "
                "cliente haya confirmado que NO quiere agregar más productos."
            ),
            "parameters": {"type": "object", "properties": {}},
        },
    },
]


def _iso_z(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_utc(value: str) -> datetime | None:
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except (TypeError, ValueError, AttributeError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _label_of(raw: dict[str, Any], start: datetime) -> str:
    """Etiqueta con el día en palabras: "hoy viernes 7 de agosto, 10:30".

    La corta del CRM ("vie 7 ago, 10:30") se presta a que el lead entienda
    otro día: basta que conteste "10:30, de mañana" a una oferta de HOY para
    agendar mal. Si el CRM no manda `dayLabel` (respuestas sin reparto, p. ej.
    las alternativas de un slot_taken), se cae a la corta.
    """
    day_label = str(raw.get("dayLabel") or "").strip()
    time = str(raw.get("time") or "").strip()
    if day_label and time:
        return f"{day_label}, {time}"
    return str(raw.get("label") or _iso_z(start))


def _slots_from_payload(
    conversation_id: int, raw_slots: list[dict[str, Any]]
) -> list[OfferedSlot]:
    """Convierte slots del CRM ({startUtc,endUtc,label}) a OfferedSlot, tolerante."""
    out: list[OfferedSlot] = []
    for raw in raw_slots[:MAX_OFFERED]:
        start = _parse_utc(str(raw.get("startUtc") or ""))
        if start is None:
            continue
        end = _parse_utc(str(raw.get("endUtc") or "")) if raw.get("endUtc") else None
        out.append(
            OfferedSlot(
                conversation_id=conversation_id,
                start_utc=start,
                end_utc=end,
                label=_label_of(raw, start),
            )
        )
    return out


def _slots_for_llm(slots: list[OfferedSlot]) -> list[dict[str, str]]:
    return [{"start_utc": _iso_z(s.start_utc), "label": s.label} for s in slots]


# -------------------------------------------------------- farmacia: helpers ---
# Extraen el miligramo (mg) y la marca de los productos devueltos por el CRM,
# para que la IA detecte cuándo un principio activo tiene varias presentaciones
# y decida preguntar (más amigable/preciso) en vez de listar un grupo grande.

_MG_RE = re.compile(r"(\d+)\s*(?:mg|miligramo)", re.IGNORECASE)


def _extraer_miligramos(products: list[dict[str, Any]]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for p in products:
        nombre = f"{p.get('producto') or ''} {p.get('presentacion') or ''}"
        m = _MG_RE.search(nombre)
        if m and m.group(1) not in seen:
            seen.add(m.group(1))
            out.append(f"{m.group(1)} mg")
    return out


def _extraer_marcas(products: list[dict[str, Any]]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for p in products:
        marca = str(p.get("laboratorio") or "").strip()
        if marca and marca.lower() not in seen:
            seen.add(marca.lower())
            out.append(marca)
    return out


def _fmt_ve(num) -> str:
    """Formato venezolano: coma decimal y punto de miles (1.234,56).

    Acepta int/float y Decimal (asyncpg devuelve decimal.Decimal para columnas
    NUMERIC del carrito; si se rechaza, el subtotal sale $— aunque el precio
    esté guardado).
    """
    if isinstance(num, Decimal):
        num = float(num)
    if not isinstance(num, (int, float)):
        return "—"
    s = f"{num:,.2f}"  # 1,234.56 (estilo US)
    # intercambiar coma y punto: 1.234,56
    return s.replace(",", "X").replace(".", ",").replace("X", ".")


def _normalizar_tildes(texto: str) -> str:
    """Quita tildes/diacríticos: 'potásico' → 'potasico', 'á' → 'a'.

    El catálogo guarda los nombres sin tildes; el motor de búsqueda matchea
    tokens exactos (AND), así que 'potásico' no encuentra 'potasico'.
    """
    import unicodedata

    return "".join(
        c for c in unicodedata.normalize("NFD", texto) if unicodedata.category(c) != "Mn"
    )


def _dedupe_por_nombre(products: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """El catálogo de Firebase repite el MISMO ítem (mismo nombre) con distintos
    productId/precio (una fila por farmacia/precio). Dedupe por nombre quedándose
    con el de MENOR precio."""
    mejores: dict[str, dict[str, Any]] = {}
    for p in products:
        n = (p.get("producto") or "").strip()
        if not n:
            continue
        precio = p.get("precio")
        prev = mejores.get(n)
        if prev is None or (isinstance(precio, (int, float)) and precio < (prev.get("precio") or 0)):
            mejores[n] = p
    return list(mejores.values())


_RE_UNIDADES_NOMBRE = {
    "mg", "mcg", "gr", "g", "ml", "cc", "ui", "kg", "meq",
    "tab", "tabs", "tableta", "tabletas", "cap", "caps", "capsula", "capsulas",
    "comp", "comprimido", "comprimidos", "gragea", "grageas", "sobre", "sobres",
    "amp", "ampolla", "ampollas", "vial", "viales", "und", "unid", "unidad", "unidades",
    "recubierta", "recubiertas", "recubierto", "recubiertos", "masticable", "masticables",
    "efervescente", "efervescentes", "x", "de", "con", "lp",  # 'lp' se re-añade abajo
}
_RE_CANTIDAD_ENVASE = re.compile(
    r"(?:x\s*)?(\d{1,4})\s*"
    r"(tab|tabs|tabletas?|caps?|c[aá]psulas?|comp|comprimidos?|grageas?|sobres?|"
    r"ampollas?|viales?|und|unidades?)\b",
    re.IGNORECASE,
)


def _separa_pegados(nombre: str) -> str:
    """'25MGX20COMP' → '25 MG X 20 COMP'; '12.5MG' → '12.5 MG'.

    El catálogo pega número y unidad, y sin separarlos el tokenizador devuelve '12.5mg' como
    si fuera una palabra: la dosis no se reconoce y la clave de presentación no agrupa.
    OJO: no se usa `_norm` porque colapsa el punto decimal ('12.5' → '12 5') y entonces la
    dosis se lee como '5 mg'.
    """
    n = (nombre or "").lower()
    n = n.replace("á", "a").replace("é", "e").replace("í", "i").replace("ó", "o").replace("ú", "u")
    n = re.sub(r"(?<=\d)([a-z])", r" \1", n)
    n = re.sub(r"([a-z])(?=\d)", r"\1 ", n)
    n = re.sub(r"\b(mg|ml|mcg|gr|g|ui|meq|cc)\s*x\b", r"\1 x", n)
    n = re.sub(r"\s{2,}", " ", n)
    return n.strip()


_CALIFICADORES_DE_NOMBRE = {
    "lp", "forte", "plus", "duo", "retard", "jr", "ped", "pediatrico", "adulto",
    "infantil", "susp", "sol", "gel", "crema", "mr", "od", "sr", "xr",
}

# SABORES: dos presentaciones del MISMO fármaco con distinto sabor son productos
# DISTINTOS para el cliente. Sin esto, el dedupe de presentación colapsaba
# 'BENZODIAZOL TAB MAST MIEL Y LIMON X 16' con 'BENZODIAZOL TAB MAST TUTTI
# FRUTTI X 16' —mismo núcleo, misma dosis, mismo envase— y el cliente que pedía
# MIEL Y LIMÓN recibía TUTTI FRUTTI (provider 04, 2026-11-18). Van de más largo a
# más corto para que 'miel y limon' gane a 'miel'.
_SABORES = (
    "miel y limon", "miel limon", "tutti frutti", "frutos rojos", "frutos secos",
    "miel de abeja", "hierbabuena", "chicle de menta",
    "miel", "limon", "fresa", "naranja", "menta", "cereza", "uva", "frambuesa",
    "mora", "durazno", "melocoton", "mango", "pina", "coco", "chocolate",
    "vainilla", "canela", "eucalipto", "propoleo", "jengibre", "sandia",
    "mandarina", "toronja", "platano", "guayaba", "parchita", "tamarindo",
    "anis", "avellana", "almendra", "banana", "pera", "manzana",
)


def _sabor_del_nombre(nombre: str) -> str:
    """Sabor declarado en el título, para que no se confunda con otra presentación."""
    limpio = _normalizar_tildes((nombre or "").lower())
    for s in _SABORES:
        if re.search(rf"(?<![a-z]){re.escape(s)}(?![a-z])", limpio):
            return s
    return ""


def _clave_de_presentacion(
    p: dict[str, Any], universo: list[dict[str, Any]] | None = None
) -> tuple:
    """(fármaco sin marca, dosis, cantidad de envase).

    El nombre se reduce a sus DOS primeras palabras útiles (molécula + sal, o 'metformina lp'):
    el resto del título es laboratorio o adorno ('DROTAFARMA', 'NEO QUIMICA', 'ANGELUS'). Así
    'HIDROCLOROTIAZIDA 12.5MG X 10 TABLETAS DROTAFARMA' y 'HIDROCLOROTIAZIDA 12.5 MG X 10 COMP
    (SPEFAR)' son la MISMA presentación para el cliente (provider 32, 2026-10-30).
    """
    nombre = _separa_pegados(p.get("producto") or "")
    tokens = _tokens_con_decimal(nombre)
    utiles = [
        w for w in tokens
        if w not in _RE_UNIDADES_NOMBRE
        and not re.fullmatch(r"[\d.,]+", w)
    ]
    # El núcleo es la MOLÉCULA y, si la segunda palabra la califica de verdad (sal o
    # cualificador), también esa: 'LOSARTAN POTASICO' ≠ 'LOSARTAN'; 'METFORMINA LP' ≠
    # 'METFORMINA'. Cualquier otra segunda palabra es el LABORATORIO ('... DROTAFARMA',
    # '... ANGELUS', '... SPEFAR') y se descarta.
    nucleo = utiles[:1]
    if len(utiles) >= 2 and (
        utiles[1] in _SALES_FARMACEUTICAS or utiles[1] in _CALIFICADORES_DE_NOMBRE
    ):
        nucleo = utiles[:2]
    dosis = _extraer_dosis(nombre)
    m = _RE_CANTIDAD_ENVASE.search(nombre)
    cantidad = m.group(1) if m else ""
    sabor = _sabor_del_nombre(nombre)
    # ── CLAVE DEGENERADA: NO HAY NADA QUE DISTINGA UNA PRESENTACIÓN ──
    #
    # Sin dosis, sin envase y sin sabor, el núcleo solo NO identifica un producto:
    # identifica una CATEGORÍA. Colapsar por él borra productos distintos de verdad.
    #
    # Caso real (provider 04, 2026-11-18): el cliente escribió "Tensiometro" y el
    # agente ofreció UNO cuando el catálogo tiene dos:
    #     TENSIOMETRO DIGITAL PORTATIL VERDE   $33,00
    #     TENSIOMETRO MANUAL AZUL              $36,05
    # Los dos dan clave ('tensiometro', '', '', ''), así que el dedupe se quedaba con
    # el más barato y el cliente nunca supo que existía el manual.
    #
    # En ese caso la clave pasa a ser el conjunto de palabras SIGNIFICATIVAS del
    # título: dos renglones idénticos de distinto laboratorio siguen colapsando (es el
    # motivo por el que el dedupe existe), pero "digital portátil verde" y "manual
    # azul" son productos distintos, igual que dos sabores.
    if not dosis and not cantidad and not sabor:
        significativas = tuple(
            sorted(
                w
                for w in utiles[1:]
                if len(w) >= 3 and not w.isdigit() and w not in _CALIFICADORES_DE_NOMBRE
            )
        )
        if significativas:
            return (tuple(nucleo), "", "", "", significativas)
    # El sabor discrimina: "miel y limón" y "tutti frutti" son productos distintos.
    return (tuple(nucleo), dosis, cantidad, sabor)


def _dedupe_por_presentacion(
    products: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Una sola opción por (fármaco, dosis, cantidad), la MÁS BARATA.

    El catálogo lista la misma presentación de cinco laboratorios con precios distintos; al
    cliente le sirve ver la más barata, no cinco renglones idénticos.
    """
    mejores: dict[tuple, dict[str, Any]] = {}
    orden: list[tuple] = []
    for p in products:
        try:
            clave = _clave_de_presentacion(p, products)
        except Exception:  # noqa: BLE001
            clave = (str(p.get("producto")), "", "")
        precio = p.get("precio")
        prev = mejores.get(clave)
        if prev is None:
            mejores[clave] = p
            orden.append(clave)
        elif isinstance(precio, (int, float)) and precio < (prev.get("precio") or 0):
            mejores[clave] = p
    return [mejores[k] for k in orden]


def _es_accesorio_medico(p: dict[str, Any]) -> bool:
    """True si el producto es un ACCESORIO/insumo médico, no un medicamento.

    El fallback por principio activo (p. ej. 'lantus' → 'insulina') puede
    devolver accesorios (jeringas, agujas, tiras reactivas) que NO son el
    fármaco que el cliente pidió. Si tras filtrar solo quedan accesorios, el
    agente debe decir honestamente que el medicamento no está disponible y
    escalar, en vez de ofrecer una jeringa como si fuera la respuesta a
    'Lantus'.
    """
    nombre = (p.get("producto") or p.get("nombre") or "").lower()
    if not nombre:
        return False
    nombre_sin = _normalizar_tildes(nombre)
    for acc in _ACCESORIOS_MEDICOS:
        if acc in nombre_sin:
            return True
    return False


def _filtrar_accesorios(products: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Descarta accesorios/insumos médicos de una lista de productos."""
    return [p for p in products if not _es_accesorio_medico(p)]


def _quitar_accesorios_no_pedidos(
    products: list[dict[str, Any]], termino: str
) -> list[dict[str, Any]]:
    """Fuera los productos que son SOLO accesorio cuando el cliente no pidió el accesorio.

    «insulina 70/30» traía JERINGA 1ML INSULINA GDG como opción 1 (el título lleva
    «insulina» y el catálogo es difuso): provider 36, 2026-12-31 12:24. Si el término ES el
    accesorio («jeringa 5 ml») no se toca. Si al quitarlos no queda nada, se devuelve la
    lista original: mejor una lista con accesorio que ninguna.
    """
    if not products:
        return products
    from app.turn import (  # noqa: PLC0415 — import local para evitar el ciclo
        _es_producto_accesorio,
        _es_solo_accesorio_de_aplicacion,
    )
    if _es_solo_accesorio_de_aplicacion(termino):
        return products
    sin = [
        p
        for p in products
        if not _es_producto_accesorio(str(p.get("nombre") or p.get("producto") or ""))
    ]
    if not sin or len(sin) == len(products):
        return products
    logger.info(
        "buscar_medicamento: '%s' — %d accesorio(s) descartado(s) de la lista",
        termino, len(products) - len(sin),
    )
    return sin


def _extraer_dosis(texto: str) -> str:
    """Extrae la dosis ("40 mg", "500 mg", "120 ml") de un término de medicamento.

    Devuelve "" si no hay. Se usa para NO perder la concentración al cambiar de
    marca a principio activo: el cliente pidió "esoz 40 mg", el LLM devuelve
    "omeprazol" sin dosis, y buscar así mezclaba 20 y 40 mg en la misma lista.

    Solo número + unidad de DOSIS (mg/mcg/g/ml/ui); nunca la cantidad de envase
    ("x 10 cap", "20 tabletas"), que no es concentración.
    """
    if not texto:
        return ""
    # «OMEGA 3.6.9» NO ES UNA DOSIS: la cadena de tres cifras se leía como «3.6 mg» y el agente
    # decía «No tengo de 3.6 mg. Lo tengo en: 1000 mg» sobre el OMEGA 3,6,9 (provider 36,
    # 2026-12-21 08:19).
    texto = re.sub(r"\b\d+(?:[.,\-]\d+){2,}\b", " ", texto)
    # DOSIS COMPUESTA: «crisomet 50/500 mg» → «50/500 mg». El par entero es la
    # concentración de una combinación (sitagliptina 50 + metformina 500); quedarse con el
    # primer número hacía que el aviso hablara de una dosis que el cliente nunca pidió.
    _mc = re.search(
        r"\b(\d+(?:[.,]\d+)?)\s*/\s*(\d+(?:[.,]\d+)?)\s*(mg|mcg|g|gr|ml|cc|ui)\b",
        texto.lower(),
    )
    if _mc:
        return (
            f"{_mc.group(1).replace(',', '.')}/{_mc.group(2).replace(',', '.')} "
            f"{_mc.group(3).replace('.', '')}"
        )
    # El par SIN unidad también es una dosis compuesta («crisomet 50/500»): el catálogo la
    # escribe en mg y el cliente omite la unidad.
    _mc_sin = re.search(
        r"\b(\d+(?:[.,]\d+)?)\s*/\s*(\d+(?:[.,]\d+)?)\b(?!\s*(?:mg|mcg|g|gr|ml|cc|ui))",
        texto.lower(),
    )
    if _mc_sin:
        return (
            f"{_mc_sin.group(1).replace(',', '.')}/"
            f"{_mc_sin.group(2).replace(',', '.')}"
        )
    m = re.search(
        r"\b(\d+(?:[.,]\d+)?)\s*(mg|mcg|g|gr|ml|cc|ui|u\.i\.)\b",
        texto.lower(),
    )
    if not m:
        return ""
    return f"{m.group(1).replace(',', '.')} {m.group(2).replace('.', '')}"


def _dosis_sin_unidad(texto: str) -> str:
    """Dosis del texto ASUMIENDO mg, cuando el cliente la escribe sin unidad.

    Una cadena de cifras («Omega 3.6.9») NO es una dosis.

    Caso real (provider 05): el cliente pidió 3 medicamentos cada uno con su dosis, sin 'mg':
        "Dame precio  de hidrocoticida de 12.5
         Cardesartan de 16
         Cardevidol 6.25"
    El pipeline descartaba los números (van sueltos, sin unidad) y el catálogo devolvía TODAS
    las concentraciones mezcladas: hidroclorotiazida 12.5 y 25; candesartán 8 y 16; carvedilol
    6.25, 12.5 y 25. El cliente había dicho la dosis de cada uno.

    DOS GUARDAS, ambas medidas:
      1. Un DECIMAL es siempre una dosis: un envase no se escribe "12.5" ni "6.25".
      2. Un ENTERO se acepta solo si NO es una cantidad de compra/envase. 'el de 30 tabletas'
         o '2 cajas' describen el ENVASE, no la concentración — asumir mg ahí mostraría un
         producto equivocado.

    Devuelve '' si no hay una dosis reconocible. NUNCA la unidad: el llamador decide (aquí se
    asume mg, que es lo que pide el caso).
    """
    if not texto:
        return ""
    t = texto.strip().lower()
    # «OMEGA 3.6.9» NO ES UNA DOSIS: la cadena de tres cifras se leía como 3.6 (y con la unidad
    # asumida, el aviso decía «No tengo de 3.6 mg» sobre el OMEGA 3,6,9).
    t = re.sub(r"\b\d+(?:[.,\-]\d+){2,}\b", " ", t)
    # Guarda 2: cantidad de compra o envase explícito → no es dosis.
    if _RE_CANTIDAD_COMPRA_DOSIS.search(t) or _RE_X_ENVASE_DOSIS.search(t):
        return ""
    # Guarda 1: decimal → dosis segura.
    m = re.search(r"\b(\d+[.,]\d+)\b", t)
    if m:
        return m.group(1).replace(",", ".")
    # Entero: solo precedido de 'de'/'del' ('de 16'), o suelto tras el fármaco.
    m = re.search(r"\b(?:de|del)\s+(\d{1,4})\b", t)
    if m:
        return m.group(1)
    m = re.search(r"\b(\d{1,4})\s*(?:mg|mcg|g|ml)?\s*$", t)
    if m and m.group(1):
        return m.group(1)
    return ""


# Cantidad de COMPRA o envase: nunca es una dosis. Se usa en `_dosis_sin_unidad`.
_RE_CANTIDAD_COMPRA_DOSIS = re.compile(
    r"\b\d+\s*(?:cajas?|unidades?|frascos?|paquetes?|blisters?|tabs?|tabletas?|"
    r"caps?|cápsulas?|capsulas?|comprimidos?|sobres?|ampollas?)\b",
    re.IGNORECASE,
)
# El "x N" del título ('x 30 tab') es envase, no dosis.
_RE_X_ENVASE_DOSIS = re.compile(r"\bx\s*\d{1,3}\b", re.IGNORECASE)

# LA FORMA FARMACÉUTICA ESCRITA CON TODAS SUS LETRAS, COMO LA ABREVIA EL CATÁLOGO.
# «notolac subligual 30mg» (con el typo del cliente) daba 0 resultados porque el motor matchea
# TODOS los tokens y el catálogo titula «KETOROLAC NOTOLAC SL 30MG. X4 TAB. FARMA»: «sublingual»
# no aparece, aparece «SL». El medicamento estaba y se anunció como no disponible (provider 36,
# 2026-12-25 16:33).
_FORMA_ABREV: dict[str, str] = {
    "sublingual": "sl", "subligual": "sl", "sublinguales": "sl",
    "inyectable": "iny", "inyectables": "iny", "inyeccion": "iny",
    "suspension": "susp", "jarabe": "jar",
    "comprimido": "comp", "comprimidos": "comp", "tableta": "tab", "tabletas": "tab",
    "capsula": "caps", "capsulas": "caps",
    "supositorio": "supos", "supositorios": "supos", "gotas": "got",
    "ampolla": "amp", "ampollas": "amp",
}


# Palabras de un PRINCIPIO ACTIVO que no identifican nada por sí solas: «vitaminas del
# complejo b» tiene una específica («complejo») y el resto son genéricas. Exigir solo
# «vitaminas» devuelve cualquier multivitamínico.
_PA_GENERICAS_T = {
    "vitamina", "vitaminas", "minerales", "mineral", "suplemento", "suplementos",
    "multivitaminas", "multivitaminico", "multivitaminicos", "nutrientes", "del", "de",
    "la", "el", "los", "las", "y", "con", "para", "acido", "sodico", "potasico",
}


def _palabras_especificas_del_pa(consulta_pa: str) -> list[str]:
    """Palabras del principio activo que de verdad lo identifican (sin genéricas)."""
    return [
        w for w in _normalizar_tildes((consulta_pa or "").lower()).split()
        if len(w) >= 3 and w not in _PA_GENERICAS_T
    ]


def _abreviar_formas_farmaceuticas(termino: str) -> str:
    """Cambia la forma escrita entera por la abreviatura del catálogo (SL, TAB, CAPS…)."""
    salida: list[str] = []
    for w in (termino or "").split():
        base = _normalizar_tildes(w.lower()).strip(",.")
        salvo = _FORMA_ABREV.get(base)
        salida.append(salvo if salvo else w)
    return " ".join(salida)


# LA FORMA FARMACÉUTICA BIEN ESCRITA EN EL ENCABEZADO. El cliente escribe «notolac subligual
# 30mg» y el encabezado salía con su typo («NOTOLAC SUBLIGUAL 30MG») aunque el producto que se
# le ofrece está bien: corregir la palabra de la forma no cambia lo que pidió, lo escribe bien.
_FORMAS_CANONICAS = (
    "sublingual", "inyectable", "suspension", "jarabe", "comprimido", "tableta", "capsula",
    "supositorio", "gotas", "ampolla", "crema", "locion", "parche", "polvo", "gel", "ovulo",
)


def _corregir_forma_farmaceutica(termino: str) -> str:
    """Corrige un typo en la palabra de la forma farmacéutica («subligual» → «sublingual»)."""
    import difflib

    salida: list[str] = []
    for w in (termino or "").split():
        base = _normalizar_tildes(w.lower()).strip(",.")
        if len(base) >= 6 and base not in _FORMAS_CANONICAS:
            cerca = difflib.get_close_matches(base, _FORMAS_CANONICAS, n=1, cutoff=0.85)
            # NO es un typo si es la misma palabra en plural («capsulas» → «capsula» perdía la
            # ese): el plural es correcto y se deja tal cual.
            if cerca and not base.startswith(cerca[0]):
                salida.append(cerca[0])
                continue
        salida.append(w)
    return " ".join(salida)


def _singularizar(termino: str) -> str:
    """Pasa al singular la última palabra que lo parezca («polivitaminicos» → «polivitaminico»).

    El catálogo escribe los productos en singular; el cliente (o el OCR de una receta) los
    escribe en plural y la búsqueda devuelve cero. Solo se toca una palabra, y solo si tiene
    más de cuatro letras y acaba en «s»: «omega 3», «caps», «vitamina c» quedan intactos.
    """
    partes: list[str] = (termino or "").split()
    for i in range(len(partes) - 1, -1, -1):
        w = partes[i]
        bajo = w.lower()
        if len(w) <= 4 or not bajo.endswith("s"):
            continue
        if bajo.endswith("es") and len(w) > 5:
            partes[i] = w[:-2]
        else:
            partes[i] = w[:-1]
        return " ".join(partes)
    return termino


def _variantes_typo(term: str, max_variantes: int | None = None) -> list[str]:
    """Genera variantes plausibles de un término mal escrito, para reintentar.

    El catálogo ya matchea Levenshtein ≤1 ("dreene"→"drene",
    "paracetmol"→"paracetamol"), así que borrar/duplicar UNA letra ya está
    cubierto: esas categorías van al final y por eso no hace falta gastar cupo
    en ellas. Lo que el catálogo NO alcanza es la DISTANCIA 2, donde domina la
    transposición de dos letras contiguas ("diclofencao"→"diclofenaco").

    Devuelve variantes en orden de probabilidad, sin repetir el original. El
    llamador las prueba contra el catálogo y se para en la primera que dé
    resultados: NUNCA se inventa un producto, solo se reformula la consulta.
    """
    t = (term or "").strip().lower()
    if not t or len(t) > 40:
        return []
    palabras = t.split()
    out: list[str] = []

    def _agrega(cand: str) -> None:
        cand = cand.strip()
        if cand and cand != t and cand not in out:
            out.append(cand)

    # Solo se corrige la ÚLTIMA palabra (la marca/fármaco); corregir la dosis
    # ("80" → "40") sería inventar la concentración que pidió el cliente.
    nucleo = palabras[-1] if palabras else ""
    if len(nucleo) < 4:
        return []
    prefijo = " ".join(palabras[:-1])

    def _variante_de(nueva: str) -> str:
        return f"{prefijo} {nueva}".strip() if prefijo else nueva

    # Presupuesto de intentos proporcional al largo de la palabra: una palabra
    # corta (≤6) casi nunca trae un typo de distancia 2 y el catálogo la cubre;
    # una larga sí, y tiene más posiciones donde fallar. Bounded para no gastar
    # una tormenta de consultas cuando el producto simplemente no existe.
    if max_variantes is None:
        max_variantes = min(12, max(5, len(nucleo)))

    # Orden: colapsado → TODAS las transposiciones → confusiones de grafía →
    # (relleno) una letra quitada/duplicada, que el catálogo ya resuelve.
    # La transposición necesita su cupo completo: en "diclofencao" la correcta
    # está en la posición 8 de 9, así que no se puede intercalar con otras
    # categorías ni quedarse con un cupo corto.
    colapsado = re.sub(r"(.)\1+", r"\1", nucleo)
    variantes: list[str] = []
    if colapsado != nucleo and len(colapsado) >= 4:
        variantes.append(colapsado)
    variantes += [
        nucleo[:i] + nucleo[i + 1] + nucleo[i] + nucleo[i + 2:]
        for i in range(len(nucleo) - 1)
    ]
    conf = [("z", "s"), ("s", "z"), ("c", "s"), ("s", "c"), ("b", "v"),
            ("v", "b"), ("ll", "y"), ("y", "ll"), ("qu", "c"), ("c", "qu")]
    variantes += [nucleo.replace(a, b, 1) for a, b in conf if a in nucleo]
    if nucleo.startswith("h"):
        variantes.append(nucleo[1:])
    if len(nucleo) >= 6:
        variantes += [nucleo[:i] + nucleo[i + 1:] for i in range(1, len(nucleo) - 1)]
    variantes += [nucleo[:i] + nucleo[i] + nucleo[i:] for i in range(len(nucleo))]

    for cand in variantes:
        _agrega(_variante_de(cand))
        if len(out) >= max_variantes:
            break
    return out[:max_variantes]


# Umbral de similitud para aceptar un token del catálogo como la grafía correcta.
# CALIBRADO con datos reales (provider 27): los typos verdaderos puntúan
# 'hidrocoticida'→hidroclorotiazida 0.800, 'cardesartan'→candesartan 0.909,
# 'cardevidol'→carvedilol 0.700, 'atamle'→atamel 0.833, 'omeprasol'→omeprazol 0.889.
# Los NO-typos quedan por debajo: 'magnesio plus life' 0.571,
# 'medicamento controlado manejan' 0.556, 'dovilin' 0.533, 'audio lead' 0.444.
# 0.65 separa ambos grupos con margen (el typo más flojo es 0.700).
_UMBRAL_TYPO_CATALOGO = 0.65

# Para RE-BUSCAR por el núcleo solo (ver `buscar_medicamento`) se exige más que para
# corregir un typo: que la corrección sea una VARIANTE DE ESCRITURA del mismo fármaco, no
# una palabra parecida de otro producto. MEDIDO contra los catálogos reales:
#     hialuronico -> hialuronato   0.818  (mismo principio activo: TOPTEAR)   -> DEBE pasar
#     sensodyne   -> sensitive     0.556  (otra marca: Colgate Sensitive)     -> NO debe pasar
#     acetalicio  -> acetilsalicilico 0.769 (typo real; no necesita esta rama)
# El umbral de typo (0.65) NO separa los dos primeros casos; 0.75 sí, con hueco 0.194.
# Con 0.65 la rama del núcleo cambiaba SENSODYNE por una pasta de otra marca y tapaba el
# aviso de que no está; con 0.85 se perdía el ácido hialurónico.
_UMBRAL_NUCLEO_MISMO_FARMACO = 0.75

# Prefijos con los que se sondea el catálogo, de más largo a más corto. Hace falta bajar
# hasta 3 letras: en 'cardevidol' el error está en la posición 4, así que 'card' NO trae
# CARVEDILOL — solo un prefijo más corto ('car') lo alcanza.
_PREFIJOS_SONDEO = (8, 6, 5, 4, 3)


def _tokens_de_catalogo(products: list[dict[str, Any]]) -> set[str]:
    """Tokens 'con cuerpo' (5+ letras) de los nombres del catálogo."""
    out: set[str] = set()
    for p in products:
        nom = str(p.get("producto") or p.get("nombre") or p.get("title") or "").lower()
        for w in re.split(r"[\s\-+/()]+", nom):
            w = w.strip(".,;:")
            if len(w) >= 5 and w.isalpha():
                out.add(w)
    return out


def _mejor_token_catalogo(nucleo: str, tokens: set[str]) -> tuple[str | None, float, float]:
    """El token del catálogo más parecido al núcleo escrito, con su margen.

    Devuelve (token, ratio, margen_sobre_el_segundo). El margen es lo que distingue
    'cardevidol'→carvedilol (margen 0.033, gana igual) de 'colmo'→colonia (margen 0.000,
    empate: no se debe elegir). Un empate significa que el catálogo tiene varias palabras
    igual de parecidas y elegir una sería adivinar.
    """
    if not nucleo or not tokens:
        return None, 0.0, 0.0
    scored = sorted(
        ((difflib.SequenceMatcher(None, nucleo, t).ratio(), t) for t in tokens),
        reverse=True,
    )
    if not scored:
        return None, 0.0, 0.0
    mejor_ratio, mejor = scored[0]
    segundo = scored[1][0] if len(scored) > 1 else 0.0
    return mejor, mejor_ratio, mejor_ratio - segundo


def _correccion_por_largo_plausible(escrito: str, candidato: str) -> bool:
    """¿La corrección tiene la FORMA de un typo y no de otra palabra?

    Un typo quita, cambia o traspone letras: la palabra queda igual de larga o MÁS
    larga (el cliente se comió una letra). No convierte una palabra en otra mucho más
    corta. Cuando lo hace, no es un typo de lo que escribió: es OTRA palabra.

    Caso real (conv 2109, provider 19):
        'panadol'  → 'panal'   (7 → 5 letras) → PANAL BABYGANICS, PANAL MIMLOT...
    El cliente pedía Panadol (acetaminofén) y recibía pañales. El ratio NO lo distingue:
    'panadol'→'panal' puntúa 0.833, EXACTAMENTE igual que 'atamle'→'atamel' (0.833) y
    por debajo de 'omeprasol'→'omeprazol' (0.889), que sí son typos legítimos. Subir el
    umbral rompería los buenos sin arreglar el malo.

    El LARGO SÍ los separa. MEDIDO con 90 typos sintéticos (borrado, transposición y
    sustitución) sobre 202 tokens reales del catálogo del provider 19: con y sin este
    guard se recuperan los MISMOS 63 (70,0%), y bloquea 'panadol'→'panal'. No cuesta
    ninguna recuperación legítima.

    Se permite UN carácter de menos: cubre al cliente que escribe una letra de más
    ('omeprazoll' → 'omeprazol') sin abrir la puerta a encoger la palabra.
    """
    return len(candidato) >= len(escrito) - 1


# ── FORMA FARMACÉUTICA: suspensión, tabletas, gotas, crema… ───────────────────────
# El cliente pide "apiret en suspensión" y el catálogo devuelve SEIS APIRET: dos tabletas,
# dos granulados en sobre, una solución oral y un frasco sin forma escrita. La forma es tan
# parte del pedido como la dosis, y hasta ahora solo se usaba para traducir unidades.
#
# Caso real (provider 05, 2026-10-27): "Me indica precio apiret en suspensión" → 6 opciones
# mezcladas, la que pidió en el puesto 6.
_FORMA_CANONICA: dict[str, str] = {
    # líquidos orales
    "suspension": "suspensión", "suspensión": "suspensión", "susp": "suspensión",
    # «SUS» y «SUSP» son las formas cortas del catálogo (SUS DROTACA).
    "sus": "suspensión", "susp.": "suspensión", "suspv": "suspensión",
    "jarabe": "jarabe", "jarabes": "jarabe", "jbe": "jarabe", "jarb": "jarabe",
    "jarab": "jarabe",
    "solucion": "solución oral", "solución": "solución oral",
    "solucion oral": "solución oral", "solución oral": "solución oral",
    "sol oral": "solución oral",
    "gotas": "gotas", "gotitas": "gotas", "gtas": "gotas", "gts": "gotas",
    "elixir": "elixir", "emulsion": "emulsión", "emulsión": "emulsión",
    # sólidos orales
    "tableta": "tabletas", "tabletas": "tabletas", "tab": "tabletas", "tabs": "tabletas",
    "comprimido": "tabletas", "comprimidos": "tabletas", "comp": "tabletas",
    "gragea": "tabletas", "grageas": "tabletas", "grag": "tabletas",
    "grage": "tabletas", "recub": "tabletas", "rec": "tabletas",
    # ABREVIATURAS DEL CATÁLOGO. Los títulos vienen como
    #   «NITAZOXANIDA 500MG X6 COMPR VO DROTACA»  · «ZOXAVAL 30ML SUSP VO VALMORCA»
    # Sin estas formas, COMPR quedaba SIN forma (y se colaba en la lista como si fuera la
    # tableta pedida) y el aviso decía «No tengo en tabletas. Lo tengo en: suspensión»
    # mostrando comprimidos debajo (provider 36, 2026-12-12 20:47).
    "compr": "tabletas", "comprs": "tabletas", "comp.": "tabletas",
    "capsula": "cápsulas", "cápsula": "cápsulas", "capsulas": "cápsulas",
    "cápsulas": "cápsulas", "cap": "cápsulas", "caps": "cápsulas",
    # BLÍSTER es el empaque de los SÓLIDOS (tabletas o cápsulas), no otra forma. Sin esto el
    # agente no reconocía la forma pedida y el cliente que pedía «blíster de Omega 3» tenía
    # que repetirlo TRES veces (provider 36, 2026-12-12) sin que nadie le ofreciera cerrar
    # con las cápsulas del catálogo.
    "blister": "blíster", "blíster": "blíster", "blisters": "blíster", "blísters": "blíster",
    # polvos
    "polvo": "polvo", "granulado": "polvo", "granulados": "polvo",
    "granulada": "polvo", "sobre": "polvo", "sobres": "polvo", "sachet": "polvo",
    # tópicos
    "crema": "crema", "cremas": "crema", "pomada": "crema",
    "unguento": "ungüento", "ungüento": "ungüento",
    "gel": "gel", "locion": "loción", "loción": "loción",
    # otros
    "ampolla": "inyectable", "ampollas": "inyectable", "inyectable": "inyectable",
    "vial": "inyectable", "iny": "inyectable", "inyect": "inyectable",
    "solucion inyectable": "inyectable",
    "ovulo": "óvulos", "óvulo": "óvulos", "ovulos": "óvulos", "óvulos": "óvulos",
    # Abreviaturas que el catálogo pega al número de envase: 'METRONIDAZOL 500MG X 10OVU'
    # son ÓVULOS (reportado en provider 32, 2026-10-28: el agente negó los óvulos que sí
    # existían). Igual con SUP (supositorios), AMP (ampolla), SOB (sobre), CRM (crema).
    "ovu": "óvulos", "ovul": "óvulos", "ovus": "óvulos",
    # "X 10VU" es una OVU truncada (METRONIDAZOL 500MG X 10VU COLMED, provider 32).
    "vu": "óvulos",
    "supositorio": "supositorios", "supositorios": "supositorios",
    "sup": "supositorios", "supo": "supositorios",
    "amp": "inyectable", "amps": "inyectable",
    "sob": "polvo", "sobs": "polvo",
    "crm": "crema", "pom": "crema", "loc": "loción",
    "oft": "gotas oftálmicas",
    "spray": "spray", "aerosol": "spray",
    "colirio": "gotas oftálmicas", "colirios": "gotas oftálmicas",
    # SOLUCIÓN BUCAL. Caso real (provider 32, 2026-10-29): el cliente pidió "solución bucal",
    # el pedido se resolvía como "solución oral" y el aviso decía "No tengo SOLUNOVAL BUCAL en
    # solución oral" MIENTRAS listaba un SOL BUCAL. La forma bucal no estaba.
    # 'SOL OFT' es como el catálogo escribe las gotas oftálmicas ('QUINOMAX 0,50% X 5ML
    # SOL OFT OFTALMI'). Sin esto la forma pedida ('gotas oftálmicas', que la receta imprime
    # en el paréntesis) no casaba y el agente avisaba "No tengo QUINOMAX en gotas oftálmicas"
    # sobre un producto que ES solución oftálmica (provider 32, 2026-10-30).
    "sol oft": "gotas oftálmicas", "sol oftalmica": "gotas oftálmicas",
    "solucion oftalmica": "gotas oftálmicas", "solucion oftalmologica": "gotas oftálmicas",
    "oftalmica": "gotas oftálmicas", "oftalmico": "gotas oftálmicas",
    "gotas oftalmicas": "gotas oftálmicas", "gotas oftalmológicas": "gotas oftálmicas",
    "colirio": "gotas oftálmicas", "colirios": "gotas oftálmicas",
    "bucal": "solución bucal", "bucales": "solución bucal",
    "solucion bucal": "solución bucal", "solución bucal": "solución bucal",
    "sol bucal": "solución bucal",
}

# La FAMILIA es lo que se compara: quien pide 'suspensión' también acepta el jarabe y la
# solución oral (es el mismo líquido pediátrico), pero no una tableta.
_FAMILIA_DE_FORMA: dict[str, str] = {
    "suspensión": "liquida", "jarabe": "liquida", "solución oral": "liquida",
    "gotas": "liquida", "elixir": "liquida", "emulsión": "liquida", "líquido": "liquida",
    # TABLETAS / CÁPSULAS / COMPRIMIDOS SON LO MISMO para el cliente (pedido del dueño,
    # 2026-12-13). Antes eran familias distintas y al pedir «en tabletas» se avisaba de que no
    # había tabletas aunque hubiera cápsulas del mismo fármaco. La AMPOLLA sí es otra cosa:
    # «inyectable» sigue siendo familia aparte.
    "tabletas": "solido", "cápsulas": "solido", "blíster": "solido",
    "polvo": "polvo",
    "crema": "topica", "ungüento": "topica", "gel": "topica", "loción": "topica",
    "inyectable": "inyectable",
    "solución bucal": "liquida",
    "óvulos": "vaginal", "supositorios": "vaginal",
    "spray": "spray",
    "gotas oftálmicas": "oftalmica",
}


def _normalizar_forma(texto: str) -> str:
    return _normalizar_tildes((texto or "").lower())


def _sin_crema_dental(texto: str) -> str:
    """Quita 'crema dental' antes de buscar una FORMA.

    'CREMA DENTAL' es el NOMBRE del producto (pasta de dientes), no la forma
    farmacéutica: tratarla como crema tópica hacía que "crema dental sensodyne" se acotara a
    cremas, avisara "No tengo DENTAL SENSODYNE en crema" y dejara el título en 'DENTAL'.
    Caso real (provider 19, 2026-10-27).
    """
    t = _normalizar_forma(texto)
    return re.sub(r"\bcremas?\s+dental(es)?\b|\bcremas?\s+dentifric[ao]s?\b", " ", t)


def _raiz_de_palabra(palabra: str) -> str:
    """Raíz para comparar el término con la línea del mensaje: 6 letras.

    «diclofenaco» y «diclofenac» son la misma palabra escrita distinto (el cliente escribe la
    marca en inglés y el modelo busca la castellana): con `in` a secas no casaban y la forma
    pedida se perdía — 9 presentaciones de diclofenaco en vez de la ampolla.
    """
    w = _normalizar_tildes((palabra or "").lower()).strip(" -.,;:()[]")
    return w[:6] if len(w) >= 6 else w


def _linea_menciona(linea: str, palabra: str) -> bool:
    """¿La línea nombra ese medicamento? Compara por raíz, no por subcadena exacta."""
    raiz = _raiz_de_palabra(palabra)
    if not raiz:
        return False
    normalizada = _normalizar_tildes((linea or "").lower())
    if raiz in normalizada:
        return True
    return any(
        _raiz_de_palabra(w) == raiz for w in re.split(r"[^a-z0-9]+", normalizada) if w
    )


def _forma_pedida(texto: str) -> tuple[str | None, str | None]:
    """(familia, etiqueta) de la forma que pide el cliente; (None, None) si no pide ninguna.

    'apiret en suspensión' → ('liquida', 'suspensión'). Se busca la palabra MÁS LARGA
    primero para que 'solución oral' gane a 'sol' y 'gotas oftálmicas' a 'gotas'.
    """
    t = _sin_crema_dental(texto)
    if not t:
        return None, None
    if re.search(r"\b(gotas|gtas|gts|colirio|colirios)\b", t) and re.search(
        r"\b(oftalmic\w*|ocular\w*|ojos?)\b", t
    ):
        return "oftalmica", "gotas oftálmicas"
    for palabra in sorted(_FORMA_CANONICA, key=len, reverse=True):
        if re.search(rf"\b{re.escape(palabra)}\b", t):
            etiqueta = _FORMA_CANONICA[palabra]
            return _FAMILIA_DE_FORMA.get(etiqueta), etiqueta
    return None, None


def _etiqueta_de_forma(titulo: str) -> str | None:
    """Qué forma es este producto, leída de su TÍTULO. None si el título no lo dice."""
    t = _normalizar_forma(titulo)
    if not t:
        return None
    if re.search(r"\bcremas?\s+dental(es)?\b", t) and not re.search(
        r"\b(tab|tabs|tableta|tabletas|caps|capsula|capsulas|sobre|granulado)\b", t
    ):
        # Pasta de dientes: producto, no forma farmacéutica. Sin familia a propósito.
        return "crema dental"
    if re.search(r"\b(gotas|gtas|gts)\b", t) and re.search(
        r"\b(oftalmic\w*|ocular\w*|colirio)\b", t
    ):
        return "gotas oftálmicas"
    # 'SOL OFT' / 'SOLUCION OFTALMICA': la forma oftálmica que el catálogo abrevia. Se exige
    # la palabra de vehículo (sol/gotas/colirio) delante para NO leer el laboratorio
    # 'OFTALMI' de las tabletas ('DICLOFENAC POTASICO 50MG X 10TAB OFTALMI').
    if re.search(r"(?:^|[^a-z])(?:sol|solucion|gotas|gtas|colirio)\s*\.?\s*oft", t):
        return "gotas oftálmicas"
    if re.search(r"\bcolirios?\b", t):
        return "gotas oftálmicas"
    pruebas = (
        # «SUS DROTACA» es suspensión (catálogo abreviado); sin esto el título caía en el
        # cajón 'líquido' y la suspensión no se reconocía como forma.
        (r"\bsus(?:p)?\b|\bsusp", "suspensión"),
        (r"\b(jarabe|jarabes|jbe|jarb|jarab)\b", "jarabe"),
        (r"\b(solucion|sol\s*oral|solucion\s*oral)\b", "solución oral"),
        (r"\b(gotas|gtas|gts)\b", "gotas"),
        # SIN `\b` a la izquierda: el catálogo pega la forma al número
        # ('APIRET 500MGX10TAB', 'AMOXICILINA 500MGX20CAPS') y ahí no hay frontera de
        # palabra. Se exige que no venga precedido de una LETRA para no leer 'ESTABLE'.
        # COMPR es la abreviatura de comprimido en los títulos del catálogo
        # («NITAZOXANIDA 500MG X6 COMPR VO»). `comp\b` no la alcanza porque sigue la R, así
        # que los comprimidos quedaban SIN FORMA y se colaban como si fueran la tableta
        # pedida, mientras el aviso decía «lo tengo en suspensión» (provider 36,
        # 2026-12-12 20:47).
        (r"(?:^|[^a-z])(compr|comprs|comp|tab|tabs|tableta|tabletas|grag|gragea|"
         r"grageas|recub)\b", "tabletas"),
        (r"(?:^|[^a-z])(cap|caps|capsula|capsulas)\b", "cápsulas"),
        (r"\b(sobre|sobres|granulado|granulados|granulada|polvo|sachet)\b", "polvo"),
        (r"\b(crema|cremas)\b", "crema"),
        (r"\b(unguento|pomada)\b", "ungüento"),
        (r"\bgel\b", "gel"),
        # 'SOL BUCAL' es solución bucal, no el cajón genérico 'líquido'.
        (r"(?:^|[^a-z])(?:sol\s*)?bucal(?:es)?\b", "solución bucal"),
        # INYECTABLE. Además de «ampolla/inyectable/vial», la VÍA lo delata: una ruta
        # (I.M/I.V, endovenoso, intramuscular) solo tiene sentido en un inyectable.
        # Sin esto, «DEXAMETASONA 8MG/2ML I.M/I.V» no se reconocía como inyectable, el
        # filtro por forma dejaba también las TABLETAS y el agente avisaba «no tengo
        # dexametasona en inyectable. Lo tengo en: tabletas» ¡con la ampolla en la lista!
        # (provider 36, 2026-12-11 20:12).
        (r"\b(ampolla|ampollas|inyectable|vial|iny)\b|(?:^|[^a-z])amp[s]?\b"
         r"|\bi\.?\s?m\.?\b|\bi\.?\s?v\.?\b|\bim\s*/\s*iv\b"
         r"|\be\.?\s?v\.?\b|\bendovenos[oa]s?\b|\bintravenos[oa]s?\b"
         r"|\bintramuscular(?:es)?\b|sol\s*\.?\s*iny", "inyectable"),
        # ÓVULOS ≠ SUPOSITORIOS: antes los dos devolvían "supositorios" y la etiqueta
        # mentía. Sin `\b` a la izquierda porque la abreviatura va pegada al envase
        # ('X 10OVU', 'X 10OVULOS'); se exige que no la preceda una LETRA.
        (r"(?:^|[^a-z])(ovu|ovul|ovus|vu|ovulo|ovulos)\b", "óvulos"),
        (r"\b(supositorio|supositorios)\b|(?:^|[^a-z])sup[s]?\b", "supositorios"),
        (r"(?:^|[^a-z])sob[s]?\b|\b(sobre|sobres)\b", "polvo"),
        (r"\b(spray|aerosol)\b", "spray"),
        (r"\b(elixir)\b", "elixir"),
    )
    for patron, etiqueta in pruebas:
        if re.search(patron, t):
            return etiqueta
    # Un VOLUMEN en ml y ninguna forma sólida: es líquido aunque el título esté roto
    # ('APIRET 180ML75ML 60ML OFTALMI').
    if re.search(r"\d+\s*ml\b", t):
        return "líquido"
    return None


def _titulo_de_producto(p: dict[str, Any]) -> str:
    return str(p.get("producto") or p.get("nombre") or p.get("title") or "")


def _clave_busqueda(termino: str) -> str:
    """Clave del cache de búsquedas del turno.

    Sin acentos, en minúsculas y con los espacios COLAPSADOS: el mismo medicamento llega
    como 'buscapina grageas' del LLM y como 'buscapina  grageas' del extractor, y con
    `.strip().lower()` a secas el cache fallaba en silencio (por eso la búsqueda se repetía
    y el aviso de forma no se restauraba).
    """
    base = unicodedata.normalize("NFD", (termino or "").lower())
    base = "".join(c for c in base if unicodedata.category(c) != "Mn")
    return " ".join(base.split())


def _termino_sin_forma(termino: str) -> str:
    """El término sin la palabra de la forma ('apiret suspensión' → 'apiret').

    Se comparan también PARES de palabras, porque hay formas de dos palabras
    ('sol oral', 'gotas oftalmicas') que se perderían al ir palabra a palabra.
    """
    _CONECTORES = {
        "en", "de", "del", "la", "el", "los", "las", "un", "una", "unos", "unas",
        "con", "para", "por", "y", "o", "su", "mi", "que", "al",
    }
    palabras = [w for w in re.split(r"\s+", (termino or "").strip()) if w]
    fuera: list[str] = []
    i = 0
    while i < len(palabras):
        actual = _normalizar_forma(palabras[i]).strip(" -.,;:()[]")
        par = actual
        if i + 1 < len(palabras):
            par = f"{actual} {_normalizar_forma(palabras[i + 1]).strip(' -.,;:()[]')}"
        if par in _FORMA_CANONICA:
            i += 2
            continue
        if actual in _FORMA_CANONICA:
            i += 1
            continue
        fuera.append(palabras[i])
        i += 1
    # los conectores que quedaban colgando al quitar la forma ('apiret EN', 'de la')
    while fuera and _normalizar_forma(fuera[-1]).strip(" -.,;:()[]") in _CONECTORES:
        fuera.pop()
    while fuera and _normalizar_forma(fuera[0]).strip(" -.,;:()[]") in _CONECTORES:
        fuera.pop(0)
    return " ".join(fuera).strip() or (termino or "")


def _filtrar_por_forma(
    productos: list[dict[str, Any]], familia: str | None
) -> list[dict[str, Any]]:
    """Los productos de esa familia de forma. Si no hay NINGUNO, devuelve la lista entera.

    Nunca se queda sin ofrecer: negar el medicamento porque la forma no está sería peor
    que mostrar otras presentaciones — pero entonces el aviso lo dice (ver `_aviso_forma`).
    """
    if not familia or not productos:
        return list(productos or [])
    dentro = [
        p for p in productos
        if _FAMILIA_DE_FORMA.get(_etiqueta_de_forma(_titulo_de_producto(p)) or "") == familia
    ]
    return dentro or list(productos)


def _aviso_forma(
    productos: list[dict[str, Any]], termino: str, etiqueta_pedida: str | None
) -> str:
    """Aviso cuando la forma pedida no está entre los productos que se van a mostrar."""
    if not etiqueta_pedida or not productos:
        return ""
    etiquetas = {_etiqueta_de_forma(_titulo_de_producto(p)) for p in productos}
    if etiqueta_pedida in etiquetas:
        return ""
    # TAB / CAP / COMP son lo mismo: si pidió tabletas y hay cápsulas, no hay nada que avisar.
    if _FAMILIA_DE_FORMA.get(etiqueta_pedida) == "solido" and any(
        _FAMILIA_DE_FORMA.get(e) == "solido" for e in etiquetas
    ):
        return ""
    # CAJÓN GENÉRICO: si NINGÚN título declara la forma, no se puede afirmar que falte.
    #
    # «Acetaminofén jarabe» → ACETAMINOFEN PEDIATRICO 120MG X 120ML (un frasco: es jarabe,
    # pero el título no lo dice) recibía «⚠️ No tengo ACETAMINOFEN en jarabe» y, dos líneas
    # abajo, «Sí hay acetaminofén pediátrico en jarabe» con los dos frascos (provider 36,
    # 2026-12-15). Cuando todas las etiquetas caen en el cajón «líquido» y lo pedido es un
    # líquido, el aviso de forma miente.
    if (
        etiquetas
        and etiquetas <= {"líquido"}
        and _FAMILIA_DE_FORMA.get(etiqueta_pedida) == "liquida"
    ):
        return ""
    # La FAMILIA manda: "solución oral" y "líquido" son lo mismo para el cliente, y negar
    # "en solución oral" mientras se lista un SOL BUCAL es una contradicción en dos líneas
    # seguidas (provider 32, 2026-10-29). Solo se avisa si NINGÚN producto es de la familia.
    # OJO: NO se relaja por FAMILIA. Quien pide "suspensión" y recibe "solución oral" tiene
    # que oír que la suspensión no está (APIRET), y el cajón 'líquido' —títulos sin forma
    # declarada— no prueba nada. El caso SOLUNOVAL se arregla en el vocabulario: 'bucal' es
    # una forma propia, igual en el pedido y en el título, y ahí manda la igualdad de arriba.
    droga = _termino_sin_forma(termino).upper()
    # 'líquido' es el cajón de los títulos rotos: no se anuncia como presentación.
    otras = sorted({e for e in etiquetas if e and e != "líquido" and e != etiqueta_pedida})
    if otras:
        # LA PREGUNTA ES PARTE DEL AVISO. El cliente pidió «blíster de Omega 3» TRES veces
        # (provider 36, 2026-12-12) y cada vez recibió «no manejamos el blíster, pero esto es
        # lo mismo en cápsulas» SIN que nadie le preguntara si le sirve: el turno siguiente
        # volvía a empezar de cero. Ahora el aviso cierra la decisión.
        # LA FORMA QUE SE OFRECE TIENE QUE ESTAR EN LA LISTA. `otras` va en orden alfabético:
        # con diclofenac decía «lo tengo en: crema, gel, inyectable, suspensión, tabletas.
        # ¿Te sirve en crema?» y la lista que seguía eran tabletas y una ampolla — la crema
        # (CAMPAL 50GR $13) no aparecía (provider 36, 2026-12-29 17:53). Se ofrece la forma
        # del PRIMER producto que el cliente va a ver.
        _primera = _etiqueta_de_forma(_titulo_de_producto(productos[0])) if productos else ""
        _ofrecida = _primera if _primera in otras else otras[0]
        return (
            f"⚠️ No tengo {droga} en {etiqueta_pedida}. Lo tengo en: {', '.join(otras)}. "
            f"¿Te sirve en {_ofrecida}?"
        )
    return f"⚠️ No tengo {droga} en {etiqueta_pedida}."


def _dosis_junto_al_farmaco(termino: str, mensajes: list[dict[str, Any]] | None) -> str:
    """La dosis que el CLIENTE escribió junto al fármaco, cuando la herramienta la omitió.

    El LLM llama `buscar_medicamento` con «hidroclorotiazida» a secas aunque el cliente haya
    escrito «HIDROCLOROTIAZIDA 12.5 MG», y entonces la lista vuelve con 25 mg y con
    combinaciones (provider 36, 2026-12-12 16:49). La dosis del mensaje manda.
    """
    droga = (_termino_sin_forma(termino) or termino or "").strip().lower()
    if not droga or not mensajes:
        return ""
    textos = [
        str(m.get("content") or "")
        for m in mensajes
        if m.get("role") == "user" and m.get("content")
    ][-3:]
    patron = (
        re.escape(droga.split()[0])
        + r"[^\n]{0,40}?(\d+(?:[.,]\d+)?\s*(?:mg|mgs|gr|g|ml|mcg|ui|%))"
    )
    for texto in reversed(textos):
        m = re.search(patron, _normalizar_tildes(texto.lower()))
        if m:
            return m.group(1)
    return ""


def _solo_la_dosis_pedida(
    productos: list[dict[str, Any]], termino: str
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(los de la dosis pedida, los de OTRAS dosis).

    El motor del catálogo matchea por el FÁRMACO e IGNORA los números: pedir
    «hidroclorotiazida 12.5 mg» devolvía también la de 25 mg y hasta
    «BISOPROLOL / HIDROCLOROTIAZIDA ANTAAR HCT 2.5/6,25» — y eso se presentaba como si fuera
    la presentación de 12.5 mg que la clienta pidió (provider 36, 2026-12-12 12:22).

    Devuelve también los descartados para poder decir qué otras concentraciones hay, en vez
    de esconderlas.
    """
    dosis = _extraer_dosis(termino) or ""
    objetivo = _normalizar_dosis_pedida(dosis)
    if not objetivo or not productos:
        return list(productos or []), []
    valor = objetivo.split()[0]
    dentro: list[dict[str, Any]] = []
    fuera: list[dict[str, Any]] = []
    for p in productos:
        nom = str(p.get("producto") or p.get("nombre") or p.get("title") or "")
        nums = {n.replace(",", ".") for n in re.findall(r"\d+(?:[.,]\d+)?", nom)}
        (dentro if valor in nums else fuera).append(p)
    # Si no hay NINGUNO de esa dosis no se descarta nada: mejor ofrecer lo que hay.
    if not dentro:
        return list(productos or []), []
    return dentro, fuera


def _aplicar_forma(
    productos: list[dict[str, Any]],
    termino: str,
    forma: tuple[str | None, str | None] | None = None,
) -> tuple[list[dict[str, Any]], str]:
    """(productos acotados a la forma pedida, aviso si esa forma no está).

    `forma` permite pasar la familia ya resuelta desde el mensaje del cliente, porque el
    LLM suele buscar solo con el fármaco ('omeprazol' en vez de 'omeprazol en cápsulas').
    """
    familia, etiqueta = forma or _forma_pedida(termino)
    if not familia or not productos:
        return list(productos or []), ""
    filtrados = _filtrar_por_forma(productos, familia)
    aviso = _aviso_forma(filtrados, termino, etiqueta)
    if not aviso and filtrados and len(filtrados) < len(productos):
        # La forma pedida SÍ está (tabletas ≡ comprimidos): no hay nada que negar, pero si el
        # catálogo también tiene otra presentación se dice — «ℹ️ También hay en suspensión».
        otras = sorted(
            {
                e
                for e in (
                    _etiqueta_de_forma(str(p.get("producto") or p.get("nombre") or ""))
                    for p in productos
                )
                if e and e != etiqueta and e != "líquido"
            }
        )
        if otras:
            aviso = f"ℹ️ También hay en {', '.join(otras)}."
    return filtrados, aviso




def _es_solo_sal(termino: str) -> bool:
    """¿El término es SOLO la sal del principio activo ('clorhidrato', 'maleato sodico')?

    Si al termino no le queda ninguna palabra que nombre un fármaco, no hay nada que buscar.
    """
    tokens = [
        w.strip(" -.,;:()[]")
        for w in _normalizar_tildes((termino or "").lower()).split()
        if w.strip(" -.,;:()[]")
    ]
    if not tokens:
        return False
    return all(w in _SALES_FARMACEUTICAS for w in tokens)


def _titulo_normalizado(valor: object) -> str:
    """Título de producto listo para comparar: sin tildes, minúsculas, sin signos en los bordes."""
    texto = _normalizar_tildes(str(valor or "").lower())
    return texto.strip(" -·.,;:()[]/*")


def _tokens_de_titulo(titulo: str) -> list[str]:
    return [t for t in re.split(r"[^a-z0-9ñ]+", titulo) if t]


def _termina_con_token(titulo: str, token: str) -> bool:
    toks = _tokens_de_titulo(titulo)
    return bool(toks) and toks[-1] == token


def _empieza_con_token(titulo: str, token: str) -> bool:
    toks = _tokens_de_titulo(titulo)
    return bool(toks) and toks[0] == token


def _es_nombre_de_laboratorio(term: str, products: list[dict[str, Any]]) -> bool:
    """¿El término es el LABORATORIO de estos productos, y no el medicamento?

    La caja de un medicamento trae el fármaco y, aparte, el laboratorio. El OCR los devuelve
    como líneas separadas, y «CALOX» acabó cotizándose como si fuera un medicamento: los 21
    productos de ese laboratorio (acetaminofén, amlodipina, albendazol, loratadina…) como
    respuesta a la foto de una FEXOFENADINA. El cliente pidió un fármaco y recibió un
    catálogo entero de una marca.

    SE DETECTA POR DATOS, sin lista de laboratorios que mantener: si la mayoría de los
    productos devueltos declara ESE valor en su campo `laboratorio`, el término nombra al
    laboratorio. Un fármaco nunca cumple eso: 'losartan' devuelve productos de muchos
    laboratorios distintos.

    Exige UN SOLO token (los laboratorios son una palabra) y al menos 2 productos con el
    campo, para no decidir con un dato suelto.
    """
    tokens = [w for w in _normalizar_tildes((term or "").lower()).split() if w]
    if not tokens:
        return False
    # Los tokens que NO pueden nombrar un fármaco (relleno, sal) se descartan antes de
    # decidir: 'nombre calox' es lo mismo que 'calox'. Sin esto, el OCR que pierde el
    # fármaco y deja 'nombre del medicamento calox' se colaba como búsqueda de marca.
    significativos = [
        w for w in tokens
        if w not in _PALABRAS_FUNCIONALES and w not in _SALES_FARMACEUTICAS
    ]
    # LABORATORIOS DE DOS PALABRAS: «blue medical», «la santé», «farmoquimica andina». La regla
    # de «los laboratorios son UNA palabra» dejaba pasar el caso real del cliente que escribe
    # «tamsulosina 0,4 la cajita azul (blue medical)»: se buscaba el laboratorio como si fuera un
    # medicamento y su catálogo entero (acetaminofén, amoxicilina, clotrimazol…) reemplazaba las
    # opciones del turno, así que «los otros precios» re-mostraba eso (provider 36, 2026-12-24).
    # Se decide por DATOS, igual que el caso de una palabra: la frase entera tiene que ser el
    # `laboratorio` (o cerrar los títulos) de la mayoría de los productos.
    _frase = " ".join(significativos) if significativos else ""
    if len(significativos) > 1:
        labs_frase = [
            _normalizar_tildes(str(p.get("laboratorio") or "").strip().lower())
            for p in products
        ]
        labs_frase = [x for x in labs_frase if x]
        if len(labs_frase) >= 2:
            iguales_frase = sum(1 for x in labs_frase if x == _frase)
            if iguales_frase / len(labs_frase) >= 0.8:
                return True
        titulos_frase = [
            _titulo_normalizado(p.get("producto") or p.get("nombre") or p.get("title"))
            for p in products
        ]
        titulos_frase = [x for x in titulos_frase if x]
        if len(titulos_frase) >= 3:
            cierra_frase = sum(1 for x in titulos_frase if x.endswith(_frase))
            abre_frase = sum(1 for x in titulos_frase if x.startswith(_frase))
            if (
                cierra_frase / len(titulos_frase) >= 0.8
                and abre_frase / len(titulos_frase) <= 0.4
            ):
                return True
        # Dos o más palabras que pueden ser fármaco: 'fexofenadina clorhidrato calox' es
        # fármaco + marca, NO una marca sola.
        return False
    t = significativos[0] if significativos else tokens[-1]
    labs = [
        _normalizar_tildes(str(p.get("laboratorio") or "").strip().lower())
        for p in products
    ]
    labs = [x for x in labs if x]
    if len(labs) >= 2:
        iguales = sum(1 for x in labs if x == t)
        if iguales / len(labs) >= 0.8:
            return True

    # SIN CAMPO `laboratorio` EN EL PAYLOAD: se decide por la POSICIÓN del término en el
    # título. El CRM (/api/bot/products) devuelve solo {id, nombre, precio, precioBs,
    # disponible} y en el catálogo real (`products-providers`) el laboratorio NO tiene
    # campo propio: 'Brand' guarda cosas como 'MEDICINAS' y el laboratorio aparece como
    # ÚLTIMA palabra del título —
    #     'ACETAMINOFEN 500 MG X 10 TAB CALOX'
    #     'LOSARTAN POTASICO 50MG TAB X 30 ( CALOX)'
    #     'AMLODIPINA TAB 5MG X 10 -CALOX-'
    # Por eso la comprobación anterior (por campo) nunca disparaba en producción: se había
    # validado con productos sintéticos que sí traían `laboratorio`.
    #
    # La regla: el término es el LABORATORIO si cierra la mayoría de los títulos y NO los
    # abre. Un fármaco siempre abre el título ('ACETAMINOFEN 500 MG … CALOX'), así que
    # 'acetaminofen' no puede pasar la primera condición y 'calox' no puede pasar la
    # segunda.
    titulos = [
        _titulo_normalizado(p.get("producto") or p.get("nombre") or p.get("title"))
        for p in products
    ]
    titulos = [x for x in titulos if x]
    if len(titulos) < 3:
        return False
    cierra = sum(1 for x in titulos if _termina_con_token(x, t))
    abre = sum(1 for x in titulos if _empieza_con_token(x, t))
    if cierra / len(titulos) >= 0.8 and abre / len(titulos) <= 0.4:
        return True
    return False


# SINÓNIMOS DE PRODUCTO (no de fármaco): la misma cosa con otro nombre.
#
# Caso real (provider 04, 2026-11-19 18:16): el cliente escribió "Tapabocas" —la
# palabra que se usa en Venezuela— y el catálogo no la tiene porque las guarda como
# MASCARILLA. El agente contestó:
#     "No tengo información confirmada sobre ese medicamento en este momento…"
# con cuatro mascarillas en el catálogo. Ni el cliente supo que sí había, ni la venta
# se cerró.
#
# Esto NO es el registro de alias de medicamentos (`app/aliases.py` + `med_aliases`):
# ahí se resuelve MARCA → PRINCIPIO ACTIVO con criterio clínico. Aquí es vocabulario:
# el mismo objeto llamado distinto según el país.
_SINONIMOS_PRODUCTO: dict[str, str] = {
    "tapabocas": "mascarilla",
    "tapaboca": "mascarilla",
    "barbijo": "mascarilla",
    "barbijos": "mascarilla",
    "cubrebocas": "mascarilla",
    "cubreboca": "mascarilla",
    "nasobuco": "mascarilla",
    "mascarillas": "mascarilla",
    "mascarilla quirurgica": "mascarilla",
    "guantes": "guante",
    "jeringuillas": "jeringa",
    # «pastillas del día después»: así se pide el anticonceptivo de emergencia.
    #
    # Caso real (provider 04, 2026-12-09 16:50): «Tienen pastillas del día después?» y el
    # agente contestó «⚠️ No tengo PASTILLAS DEL DESPUES» — con LEVONORGESTREL 1.5 X 1
    # OVERNOL en el catálogo. Peor: buscar «dia despues» a secas devuelve FIN-AL-GRIP DIA,
    # TERAGRIP y NOXPIRIN (antigripales), que sería una respuesta peligrosa a esa pregunta.
    #
    # Las frases LARGAS van antes: `_con_sinonimo_conocido` se queda con la primera que casa.
    # SERETIDE = salmeterol + fluticasona. El registro oficial del INHRR resuelve la marca
    # a UN solo componente ('fluticasona propionato') y por eso el cruce por principio no
    # encuentra la combinación que el catálogo SÍ tiene («SALMETEROL-FLUTICASONA X 120 DOSIS»):
    #     GET /api/bot/equivalente?termino=Seretide → {principioActivo:[fluticasona propionato],
    #                                                  sin_equivalente: true}
    # Buscar «salmeterol» (o «fluticasona») sí la encuentra; buscar «salmeterol fluticasona»
    # devuelve 0. Caso real (provider 04, 2026-12-10 19:23): «Tendrán Seretide 25/250» →
    # «no tengo», con el inhalador en catálogo a $27,70.
    "seretide diskus": "salmeterol",
    "seretide evohaler": "salmeterol",
    "seretide": "salmeterol",
    # OJO: `_extraer_termino_medicamento` descarta «dia» (palabra funcional), así que el
    # término que llega aquí suele ser «pastillas del despues». Esa forma tiene que estar.
    "pastillas del despues": "levonorgestrel",
    "pastilla del despues": "levonorgestrel",
    "pildoras del despues": "levonorgestrel",
    "pildora del despues": "levonorgestrel",
    "pastillas del dia despues": "levonorgestrel",
    "pastilla del dia despues": "levonorgestrel",
    "pildoras del dia despues": "levonorgestrel",
    "pildora del dia despues": "levonorgestrel",
    "pastillas de emergencia": "levonorgestrel",
    "pastilla de emergencia": "levonorgestrel",
    "anticonceptivo de emergencia": "levonorgestrel",
    "anticonceptivos de emergencia": "levonorgestrel",
    "dia despues": "levonorgestrel",
    "dia d": "levonorgestrel",
    "diad": "levonorgestrel",
}


def _con_sinonimo_conocido(term: str) -> tuple[str, str]:
    """(término a buscar, aviso para el cliente). Aviso '' si no hubo cambio.

    Se sustituye SOLO el token conocido, sin tocar el resto del término: "tapabocas
    quirurgico" busca "mascarilla quirurgico".
    """
    normalizado = _normalizar_tildes((term or "").strip().lower())
    if not normalizado:
        return term, ""
    for sinonimo, canonico in _SINONIMOS_PRODUCTO.items():
        if normalizado == sinonimo:
            return canonico, (
                f"Ojo: a lo que te refieres lo tengo como *{canonico.upper()}*. "
                "Esto es lo que hay:"
            )
        patron = rf"(?<![a-z0-9]){re.escape(sinonimo)}(?![a-z0-9])"
        if re.search(patron, normalizado):
            nuevo = re.sub(patron, canonico, normalizado)
            return nuevo, (
                f"Ojo: a lo que te refieres lo tengo como *{canonico.upper()}*. "
                "Esto es lo que hay:"
            )
    return term, ""


def _sin_dosis_ni_unidades(term: str) -> str:
    """El término sin la dosis ni la unidad: «salmeterol 25/250» → «salmeterol».

    El buscador del CRM es literal con lo que recibe: `q=salmeterol` devuelve
    «SALMETEROL-FLUTICASONA X 120 DOSIS», pero `q=salmeterol 25/250` devuelve 0 (la dosis no
    aparece con esa grafía en el nombre). Esta pasada solo se intenta cuando la búsqueda
    literal ya falló, y el resultado se re-filtra contra el término ORIGINAL, así que la dosis
    no puede colar un producto ajeno.
    """
    t = re.sub(
        r"\b\d+(?:[.,]\d+)?\s*(?:mg|mcg|ml|cc|gr?|g|ui|iu|dosis|tabs?|caps?|comp)\b",
        " ",
        term or "",
        flags=re.IGNORECASE,
    )
    t = re.sub(r"\b\d+\s*/\s*\d+\b", " ", t)
    t = re.sub(r"\b\d+\b", " ", t)
    t = re.sub(r"\s+", " ", t).strip()
    # si se quedó sin letras no hay nada que buscar
    return t if re.search(r"[A-Za-zÁÉÍÓÚÑáéíóúñ]{3,}", t) else ""


def _sinonimo_en_texto(texto: str) -> tuple[str, str] | None:
    """(frase del cliente, canónico) si el texto usa un sinónimo conocido. None si no.

    `_con_sinonimo_conocido` traduce un TÉRMINO de búsqueda; esto mira lo que ESCRIBIÓ el
    cliente, para registrar el vocabulario antes de que el LLM o la capa de comprensión
    hagan su propia traducción.
    """
    norm = _normalizar_tildes((texto or "").lower())
    if not norm:
        return None
    # las frases largas primero ('pastillas del dia despues' antes que 'dia despues')
    for sinonimo in sorted(_SINONIMOS_PRODUCTO, key=len, reverse=True):
        if re.search(rf"(?<![a-z0-9]){re.escape(sinonimo)}(?![a-z0-9])", norm):
            return sinonimo, _SINONIMOS_PRODUCTO[sinonimo]
    return None


# ── EL PROPÓSITO NO ES EL NOMBRE DEL PRODUCTO ────────────────────────────────────────
#
# «Aceite para hacer crecer el cabello» se buscaba como 'aceite crecer cabello', el
# corrector convertía 'cabello' en 'caballero' y el cliente recibía «⚠️ No disponibles en el
# catálogo: CRECER CABELLO» (provider 36, 2026-12-14). Un «para …» que describe PARA QUÉ lo
# quiere no forma parte del nombre: se quita del término y se recuerda aparte, para poder
# contestar «no tengo un aceite para el crecimiento del cabello» en vez de listar aceites
# cualquiera.
_RE_PROPOSITO = re.compile(
    r"\bpara\s+(?:(?:el|la|los|las|un|una|mi|su|tu|que|hacer)\s+)*"
    r"(?:crecimiento|crecer|caida|caída|cabello|pelo|dolor|fiebre|tos|gripe|resfriado|"
    r"cicatriz\w*|acne|acné|piel|peso|digestion|digestión|colesterol|azucar|azúcar|"
    r"presion|presión|ansiedad|sueno|sueño|inflamacion|inflamación|quitar|aliviar|bajar|"
    r"subir|dormir|adelgazar|desinflamar|mejorar|curar|calmar|combatir|eliminar|prevenir|"
    r"blanquear|hidratar|limpiar|controlar|manchas?|arrugas?|estrias|estrías)\b.*$",
    re.IGNORECASE,
)

# Bases GENÉRICAS: si el cliente pide «<base> para <propósito>» y no hay un producto con ese
# propósito, listar «aceites» u «cremas» cualesquiera es exactamente lo que no hay que hacer.
_BASES_GENERICAS = {
    "aceite", "aceites", "crema", "cremas", "jabon", "jabón", "shampoo", "champu", "champú",
    "gel", "locion", "loción", "pomada", "talco", "suero", "tonico", "tónico", "balsamo",
    "bálsamo", "espuma", "serum", "sérum",
}


def _sin_proposito(texto: str) -> tuple[str, str]:
    """Separa el producto del PROPÓSITO: ('aceite', 'para hacer crecer el cabello')."""
    original = str(texto or "")
    m = _RE_PROPOSITO.search(original)
    if not m:
        return original, ""
    limpio = (original[: m.start()] + original[m.end():]).strip(" ,.;-")
    proposito = m.group(0).strip()
    if not limpio:
        return original, ""
    return limpio, proposito


# SALES Y ÉSTERES: forman parte del nombre químico pero el catálogo casi nunca los escribe.
# «acetato de ciproterona» → el catálogo tiene «CIPROTERONA+ETINILESTRADIOL» y el aviso decía
# «No tengo ACETATO DE CIPROTERONA 0.035 MG» con el producto justo debajo.
_SALES_NO_DISTINTIVAS = {
    "acetato", "clorhidrato", "hidrocloruro", "sodico", "sodica", "potasico", "potasica",
    "calcico", "calcica", "fosfato", "succinato", "tartrato", "maleato", "besilato",
    "mesilato", "fumarato", "hemifumarato", "dipropionato", "valerato", "furoato",
    "propionato", "sulfato", "nitrato", "citrato", "gluconato", "lactato", "bromuro",
    "yoduro", "base", "sal",
}


def _termino_es_de_la_receta(runtime: Any, nombre: str) -> bool:
    """¿El término es uno de los medicamentos que el cliente pidió (receta o lista)?

    Compara contra los términos que el backstop extrajo de la receta y, como red de
    seguridad, contra el texto del cliente (con tolerancia a tildes y plural).
    """
    termino = _normalizar_tildes((nombre or "").strip().lower())
    if not termino:
        return False
    for pedido in getattr(runtime, "medicamentos_receta", None) or []:
        pedido_n = _normalizar_tildes(str(pedido or "").strip().lower())
        if not pedido_n:
            continue
        if pedido_n == termino or _mismo_producto(nombre, str(pedido)):
            return True
        # «acetaminofen» ⊂ «acetaminofen 500 mg» y al revés.
        if pedido_n in termino or termino in pedido_n:
            return True
    texto = _normalizar_tildes(str(getattr(runtime, "texto_cliente", "") or "").lower())
    if texto and termino and termino in texto:
        return True
    return False


# OJO: aquí SOLO envases que nunca son el producto. «jeringa», «bureta», «jelco», «ampolla»,
# «gasa» o «guante» SON el producto cuando el cliente los pide: meterlos aquí hizo que
# «Jeringa 10cc» se tratara como presentación y no se buscara (provider 36, 2026-12-17 12:14).
_ENVASE_O_PRESENTACION = frozenset({
    "caja", "cajas", "unidad", "unidades", "blister", "blisters", "pote", "botella",
    "pluma", "lata", "tarro", "sachet", "display", "estuche", "paquete", "paquetes",
    "docena", "par", "pares",
})


_RE_PLURAL = re.compile(r"^([a-zñáéíóúü]{4,})s$")


def _singularizar_termino(termino: str) -> str:
    """Singulariza las palabras en plural del término («Macrogoteros» → «Macrogotero»).

    El catálogo titula en singular y el cliente escribe en plural: «Macrogoteros» devolvía 2
    productos que el filtro de relevancia descartaba («solo comparten una palabra genérica») y
    el agente contestaba que no tenía un macrogotero que SÍ está.
    """
    palabras = []
    for w in (termino or "").split():
        m = _RE_PLURAL.match(_normalizar_tildes(w.lower()))
        if m and not _es_forma_farmaceutica(w) and w.lower() not in _MULETILLAS_CONVERSACION:
            palabras.append(m.group(1))
        else:
            palabras.append(w)
    return " ".join(palabras).strip()


def _es_solo_presentacion(termino: str) -> bool:
    """¿El término es SOLO la presentación («30 tabletas», «caja de 30»), sin fármaco?

    Caso real (provider 36, 2026-12-16 11:43): «Pregnisona de 5 mg de **30 tabletas**» se
    partió en dos medicamentos y el segundo —«30 TABLETAS»— se buscó en el catálogo, que
    devolvió VITALIT NATAL D CALCIO +D bajo ese encabezado. La presentación refina el
    medicamento que se acaba de nombrar; no es otro medicamento.
    """
    t = _normalizar_tildes((termino or "").lower())
    palabras = re.findall(r"[a-zñáéíóúü]+", t)
    if not palabras:
        return True  # solo números y signos («30», «x 30»)
    for w in palabras:
        if _es_forma_farmaceutica(w):
            continue
        if w in _ENVASE_O_PRESENTACION or w in _MULETILLAS_CONVERSACION:
            continue
        if w in _PALABRAS_DE_CONSULTA_TOOLS:
            continue
        return False
    return True


def _es_forma_farmaceutica(palabra: str) -> bool:
    """¿La palabra es una FORMA farmacéutica (jarabe, tabletas, crema…)?

    La forma dice CÓMO viene el producto, no cuál es. El catálogo titula
    «AZITROMICINA 200MG/5ML» y el cliente pide «azitromicina jarabe»: tratar «jarabe» como
    palabra del nombre hacía que el agente negaran un medicamento que sí tenía
    (provider 36, 2026-12-16 16:13).
    """
    t = _normalizar_tildes((palabra or "").lower())
    if not t:
        return False
    return t in _FORMAS_EVIDENCIA or t in _TOKENS_DE_DOSIS or (
        _etiqueta_de_forma(t) is not None
    )


# Copia mínima de las palabras de CONSULTA (en `turn.py` está la lista completa; aquí no se
# puede importar porque `turn` importa `tools`).
_PALABRAS_DE_CONSULTA_TOOLS = frozenset({
    "hola", "buenas", "buenos", "buen", "buena", "tardes", "tarde", "noches", "dias", "dia",
    "saludos", "tienen", "tiene", "hay", "habra", "venden", "manejan", "precio", "precios",
    "cuanto", "cuesta", "vale", "costo", "favor", "porfa", "gracias", "disculpe", "disculpa",
    "sirve", "sirven", "queda", "quedan", "trae", "traen", "tengo", "tienes", "funciona",
    "sabe", "saben", "recomienda", "recomiendan", "atienden", "abren", "cierran", "aceptan",
    # artículos y preposiciones: sobran en el aviso («No tengo LA AZITROMICINA»).
    "el", "la", "los", "las", "un", "una", "unos", "unas", "de", "del", "al", "a", "en",
})


def _termino_para_mostrar(nombre: str) -> str:
    """El término del aviso, sin saludo, precio ni descriptores.

    «No tengo BUENA TARDE PRECIO DE LA AZITROMICINA PEDIÁTRICA» no es una frase que un humano
    escriba: el aviso tiene que nombrar el medicamento, no el mensaje entero.
    """
    limpio = _sin_muletillas_iniciales(nombre)
    palabras = []
    for w in limpio.split():
        clave = _clave_busqueda(w)
        if clave in _MULETILLAS_CONVERSACION:
            continue
        if clave in _ATRIBUTOS_NO_PRODUCTO or clave in _ORIGEN_NO_PRODUCTO:
            continue
        if clave in _PALABRAS_DE_CONSULTA_TOOLS:
            continue
        if clave in _PALABRAS_DE_CONSULTA_TOOLS:
            continue
        palabras.append(w)
    return " ".join(palabras).strip() or limpio


def _sin_muletillas_iniciales(nombre: str) -> str:
    """Quita las palabras de RELLENO del principio del término.

    El modelo cuelga muletillas: «nececito clorotrimazol 1 crema» se buscó tres veces en el
    mismo turno (3.5 s cada una) porque cada variante era una clave de cache distinta.
    Solo se tocan las palabras INICIALES: «gotas del carmen» no se rompe.
    """
    for _ in range(6):
        partes = nombre.split()
        if len(partes) > 1 and _clave_busqueda(partes[0]) in _MULETILLAS_CONVERSACION:
            nombre = " ".join(partes[1:]).strip()
            continue
        # También AL FINAL: «azitromicina jarabe ppr» → «azitromicina jarabe». Sin esto el
        # encabezado salía «AZITROMICINA JARABE PPR» con el producto ya correcto.
        if len(partes) > 1 and _clave_busqueda(partes[-1]) in _MULETILLAS_CONVERSACION:
            nombre = " ".join(partes[:-1]).strip()
            continue
        break
    return nombre


def _es_subtermino_de_ausente(clave: str, ausentes: set[str]) -> bool:
    """¿Este término es un pedazo de uno que ya se marcó como ausente?

    El modelo busca varias veces el mismo producto con menos palabras: el cliente pidió
    «hierro bisglicinato 65 mg», se marcó ausente porque «bisglicinato» no está en ningún
    título, y después el modelo buscó «hierro» —que sí devuelve HIERRO SACAROSA y FERGANIC—
    y esa lista acabó en la respuesta (provider 36, 2026-12-15).
    """
    if not clave:
        return False
    partes = set(clave.split())
    for ausente in ausentes or set():
        if not ausente:
            continue
        if clave in ausente or partes <= set(ausente.split()):
            return True
    return False


# EL MISMO FÁRMACO EN INGLÉS Y EN ESPAÑOL. El catálogo titula «ALPHA LIPOIC ACID 600MG X60 CAP
# NOW» y el cliente pide «ácido alfa lipoico 600mg»: la palabra «alfa» no aparecía en ningún
# título, el guard la marcaba como «falta del NOMBRE» y el producto —que SÍ es— se descartaba
# (provider 36, 2026-12-22 16:19: nueve medicamentos, la respuesta acabó en «no tengo» para todos).
_EQUIVALENTES_EN_ES: dict[str, str] = {
    "alfa": "alpha", "acido": "acid", "lipoico": "lipoic", "folico": "folic",
    "vitamina": "vitamin", "omega": "omega", "calcio": "calcium", "hierro": "iron",
    "magnesio": "magnesium", "potasio": "potassium", "zinc": "zinc",
}


def _palabra_en_titulos(palabra: str, titulos: str) -> bool:
    """¿La palabra (o su equivalente en inglés) aparece en los títulos?"""
    w = palabra
    if re.search(rf"(?<![a-z0-9]){re.escape(w)}(?![a-z0-9])", titulos):
        return True
    equivalente = _EQUIVALENTES_EN_ES.get(w)
    if equivalente and re.search(
        rf"(?<![a-z0-9]){re.escape(equivalente)}(?![a-z0-9])", titulos
    ):
        return True
    return False


def _faltan_del_nombre(faltan: list[str]) -> list[str]:
    """Palabras que faltan y que son parte del NOMBRE (no una variante, forma ni dosis).

    Se separa de la búsqueda para poder probarlo: si lo que falta es «romero», el
    medicamento no está; si lo que falta es «forte» o «b12», es una variante comercial y sí
    se puede ofrecer el fármaco base.
    """
    return [
        w
        for w in faltan
        if len(w) >= 4
        and not re.search(r"\d", w)
        and w not in _VARIANTES_DE_MARCA
        and w not in _PRESENTACION
        and w not in _SALES_NO_DISTINTIVAS
    ]


def _nucleo_ausente(term: str, products: list[dict[str, Any]]) -> str | None:
    """El fármaco que el cliente NOMBRÓ no aparece en NINGÚN producto devuelto.

    Devuelve ese token (para intentar corregir su escritura), o None si no aplica.

    POR QUÉ: el motor del CRM matchea por palabras y devuelve lo que comparte CUALQUIER
    token. Si el cliente escribe un fármaco con un typo grande, el término puede acabar
    apoyándose en una palabra GENÉRICA compartida y devolver una lista entera de otra
    cosa — sin que la lista esté vacía, así que ningún camino de corrección se activa.

    Caso real (conv 2109, provider 19, 2026-10-16): el cliente pidió
        'acido acetalicio'   (typo de ácido acetilsalicílico = aspirina)
    y el CRM devolvió 20 productos que comparten solo 'ácido': ACIDO FOLICO, ACIDO
    ASCORBICO, ACIDO TRANEXAMICO... Ninguno es lo que pidió. `filtrar_relevantes`
    tampoco los quita, porque el rescate escalonado encuentra 'acido' (20 de 20) y lo da
    por bueno. La aspirina SÍ está en el catálogo como ACIDO ACETILSALICILICO.

    El núcleo es el ÚLTIMO token de fármaco: el cliente escribe el nombre y añade
    descriptores después ('magnesio plus life', 'acido acetalicio').
    """
    farmacos = tokens_farmaco(term)
    if len(farmacos) < 2:
        return None
    nucleo = farmacos[-1]
    if any(es_relevante(nucleo, str(p.get("nombre") or "")) for p in products):
        return None
    return nucleo


async def _tokens_catalogo_por_prefijos(
    crm: Any, provider_id: str | None, nucleo: str, deadline: float | None = None
) -> set[str]:
    """Sondea el catálogo con prefijos DECRECIENTES del núcleo y devuelve sus tokens.

    El catálogo no tiene endpoint de listado, solo búsqueda. En 'cardevidol' el error
    está en la posición 4, así que el prefijo 'card' NO trae CARVEDILOL: hay que bajar
    hasta 'car'. Se acumulan tokens hasta tener suficientes para comparar.
    """
    tokens: set[str] = set()
    for n_p in _PREFIJOS_SONDEO:
        if n_p > len(nucleo):
            continue
        # SONDEOS DECRECIENTES CONTRA EL CRM: hasta cinco búsquedas de 1-1,5 s cada una. Si se
        # acabó el presupuesto de la búsqueda, se corta aquí (era el grueso de los 20 s de
        # «faja pélvica»).
        if deadline is not None and time.monotonic() > deadline:
            break
        try:
            d_p = await crm.get_products(provider_id, q=nucleo[:n_p], limit=25)
        except Exception:
            continue
        tokens |= _tokens_de_catalogo(d_p.get("products") or [])
        if len(tokens) >= 60:
            break
    return tokens


def _cabeza_comun_de_productos(productos: list[dict], max_palabras: int = 4) -> str:
    """Palabras que TODOS los títulos comparten al principio: el nombre del principio activo.

    «DECA LENTERMINA COMPLEJO B + LIDOCAINA» y «NEUROMIX COMPLEJO B» → «COMPLEJO B». Es el
    encabezado de una sustitución por principio activo: la marca que pidió el cliente no
    describe lo que se le ofrece (provider 36, 2026-12-26).
    """
    cabezas: list[list[str]] = []
    for p in productos or []:
        titulo = str((p or {}).get("producto") or (p or {}).get("nombre") or "").strip()
        cabeza = re.split(r"\s*[Xx]\s*\d", titulo)[0].strip()
        if cabeza:
            cabezas.append(cabeza.split())
    if not cabezas:
        return ""
    comunes = [
        w for w in cabezas[0]
        if all(
            w.lower().strip("+.,") in {x.lower().strip("+.,") for x in c}
            for c in cabezas[1:]
        )
    ]
    salida = " ".join(comunes).strip(" +")
    if not salida or len(salida) < 4:
        return " ".join(cabezas[0][:max_palabras]).strip(" +")
    return salida[:60]


def _formatear_lista_productos(
    products: list[dict[str, Any]], titulo: str
) -> str:
    """Genera la lista de resultados en formato amigable y determinista:
    título del medicamento + opciones enumeradas, ordenadas por precio (menor a
    mayor), cada una con emoji 💊 y precio en USD y Bs. El LLM la cita literal."""
    if not products:
        return ""
    # EL ENCABEZADO «INH» / «SOL INH» ES LA ABREVIATURA DEL CATÁLOGO: al cliente se le dice
    # «PARA NEBULIZAR» (consulta «precio de las gotas para nebulizar», provider 36, 2026-12-30).
    if (titulo or "").strip().lower() in {"inh", "sol inh", "sol. inh", "nebulizar"}:
        titulo = "PARA NEBULIZAR"
    # Ordenar por precio USD de menor a mayor (estable).
    ordenados = sorted(
        products,
        # Los productos SIN precio van al final: no pueden encabezar la lista (el
        # catálogo del provider 32 trae ProductPrice=0 en algunos SKU y salían primeros
        # con "$—").
        key=lambda p: (
            p.get("precio") if isinstance(p.get("precio"), (int, float)) and p.get("precio") > 0
            else float("inf")
        ),
    )
    lineas = [titulo.strip().upper()]
    for i, p in enumerate(ordenados, 1):
        nombre = str(p.get("producto") or p.get("title") or "").strip()
        usd = p.get("precio")
        bs = p.get("precioBs")
        usd_s = f"${_fmt_ve(usd)}" if isinstance(usd, (int, float)) else "$—"
        bs_s = f"Bs {_fmt_ve(bs)}" if isinstance(bs, (int, float)) else "Bs —"
        lineas.append(f"💊 {i}. {nombre}")
        lineas.append(f"   {usd_s}  |  {bs_s}")
    return "\n".join(lineas)


class ToolRuntime:
    """Ejecuta las tool-calls de UN turno y acumula sus efectos."""

    def __init__(
        self,
        ctx: AppContext,
        conv: Conversation,
        crm_conversation_id: str,
        profile: BusinessProfile | None = None,
        provider_id: str = "",
    ) -> None:
        self._ctx = ctx
        self._conv = conv
        self._crm_conv_id = crm_conversation_id
        self._profile = profile or BusinessProfile()
        # proveedor (dirección, horario, ciudad).
        self._provider_id_val = provider_id or ""
        # (provider, término) → {total, porDosis} de las presentaciones de esa molécula.
        self._cache_equivalencias: dict[tuple[str, str], dict[str, Any]] = {}
        # Avisos «de X hay N presentaciones» de TODOS los medicamentos del turno.
        self.avisos_equivalencias: list[str] = []
        # Aviso «no tengo X, por principio activo tengo:» — se calcula por búsqueda.
        self.sustitucion_pa = ""
        # Dosis que pidió el cliente en ESTA búsqueda: el turno la usa para anteponer el
        # aviso «no tengo de 5 mg, lo tengo en 10 mg» si el modelo se lo calla.
        self.dosis_pedida_turno = ""
        # Cuántos medicamentos trae la consulta (lo pone el backstop de receta). Con tres o
        # más se ahorran llamadas al CRM: las respuestas largas agotan el presupuesto.
        self.medicamentos_del_turno = 0
        # Reloj por medicamento: pasado este instante no se gastan rescates caros (LLM).
        self.deadline_medicamento: float | None = None
        # Tiempo gastado en rescates de catálogo en TODO el turno (ver
        # `_presupuesto_rescates_agotado`).
        self.tiempo_rescates: float = 0.0
        # Tiempo total dentro de herramientas (lo llena `execute`).
        self.tiempo_herramientas: float = 0.0
        # Alias de escritura aplicado en la búsqueda: (lo que pidió, lo que se buscó).
        self.alias_usado: tuple[str, str] | None = None
        # Lo que el cliente pidió no existe como nombre (aceite de romero): no se listan
        # productos que solo comparten una palabra genérica.
        self.no_hay_con_ese_nombre = False
        # …y PEGAJOSO durante el turno: una segunda búsqueda del mismo producto no puede
        # borrar la marca y devolver la lista que se acababa de descartar.
        self.nombres_ausentes: set[str] = set()
        # «para hacer crecer el cabello»: se quitó del término y se recuerda para contestar.
        self.proposito_pedido = ""
        # Marca que pidió el cliente («marca ci farma»), para avisar si no es la que hay.
        self.marca_pedida_turno = ""
        # EL TURNO VIENE DE UNA RECETA (OCR o lista recetada): cada línea es un medicamento
        # que el cliente pide. La capa de comprensión NO puede vetar esas búsquedas.
        self.en_receta = False
        # …y solo ESAS: la lista de términos de la receta, para no autorizar ocurrencias.
        self.medicamentos_receta: list[str] = []
        # Opciones que el cliente YA vio en el turno anterior (para no repetir la lista).
        self.opciones_previas_turno: list[dict[str, Any]] = []
        # FAMILIAS DE FORMA YA NEGADAS en el turno («no tengo ácido fólico en jarabe»).
        # El backstop de refinamiento insistía: el cliente preguntaba por jarabe, se le
        # decía que no había, y el turno siguiente forzaba 'acido folico gotas jarabe'
        # volviendo a negar lo mismo (provider 36, 2026-12-13).
        self.formas_negadas: set[str] = set()
        # «No tengo ANALPER FORTE. De ANALPER tengo:» — cuando se ofrece el fármaco solo.
        # OJO: el reset va en el bloque de INICIO de la búsqueda, no al final (allí borraba
        # el aviso que se acababa de calcular).
        self.aviso_variante = ""
        # ¿Hubo alguna búsqueda en ESTE turno? El guard de «otro fármaco» no puede dispararse
        # contra lo que se cotizó en el turno anterior.
        self.busqueda_en_turno = False
        # Formas de pago del tenant (markdown `paymenType` de providers/{id} en
        # Firestore). Se carga con buscar_medicamento/_info_provider; el resumen
        # del pedido lo muestra OBLIGATORIAMENTE (cada farmacia define el suyo).
        self.paymen_type: str | None = None
        self.provider_hours: str | None = None
        # Efectos observables por turn.py:
        self.handoff_reason: str | None = None  # se ejecuta DESPUÉS de la despedida
        # Paso 8 (UC-08): categoría clínica detectada en el turno (dato MÍNIMO, sin
        # texto). Si está puesta, el handoff es una derivación clínica: la seguridad
        # prevalece (no se cancela por carrito activo) y se registra de forma durable
        # e idempotente. La categoría NO se envía al CRM (se mapea a `cliente`).
        self.clinical_category: str | None = None
        self.booked = False
        self.routed_out = False
        self.proposed = False
        # Backstop de horario: evita forzar info_provider más de una vez por turno.
        self.info_provider_forced = False
        # true si el turno consultó el catálogo (buscar_medicamento o
        # sugerir_generico). Sirve como backstop anti-alucinación: si el usuario
        # preguntó por un medicamento y NO se consultó, forzamos la consulta.
        self.consulted_catalog = False
        # RESULTADOS YA OBTENIDOS EN ESTE TURNO, por término. El backstop de receta
        # vuelve a pedir cada medicamento y con él se repetían búsquedas que el LLM ya
        # había hecho segundos antes: misma consulta al catálogo, misma cascada de typos y
        # un turno que se alargaba hasta dejar al cliente sin respuesta (medido en vivo,
        # provider 05, 2026-11-07: dos mensajes a las 22:36:42 y 22:36:44, una sola
        # respuesta, y el turno en vuelo más de 3 minutos).
        self.busquedas_previas: dict[str, Any] = {}
        # Resultado COMPLETO por término (para no repetir la misma búsqueda en el turno).
        self.resultados_previos: dict[str, dict[str, Any]] = {}
        # Líneas del mensaje del cliente ya usadas para resolver una FORMA. Una línea
        # contesta por un solo medicamento (ver `_forma_del_pedido`).
        # línea del mensaje → medicamento (clave) que YA la usó para su forma. Antes era un
        # `set` de líneas y la segunda búsqueda del MISMO medicamento en el turno se quedaba sin
        # forma pedida: «Diclofenac inyectable» → 1 ampolla; el modelo volvía a buscar
        # «diclofenac» y recibía las 9 presentaciones (tabletas, gel, crema, colirio), que además
        # reemplazaban `last_options` (provider 36, 2026-12-26 17:13).
        self.lineas_forma_usadas: dict[str, str] = {}
        # Último término consultado con buscar_medicamento (para re-consultar
        # cuando el cliente refina con miligramo/marca sin repetir el nombre).
        self.last_term = ""
        # Término de medicamento leído por OCR de la última imagen del cliente.
        # Cuando el turno actual solo REFERENCIA una imagen ("el producto de la
        # foto lo tienes?") sin aportar fármaco, se busca con ESTE término y no
        # con las palabras de la pregunta (buscar "foto" trae FOTORRETIN).
        self.last_ocr_term = ""
        # OCR del turno ANTERIOR (antes de que este turno lo pise). Vive aquí porque
        # `_tool_loop` no ve las variables locales de `run_turn`: tenerlo como local
        # produjo un NameError que mataba en silencio todos los turnos en los que el
        # cliente "referencia la foto" ("gracias, ya vi la foto" → sin respuesta).
        self.prev_last_ocr_term = ""
        # Corrección por typo: si el catálogo no encontró el término original y
        # SÍ lo encontró una variante ("diclofencao" → "diclofenaco"), se anotan
        # ambos para que la respuesta pueda confirmar la grafía al cliente en vez
        # de dejar la duda. None cuando no hubo corrección.
        self.corregido_desde: str | None = None
        self.corregido_a: str | None = None
        # Mapeo marca → principio activo que el LLM ADIVINÓ (no viene de app/aliases.py).
        # Se anota (marca, principio) para que la respuesta no pueda AFIRMAR la
        # equivalencia: "Vivacina es sertralina, y sí la tengo" (prueba en vivo con
        # tráfico real de Ospino, provider 05, 2026-11-06) — la misma palabra había dado
        # DOXICICLINA dos turnos antes. Sin certeza se pregunta, no se afirma.
        self.principio_inferido: tuple[str, str] | None = None
        # Último producto consultado con buscar_medicamento. Lo usan los backstops
        # de carrito: si el cliente responde con una cantidad y el LLM no llama
        # agregar_al_carrito, forzamos el add con este producto.
        self.last_product: dict[str, Any] | None = None
        # Lista completa de productos consultados (backstop de contradicción).
        self.last_products: list[dict[str, Any]] = []
        # D-A2/D-A4: TODOS los productos con resultados de ESTE turno (deduplicados
        # por productId), acumulados sobre cada buscar_medicamento. `last_products`
        # guarda solo la ÚLTIMA búsqueda; esto conserva las anteriores para que el
        # respaldo de agotamiento no pierda ningún medicamento ya obtenido.
        self.productos_turno: list[dict[str, Any]] = []
        # TÉRMINO DEL QUE SALIÓ `last_products`. Los backstops de turn.py componen el
        # título con `last_term` y las líneas con `last_products`: si ambos vienen de
        # búsquedas distintas, la respuesta mezcla dos consultas y el cliente recibe un
        # producto que NO pidió (ver `_lista_coincide_con_termino` en turn.py). Comparar
        # estos dos valores es un criterio EXACTO, a diferencia de comparar textos: el
        # camino de principio activo ('depomedrol' → 'METILPREDNISOLONA') tiene título y
        # productos con nombres legítimamente distintos, y una comparación textual lo
        # bloquearía.
        self.last_products_term: str = ""
        # Lista de opciones del último buscar_medicamento, ORDENADA por precio
        # (menor a mayor), tal como la muestra el formateador. Permite resolver
        # "quiero X cajas de la opción Z" en un turno nuevo.
        self.last_options: list[dict[str, Any]] = []
        # true cuando el backstop de carrito ya forzó el add este turno (evita loops).
        self.cart_forced = False
        # F14.2 — true cuando el mensaje traía "opción N" y la opción se resolvió
        # contra `last_options` (lista que el cliente YA vio). Es una COMPRA
        # CONFIRMADA, no una consulta nueva: el backstop de catálogo NO debe
        # reinterpretar el resto del mensaje como medicamento (caso real:
        # "Precio de la macrodantina?? Voy a querer una vitamina C de la opción
        # 9" extraía "macrodantina querer vitamina opción" y buscaba esa basura).
        self.opcion_resuelta = False
        # Texto del cliente de ESTE turno (lo escribe app/turn.py:542). Se
        # inicializa aquí para que cualquier lectura del runtime —incluido
        # `_forma_del_pedido`— no reviente si el turno todavía no lo puso.
        self.texto_cliente: str = ""
        # Lo marca `run_turn` con `_es_consulta_sin_compra`: si el cliente solo pregunta
        # precios, `agregar_al_carrito` no toca el carrito.
        self.es_consulta_de_precio: bool = False
        # El cliente pregunta por la dirección de la farmacia: no hay nada que buscar.
        self.es_pregunta_de_ubicacion: bool = False
        # SKU reales que el BACKSTOP ya agregó al carrito en ESTE turno (pre-LLM
        # o en-loop). El LLM luego vuelve a llamar agregar_al_carrito con los
        # mismos productos (pensa que debe confirmar la selección); sin esto, el
        # ON CONFLICT de cart_add suma +1 y la cantidad sale doblada (pidió 1 y
        # quedan 2). Estos SKU se tratan como ya-agregados: idempotente.
        self.backstop_added_skus: set[str] = set()
        # CONFIRMACIONES del carrito para el texto final. Caso real (provider 32,
        # 2026-10-29): "Precio de la macrodantina?? Voy a querer una vitamina C de la
        # opción 9" → el backstop SÍ agregó la opción 9 al carrito (lo dice el log), pero
        # la respuesta fue solo la lista de precios: el cliente nunca supo que se lo
        # habíamos agregado.
        self.cart_confirmaciones: list[str] = []
        # true cuando el backstop anti-alucinación ya re-consultó el catálogo
        # con el término deterministicamente correcto (evita loops infinitos).
        self.catalog_retried = False
        # true cuando el backstop de receta ya consultó todos los medicamentos
        # de la imagen y envió la respuesta formateada (evita re-procesar).
        self.receta_atendida = False
        # flags de backstops de resumen/finalizar (evitan loops).
        self.summary_forced = False
        self.finalize_forced = False
        # G13 (señales de estado aditivas): la acción afirmada ¿ocurrió de verdad
        # en ESTE turno? pedido_finalizado solo si _finalizar_pedido devolvió ok;
        # carrito_agregado_turno si _agregar_al_carrito agregó (modelo o backstop).
        self.pedido_finalizado = False
        # MÉTODO DE ENTREGA con el que se CERRÓ el pedido en este turno.
        # `_finalizar_pedido` limpia `delivery_method`/`delivery_address` para que el
        # pedido SIGUIENTE vuelva a preguntar, pero el resumen de cierre tiene que
        # seguir mostrando cómo se entrega: sin este snapshot el resumen salía sin
        # MÉTODO DE ENTREGA y el guard lo interpretaba como "nunca se preguntó" —
        # volvía a pedir delivery/retiro DESPUÉS de que el cliente ya había dicho SI
        # (provider 33, 2026-11-27 13:27: pedido cerrado y menú de entrega otra vez).
        self.entrega_cerrada: tuple[str | None, str | None] | None = None
        self.carrito_agregado_turno = False
        # true si este turno se consultó un medicamento que NO está en el catálogo.
        # Lo usa el turno para escalar a humano de forma determinista (no depender
        # de que el LLM llame handoff).
        self.med_not_found = False
        # true si el último `buscar_medicamento` descartó el término por ser el
        # LABORATORIO de los productos (CALOX, GENVEN...), no un medicamento. El turno lo
        # usa para IGNORAR ese término en silencio: no es un "no disponible", es que el
        # cliente nunca nombró un fármaco.
        self.es_laboratorio = False
        # true si el término era SOLO la sal del principio activo ('clorhidrato'): no es un
        # medicamento y no debe aparecer en la lista de "no disponibles".
        self.es_sal = False
        # Aviso cuando la FORMA pedida (suspensión, gotas, crema…) no está entre los
        # productos: el turno lo antepone a la respuesta para que el cliente sepa que le
        # estamos ofreciendo otra presentación.
        self.aviso_forma = ""
        # F15 — veredicto de la CAPA DE COMPRENSIÓN de este turno (auditoría). El turno
        # lo rellena ANTES de buscar; `_log_med_query` lo guarda en `med_queries` para
        # poder medir la capa y saber qué decidió en un caso real.
        self.intent_fuente = ""
        self.intent_acto = ""
        self.intent_motivo = ""
        self.intent_confianza: float | None = None
        # Veredicto completo (para registrar también las decisiones que NO buscan).
        self.intent_hay_consulta: bool | None = None
        self.intent_termino: str | None = None
        # Resultado de la autorización central de búsqueda en este turno (None = no se
        # ha consultado todavía). Espejo de la ÚLTIMA autorización, para auditoría.
        self.intent_autorizado: bool | None = None
        # F15.1 — la autorización es POR TÉRMINO, no por turno. Aquí quedan las CLAVES
        # de los términos que la comprensión ya aprobó en este turno: aprobar «vivacina»
        # no habilita las búsquedas que el modelo decide después («vitamina», «acabo»,
        # «ustedes»), que fueron las que devolvieron VITAMINA C/K/E al cliente.
        self.intent_terminos_autorizados: set[str] = set()
        # Rechazos CONCLUSIVOS del turno: clave → (acto, motivo). Evita pagar otra
        # llamada (y duplicar la fila de auditoría) si el modelo insiste con el mismo
        # término ya rechazado.
        self.intent_rechazos: dict[str, tuple[str, str]] = {}
        # Si se llamó ver_carrito este turno, aquí queda el texto determinista del
        # resumen (cada producto con cantidad y subtotal en USD y Bs, y el total).
        # turn.py lo usa para reemplazar lo que haya generado el LLM, garantizando
        # que el monto SIEMPRE aparezca en Bs y por medicamento aunque el modelo
        # omita ese formato.
        self.cart_summary_text: str | None = None
        # Cuántas cajas/unidades pidió comprar el cliente en ESTE mensaje (0 = no lo
        # dijo). Lo llena el turno antes del LLM; `_buscar_medicamento` lo consume para
        # agregar directo cuando hay UNA sola presentación (una sola opción no se
        # pregunta: se agrega).
        self.cantidad_de_compra: int = 0
        # True si la lista de opciones que hay en `last_options` es de AHORA (se cargó
        # hace menos de OPCIONES_VIGENTES_HORAS o la llenó una búsqueda de este turno).
        # El cierre de G6 solo pregunta «¿cuál de las opciones que te mostré?» si es así.
        self.opciones_frescas: bool = False
        # Se enciende cuando el término se tradujo por VOCABULARIO ("tapabocas" →
        # "mascarilla"). El guard de "otro fármaco" lo consulta: cambiar de palabra
        # aquí es legítimo, como marca → principio activo.
        self.busqueda_por_sinonimo: bool = False
        # Términos traducidos en ESTE turno (original → canónico). El flag de arriba dice
        # «la ÚLTIMA búsqueda fue por sinónimo» y se apaga con la siguiente; el mapa no, y es
        # lo que necesita el guard de «otro fármaco» para no corregir lo que el propio agente
        # acaba de traducir.
        # Caso real (provider 04, 2026-12-10): «pastillas del día después» se traducía a
        # levonorgestrel, el turno hacía una segunda búsqueda y el guard negaba el producto:
        # «No tengo PASTILLAS DEL DESPUES» con LEVONORGESTREL cotizado.
        self.sinonimos_usados: dict[str, str] = {}
        # Lo fija `run_turn`: ¿el cliente no ha escrito nada en esta sesión? Decide si el
        # saludo que se manda es el del NEGOCIO (bienvenida) o el corto.
        self.primer_turno_sesion: bool | None = None
        # Mensajes del turno (los fija `run_turn`): los guards que miran lo que el cliente
        # ENUMERÓ antes de cerrar el pedido los necesitan.
        self.mensajes_turno: list[dict[str, Any]] = []
        # Aviso de vocabulario para el cliente ("a lo que te refieres lo tengo como
        # MASCARILLA"). Vive TODO el turno: `aviso_forma` se limpia en cada búsqueda y
        # una segunda búsqueda del mismo turno lo borraba antes de que el turno lo
        # antepusiera al texto final.
        self.aviso_sinonimo: str = ""
        # Texto determinista cuando la búsqueda agregó sola al carrito: el turno lo
        # envía tal cual (no se le deja al modelo reescribirlo).
        self.auto_agregado_texto: str | None = None
        # PASO DE ENTREGA (delivery / retiro). Coordina la pregunta dentro del turno:
        #   delivery_pregunta_enviada → ya se envió el menú 1/2 en ESTE turno (evita
        #     repetirlo si el loop vuelve a pasar por el backstop).
        #   delivery_pregunta / delivery_pendiente → espejo del estado de la
        #     conversación, para no re-consultar la BD en cada vuelta del loop.
        self.delivery_pregunta_enviada = False
        self.delivery_pregunta = False
        self.delivery_pendiente = ""

    async def marcar_confirmacion_pendiente(self, pendiente: bool) -> None:
        """Enciende/apaga el sello del resumen esperando confirmación.

        Lo enciende `ver_carrito` (es quien imprime la pregunta de cierre) y lo apaga
        cualquier movimiento del carrito, el cierre del pedido o un mensaje que hable
        de otra cosa (ver el paso de entrega en `app/turn.py`).
        """
        if bool(self._conv.confirmacion_pendiente) == bool(pendiente):
            return
        await self._ctx.store.update_conversation(
            self._conv.id, confirmacion_pendiente=bool(pendiente)
        )
        self._conv.confirmacion_pendiente = bool(pendiente)

    async def guardar_eleccion_entrega(self, metodo: str) -> None:
        """Guarda el MÉTODO DE ENTREGA elegido ('delivery' | 'pickup').

        Con 'pickup' no hay dirección que pedir: el resumen ya puede mostrarse.
        Con 'delivery' queda pendiente la dirección.
        """
        metodo = "pickup" if metodo == "pickup" else "delivery"
        pendiente = "address" if metodo == "delivery" else ""
        await self._ctx.store.update_conversation(
            self._conv.id,
            delivery_method=metodo,
            delivery_pending=pendiente,
        )
        self._conv.delivery_method = metodo
        self._conv.delivery_pending = pendiente
        self.delivery_pendiente = pendiente

    async def guardar_direccion_entrega(self, direccion: str) -> None:
        """Guarda la DIRECCIÓN de entrega y cierra la pregunta pendiente."""
        await self._ctx.store.update_conversation(
            self._conv.id,
            delivery_address=direccion,
            delivery_method="delivery",
            delivery_pending="",
        )
        self._conv.delivery_address = direccion
        self._conv.delivery_method = "delivery"
        self._conv.delivery_pending = ""
        self.delivery_pendiente = ""

    async def execute(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        # RELOJ POR HERRAMIENTA. Sin esto no se sabe si el turno se va en el modelo o en los
        # rescates de catálogo, y se optimiza a ciegas. Se acumula por turno y se registra lo
        # que pasa de `NEA_LOG_TOOL_LENTO_S` (2 s por defecto).
        _t0 = time.monotonic()
        resultado: dict[str, Any] | None = None
        # CACHE DEL TURNO A NIVEL DE HERRAMIENTA: el modelo repite la MISMA búsqueda
        # («valeriana» y «valeriana gotas» y «nececito clorotrimazol 1 crema» tres veces) y
        # cada repetición son 2-5 s contra el CRM. Si el término ya se buscó en este turno, se
        # devuelve el mismo resultado.
        _clave_prev = ""
        if name == "buscar_medicamento":
            _clave_prev = _clave_busqueda(
                _sin_muletillas_iniciales(str(args.get("nombre") or ""))
            )
            if _clave_prev and _clave_prev in self.resultados_previos:
                logger.info(
                    "buscar_medicamento: '%s' ya se buscó en este turno — sin ir al CRM",
                    _clave_prev,
                )
                return self.resultados_previos[_clave_prev]
        try:
            resultado = await self._ejecutar_herramienta(name, args)
            return resultado
        finally:
            _dt = time.monotonic() - _t0
            self.tiempo_herramientas += _dt
            # Una búsqueda que NO encuentra nada es, en la práctica, todo rescate: la cascada
            # de tokens del catálogo, el cruce por principio activo y las variantes de typo.
            # Se cuenta así para acotar el turno sin instrumentar cada rama.
            if name == "buscar_medicamento" and _clave_prev and resultado:
                self.resultados_previos[_clave_prev] = resultado
            if name == "buscar_medicamento" and not (
                (resultado or {}).get("products") or (resultado or {}).get("productos")
            ):
                self.tiempo_rescates += _dt
            if _dt >= float(os.environ.get("NEA_LOG_TOOL_LENTO_S", "2")):
                logger.info(
                    "t=%.1fs herramienta lenta: %s %r (rescates acumulados %.1fs)",
                    _dt, name, str(args)[:60], self.tiempo_rescates,
                )

    async def _ejecutar_herramienta(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        try:
            if name == "update_ficha":
                return await self._update_ficha(args)
            if name == "propose_slots":
                return await self._propose_slots()
            if name == "book_session":
                return await self._book_session(args)
            if name == "reschedule_session":
                return await self._reschedule_session(args)
            if name == "route_out":
                return await self._route_out()
            if name == "handoff":
                return self._handoff(args)
            if name == "buscar_medicamento":
                return await self._buscar_catalogo(args)
            if name == "sugerir_generico":
                return await self._sugerir_generico(args)
            if name == "info_provider":
                return await self._info_provider()
            if name == "agregar_al_carrito":
                return await self._agregar_al_carrito(args)
            if name == "ver_carrito":
                return await self._ver_carrito()
            if name == "actualizar_cantidad":
                return await self._actualizar_cantidad(args)
            if name == "finalizar_pedido":
                return await self._finalizar_pedido()
            logger.warning("tools: herramienta desconocida %r", name)
            return {"ok": False, "error": f"herramienta desconocida: {name}"}
        except CrmError as exc:
            logger.warning("tools: %s falló contra el CRM: %s", name, exc)
            return {
                "ok": False,
                "error": "crm_error",
                "detalle": "no pude completar la acción; continúa la conversación o haz handoff",
            }

    async def _update_ficha(self, args: dict[str, Any]) -> dict[str, Any]:
        # Tolera el drift del LLM: manda lo que haya, el CRM normaliza flojo.
        ficha = {k: v for k, v in args.items() if v is not None}
        if not ficha:
            return {"ok": True, "nota": "sin campos nuevos"}
        await self._ctx.crm.put_ficha(self._crm_conv_id, ficha)
        return {"ok": True}

    async def _propose_slots(self) -> dict[str, Any]:
        raw = await self._ctx.crm.get_availability(
            limit=MAX_OFFERED, per_day=OFFER_PER_DAY, days=OFFER_DAYS
        )
        slots = _slots_from_payload(self._conv.id, raw)
        if not slots:
            return {
                "ok": False,
                "error": "sin_disponibilidad",
                "detalle": "no hay horarios abiertos; ofrece handoff para coordinar directo",
            }
        await self._ctx.store.replace_offered_slots(self._conv.id, slots)
        self.proposed = True
        return {
            "ok": True,
            "slots": _slots_for_llm(slots),
            "dias_con_agenda": sorted(
                {s.label.rsplit(",", 1)[0].strip() for s in slots}
            ),
            "instrucciones": (
                "esta es TODA la agenda abierta: los días que no aparecen aquí "
                "NO tienen agenda, dilo en vez de mover al lead a otro día. "
                "Ofrécele máximo 3, con su etiqueta tal cual (día incluido), "
                "los que embonen con lo que pidió."
            ),
        }

    async def _resolve_offered(
        self, args: dict[str, Any], accion: str
    ) -> tuple[OfferedSlot | None, dict[str, Any] | None]:
        """Slot elegido, o el error listo para devolverle al LLM.

        Validación server-side por epoch exacto: solo lo ofrecido es reservable.
        """
        wanted = _parse_utc(str(args.get("start_utc") or ""))
        offered = await self._ctx.store.get_offered_slots(self._conv.id)
        if wanted is None:
            return None, {
                "ok": False,
                "error": "start_utc_invalido",
                "slots_ofrecidos": _slots_for_llm(offered),
            }
        chosen = next(
            (
                s
                for s in offered
                if int(s.start_utc.timestamp()) == int(wanted.timestamp())
            ),
            None,
        )
        if chosen is None:
            logger.info(
                "tools: %s rechazado — %s no está entre los ofrecidos",
                accion,
                args.get("start_utc"),
            )
            return None, {
                "ok": False,
                "error": "slot_no_ofrecido",
                "detalle": "solo puedes agendar un horario que ya ofreciste",
                "slots_ofrecidos": _slots_for_llm(offered),
            }
        # Deja rastro de sobre qué frase del lead se tomó la decisión: cuando
        # una cita sale mal, esto dice si hubo confirmación o se asumió.
        logger.info(
            "tools: %s a %s (el lead confirmó con: %r)",
            accion,
            chosen.label,
            str(args.get("dia_confirmado") or "")[:120],
        )
        return chosen, None

    async def _book_session(self, args: dict[str, Any]) -> dict[str, Any]:
        chosen, error = await self._resolve_offered(args, "book_session")
        if error is not None or chosen is None:
            return error or {"ok": False, "error": "slot_no_ofrecido"}
        try:
            result = await self._ctx.crm.create_booking(
                self._crm_conv_id, _iso_z(chosen.start_utc)
            )
        except SlotTaken as exc:
            # El slot se ocupó entre oferta y elección: alternativas frescas.
            fresh = _slots_from_payload(self._conv.id, exc.slots)
            await self._ctx.store.replace_offered_slots(self._conv.id, fresh)
            return {
                "ok": False,
                "error": "slot_taken",
                "detalle": "ese horario se acaba de ocupar; discúlpate breve y ofrece estas alternativas",
                "slots": _slots_for_llm(fresh),
            }
        await self._ctx.store.clear_offered_slots(self._conv.id)
        self.booked = True
        try:
            await self._ctx.crm.put_ficha(
                self._crm_conv_id, {"calificado": True, "resultado": "agendo"}
            )
        except CrmError as exc:  # best-effort: la cita ya existe
            logger.warning("tools: no pude actualizar ficha tras booking: %s", exc)
        return {
            "ok": True,
            # La etiqueta del slot ofrecido trae el día en palabras; la del
            # CRM es la corta. Se repite ESTA para que el lead lea el día.
            "label": chosen.label or result.get("label"),
            "zoom_url": result.get("zoomJoinUrl"),
            "instrucciones": (
                "confirma el día COMPLETO y la hora tal cual dice label, "
                "comparte el link de la videollamada si existe y menciona lo "
                "que el negocio pida para llegar preparado"
            ),
        }

    async def _reschedule_session(self, args: dict[str, Any]) -> dict[str, Any]:
        chosen, error = await self._resolve_offered(args, "reschedule_session")
        if error is not None or chosen is None:
            return error or {"ok": False, "error": "slot_no_ofrecido"}
        try:
            result = await self._ctx.crm.reschedule_booking(
                self._crm_conv_id, _iso_z(chosen.start_utc)
            )
        except SlotTaken as exc:
            fresh = _slots_from_payload(self._conv.id, exc.slots)
            await self._ctx.store.replace_offered_slots(self._conv.id, fresh)
            return {
                "ok": False,
                "error": "slot_taken",
                "detalle": "ese horario se acaba de ocupar; discúlpate breve y ofrece estas alternativas",
                "slots": _slots_for_llm(fresh),
            }
        except CrmConflict as exc:
            if exc.code == "no_booking":
                return {
                    "ok": False,
                    "error": "sin_cita",
                    "detalle": "el lead no tiene cita por delante; usa book_session",
                }
            raise
        await self._ctx.store.clear_offered_slots(self._conv.id)
        self.booked = True
        return {
            "ok": True,
            "label": chosen.label or result.get("label"),
            "zoom_url": result.get("zoomJoinUrl"),
            "instrucciones": (
                "confirma que quedó movida, con el día COMPLETO y la hora tal "
                "cual dice label; el link de la videollamada sigue siendo el "
                "mismo salvo que aquí venga otro"
            ),
        }

    async def _route_out(self) -> dict[str, Any]:
        # "dio_diy" es el valor del enum `resultado` en el gateway del CRM
        # (006); el nombre de la herramienta es genérico, el cable no cambia.
        await self._ctx.crm.put_ficha(
            self._crm_conv_id, {"calificado": False, "resultado": "dio_diy"}
        )
        self.routed_out = True
        out: dict[str, Any] = {"ok": True}
        if self._profile.resources:
            out["recursos"] = self._profile.resources
            out["instrucciones"] = "comparte estos recursos al despedirte, puerta abierta"
        return out

    def _handoff(self, args: dict[str, Any]) -> dict[str, Any]:
        self.handoff_reason = str(args.get("reason") or "lead_request")
        return {
            "ok": True,
            "nota": (
                "el pase a humano se ejecutará después de tu mensaje de despedida"
            ),
        }

    def _cancelar_handoff_por_no_disponible(self) -> None:
        """Cancela un handoff pendiente si fue por no-disponibilidad y la
        búsqueda posterior SÍ encontró productos (p. ej. fallback de principio
        activo). El LLM pudo llamar handoff tras un sin_resultados basura
        ('marca 125 mg') y luego la búsqueda real encontró alternativas."""
        if self.handoff_reason and (
            "no disponible" in self.handoff_reason
            or "no encontrado" in self.handoff_reason
            or "medicamento" in self.handoff_reason
            or self.handoff_reason == "medicamento_no_disponible"
        ):
            logger.info(
                "handoff cancelado: la búsqueda encontró productos (%s)",
                self.handoff_reason,
            )
            self.handoff_reason = None

    # ------------------------------------------------------------- farmacia ---
    # Tools del rol farmacéutico (spec 001). Consultan el catálogo del tenant vía
    # el CRM; NUNCA inventan precios (la fuente es el catálogo por providerId).

    @property
    def _provider_id(self) -> str:
        return self._provider_id_val

    async def registrar_decision_intencion(self, candidato: str | None = None) -> None:
        """F15 — registra la DECISIÓN de la capa, busque o no.

        Revisión externa (#6): «los rechazos sin búsqueda también deben quedar
        registrados». Sin esto no se puede medir cuántas búsquedas basura se
        evitaron ni por qué decidió lo que decidió.
        """
        if not self.intent_fuente:
            return
        try:
            await self._ctx.store.log_intent_decision(
                conversation_id=self._conv.id,
                provider_id=self._provider_id,
                fuente=self.intent_fuente,
                acto=self.intent_acto or None,
                hay_consulta=self.intent_hay_consulta,
                termino=self.intent_termino or None,
                candidato=candidato,
                motivo=self.intent_motivo or None,
                confianza=self.intent_confianza,
            )
        except Exception as exc:  # la auditoría jamás rompe el turno
            logger.debug("no se pudo registrar la decisión de la capa (%s)", exc)

    async def _log_med_query(
        self,
        term: str,
        products: list[dict[str, Any]],
        added_to_cart: bool = False,
    ) -> None:
        """Registra la consulta de medicamento (analytics Fase 1)."""
        # Filtro anti-basura: no registrar frases alucinadas del LLM como si
        # fueran medicamentos (manchan el dashboard de Analítica).
        if not _termino_busqueda_plausible(term):
            logger.info("med_query descartada (término no plausible): %r", term[:60])
            return
        try:
            await self._ctx.store.log_med_query(
                conversation_id=self._conv.id,
                provider_id=self._provider_id,
                term=term,
                product_id=products[0].get("productId") if products else None,
                product_name=products[0].get("producto") if products else None,
                result_count=len(products),
                added_to_cart=added_to_cart,
                # F15 — qué decidió la capa de comprensión (auditoría). Si el turno no la
                # usó (camino rápido, capa apagada o fail-safe), van vacíos/NULL.
                intent={
                    # Si la búsqueda la pidió el MODELO por su cuenta (tool call) y no el
                    # backstop de la capa, `intent_fuente` está vacío: se marca "llm" para
                    # que toda fila sea atribuible y se pueda medir quién buscó basura.
                    "fuente": self.intent_fuente or "llm",
                    "acto": self.intent_acto or None,
                    "motivo": self.intent_motivo or None,
                    "confianza": self.intent_confianza,
                },
            )
            # Fase 2: clasificación automática de pacientes crónicos. Si el
            # término matchea un medicamento crónico, registra la consulta y
            # actualiza el perfil (best-effort, jamás tumba el turno).
            condiciones = await self._ctx.store.condiciones_para_termino(term)
            if condiciones:
                await self._ctx.store.registrar_consulta_cronica(
                    provider_id=self._provider_id,
                    wa_identity=self._conv.wa_identity,
                    condiciones=condiciones,
                )
        except Exception:
            logger.exception("_log_med_query: fallo al registrar consulta")

    def _autorizados_del_turno(self) -> set[str]:
        """Términos que la comprensión ya aprobó en ESTE turno (F15.1).

        Se crea si falta: hay runtimes parciales (tests y sondas construyen `ToolRuntime`
        sin `__init__`), y la puerta no puede caerse por eso — la ausencia de estado se
        trata como «aún no se ha autorizado nada», que es el lado seguro.
        """
        actual = getattr(self, "intent_terminos_autorizados", None)
        if not isinstance(actual, set):
            actual = set()
            self.intent_terminos_autorizados = actual
        return actual

    def _rechazos_del_turno(self) -> dict[str, tuple[str, str]]:
        """Rechazos CONCLUSIVOS del turno: clave → (acto, motivo)."""
        actual = getattr(self, "intent_rechazos", None)
        if not isinstance(actual, dict):
            actual = {}
            self.intent_rechazos = actual
        return actual

    async def _autorizar_busqueda(self, nombre: str) -> dict[str, Any] | None:
        """F15 — AUTORIZACIÓN CENTRAL de toda búsqueda. `None` = autorizada.

        Revisión externa del cambio (gpt-6-astra-pro, 2026-11): «esta implementación no
        controla herramientas: únicamente devuelve un veredicto… si la integración solo
        consulta `entender()` desde el backstop, el agujero es real». Y lo era: si el
        MODELO del chat llamaba esta herramienta por su cuenta, buscaba sin control (en
        el log quedaron `ladrones`, `estafa`, `puedo devolverlas`, `sirvieron`).

        Regla (F15.1, PENDIENTE #1): la autorización es **por TÉRMINO**, no por turno:
        con el turno ya autorizado, las búsquedas que el MODELO lanzaba después
        (`vitamina`, `acabo`, `ustedes`) pasaban la puerta y sus resultados llegaban al
        cliente (listados de VITAMINA C/K/E partiendo de «tienes vivacina?»). El MISMO
        término ya aprobado se reutiliza (0 llamadas adicionales); el término que decidió
        el backstop hereda SU veredicto (autorice o niegue); un término DISTINTO pasa por
        la capa con el mensaje del cliente delante — el atajo por dosis/forma farmacéutica
        solo vale para la PRIMERA búsqueda del turno. Sin autorización, NO se busca: se le
        pide al modelo que aclare en vez de responder sobre algo que el cliente no pidió.
        """
        clave = _clave_termino(nombre)
        autorizados = self._autorizados_del_turno()
        rechazos = self._rechazos_del_turno()
        # 1) Mismo término ya aprobado en este turno: se reutiliza (sin llamada).
        if clave and clave in autorizados:
            return None
        # 1a) RECETA: cada medicamento de la receta es una consulta por definición.
        #
        # Caso real (provider 36, 2026-12-14, foto de receta): el OCR leyó ocho medicamentos
        # —Fergonio, Omega 3, D3, Mionit, Acetaminofen, Polivitamínicos, Frutacof, Biotalol— y
        # la capa de comprensión VETÓ 'acetaminofen' con el motivo «El cliente pide Omega 3,
        # Biotalol y Plaquinol, no acetaminofén». La receta se respondió con
        # «⚠️ No disponibles: MIONIT, ACETAMINOFEN, POLIVITAMINICOS» y el cliente vio negado
        # un medicamento que el catálogo tiene seis veces. En una receta no hay nada que
        # interpretar: lo que está escrito es lo que se pide.
        if getattr(self, "en_receta", False) and clave:
            # SOLO LOS MEDICAMENTOS DE LA RECETA, no cualquier término. Con el permiso
            # abierto, el MODELO aprovechaba para buscar lo que se le antojara dentro del
            # mismo turno y el resultado entraba en la respuesta: «⚠️ No tengo ELECTRICO.
            # ¿Escribías ELECTRODO?» encabezando una lista de cinco medicamentos que no
            # tenían nada que ver (provider 36, 2026-12-15).
            _es_de_la_receta = _termino_es_de_la_receta(self, nombre)
            if _es_de_la_receta:
                autorizados.add(clave)
                self.intent_autorizado = True
                self.intent_fuente = "receta"
                self.intent_acto = "consulta_medicamento"
                logger.info(
                    "búsqueda autorizada por la receta: '%s' — cada línea de la receta es un "
                    "medicamento que el cliente pide", nombre,
                )
                return None
            logger.info(
                "búsqueda NO autorizada: '%s' no está en la receta ni en el mensaje del "
                "cliente — se sigue por la capa", nombre,
            )
        # 1b) El MISMO producto con otro formato («losartan 50 mg» después de aprobar
        # «losartan 50»): el modelo solo añadió la dosis o el sufijo del catálogo, no
        # cambió de medicamento → tampoco paga llamada.
        if clave and any(_mismo_producto(nombre, previo) for previo in autorizados):
            autorizados.add(clave)
            return None
        # 2) El backstop del turno ya decidió ESTE término: se respeta su veredicto.
        if (
            self.intent_fuente
            and self.intent_fuente != "llm"
            and clave
            and _mismo_producto(nombre, self.intent_termino or "")
        ):
            if self.intent_hay_consulta:
                autorizados.add(clave)
                self.intent_autorizado = True
                return None
            if self.intent_hay_consulta is False:
                # El backstop ya dictó que este término no es consulta: no se busca y no
                # se duplica la fila de auditoría (su veredicto ya está registrado).
                return self._rechazo_comprension(nombre)
            # hay_consulta None (fail-safe del backstop): decide la capa, más abajo.
        # Un rechazo CONCLUSIVO de este mismo término no se paga dos veces.
        if clave and clave in rechazos:
            acto, motivo = rechazos[clave]
            self.intent_acto, self.intent_motivo = acto, motivo
            self.intent_autorizado = False
            return self._rechazo_comprension(nombre)
        # 3) Término nuevo. Evidencia fuerte (dosis con unidad o forma farmacéutica): es
        # un producto en la práctica totalidad de los casos y no paga llamada — pero solo
        # abre la PRIMERA búsqueda del turno. Después, todo término distinto lo confirma
        # la capa contra el mensaje del cliente (el modelo pudo inventarlo o sacar ruido).
        if (
            not autorizados
            and self.intent_autorizado is not True
            and _tiene_evidencia_de_producto(nombre)
        ):
            autorizados.add(clave)
            self.intent_autorizado = True
            return None
        try:
            from app.intencion import entender as entender_intencion
        except Exception as exc:
            # F15 es una barrera de autorización, no una mejora opcional:
            # si no se puede cargar, la búsqueda queda denegada (fail-closed).
            logger.warning("autorización de búsqueda: capa no disponible; búsqueda denegada (%s)", exc)
            return await self._rechazar_por_fallo_comprension(nombre, "capa no disponible")
        _t_capa = time.monotonic()
        try:
            ent = await entender_intencion(
                self.texto_cliente or nombre,
                llm=self._ctx.llm,
                settings=self._ctx.settings,
                termino_candidato=nombre,
                producto_previo=(self.last_product or {}).get("nombre")
                or (self.last_product or {}).get("producto"),
                # F15.1 — la puerta pregunta por ESTE término, no por el mensaje: sin esto
                # la capa aprobaba «el mensaje trae una consulta» (la del cliente) y ese
                # veredicto autorizaba el término que el modelo eligió (`oiga`, `firma`,
                # `maria fernandez cmp 45231`, `medica` llegaron al catálogo).
                candidato_obligatorio=True,
            )
        except Exception as exc:
            # Un error inesperado no debe convertir una consulta ambigua en búsqueda.
            logger.warning("autorización de búsqueda: fallo de la capa; búsqueda denegada (%s)", exc)
            return await self._rechazar_por_fallo_comprension(nombre, "fallo de comprensión")
        # MEDICIÓN: cuánto cuesta la capa por término. Es el único paso del turno que llama al
        # modelo antes de buscar, y en consultas simples (un medicamento) no hay nada ambiguo
        # que interpretar.
        logger.info(
            "capa de comprensión: %.2f s para '%s' (consulta=%s)",
            time.monotonic() - _t_capa, nombre, ent.hay_consulta,
        )
        self.intent_fuente = "llm" if self.intent_fuente != "capa" else self.intent_fuente
        self.intent_acto = ent.acto
        self.intent_motivo = ent.motivo
        self.intent_confianza = ent.confianza
        self.intent_hay_consulta = ent.hay_consulta
        self.intent_termino = ent.termino
        await self.registrar_decision_intencion(nombre)
        if ent.hay_consulta:
            autorizados.add(clave)
            self.intent_autorizado = True
            return None
        self.intent_autorizado = False
        if ent.hay_consulta is False and clave:
            # Veredicto conclusivo: insistir con el MISMO término no vuelve a pagar
            # llamada ni duplica la fila de auditoría.
            self.intent_rechazos[clave] = (ent.acto, ent.motivo)
        logger.info(
            "búsqueda NO autorizada por la capa: '%s' (acto=%s, consulta=%s): %s",
            nombre, ent.acto, ent.hay_consulta, ent.motivo,
        )
        return self._rechazo_comprension(nombre)

    async def _rechazar_por_fallo_comprension(
        self, nombre: str, motivo: str
    ) -> dict[str, Any]:
        """Deniega la búsqueda cuando F15 no puede emitir un veredicto."""
        self.intent_fuente = "fail-safe"
        self.intent_acto = "otro"
        self.intent_motivo = motivo
        self.intent_confianza = None
        self.intent_hay_consulta = None
        self.intent_termino = None
        self.intent_autorizado = False
        await self.registrar_decision_intencion(nombre)
        return self._rechazo_comprension(nombre)

    def _rechazo_comprension(self, nombre: str) -> dict[str, Any]:
        """Resultado que le dice al modelo que aclare, en vez de hablar del término."""
        return {
            "ok": False,
            "error": "no_autorizado_por_comprension",
            "detalle": (
                f"'{nombre}' no es una consulta de medicamento según la comprensión del "
                f"mensaje (acto={self.intent_acto or '?'}: {self.intent_motivo or 'sin motivo'}). "
                "NO busques ni respondas sobre ese término como si fuera un medicamento: "
                "contesta a lo que el cliente dijo realmente y, si no sabes qué medicamento "
                "quiere, pídele el nombre exacto."
            ),
            "busqueda": nombre,
        }

    def _acumular_productos_turno(self, nuevos: list[dict[str, Any]]) -> None:
        """D-A2/D-A4: suma los productos de una búsqueda al acumulado del turno,
        deduplicando por productId (o por producto si no hay id)."""
        vistos = {
            str(p.get("productId") or p.get("producto") or id(p))
            for p in self.productos_turno
        }
        for p in nuevos or []:
            clave = str(p.get("productId") or p.get("producto") or id(p))
            if clave not in vistos:
                self.productos_turno.append(p)
                vistos.add(clave)

    def _termino_inferido_si_mejora(self, nombre: str) -> str | None:
        """Comprender → inferir el medicamento → buscar.

        Si la capa de comprensión autorizó esta búsqueda e infirió un término
        (`intent_termino`) que es una EXTRACCIÓN más limpia de `nombre` (el
        medicamento sacado de una frase conversacional), lo devuelve para buscar
        con él en vez de con la frase cruda. Devuelve None si no aplica.

        Guardas: (1) solo si la capa concluyó que hay consulta; (2) el inferido
        debe ser subconjunto de tokens del crudo —así es una extracción de ESTE
        término, no un fármaco distinto ni un veredicto viejo (stale)—; (3) debe
        tener menos tokens (quitó ruido); (4) no se pierde una dosis que el crudo
        traía (no degradar la concentración pedida).
        """
        if self.intent_hay_consulta is not True:
            return None
        inferido = (self.intent_termino or "").strip()
        crudo = (nombre or "").strip()
        if not inferido or not crudo:
            return None

        def _toks(s: str) -> list[str]:
            s = s.lower().replace("á", "a").replace("é", "e").replace("í", "i")
            s = s.replace("ó", "o").replace("ú", "u").replace("ü", "u")
            return re.findall(r"[a-z0-9]+", s)

        ti, tc = _toks(inferido), _toks(crudo)
        if not ti or ti == tc:
            return None
        if not set(ti).issubset(set(tc)) or len(ti) >= len(tc):
            return None
        if re.search(r"\d", crudo) and not re.search(r"\d", inferido):
            return None  # el crudo traía dosis y el inferido la perdería
        return inferido

    async def _productos_primera_consulta(self, q: str) -> dict[str, Any]:
        """Primera consulta de un término, con caché del turno (la llena el prefetch).

        Las ocho búsquedas de una cotización se hacían de una en una: 2-8 s cada una y 38 s el
        turno (provider 36, 2026-12-19). `precargar_terminos` lanza en PARALELO la primera
        consulta de cada medicamento; aquí solo se recoge el resultado.
        """
        cache: dict[str, Any] = getattr(self, "_cache_primera", None) or {}
        self._cache_primera = cache
        clave = _clave_busqueda(q) or q
        if clave in cache:
            return cache[clave]
        data = await self._ctx.crm.get_products(self._provider_id, q=q, limit=20)
        cache[clave] = data
        return data

    async def precargar_terminos(self, terminos: list[str]) -> int:
        """Lanza EN PARALELO la primera consulta de cada término. Devuelve cuántas hizo."""
        cache: dict[str, Any] = getattr(self, "_cache_primera", None) or {}
        self._cache_primera = cache
        pendientes = []
        for t in terminos or []:
            limpio = _limpiar_termino_medicamento(t) or str(t or "").strip()
            clave = _clave_busqueda(limpio) or limpio
            if clave and clave not in cache:
                pendientes.append((clave, limpio))
        if len(pendientes) < 2:
            return 0
        # Se acota a 12 para no abrir una tormenta de peticiones contra el CRM.
        pendientes = pendientes[:12]
        _t0 = time.monotonic()

        async def _uno(clave: str, termino: str) -> None:
            try:
                cache[clave] = await self._ctx.crm.get_products(
                    self._provider_id, q=termino, limit=20
                )
            except Exception:  # noqa: BLE001
                pass

        await asyncio.gather(*(_uno(c, t) for c, t in pendientes))
        logger.info(
            "prefetch: %d término(s) consultados en paralelo en %.1f s",
            len(pendientes), time.monotonic() - _t0,
        )
        return len(pendientes)

    def _dentro_del_presupuesto(self) -> bool:
        """¿Queda tiempo del presupuesto de ESTA búsqueda?

        Cada búsqueda que no encuentra nada arrancaba la cascada completa (tokens del catálogo,
        principio activo, variantes por typo con LLM, marcas). Medido: «cincha pélvica» —
        inexistente— gastó **27,6 s en una sola llamada**, y el turno entero 57 s (provider 36,
        2026-12-17 19:28). El presupuesto del turno no bastaba: hay que cortar DENTRO de la
        búsqueda.
        """
        limite = getattr(self, "deadline_medicamento", None)
        return limite is None or time.monotonic() < limite

    def _presupuesto_rescates_agotado(self) -> bool:
        """¿Ya se gastó el tiempo de rescates del turno?

        Cada rescate (barrido de tokens del catálogo, cruce por principio activo, variantes
        de typo) son llamadas al CRM de 1-11 s. Con cuatro medicamentos que no están, el turno
        se iba a más de un minuto haciendo arqueología en vez de contestar. Se acota el TOTAL
        del turno, no solo el de cada medicamento.
        """
        try:
            limite = float(os.environ.get("NEA_PRESUPUESTO_RESCATES_S", "12"))
        except ValueError:
            limite = 12.0
        return getattr(self, "tiempo_rescates", 0.0) >= limite

    def _rescates_caros_permitidos(self) -> bool:
        """¿Se pueden gastar los rescates caros (LLM / variantes) en este medicamento?

        Con CUATRO o más medicamentos en la consulta el cliente espera una respuesta, no una
        investigación: cada rescate con LLM suma 6-17 s y un turno de diez medicamentos se iba a
        tres minutos (Blanca Obando, provider 36, 2026-12-13). En listas largas se responde con
        lo que dé la búsqueda directa.
        """
        if int(getattr(self, "medicamentos_del_turno", 0) or 0) >= 4:
            return False
        if self._presupuesto_rescates_agotado():
            return False
        limite = getattr(self, "deadline_medicamento", None)
        if limite is not None and time.monotonic() > limite:
            return False
        return True

    def _dosis_es_ambigua(self) -> bool:
        """¿La dosis que acaba de dar el cliente puede ser de VARIOS medicamentos?

        En un hilo de tres medicamentos (`last_options` mezcla prednisona, omega y
        naproxeno) un «de 5mg» NO es del último que se buscó: hay que preguntar de cuál.
        Pegarla al `last_term` a ciegas respondía «⚠️ No tengo de 5 mg. Lo tengo en: 1000 mg»
        sobre el OMEGA (provider 36, 2026-12-12 15:39).
        """
        cabezas = {
            t.split()[0].lower()
            for t in (
                str(p.get("producto") or p.get("nombre") or "")
                for p in (self.last_options or [])
            )
            if t
        }
        return len(cabezas) > 1

    async def _buscar_catalogo(self, args: dict[str, Any]) -> dict[str, Any]:
        """Adaptador de la herramienta `buscar_medicamento` → caso de uso UC-01.

        `execute` despacha aquí: construye el caso de uso sobre el motor existente
        (sin reescribirlo) y lo invoca **una sola vez**. El caso de uso orquesta la
        búsqueda y produce un `CatalogSearchResult` tipado (fuente/campos/limitaciones);
        a la herramienta se le devuelve `to_tool_dict()`, que es el **mismo dict** que
        emitía el motor, para no cambiar el formato externo ni lo que ve el LLM.

        El caso de uso NO autoriza ni llama al LLM: la puerta única F15.1
        (`_autorizar_busqueda`) sigue dentro del motor (`_buscar_medicamento`). Un
        `CrmError` del motor propaga a través del caso de uso hasta el `except CrmError`
        de `execute` (mismo manejo que antes).
        """
        # El PROPÓSITO se quita AQUÍ y no solo dentro del motor: para cuando el motor
        # recibe el término, «para» y «hacer» ya se filtraron como muletillas y quedaba
        # 'aceite crecer cabello' (el corrector llegaba a proponer 'caballero').
        _termino, _proposito = _sin_proposito(str(args.get("nombre") or ""))
        # LA MARCA NO ES PARTE DEL NOMBRE BUSCABLE: «ciproterona ci farma» no existe en el
        # catálogo y solo produce «No tengo CIPROTERONA FARMA». Se quita del término y se
        # recuerda para avisar de que la que hay es de otro laboratorio.
        _m = re.search(
            r"\b(?:marcas?|laboratorios?)\s+([A-Za-zÁÉÍÓÚÑáéíóúñ0-9][A-Za-zÁÉÍÓÚÑáéíóúñ0-9 .-]{1,26})",
            _termino,
            re.IGNORECASE,
        )
        if _m:
            _marca = " ".join(
                w.strip(" .,;:?!")
                for w in _m.group(1).split()
                if w.strip(" .,;:?!")
                and w.lower() not in {"de", "del", "la", "el", "los", "las", "por", "para", "que", "y", "o"}
            )
            if _marca:
                self.marca_pedida_turno = _marca
                _termino = (_termino[:_m.start()] + _termino[_m.end():]).strip(" ,.;-")
                logger.info(
                    "buscar_medicamento: marca pedida «%s» — se busca '%s'", _marca, _termino
                )
        # La marca puede venir SOLO en el mensaje del cliente («… marca ci farma») y el
        # término del modelo traerla sin la palabra «marca» («ciproterona 0.035 ci farma»).
        if not self.marca_pedida_turno and self.texto_cliente:
            _m_msg = re.search(
                r"\b(?:marcas?|laboratorios?)\s+([A-Za-zÁÉÍÓÚÑáéíóúñ0-9][A-Za-zÁÉÍÓÚÑáéíóúñ0-9 .-]{1,26})",
                self.texto_cliente,
                re.IGNORECASE,
            )
            if _m_msg:
                _marca_msg = " ".join(
                    w.strip(" .,;:?!")
                    for w in _m_msg.group(1).split()
                    if w.strip(" .,;:?!")
                    and w.lower() not in {"de", "del", "la", "el", "los", "las", "por", "para", "que", "y", "o"}
                )
                if _marca_msg:
                    self.marca_pedida_turno = _marca_msg
                    _palabras_marca = {
                        _normalizar_tildes(w.lower()) for w in _marca_msg.split()
                    }
                    _antes_termino = _termino
                    _termino = " ".join(
                        w for w in _termino.split()
                        if _normalizar_tildes(w.lower().strip(" .,;:?!")) not in _palabras_marca
                    ).strip(" ,.;-") or _termino
                    if _termino != _antes_termino:
                        logger.info(
                            "buscar_medicamento: se quita la marca «%s» del término: '%s'",
                            _marca_msg, _termino,
                        )
        self.proposito_pedido = _proposito
        if _proposito:
            logger.info(
                "buscar_medicamento: objetivo del cliente «%s» — se busca '%s'",
                _proposito, _termino,
            )
        caso_de_uso = BuscarCatalogoUseCase(ToolRuntimeEngineCatalogAdapter(self))
        resultado = await caso_de_uso.ejecutar(
            CatalogSearchRequest(termino=_termino)
        )
        return resultado.to_tool_dict()

    async def _info_equivalencias(self, termino: str) -> dict[str, Any]:
        """{total, porDosis, alternativas} del cruce por principio activo, con cache del turno."""
        clave = (self._provider_id, _clave_busqueda(termino))
        if clave in self._cache_equivalencias:
            return self._cache_equivalencias[clave]
        info: dict[str, Any] = {}
        try:
            data = await self._ctx.crm.get_equivalente(self._provider_id, termino, limit=5)
        except Exception:  # noqa: BLE001 — nunca romper la búsqueda por esto
            return {}
        if data:
            info = {
                "total": int(data.get("totalEquivalentes") or 0),
                "porDosis": (data.get("presentaciones") or {}).get("porDosis") or {},
                "alternativas": data.get("alternativas") or [],
                "principioActivo": data.get("principioActivo") or [],
            }
        self._cache_equivalencias[clave] = info
        return info

    async def _aviso_menos_opciones(self, termino: str, mostrados: list[dict[str, Any]]) -> str:
        """«De HIDROCLOROTIAZIDA 12.5 MG el catálogo tiene 3 presentaciones...» — PRECISO.

        El aviso viejo solo comparaba totales por principio activo, así que decía «tiene 3
        presentaciones» cuando las 3 eran 12.5, 25 y 50 mg: el cliente pedía 12.5 mg, veía una
        sola y el mensaje le contradecía al agente («es la única presentación de 12.5 mg» …
        «tiene 3 presentaciones»). Provider 36, 2026-12-12 12:22.

        Ahora se mira el desglose por DOSIS:
          - hay más MARCAS de la dosis pedida  → «hay N presentaciones de X MG; te muestro M»;
          - solo hay OTRA concentración        → «de X MG solo manejo M; también hay Y».
        """
        if not mostrados or not termino:
            return ""
        # EN UNA CONSULTA DE VARIOS MEDICAMENTOS ESTA NOTA NO SE MUESTRA, así que tampoco se
        # consulta: es una llamada al CRM por medicamento y con diez medicamentos agotaba el
        # presupuesto del turno («no me alcanzó a consultar: …», Blanca Obando, provider 36).
        if int(getattr(self, "medicamentos_del_turno", 0) or 0) >= 3:
            return ""
        info = await self._info_equivalencias(termino)
        total = int(info.get("total") or 0)
        if total <= len(mostrados):
            return ""
        droga = _termino_sin_forma(termino).upper()
        por_dosis = {
            str(k).strip().lower(): int(v)
            for k, v in (info.get("porDosis") or {}).items()
        }
        dosis_ped = _normalizar_dosis_pedida(_extraer_dosis(termino) or "")
        # 1) MARCAS de la MISMA dosis: son alternativas que sí le sirven.
        if dosis_ped and por_dosis.get(dosis_ped, 0) > len(mostrados):
            otra_marca = len(mostrados) == 1
            logger.info(
                "buscar_medicamento: '%s' — %d mostrados de %d con la misma dosis",
                termino, len(mostrados), por_dosis.get(dosis_ped),
            )
            # NO SE AVISA DEL CONTEO. El dueño lo pidió explícito:
            #   «No mostrar: ℹ️ De TAMSULOSINA 0,4 MG en 0.4 MG hay 9 presentaciones y te
            #    muestro 5. Dime si quieres ver las demás.» (2026-12-24)
            # Además esos avisos aparecían DUPLICADOS al final, fuera de su grupo, y el cliente
            # leía «De TAMSULOSINA 0,4 MG…» debajo de una lista de losartán. La lista ya ofrece
            # «dime si quieres ver las demás» implícitamente; el conteo es ruido.
            logger.info(
                "buscar_medicamento: '%s' — %d mostrados de %d con la misma dosis (sin aviso)",
                termino, len(mostrados), por_dosis.get(dosis_ped),
            )
            return ""
        # 2) OTRAS CONCENTRACIONES: no son lo que pidió, pero existen y él decide.
        #
        # CON FILTRO DE PLAUSIBILIDAD. El enriquecimiento a veces cuelga del fármaco la dosis
        # del SEGUNDO componente de una combinación (AMLODIPINA 5MG/VALSARTAN 160MG queda como
        # «amlodipina, 160 mg») y el aviso decía «de AMLODIPINA 5 MG también hay en 160 MG,
        # 80 MG» (provider 36, 2026-12-12 13:38). Una concentración 16 veces mayor que la
        # pedida no es una presentación del mismo medicamento: se calla.
        _valor_pedido = _dosis_valor(dosis_ped)
        _unidad_ped = (dosis_ped.split() or ["", ""])[-1]

        def _misma_unidad(d: str) -> bool:
            partes = d.split()
            return bool(partes) and partes[-1] == _unidad_ped

        def _dosis_artefacto(d: str) -> bool:
            """«618.64 MG» no es una concentración que exista: es un artefacto de conversión."""
            m = re.search(r"(\d+)[.,](\d+)", d or "")
            return bool(m) and len(m.group(2)) >= 2

        otras = [
            d
            for d in por_dosis
            if d and d != dosis_ped and d != "sin dosis"
            # «240 ML» no es otra concentración de una cápsula: es otro envase.
            and _misma_unidad(d)
            and not _dosis_artefacto(d)
            and (
                not _valor_pedido
                or not _dosis_valor(d)
                or 0.2 * _valor_pedido <= _dosis_valor(d) <= 3 * _valor_pedido
            )
        ]
        # EL AVISO ES DE ESTE FÁRMACO. El registro puede estar hablando de OTRA molécula con la
        # misma marca: «cripsomet» → el INHRR tiene «crisomet 300 mg capsulas» (gabapentina) y
        # el agente avisaba «también hay en 300 MG, 400 MG» debajo del CRISOMET de
        # sitagliptina+metformina que estaba mostrando (provider 36, 2026-12-30 18:57).
        _pas_info = [
            _normalizar_tildes(str(p).lower())
            for p in (info.get("principioActivo") or [])
            if str(p).strip()
        ]
        if _pas_info and mostrados:
            _titulo_mostrado = " ".join(
                _normalizar_tildes(
                    str(p.get("producto") or p.get("nombre") or p.get("title") or "").lower()
                )
                for p in mostrados
            )
            if not any(
                w in _titulo_mostrado
                for pa in _pas_info
                for w in re.split(r"[^a-z0-9]+", pa)
                if len(w) >= 5
            ):
                logger.info(
                    "aviso de otras concentraciones: el registro dice %s pero lo mostrado no es "
                    "esa molécula — no se avisa", info.get("principioActivo"),
                )
                return ""
        otras = sorted(otras, key=lambda d: por_dosis[d], reverse=True)
        if otras and dosis_ped:
            logger.info(
                "buscar_medicamento: '%s' — el catálogo solo tiene %s en otra dosis (%s)",
                termino, dosis_ped, otras[:3],
            )
            # Aquí ya se están mostrando TODAS las de la dosis pedida: lo que falta decir es
            # que existen otras concentraciones (y no «solo tengo en 12.5 MG», que se lee mal
            # después de listar dos opciones de 12.5).
            return (
                f"ℹ️ De {droga} también hay en "
                f"{', '.join(o.upper() for o in otras[:3])}; dime si te sirve otra "
                "concentración."
            )
        return ""

    async def _buscar_medicamento(self, args: dict[str, Any]) -> dict[str, Any]:
        nombre = str(args.get("nombre") or "").strip()
        # EL MODELO CUELGA MULETILLAS EN EL TÉRMINO: «nececito clorotrimazol 1 crema» se buscó
        # tal cual tres veces en el mismo turno, 3.5 s cada una, y cada variante era un cache
        # miss. Se quitan las palabras de relleno del PRINCIPIO (solo del principio: «gotas
        # del carmen» no se toca).
        # «capsula cada 12 horas», «3 meses»: es la POSOLOGÍA, no un producto. Sin esto el
        # aviso salía como «No disponibles en el catálogo: CAPSULA CADA 12 HORAS, 3 MESES»
        # (provider 36, 2026-12-19 09:32).
        if re.fullmatch(
            r"\s*(?:\d+\s*)?(?:c[aá]psulas?|tabletas?|comprimidos?|pastillas?|gotas?|sobres?|"
            r"ampollas?|unidades?|d[ií]as?|semanas?|mes(?:es)?|a[nñ]os?|horas?|veces)\s*\d*\s*",
            _normalizar_tildes(nombre.lower()),
        ):
            logger.info(
                "buscar_medicamento: '%s' es una POSOLOGÍA, no un medicamento — no se busca",
                nombre,
            )
            return {
                "ok": False,
                "error": "no_es_consulta_de_catalogo",
                "detalle": (
                    "Eso es la posología (cómo tomarlo) o el tiempo del tratamiento, no un "
                    "medicamento. No lo busques ni lo anuncies como no disponible."
                ),
            }
        # EL AGUA Y LA JERINGA QUE ACOMPAÑAN A UNA AMPOLLA NO SON MEDICAMENTOS: el troceo
        # producía «jeringa 250 mg» y el agente cotizaba seis jeringas y una semaglutida
        # prellenada de $190 cuando el cliente preguntaba por la ampolla de Becentacir
        # (provider 36, 2026-12-28 12:00). Solo se descarta si el mensaje trae otro
        # medicamento: «¿tienen jeringas de 5 ml?» a secas sigue siendo una consulta válida.
        # «GOTAS PARA NEBULIZAR» NO ES UN MEDICAMENTO: es un uso, y en el catálogo esos
        # productos se titulan «SOL. INH» / «SOL INH». Buscar «nebulizar» daba 0 y el agente
        # contestaba «⚠️ No tengo NEBULIZAR en gotas… solo tengo el equipo nebulizador»
        # teniendo dos soluciones para inhalación (provider 36, 2026-12-30 08:42).
        try:
            from app.turn import (  # noqa: PLC0415 — import local, evita el ciclo
                _es_termino_de_nebulizar,
                _TERMINO_NEBULIZAR,
            )
            if _es_termino_de_nebulizar(nombre):
                logger.info(
                    "buscar_medicamento: '%s' es una consulta de NEBULIZACIÓN → se busca '%s'",
                    nombre, _TERMINO_NEBULIZAR,
                )
                nombre = _TERMINO_NEBULIZAR
        except Exception:  # noqa: BLE001 — si el import falla, sigue el camino normal
            pass

        # «¿CUÁNTO CUESTA LA OPCIÓN 1?» SIN LISTA VIGENTE NO ES UN MEDICAMENTO: el término
        # «opcion 1» se buscaba en el catálogo, traía ACETAMINOFEN y el backstop lo metía al
        # carrito (línea de laboratorio, 2026-12-29, justo después de un reinicio).
        # también cuando el CLIENTE solo dijo «la opción 1» (el modelo, sin lista, busca
        # cualquier cosa que haya visto en la ficha: pasó con ACETAMINOFEN 650 y el backstop
        # lo metió al carrito).
        _cliente = _normalizar_tildes((getattr(self, "texto_cliente", "") or "").lower().strip())
        _cliente_es_opcion = bool(
            re.fullmatch(
                r"(?:y\s+)?(?:cuanto\s+(?:cuesta|sale|vale)\s+)?(?:la\s+|el\s+)?"
                r"(?:opcion|alternativa|numero|num)\s*\d{1,2}\??",
                _cliente,
            )
        ) and not getattr(self, "last_options", None)
        if _cliente_es_opcion or (
            re.fullmatch(
                r"(?:la\s+|el\s+)?(?:opcion|opciones|alternativa|numero|num|#)?\s*\d{1,2}\??",
                _normalizar_tildes(nombre.lower()).strip(),
            ) and re.search(r"opcion|alternativa|numero|#|\b\d{1,2}\b", nombre.lower())
        ):
            logger.info(
                "buscar_medicamento: '%s' es una referencia a una lista, no un medicamento — "
                "no se busca", nombre,
            )
            return {
                "ok": False,
                "error": "referencia_a_lista",
                "detalle": (
                    "El cliente habla de una opción de una lista que ya no está vigente. No "
                    "busques eso en el catálogo: pregúntale el nombre del medicamento que "
                    "quiere y búscalo por nombre."
                ),
            }
        from app.turn import (  # noqa: PLC0415 — import local para evitar el ciclo
            _es_solo_accesorio_de_aplicacion,
            _mensaje_trae_otro_medicamento,
        )
        if _es_solo_accesorio_de_aplicacion(nombre) and _mensaje_trae_otro_medicamento(
            getattr(self, "texto_cliente", "") or "", nombre
        ):
            logger.info(
                "buscar_medicamento: '%s' es un ACCESORIO de aplicación (agua, jeringa…) y el "
                "mensaje pide otra cosa — no se busca",
                nombre,
            )
            return {
                "ok": False,
                "error": "no_es_consulta_de_catalogo",
                "detalle": (
                    "Eso es un accesorio de aplicación (el agua, la jeringa), no el "
                    "medicamento que pide el cliente. No lo busques ni cotes jeringas: "
                    "responde por el medicamento y, si no lo tienes, ofrécele el encargo "
                    "al equipo."
                ),
            }
        if getattr(self, "es_pregunta_de_ubicacion", False):
            logger.info(
                "buscar_medicamento: '%s' — el cliente pregunta por la UBICACIÓN, no por un "
                "medicamento: no se consulta el catálogo", nombre,
            )
            return {
                "ok": False,
                "error": "no_es_consulta_de_catalogo",
                "detalle": (
                    "El cliente pregunta por la DIRECCIÓN / ubicación de la farmacia. Contesta "
                    "con la dirección y el horario que tienes en tu contexto. NO busques en el "
                    "catálogo y no ofrezcas medicamentos."
                ),
            }
        nombre = _sin_muletillas_iniciales(nombre)
        # PUNTUACIÓN PEGADA A LA PALABRA: «Buenos días. Tensiómetro? Precio x favor gracias.»
        # llegaba como «días. tensiómetro» y el guard de nombre ausente marcaba ['dias.',
        # 'gracias.'] — el cliente leía «⚠️ No tengo TENSIOMETRO» con el tensiómetro en catálogo
        # (provider 36, 2026-12-19 07:10). Solo se quita el punto tras una letra y antes de un
        # espacio o del final: «0.4 mg» queda intacto.
        nombre = re.sub(r"(?<=[^\W\d_])[.,;:!?]+(?=\s|$)", "", nombre).strip()
        # EL ENVASE Y LA CANTIDAD TAMBIÉN AQUÍ, no solo en `_limpiar_termino_medicamento`:
        # `nombre_pedido` se captura más abajo y el guard de «nombre ausente» comparaba
        # ['pastillas'] contra los títulos, marcaba el producto como inexistente y el flag
        # (pegajoso) vaciaba la lista que la búsqueda limpia SÍ había encontrado.
        # «olmesartan 40mg 1 pastillas» → OLMESARTAN 40MG X14 COMPR GENVEN descartado
        # (provider 36, 2026-12-19 13:41).
        nombre = re.sub(
            r"\b\d+\s*x?\s*(?:bl[ií]ster(?:es)?|cajas?|pastillas?|tabletas?|comprimidos?|"
            r"c[aá]psulas?|unidades?|frascos?|sobres?|ampollas?|tubos?|viales?|tiras?|"
            r"caps?|tabs?|comp(?:rimidos?)?|grageas|ovulos|óvulos)\b",
            " ",
            nombre,
            flags=re.IGNORECASE,
        )
        nombre = re.sub(
            r"\b(?:bl[ií]ster(?:es)?|cajas?|pastillas?|unidades?|frascos?|sobres?|viales?)\b",
            " ",
            nombre,
            flags=re.IGNORECASE,
        )
        nombre = re.sub(r"\s{2,}", " ", nombre).strip()
        # EL FLAG DE «NO HAY CON ESE NOMBRE» ES DE ESTA BÚSQUEDA, NO DEL TURNO.
        # Se quedaba encendido tras el primer medicamento inexistente y TODOS los siguientes
        # descartaban sus productos: en una lista de ocho, el primero que no estaba
        # (empagliflozina 10 mg, que solo hay de 25) hacía que rivaroxabán, ketorolaco,
        # omeprazol, tadalafilo y olmesartán —todos en catálogo— salieran como «no
        # disponibles» (provider 36, 2026-12-19 09:31). La memo por producto sigue en
        # `nombres_ausentes`, que va por CLAVE.
        self.no_hay_con_ese_nombre = False
        # «30 tabletas» / «caja de 30» NO es un medicamento: refina el último que se buscó.
        if nombre and _es_solo_presentacion(nombre):
            _previo = str(getattr(self, "last_term", "") or "").strip()
            if _previo and not getattr(self, "no_hay_con_ese_nombre", False):
                logger.info(
                    "buscar_medicamento: '%s' es solo la PRESENTACIÓN — se refina '%s'",
                    nombre, _previo,
                )
                nombre = f"{_previo} {nombre}".strip()
            else:
                logger.info(
                    "buscar_medicamento: '%s' es solo la PRESENTACIÓN y no hay medicamento "
                    "previo — no se busca", nombre,
                )
                return {
                    "ok": False,
                    "error": "solo_presentacion",
                    "detalle": (
                        "Ese texto es la PRESENTACIÓN (cantidad, tabletas, cajas), no un "
                        "medicamento. Pregunta qué medicamento necesita."
                    ),
                }
        # El término TAL COMO LO PIDIERON. Más abajo `nombre` se queda con el sustantivo
        # ('buscapina grageas' → 'buscapina') y con él se pierde la forma pedida, así que
        # se guarda aparte para el cache del turno y para recuperar la forma.
        nombre_pedido = nombre
        # PRESUPUESTO POR BÚSQUEDA: pasado este instante no se gastan rescates (catálogo por
        # prefijos, equivalencias, marcas, variantes con LLM). Medido: «cincha pélvica»
        # —inexistente— gastaba 27,6 s en UNA búsqueda y el turno entero 57 s.
        try:
            _presupuesto = float(os.environ.get("NEA_PRESUPUESTO_BUSQUEDA_S", "6"))
        except ValueError:
            _presupuesto = 6.0
        self.deadline_medicamento = time.monotonic() + max(2.0, _presupuesto)
        # El principio activo resuelto es de ESTA búsqueda, no del turno: si no se limpia, el
        # ácido acetilsalicílico de ASAPROL se le achacaba al acetaminofén y al citrato de
        # magnesio (provider 36, 2026-12-12 18:29).
        self.principio_activo_resuelto = []
        self.sustitucion_pa = ""
        self.aviso_variante = ""
        # Se resetean en CADA búsqueda: si no, el flag de la búsqueda anterior
        # ('calox' era un laboratorio) se arrastra al siguiente medicamento de la misma
        # receta y lo saltaría en silencio.
        self.es_laboratorio = False
        self.es_sal = False
        self.aviso_forma = ""
        self.busqueda_por_sinonimo = False
        # Se enciende cuando el cliente DESCRIBE el producto sin nombrarlo ('crema para
        # cabello rizado'): el turno lo usa para no quedarse en silencio si el modelo gasta
        # las rondas reintentando búsquedas.
        self.pide_recomendacion = False
        self.pide_recomendacion_intentos = 0
        # ── LA DOSIS SUELTA REFINA EL TÉRMINO ANTERIOR ──
        #
        # El agente preguntó «¿de cuántos mg lo necesitas?» y el cliente contestó «de 5mg»:
        # se buscaba «5mg» a secas y no aparecía nada. Si el término es SOLO dosis o forma,
        # se le pega el último término buscado (provider 36, 2026-12-12).
        if _es_solo_dosis(nombre):
            if not self.last_term:
                return {
                    "ok": False,
                    "error": "dosis_sin_medicamento",
                    "detalle": (
                        "el cliente dio SOLO una dosis y no hay medicamento previo en el hilo. "
                        "Pregúntale de qué medicamento es esa dosis; no busques la dosis sola."
                    ),
                }
            if self._dosis_es_ambigua():
                return {
                    "ok": False,
                    "error": "dosis_ambigua",
                    "detalle": (
                        "el cliente dio SOLO una dosis y en el hilo hay VARIOS medicamentos. "
                        "Pregúntale a cuál se la aplica (nómbralos). No busques la dosis sola "
                        "ni la cuelgues del último medicamento: sería un precio equivocado."
                    ),
                }
            nombre = f"{self.last_term} {nombre}".strip()
            logger.info(
                "buscar_medicamento: término solo-dosis '%s' → refino con last_term → '%s'",
                nombre_pedido, nombre,
            )
        # Se enciende si la respuesta salió del PRINCIPIO ACTIVO de una marca
        # ('depomedrol' → 'metilprednisolona'): ese cambio de término es legítimo y el
        # guard de "otro fármaco" no debe dispararse.
        self.busqueda_por_principio = False
        if not nombre:
            return {"ok": False, "error": "nombre_vacio", "detalle": "indica qué medicamento buscas"}
        # F15 — AUTORIZACIÓN CENTRAL: ninguna búsqueda ocurre sin que la comprensión la
        # autorice (o el backstop ya lo haya hecho). Cierra el agujero del modelo que
        # llama la herramienta por su cuenta con un término de conversación.
        _negado = await self._autorizar_busqueda(nombre)
        if _negado is not None:
            return _negado
        # Comprender → inferir el medicamento → buscar: si la capa autorizó e
        # infirió un término más limpio (extrajo el fármaco de una frase), se busca
        # con ÉL en vez de con la frase cruda del backstop/modelo.
        _nombre_escrito = nombre
        _inferido = self._termino_inferido_si_mejora(nombre)
        if _inferido:
            logger.info(
                "buscar_medicamento: uso el término inferido por la comprensión '%s' (en vez de '%s')",
                _inferido, nombre,
            )
            nombre = _inferido
            args = {**args, "nombre": _inferido}
        # EL REGISTRO OFICIAL MANDA SOBRE LA INFERENCIA DEL MODELO.
        #
        # «tienen Neblum de 50 mg»: la capa de comprensión dedujo «Neblum es marca de
        # nebivolol» y buscó NEBIVOLOL. Es falso —NEBLUM es sacubitrilo/valsartán— y el guard
        # de «otro fármaco» terminó borrando la lista: el cliente recibió «no tengo NEBLUM»
        # sin que nadie mirara el registro (provider 36, 2026-12-21 14:55).
        #
        # Si el término que ESCRIBIÓ el cliente resuelve principio activo en `medicamentos_inhrr`,
        # se busca por ESE y no por lo que adivinó el modelo.
        # EL TÉRMINO QUE BUSCA EL MODELO TIENE QUE SER EL QUE ESCRIBIÓ EL CLIENTE.
        #
        # El modelo llama la herramienta por su cuenta con «nebivolol» cuando el cliente
        # escribió «Neblum» (dos corridas seguidas de la misma consulta: una acertó y otra
        # cotizó nebivolol). Aquí no hay inferencia de la capa que corregir: el término
        # simplemente no comparte NI UNA palabra con el mensaje del cliente, y el registro
        # sí sabe qué es «Neblum». Se busca por el principio activo oficial.
        _texto_cli = str(getattr(self, "texto_cliente", "") or "")
        if (
            self._provider_id
            and _texto_cli
            and not getattr(self, "principio_activo_resuelto", None)
        ):
            _palabras_cli = {
                w
                for w in _normalizar_tildes(_texto_cli.lower()).split()
                if len(w) >= 4 and not re.search(r"\d", w)
            }
            _palabras_buscadas = {
                w
                for w in _normalizar_tildes(nombre.lower()).split()
                if len(w) >= 4 and not re.search(r"\d", w)
            }
            if _palabras_cli and _palabras_buscadas and not (_palabras_cli & _palabras_buscadas):
                try:
                    _eq_cli = await self._ctx.crm.get_equivalente(
                        self._provider_id, _texto_cli[:120]
                    )
                except Exception:  # noqa: BLE001
                    _eq_cli = {}
                _pa_cli = [
                    str(x) for x in (_eq_cli.get("principioActivo") or []) if str(x).strip()
                ]
                if _pa_cli:
                    _por_pa_cli = " ".join(_pa_cli)
                    logger.info(
                        "buscar_medicamento: el modelo buscó '%s', que no es nada de lo que "
                        "escribió el cliente (%s) — se busca por el principio activo del "
                        "registro: %s", nombre, _texto_cli[:60], _por_pa_cli,
                    )
                    nombre = _por_pa_cli
                    args = {**args, "nombre": _por_pa_cli}
                    self.principio_activo_resuelto = _pa_cli
        if _inferido and _inferido != _nombre_escrito and self._provider_id:
            try:
                _eq_inf = await self._ctx.crm.get_equivalente(
                    self._provider_id, _nombre_escrito
                )
            except Exception:  # noqa: BLE001 — nunca romper la búsqueda por esto
                _eq_inf = {}
            _pa_oficial = [
                str(x) for x in (_eq_inf.get("principioActivo") or []) if str(x).strip()
            ]
            if _pa_oficial:
                _inferido_norm = _normalizar_tildes(_inferido.lower())
                if not any(
                    _normalizar_tildes(p) in _inferido_norm for p in _pa_oficial
                ):
                    _por_pa = " ".join(_pa_oficial)
                    logger.info(
                        "buscar_medicamento: la inferencia '%s' NO es el principio activo del "
                        "registro (%s) — se busca por el oficial", _inferido, _pa_oficial,
                    )
                    nombre = _por_pa
                    args = {**args, "nombre": _por_pa}
                    self.principio_activo_resuelto = _pa_oficial
        # Guarda anti-saludo: si el LLM llamó buscar_medicamento con un término
        # que es SOLO saludos/cortesía ("saludos", "buen día"), NO es una
        # consulta de medicamento. Devolver una lista de productos aquí sería
        # un error grave (el cliente saludó y le respondemos con 19 productos).
        # Se devuelve un resultado que le dice al LLM que responda con un
        # saludo, sin tocar el catálogo.
        # ¿EL TÉRMINO ES UNA PREGUNTA DE PRECIO, NO UN MEDICAMENTO?
        # Caso real (provider 19, 2026-10-27): "Buenas tardes tiene disponible crema dental
        # sensodyne y que costo porf" → el LLM buscó 'costo porf' y el matcher difuso lo
        # apoyó en 'POR': AMPICILINA "POR 1 AMPOLLA" y ANTILAX "POR 10 TABLETAS" aparecieron
        # como si fueran lo que el cliente pidió. `_limpiar_termino_medicamento` ya sabe que
        # 'costo' y 'porf' son palabras funcionales; si al limpiarlo no queda NADA, no hay
        # medicamento que buscar. No se marca `med_not_found` (no es un "no disponible": el
        # cliente no nombró ningún fármaco).
        _termino_limpio = _limpiar_termino_medicamento(nombre)
        if _termino_limpio.strip() and _es_solo_sal(_termino_limpio):
            logger.info(
                "buscar_medicamento: '%s' es la SAL del principio activo, no un medicamento "
                "— no busco en catálogo", nombre,
            )
            self.es_sal = True
            self.med_not_found = False
            return {
                "ok": False,
                "error": "solo_sal",
                "detalle": (
                    "Ese término es la SAL del principio activo (clorhidrato, maleato, "
                    "fosfato…), no un medicamento: decenas de fármacos distintos la "
                    "comparten. NO busques en el catálogo y NO muestres productos. Pide al "
                    "cliente el NOMBRE del medicamento que aparece en la caja (el que va "
                    "antes de 'clorhidrato'), o el que le recetaron."
                ),
            }
        if not _termino_limpio.strip():
            logger.info(
                "buscar_medicamento: '%s' son solo palabras funcionales (precio/cortesía) — "
                "no busco en catálogo",
                nombre,
            )
            return {
                "ok": False,
                "error": "sin_medicamento",
                "detalle": (
                    "El mensaje no nombra ningún medicamento: es una pregunta de precio o "
                    "cortesía. NO busques en el catálogo y NO inventes productos: si el "
                    "cliente ya recibió una lista de opciones, responde con el precio de lo "
                    "que acabas de listar."
                ),
            }
        if _es_solo_saludo(nombre):
            logger.info(
                "buscar_medicamento: término '%s' es solo saludo — no busco en catálogo",
                nombre,
            )
            return {
                "ok": False,
                "error": "solo_saludo",
                "detalle": (
                    "El cliente solo saludó (no pidió ningún medicamento). "
                    "Responde con un saludo cálido y pregunta qué medicamento "
                    "necesita. NO muestres lista de productos."
                ),
            }
        # Quitar saludos/cortesía que el LLM dejó pegados al medicamento
        # ('epa panadol' → 'panadol'). Sin esto, 'epa' matchea con 'EPAX'
        # en el catálogo y devuelve el producto equivocado.
        # La coma decimal se convierte ANTES de quitar saludos: '2,5 mg' es 2.5, no una
        # lista de dos cosas (ver `_coma_decimal` en app/turn.py).
        from app.turn import _coma_decimal  # import local: tools no puede depender de turn
        nombre = _coma_decimal(nombre)
        nombre_limpio = _quitar_saludos(nombre)
        if nombre_limpio and nombre_limpio != nombre.lower():
            logger.info(
                "buscar_medicamento: término '%s' → limpio '%s' (quité saludos)",
                nombre, nombre_limpio,
            )
            nombre = nombre_limpio
        # Limpiar TODAS las palabras funcionales/relleno en cualquier posición
        # ('genérico del daflon económico' → 'daflon'). Si el LLM llamó la
        # búsqueda con una frase que tras limpiar NO deja ningún sustantivo
        # plausible, es ruido (CAJAS OPCION ECONOMICA, ...) — NO consultar el
        # catálogo, que devolvería basura irrelevante.
        nombre_sustantivo = _limpiar_termino_medicamento(nombre)
        # MULETILLAS DEL HABLA: si TODOS los tokens del término son cortesía/coletilla, el
        # LLM lo extrajo de una nota de voz y NO es un medicamento. Caso real (conv 2834):
        # "Buenos días mi amor... verdad?" produjo los términos 'amor' y 'verdad', se
        # consultaron y el cliente recibió "No disponibles: DÍAS AMOR, VERDAD".
        #
        # Va ANTES del guard de sustantivo porque ese los deja pasar: 'amor' y 'verdad'
        # tienen 5-6 letras y no son funcionales, así que parecen plausibles sueltos.
        if _es_solo_muletilla_habla(nombre):
            logger.info(
                "buscar_medicamento: '%s' es solo muletilla del habla — no busco "
                "en catálogo (extraída de una nota de voz)",
                nombre,
            )
            return {
                "ok": False,
                "error": "no_medicamento",
                "detalle": (
                    "Ese texto es parte de la CONVERSACIÓN del cliente (un saludo o una "
                    "coletilla del habla), NO un medicamento. NO lo presentes como un "
                    "producto que no está en el catálogo. Responde a lo que el cliente "
                    "realmente pide: si preguntó por un producto, búscalo con su NOMBRE; "
                    "si solo saludó, saluda y pregunta qué medicamento necesita. "
                    "NUNCA muestres lista de productos."
                ),
            }
        # CATEGORÍA TERAPÉUTICA SOLA ("anticonceptivas", "antibióticos"): no es un producto.
        # El cliente necesita que le PREGUNTEN cuál, no que le digan que no está.
        _palabras_cat = [
            _normalizar_tildes(w.strip(" -.,;:()[]").lower())
            for w in (nombre or "").split()
            if w.strip(" -.,;:()[]")
        ]
        if (
            _palabras_cat
            and any(
                w in _CATEGORIAS_TERAPEUTICAS or w in _ENFERMEDADES
                for w in _palabras_cat
            )
            and all(
                len(w) < 3
                or w in _CATEGORIAS_TERAPEUTICAS
                or w in _VIAS_ADMINISTRACION
                or w in _ENFERMEDADES
                or w in _PALABRAS_FUNCIONALES
                for w in _palabras_cat
            )
        ):
            logger.info(
                "buscar_medicamento: '%s' es una CATEGORÍA, no un producto — pregunto cuál",
                nombre,
            )
            return {
                "ok": False,
                "error": "solo_categoria",
                "detalle": (
                    f"El cliente pidió una CATEGORÍA ('{nombre}'), no un producto concreto. "
                    "NO digas que no lo tienes ni que no está en el catálogo: no has buscado "
                    "nada. Pregúntale con naturalidad qué marca o nombre exacto necesita "
                    "(una sola pregunta, corta) y ofrécele ayuda para encontrarlo. "
                    "NUNCA muestres listas de productos."
                ),
            }
        # DESCRIPCIÓN SIN NOMBRE ("una crema para cabello rizado", "para adultos"): el
        # cliente pide una recomendación, no un artículo concreto. Listar es garantía de
        # basura (pañales, cintas, rociadores). Se pregunta qué busca exactamente.
        _palabras_atr = [
            _normalizar_tildes(w.strip(" -.,;:()[]").lower())
            for w in (nombre or "").split()
            if w.strip(" -.,;:()[]")
        ]
        # La señal puede ser un ATRIBUTO ('cabello', 'adultos'), una ENFERMEDAD ('hongos') o
        # una CATEGORÍA ('antibiótico'): en los tres casos describe, no nombra.
        if _palabras_atr and any(
            w in _ATRIBUTOS_NO_PRODUCTO
            or w in _ENFERMEDADES
            or w in _CATEGORIAS_TERAPEUTICAS
            for w in _palabras_atr
        ) and all(
            # Los artículos y preposiciones de 1-2 letras ('el', 'la', 'de', 'y') no
            # cuentan: 'gel para el pelo' fallaba justo por 'el'.
            len(w) < 3
            or w in _ATRIBUTOS_NO_PRODUCTO
            or w in _CATEGORIAS_TERAPEUTICAS
            or w in _VIAS_ADMINISTRACION
            or w in _ENFERMEDADES
            or w in _PALABRAS_FUNCIONALES
            or w in _FORMA_CANONICA
            for w in _palabras_atr
        ):
            self.pide_recomendacion = True
            self.pide_recomendacion_intentos += 1
            logger.info(
                "buscar_medicamento: '%s' describe el producto pero no lo nombra — pregunto "
                "(intento %d)", nombre, self.pide_recomendacion_intentos,
            )
            if self.pide_recomendacion_intentos >= 2:
                # Ya intentó variantes: responder AHORA.
                return {
                    "ok": False,
                    "error": "pide_recomendacion",
                    "detalle": (
                        "YA intentaste buscar esto más de una vez y no hay nada que buscar: el "
                        "cliente NO ha nombrado ningún producto. NO vuelvas a llamar a "
                        "buscar_medicamento en este turno. RESPONDE AHORA al cliente con UNA "
                        "pregunta corta pidiéndole el producto o la marca que busca."
                    ),
                }
            return {
                "ok": False,
                "error": "pide_recomendacion",
                "detalle": (
                    f"El cliente describe PARA QUÉ o PARA QUIÉN quiere el producto "
                    f"('{nombre}'), pero NO nombra ninguno. NO has buscado nada y NO "
                    "puedes listar productos: en el catálogo esas palabras están en cientos "
                    "de artículos que no tienen nada que ver. Pregúntale, en UNA línea y con "
                    "naturalidad, qué producto o marca busca (por ejemplo: ¿champú, crema de "
                    "peinar, tratamiento?), y ofrécele ayuda para encontrarlo."
                ),
            }
        if not _termino_es_medicamento_plausible(nombre) and not nombre_sustantivo:
            logger.info(
                "buscar_medicamento: término '%s' sin sustantivo de fármaco — no busco en catálogo",
                nombre,
            )
            return {
                "ok": False,
                "error": "no_medicamento",
                "detalle": (
                    "El cliente NO está pidiendo un medicamento: pide otra cosa "
                    "(un comparador de precios, un reclamo, un saludo, una "
                    "pregunta general, etc.). NO digas que buscaste un "
                    "medicamento ni que 'no encontraste nada' — eso confunde. "
                    "Responde a lo que el cliente realmente pide: si pide un "
                    "comparador de precios, aclara que solo consultas el precio "
                    "de medicamentos específicos y pregúntale cuál quiere; si "
                    "es un reclamo, escúchalo y escala a un humano; si es un "
                    "saludo, saluda y pregunta qué medicamento necesita. "
                    "NUNCA muestres lista de productos."
                ),
            }
        # GUARD DE ENTRADA: un término SIN NINGÚN token con cuerpo de fármaco no
        # puede ser una consulta de medicamento, por larga que sea la frase. El
        # catálogo es difuso y devuelve productos con los que comparte una letra
        # ('hasta' → PASTA PRIMOR, 'todo' → DESODORANTE DOVE), así que buscar con
        # relleno no es inocuo: el agente le muestra al cliente esos productos.
        # Casos reales: "No gracias no las voy a comprar y disculpe" (despedida
        # respondida con chocolates), "gracias por todo", "hasta luego".
        # Se comprueba ANTES de consultar: `filtrar_relevantes` protege la
        # salida, pero no vale la pena ni hacer la llamada.
        # GUARD DE PRESENTACIÓN: "soy víctor" / "me llamo Ana" no es una consulta de
        # medicamento aunque el nombre tenga "cuerpo de fármaco" (6 letras, sin ser
        # relleno). Sin esto el catálogo difuso busca el nombre de la PERSONA.
        # Caso real (conv 2720, 2026-10): el cliente escribió "Soy víctor" y el agente
        # respondió "No te tengo información sobre 'Víctor' en el catálogo".
        if parece_presentacion_personal(nombre):
            logger.info(
                "buscar_medicamento: '%s' es una PRESENTACIÓN de la persona — no busco",
                nombre,
            )
            return {
                "ok": False,
                "error": "presentacion_personal",
                "detalle": (
                    "El cliente se está PRESENTANDO (dijo su nombre), no pidiendo un "
                    "medicamento. NO busques su nombre en el catálogo y NUNCA digas que "
                    "no lo tienes: sería tratarlo como un producto. Salúdalo por su "
                    "nombre con calidez y pregúntale en qué puedes ayudarlo."
                ),
            }
        if not hay_senal_de_farmaco(nombre):
            logger.info(
                "buscar_medicamento: término '%s' sin señal de fármaco — no busco en catálogo",
                nombre,
            )
            return {
                "ok": False,
                "error": "no_medicamento",
                "detalle": (
                    "El cliente NO está pidiendo un medicamento: es cortesía, un "
                    "cierre o una despedida. Responde con naturalidad y brevedad "
                    "(agradece y despídete si corresponde), deja la puerta abierta "
                    "a que vuelva cuando necesite algo y NO muestres listas de "
                    "productos ni digas que 'no encontraste' nada."
                ),
            }
        # Limpio quedó un solo fármaco: usarlo como término (evita basura).
        if nombre_sustantivo and nombre_sustantivo != nombre.lower():
            logger.info(
                "buscar_medicamento: término '%s' → sustantivo '%s'",
                nombre, nombre_sustantivo,
            )
            nombre = nombre_sustantivo
        if not self._provider_id:
            return {
                "ok": False,
                "error": "sin_provider",
                "detalle": "no hay catálogo configurado; di que consultarás o haz handoff",
            }
        # El cliente inició una CONSULTA nueva de medicamento. El carrito SOLO se
        # reinicia si el pedido anterior ya se CERRÓ formalmente (LISTO /
        # finalizar_pedido). El flag `cart_summary_shown` NO sirve para esto:
        # se activa cada vez que se muestra el Resumen del Pedido, incluido el
        # flujo normal ("¿Deseas buscar otro medicamento?" → "no" → resumen →
        # "quiero atamel"), y ahí el cliente está AMPLIANDO el pedido, no
        # cerrándolo. Usarlo borraba el pedido recién armado (bug 29/09:
        # resumen de 10 productos → "si atamel" → resumen final con 1 solo).
        # `cart_closed` se activa únicamente en finalizar_pedido.
        if self._conv.cart_closed:
            logger.info(
                "buscar_medicamento: pedido previo cerrado — carrito nuevo para '%s'",
                nombre,
            )
            await self._ctx.store.cart_clear(self._conv.id)
            await self._ctx.store.update_conversation(
                self._conv.id, cart_closed=False
            )
        self.consulted_catalog = True
        # F14.4 — ALIAS de escritura: si el término es una grafía CONOCIDA de un
        # medicamento, se reescribe a la canónica ANTES de consultar y se apaga
        # la tolerancia a typos de esa búsqueda. Una grafía conocida no necesita
        # que el matcher adivine, y el fuzzy de 2 ediciones es justo lo que hacía
        # saltar de categoría terapéutica ('vivacina' → VITAMINA K y C).
        nombre_original = nombre
        # El PROPÓSITO («para hacer crecer el cabello») no es parte del nombre del producto.
        nombre, _proposito = _sin_proposito(nombre)
        # NO se borra el propósito que ya fijó el adaptador: aquí el término puede llegar
        # sin el «para …» y `_sin_proposito` devolvería "".
        if _proposito:
            self.proposito_pedido = _proposito
            logger.info(
                "buscar_medicamento: '%s' — el propósito «%s» no se busca en el catálogo",
                nombre_original, _proposito,
            )
        nombre_alias, es_alias = _reescribir_alias(nombre)
        if es_alias:
            logger.info(
                "buscar_medicamento: alias '%s' → '%s' (sin fuzzy en esta búsqueda)",
                nombre, nombre_alias,
            )
            # Se recuerda el par para que el aviso diga «No tengo MIONIT. Lo tengo como
            # MIOVIT:» en vez de «No tengo MIONIT. De MIONIT tengo:» (se contradecía).
            self.alias_usado = (
                (nombre_original or "").strip().upper(),
                (nombre_alias or "").strip().upper(),
            )
            nombre = nombre_alias
        # Normalizar tildes: el catálogo guarda 'potasico' sin tilde; si el
        # cliente escribe 'potásico', el motor no matchea (AND sobre tokens).
        nombre = _normalizar_tildes(nombre)
        # VOCABULARIO: "tapabocas" → "mascarilla". El aviso se antepone al texto final
        # (mismo canal que el aviso de forma), para que el cliente vea que se le
        # entendió y no que el agente cambió de tema.
        _nombre_sin, _aviso_sin = _con_sinonimo_conocido(nombre)
        if _aviso_sin and _nombre_sin != nombre:
            logger.info(
                "buscar_medicamento: '%s' es un sinónimo conocido — busco '%s'",
                nombre, _nombre_sin,
            )
            nombre = _nombre_sin
            self.aviso_forma = _aviso_sin
            self.aviso_sinonimo = _aviso_sin
            self.busqueda_por_sinonimo = True
            self.sinonimos_usados[_normalizar_tildes(nombre.lower()).strip()] = _nombre_sin
        # EL CATÁLOGO TITULA EN SINGULAR: «Macrogoteros» devolvía 2 productos que los filtros
        # de relevancia descartaban y el agente contestaba que no tenía un macrogotero que SÍ
        # está. Se singulariza SOLO la consulta, DESPUÉS del veto de autorización (si se
        # cambiara `nombre` antes, el veredicto del backstop —que va por término— no casa).
        _q = _singularizar_termino(nombre)
        # TAMBIÉN FUERA LA FORMA INICIAL Y LA VÍA: «Ampolla d ranitidina endovenosa» no
        # encuentra RANITIDINA 50MG/2ML AMP — el catálogo titula con el fármaco, no con el
        # envase ni la vía (provider 36, 2026-12-17 12:14).
        _sin_forma = _termino_sin_forma(_q) or _q
        _palabras_q = [
            w for w in _sin_forma.split()
            if len(w) > 1 and _normalizar_tildes(w.lower()) not in _VIAS_ADMINISTRACION
        ]
        _limpia = " ".join(_palabras_q).strip()
        if _limpia and len(_limpia) >= 4 and _limpia != _q:
            _q = _limpia
        if _q != nombre:
            logger.info("buscar_medicamento: consulta limpia '%s' → '%s'", nombre, _q)
        data = await self._productos_primera_consulta(_q)
        self.last_term = nombre
        # Formas de pago del tenant (markdown `paymenType` de providers/{id}).
        # El CRM las devuelve en el mismo response; se cachean en el runtime para
        # el resumen del pedido.
        if data.get("paymenType"):
            self.paymen_type = str(data.get("paymenType"))
        if data.get("hours"):
            self.provider_hours = str(data.get("hours"))
        products = data.get("products") or []
        # FILTRO DE RELEVANCIA: el motor del CRM es difuso por diseño (Levenshtein
        # ≤1 y prefijos) porque los typos del cliente DEBEN funcionar
        # ('diclofencao' → DICLOFENAC). El precio de eso es que un término
        # conversacional devuelve productos con los que comparte una letra:
        # medido contra el catálogo real, 'hasta' → PASTA PRIMOR, 'tarda delivery'
        # → VENDA ELASTICA, 'muchas todo muy' → DESODORANTE DOVE. El agente le
        # mostraba esos productos al cliente como respuesta a una despedida.
        # Se descarta lo que no comparte señal real con el término, SIN tocar el
        # resultado cuando el filtro lo vaciaría (ver filtrar_relevantes).
        antes = len(products)
        products = filtrar_relevantes(nombre, products, permitir_typo=not es_alias)
        if len(products) != antes:
            logger.info(
                "buscar_medicamento: '%s' — %d/%d productos descartados por relevancia",
                nombre, antes - len(products), antes,
            )

        # EL ACCESORIO NO ES EL MEDICAMENTO. «insulina 70/30» traía JERINGA 1ML INSULINA
        # como opción 1 de la lista (provider 36, 2026-12-31 12:24): la jeringa lleva la
        # palabra «insulina» en el título y el catálogo es difuso por diseño.
        products = _quitar_accesorios_no_pedidos(products, nombre)

        # ¿EL TÉRMINO ES UN LABORATORIO Y NO UN MEDICAMENTO? (ver el docstring)
        # Va ANTES de cualquier recuperación: no hay nada que recuperar, el cliente no
        # nombró un fármaco. Sin esto, 'calox' devolvía 21 productos de esa marca como
        # respuesta a la foto de una FEXOFENADINA.
        if products and _es_nombre_de_laboratorio(nombre, products):
            # SI EL LABORATORIO ES EL DE LO QUE YA SE MOSTRÓ, SE CONFIRMA.
            #
            # El cliente leyó «PREDNISONA 50MG X10 TAB VO CALOX» y contestó «Calox»: está
            # confirmando la marca, no pidiendo otra cosa. Negar («No tengo CALOX») es
            # incoherente con lo que acaba de ver (provider 36, 2026-12-16 11:43).
            _lab = _normalizar_tildes(nombre.lower())
            _previos = [
                p for p in (getattr(self, "last_products", None) or [])
                if _lab
                and (
                    _lab in _normalizar_tildes(str(p.get("producto") or p.get("nombre") or "").lower())
                    or _lab in _normalizar_tildes(str(p.get("laboratorio") or "").lower())
                )
            ]
            if _previos:
                logger.info(
                    "buscar_medicamento: '%s' es el laboratorio de lo ya mostrado — se confirma",
                    nombre,
                )
                self.es_laboratorio = True
                self.med_not_found = False
                self.last_products = _previos
                self.last_options = sorted(
                    _previos,
                    key=lambda p: (p.get("precio") if isinstance(p.get("precio"), (int, float)) else 0),
                )
                return {
                    "ok": True,
                    "products": _previos,
                    "provider": data.get("provider"),
                    "match": "laboratorio_confirmado",
                    "instrucciones": (
                        f"'{nombre}' es el LABORATORIO del producto que ya le mostraste, no otro "
                        "medicamento. Confírmalo en una línea («sí, es de "
                        f"{nombre.strip().title()}, la que te mostré») y NO busques ni ofrezcas "
                        "más productos de esa marca."
                    ),
                }
            logger.info(
                "buscar_medicamento: '%s' es un LABORATORIO (no un medicamento) — "
                "descarto los %d productos de esa marca", nombre, len(products),
            )
            self.es_laboratorio = True
            # `med_not_found` NO se marca: no es un "no disponible" (el cliente no nombró
            # ningún fármaco) y marcarlo dispara el handoff determinista.
            self.med_not_found = False
            # NO SE VACÍAN LAS OPCIONES DEL TURNO. Si antes, en este mismo turno, ya se mostraron
            # productos («tamsulosina 0,4 … (blue medical)» → 8 tamsulosinas), la búsqueda del
            # laboratorio no aporta nada y vaciarlas dejaba el turno SIN opciones: «los otros
            # precios» no tenía qué re-mostrar (provider 36, 2026-12-24 07:48).
            if not getattr(self, "last_products", None):
                self.last_products = []
                self.last_options = []
            # RETURN INMEDIATO: sin esto, la cascada de "sin resultados" que viene después
            # intenta variantes por typo y RESUCITA el catálogo de la marca. Medido:
            #   'calox' es un LABORATORIO — descarto los 20 productos de esa marca
            #   'calox' sin resultados — encontrado con la variante 'salox' (20 productos)
            return {
                "ok": False,
                "error": "solo_laboratorio",
                "detalle": (
                    "Ese término es el LABORATORIO que aparece en la caja, no el medicamento: "
                    "esa marca fabrica decenas de fármacos distintos. NO busques en el catálogo "
                    "y NO muestres productos de esa marca. Pide al cliente el NOMBRE del "
                    "medicamento que va antes de la marca."
                ),
            }

        # EL FÁRMACO QUE EL CLIENTE NOMBRÓ NO ESTÁ EN LA LISTA (pero la lista NO está
        # vacía, así que ninguno de los caminos de abajo se activaría).
        #
        # Caso real (conv 2109, provider 19, 2026-10-16): 'acido acetalicio' (typo de
        # ácido acetilsalicílico) devolvía 20 productos que solo comparten 'ácido'
        # (ACIDO FOLICO, ACIDO ASCORBICO, ACIDO TRANEXAMICO...). Ninguno es lo que el
        # cliente pidió. Se intenta la MISMA corrección por catálogo que ya existe para
        # los typos largos, pero disparada por «el fármaco nombrado no está» en vez de
        # por «la lista está vacía». NUNCA se inventa el término: el token corregido
        # tiene que EXISTIR en el catálogo.
        if products:
            nucleo = _nucleo_ausente(nombre, products)
            token_ok = None
            if nucleo and self._dentro_del_presupuesto():
                tokens_cat = await _tokens_catalogo_por_prefijos(
                    self._ctx.crm, self._provider_id, nucleo, self.deadline_medicamento
                )
                token_ok, ratio_t, margen_t = _mejor_token_catalogo(nucleo, tokens_cat)
                if (
                    token_ok
                    and token_ok != nucleo
                    and ratio_t >= _UMBRAL_TYPO_CATALOGO
                    and margen_t > 0.0
                    and _correccion_por_largo_plausible(nucleo, token_ok)
                    # F14: además de parecerse (ratio de catálogo), tiene que ser un
                    # TYPO CREÍBLE del mismo fármaco. Sin esto, 'vivacina' se
                    # "corregía" a 'vitamina' y el cliente recibía vitaminas.
                    and correccion_creible(nucleo, token_ok)
                ):
                    prefijo = " ".join(nombre.strip().split()[:-1])
                    term_corregido = (
                        f"{prefijo} {token_ok}".strip() if prefijo else token_ok
                    )
                    data_c = await self._ctx.crm.get_products(
                        self._provider_id, q=term_corregido, limit=20
                    )
                    candidatos_c = _dedupe_por_nombre(data_c.get("products") or [])
                    corregidos = filtrar_relevantes(term_corregido, candidatos_c)
                    if corregidos:
                        logger.info(
                            "buscar_medicamento: '%s' — el fármaco '%s' no está en los "
                            "%d resultados; recuperado por catálogo: '%s' "
                            "(ratio %.3f, margen %.3f)",
                            nombre, nucleo, len(products), term_corregido,
                            ratio_t, margen_t,
                        )
                        self.corregido_desde = nombre
                        self.corregido_a = term_corregido
                        self.last_term = term_corregido
                        data = data_c
                        products = corregidos

                # SI EL FÁRMACO SIGUE SIN APARECER, BUSCAR SOLO CON EL NÚCLEO.
                #
                # Corregir el typo no basta cuando el cliente usa un SINÓNIMO que el
                # catálogo escribe de otra forma: la frase corregida puede volver a caer
                # al OR por una palabra genérica. Hay que soltar el resto del término y
                # pedir el fármaco a secas.
                #
                # Caso real (conv 3132, provider 05, 2026-10-19):
                #     cliente: "Ácido hialuronico 25mg/ 2,5ml"
                #     'acido hialuronico'  -> corregido a 'acido hialuronato' -> 20 ACIDO
                #       FOLICO / ASCORBICO / BORICO (el AND falla y el OR se apoya en
                #       'acido'); TOPTEAR NO aparecía.
                #     'hialuronico' o 'hialuronato' SOLOS -> 1 producto:
                #       TOPTEAR 4 MG / 10 ML (HIALURONATO DE SODIO)   <- el que pedía
                # El catálogo lo tenía todo el tiempo; lo escondía la palabra 'acido'.
                if _nucleo_ausente(self.corregido_a or nombre, products):
                    nucle_buscar = token_ok or nucleo
                    # SOLO si el núcleo sigue siendo EL MISMO FÁRMACO. Una corrección
                    # «parecida» de OTRA marca no sirve: 'hialuronico'→'hialuronato'
                    # puntúa 0.95 (es el mismo principio activo, y en el catálogo está
                    # TOPTEAR), pero 'sensodyne'→'sensitive' puntúa 0.78 y lo único que
                    # consigue es tapar el aviso de que SENSODYNE no está, cambiándolo por
                    # una pasta de otra marca. Se exige variante de escritura.
                    # SOLO CUANDO EL NÚCLEO ERA UN TYPO. Si la palabra ausente EXISTE tal
                    # cual en el catálogo, buscar solo por ella no corrige nada: CAMBIA DE
                    # TEMA. Caso real (provider 32, 2026-10-27): "tiras reactivas para el
                    # glucómetro" → 3 tiras encontradas, el núcleo 'glucometro' no estaba en
                    # ellas, y el agente buscaba SOLO por 'glucometro' → el cliente preguntó
                    # por tiras y recibió glucómetros.
                    if nucle_buscar != nucleo and ratio_t >= _UMBRAL_NUCLEO_MISMO_FARMACO:
                        if not correccion_creible(nucleo, nucle_buscar):
                            # F14 (hallazgo de la simulación de conversaciones):
                            # la similitud de catálogo NO basta. 'vivacina' puntúa
                            # alto contra 'vitamina' y el cliente que pedía otra cosa
                            # recibía VITAMINA C/K/E con un «Asumí que buscas
                            # VITAMINA»; el filtro de relevancia no lo veía porque
                            # comparaba el término YA corregido. Se exige la regla C2
                            # (mismo fármaco: prefijo 3+ o desplazamiento de una letra).
                            logger.info(
                                "buscar_medicamento: '%s' — la corrección '%s' (ratio %.3f) "
                                "NO es un typo creíble: no cruzo de categoría",
                                nombre, nucle_buscar, ratio_t,
                            )
                        else:
                            data_n = await self._ctx.crm.get_products(
                                self._provider_id, q=nucle_buscar, limit=20
                            )
                            cand_n = _dedupe_por_nombre(data_n.get("products") or [])
                            solo_nucleo = filtrar_relevantes(nucle_buscar, cand_n)
                            # Tiene que aparecer DE VERDAD en algún nombre: si no, no mejora.
                            _nu = _normalizar_tildes(nucle_buscar.lower())
                            if solo_nucleo and any(
                                _nu in _normalizar_tildes(
                                    str(p.get("nombre") or p.get("producto") or "").lower()
                                )
                                for p in solo_nucleo
                            ):
                                logger.info(
                                    "buscar_medicamento: '%s' — '%s' sigue sin estar en los %d "
                                    "resultados; busco SOLO por el núcleo '%s' (%d productos)",
                                    nombre, nucleo, len(products), nucle_buscar, len(solo_nucleo),
                                )
                                products = solo_nucleo
                                data = data_n
                                self.last_term = nucle_buscar
                                if not self.corregido_a:
                                    self.corregido_desde = nombre
                                    self.corregido_a = nucle_buscar

        # Dedupe por nombre de producto: el catálogo de Firebase repite el MISMO
        # ítem (mismo nombre) con distintos productId/precio (una entrada por
        # farmacia/precio). Quedarse con el de MENOR precio evita listas de 20
        # con 14 duplicados idénticos.
        products = _dedupe_por_nombre(products)
        # Y una sola vez por (fármaco, dosis, cantidad): la misma presentación de cinco
        # laboratorios distintos es UN renglón (el más barato). Pedido del usuario,
        # 2026-10-30: "filtrar de todas las opciones con el mismo nombre y mismo mg, la marca".
        _antes = len(products)
        products = _dedupe_por_presentacion(products)
        if len(products) != _antes:
            logger.info(
                "buscar_medicamento: %d presentaciones repetidas por laboratorio descartadas "
                "(%d → %d)", _antes - len(products), _antes, len(products),
            )
        # FAIL-SAFE del alias (F14.4): si la grafía canónica no dio NADA en este
        # catálogo, se reintenta con la grafía ORIGINAL del cliente y tolerancia
        # a typos. Un alias solo puede ayudar: nunca puede esconder un resultado
        # (p. ej. el catálogo tiene MACRODANTINA y no NITROFURANTOINA).
        if not products and es_alias and nombre_original:
            logger.info(
                "buscar_medicamento: alias '%s' sin resultados — reintento con la "
                "grafía original", nombre,
            )
            data_orig = await self._ctx.crm.get_products(
                self._provider_id, q=_normalizar_tildes(nombre_original), limit=20
            )
            candidatos_orig = _dedupe_por_nombre(data_orig.get("products") or [])
            products = filtrar_relevantes(
                _normalizar_tildes(nombre_original), candidatos_orig
            )
            if products:
                nombre = _normalizar_tildes(nombre_original)
                self.last_term = nombre
                es_alias = False

        # ── RESCATE POR PRINCIPIO ACTIVO, TEMPRANO ──────────────────────────────────────
        #
        # Va ANTES de los reintentos caros. Antes estaba al final de la cadena y cuando
        # llegaba ya no quedaba presupuesto: el registro oficial NUNCA se consultaba y el
        # log decía «sin rescates (consulta de varios medicamentos)» con una sola marca en
        # el mensaje («Muy buenas dias, tienen Neblum de 50 mg», provider 36, 2026-12-21).
        #
        # Es UNA llamada barata: si lo que escribió el cliente es una MARCA, el registro
        # dice de qué principio activo es (NEBLUM → sacubitrilo/valsartán).
        if (
            not products
            and self._provider_id
            and not getattr(self, "principio_activo_resuelto", None)
        ):
            try:
                _eq_temprano = await self._ctx.crm.get_equivalente(
                    self._provider_id, nombre
                )
            except Exception:  # noqa: BLE001 — el rescate nunca rompe la búsqueda
                _eq_temprano = {}
            _pa_temprano = [
                str(x) for x in (_eq_temprano.get("principioActivo") or []) if str(x).strip()
            ]
            # EL PRINCIPIO ACTIVO TIENE QUE PARECERSE A LO QUE PIDIÓ EL CLIENTE. Con la
            # composición de una caja («cloruro cetilpiridinio clorhidrato lidocaina») el
            # registro devolvía ['calcio'] y el agente se ponía a cotizar calcio para una
            # pastilla de garganta (provider 36, 2026-12-29 09:19).
            if _pa_temprano:
                _palabras_pedidas = {
                    w for w in re.split(r"[^a-z0-9]+", _normalizar_tildes(nombre.lower()))
                    if len(w) >= 4
                }
                _palabras_pa = {
                    w for p in _pa_temprano
                    for w in re.split(r"[^a-z0-9]+", _normalizar_tildes(str(p).lower()))
                    if len(w) >= 4
                }
                if _palabras_pedidas and _palabras_pa and not (_palabras_pedidas & _palabras_pa):
                    logger.info(
                        "principio activo (temprano): el registro dice %s para '%s' pero no "
                        "comparte ninguna palabra — no se usa como sustitución",
                        _pa_temprano, nombre,
                    )
                    _pa_temprano = []
            if _pa_temprano:
                _consulta_pa = " ".join(_pa_temprano)
                try:
                    _d_pa = await self._ctx.crm.get_products(
                        self._provider_id, q=_consulta_pa, limit=20
                    )
                except Exception:  # noqa: BLE001
                    _d_pa = {}
                # EL FILTRO DE RELEVANCIA SE EQUIVOCA CON UN PA GENÉRICO: en «vitaminas del
                # complejo b» toma «vitaminas» como el fármaco y devuelve multivitamínicos
                # (PROVIM, PRENATALES, NATURISTIK, CENTAB-BETA) en vez de las ampollas de
                # COMPLEJO B (provider 36, 2026-12-26 18:12). Se exige la palabra ESPECÍFICA del
                # PA cuando la hay.
                _crudos_pa = _dedupe_por_nombre(_d_pa.get("products") or [])
                _prods_pa = [
                    pr for pr in _crudos_pa
                    if all(
                        w in _normalizar_tildes(
                            str(pr.get("producto") or pr.get("nombre") or "").lower()
                        )
                        for w in _palabras_especificas_del_pa(_consulta_pa)
                    )
                ] or filtrar_relevantes(_consulta_pa, _crudos_pa, permitir_typo=False)
                if _prods_pa:
                    logger.info(
                        "principio activo (temprano): '%s' es %s en el registro — %d "
                        "producto(s) de eso en el catálogo",
                        nombre, _pa_temprano, len(_prods_pa),
                    )
                    products = _prods_pa
                    data = _d_pa
                    self.principio_activo_resuelto = _pa_temprano
                    self.last_term = _consulta_pa
                    # LA DOSIS PEDIDA TIENE QUE SONAR. «tienen Neblum de 50 mg» recibió
                    # cinco presentaciones de 24,3 / 49 / 26 / 48,6 mg sin decir que de
                    # 50 mg no hay: el cliente ve precios de algo que no es lo que pidió
                    # (provider 36, 2026-12-21).
                    _dosis_pedida = _extraer_dosis(nombre)
                    _hay_dosis = bool(_dosis_pedida) and any(
                        _dosis_pedida.replace(" ", "") in _normalizar_tildes(
                            str(pr.get("producto") or pr.get("nombre") or "").lower()
                        ).replace(" ", "")
                        for pr in _prods_pa
                    )
                    _nota_dosis = (
                        f"De {_dosis_pedida} no hay. "
                        if _dosis_pedida and not _hay_dosis
                        else ""
                    )
                    self.sustitucion_pa = (
                        f"⚠️ No tengo {nombre.strip().upper()}. {_nota_dosis}"
                        f"Es {', '.join(_pa_temprano).upper()}; de eso tengo:"
                    )
        # REINTENTO POR EL FÁRMACO CABEZA (cliente): la frase completa no trajo el
        # fármaco al catálogo (el motor matchea TODOS los tokens). Se aísla el
        # primer token con cuerpo de fármaco y se re-filtra con el término original.
        if not products:
            cabeza = _token_cabeza_farmaco(nombre)
            if cabeza and cabeza != nombre.lower():
                data_c = await self._ctx.crm.get_products(
                    self._provider_id, q=cabeza, limit=20
                )
                candidatos = _dedupe_por_nombre(data_c.get("products") or [])
                products = filtrar_relevantes(
                    nombre, candidatos, permitir_typo=not es_alias
                )
                if products:
                    logger.info(
                        "buscar_medicamento: '%s' sin resultados — encontrado por el "
                        "fármaco cabeza '%s' (%d productos)",
                        nombre, cabeza, len(products),
                    )
                    self.last_term = cabeza
                    data = data_c
        # ── EL CATÁLOGO ESTÁ EN SINGULAR ──────────────────────────────────────────────
        # «Polivitamínicos» daba 0 resultados y el medicamento se anunciaba como no
        # disponible, teniéndolo («polivitaminico» → MULTIVITAMINICO X10 CAPS). Se
        # reintenta quitando la marca de plural de la última palabra significativa.
        if not products:
            singular = _singularizar(nombre)
            if singular and singular != nombre:
                logger.info(
                    "buscar_medicamento: '%s' sin resultados — reintento en singular '%s'",
                    nombre, singular,
                )
                data = await self._ctx.crm.get_products(
                    self._provider_id, q=singular, limit=20
                )
                products = filtrar_relevantes(
                    nombre,
                    _dedupe_por_nombre(data.get("products") or []),
                    permitir_typo=not es_alias,
                )
                if products:
                    self.last_term = singular
        # ── LA FORMA FARMACÉUTICA EN ABREVIATURA ──────────────────────────────────────
        if not products:
            abreviado = _abreviar_formas_farmaceuticas(nombre)
            if abreviado and abreviado != nombre:
                logger.info(
                    "buscar_medicamento: '%s' sin resultados — reintento con la forma abreviada '%s'",
                    nombre, abreviado,
                )
                data = await self._ctx.crm.get_products(
                    self._provider_id, q=abreviado, limit=20
                )
                products = filtrar_relevantes(
                    nombre,
                    _dedupe_por_nombre(data.get("products") or []),
                    permitir_typo=not es_alias,
                )
                if products:
                    self.last_term = abreviado
        # Fallback de acortamiento: si el término completo (p. ej. un OCR muy
        # verboso "sitagliptina metformina clorhidrato 50 mg 500 mg comprimidos")
        # no da resultados porque el motor matchea TODOS los tokens (AND), suelta
        # tokens finales de la cola hasta encontrar algo. 'clorhidrato',
        # 'comprimidos', 'recubiertos' sobran; el nombre del fármaco es lo que
        # matchea en el catálogo.
        if not products:
            tokens = [
                t
                for t in re.split(r"[\s,/-]+", nombre)
                if t and t.lower()
                not in {
                    "mg", "ml", "g", "mcg", "tab", "tabletas", "tabletas",
                    "comprimidos", "recubiertos", "clorhidrato", "clorhidrat",
                    "gotas", "jarabe", "x", "de", "con", "y", "solucion",
                    "suspension", "amp", "ampolla", "frasco", "x30", "x20",
                    "x10", "caja", "blister",
                }
            ]
            fallback = " ".join(tokens[:4]) if tokens else nombre
            if fallback != nombre:
                logger.info(
                    "buscar_medicamento: '%s' sin resultados — reintento con '%s'",
                    nombre, fallback,
                )
                data = await self._ctx.crm.get_products(
                    self._provider_id, q=fallback, limit=20
                )
                # RE-FILTRAR el reintento. Sin esto, un fallback que afloja el término
                # devuelve CUALQUIER producto que comparta una palabra genérica.
                # Caso real: 'dovilin jarabe adulto' → el filtro lo vacía (DOVILIN no
                # existe) → aquí se prueba 'dovilin adulto' → el catálogo devuelve 16
                # productos con 'adulto' (ELECTRODO DESECHABLE ADULTO, RECOLECTOR DE
                # ORINA ADULTO, CANULA NASAL ADULTO...) y se le mostrarían al cliente
                # como respuesta a su consulta de DOVILIN. El acortamiento sirve para
                # quitar ruido del TÉRMINO (un OCR verboso), nunca para aflojar la
                # RELEVANCIA.
                products = _dedupe_por_nombre(data.get("products") or [])
                products = filtrar_relevantes(nombre, products, permitir_typo=not es_alias)
                if products:
                    self.last_term = fallback
        # ── RESCATE DEL TOKEN ESPECÍFICO ───────────────────────────────────────────────
        # El buscador del CRM devuelve los 20 primeros SEGÚN SU RANKING. Con
        # «amoxicilina acido clavulanico» (provider 36, 2026-12-11 13:29) esos 20 eran
        # ACIDO FOLICO, ACIDO IBUPROFENICO, ACIDO TRANEXAMICO… y la combinación
        # AMOXICILINA + AC. CLAVULANICO —que SÍ está en inventario— quedaba fuera del corte.
        # El agente contestaba «el catálogo no trae la combinación» y ofrecía amoxicilina sola,
        # justo lo que el cliente no puede usar.
        #
        # Si el token MODIFICADOR del pedido (el último fármaco: «clavulanico») no aparece en
        # ningún producto devuelto, se busca por él y se AÑADEN sus resultados a la lista.
        _farmacos_pedido = tokens_farmaco(nombre)
        if products and len(_farmacos_pedido) >= 2:
            _modificador = _farmacos_pedido[-1]
            _aparece = any(
                _modificador
                in re.findall(
                    r"[a-z0-9]+",
                    _normalizar_tildes(str(p.get("nombre") or p.get("producto") or "").lower()),
                )
                for p in products
            )
            if not _aparece:
                try:
                    data_mod = await self._ctx.crm.get_products(
                        self._provider_id, q=_modificador, limit=20
                    )
                except Exception:  # noqa: BLE001 — el rescate nunca rompe la búsqueda
                    data_mod = {}
                cand_mod = _dedupe_por_nombre(data_mod.get("products") or [])
                extra_mod = filtrar_relevantes(nombre, cand_mod, permitir_typo=not es_alias)
                if extra_mod:
                    logger.info(
                        "buscar_medicamento: '%s' — el modificador '%s' no estaba en los %d "
                        "resultados; se busca solo por él y se añaden %d productos",
                        nombre, _modificador, len(products), len(extra_mod),
                    )
                    products = _dedupe_por_presentacion(
                        _dedupe_por_nombre(list(products) + list(extra_mod))
                    )
                    # LA COMBINACIÓN MANDA. Si el cliente pidió dos principios y el catálogo
                    # los tiene juntos, la amoxicilina SOLA no es la respuesta: ofrecerla bajo
                    # el título «AMOXICILINA ACIDO CLAVULANICO» es vender otro medicamento.
                    # No se aplica a las SALES (potásico, sódico, clorhidrato…): esas sí son
                    # intercambiables y descartarlas escondería el producto bueno.
                    if _modificador not in _SALES_FARMACEUTICAS:
                        con_mod = [
                            x for x in products
                            if _modificador in re.findall(
                                r"[a-z0-9]+",
                                _normalizar_tildes(
                                    str(x.get("nombre") or x.get("producto") or "").lower()
                                ),
                            )
                        ]
                        if con_mod and len(con_mod) < len(products):
                            logger.info(
                                "buscar_medicamento: '%s' — %d producto(s) sin el principio "
                                "'%s' descartados: la combinación sí está",
                                nombre, len(products) - len(con_mod), _modificador,
                            )
                            products = con_mod

            # ── LA MARCA NO DICE EL PRINCIPIO ──────────────────────────────────────────
            # FULGRAM 875/125 (LETI) es amoxicilina + ácido clavulánico, pero su TÍTULO no
            # nombra ninguno de los dos: ninguna búsqueda por texto lo encuentra. El registro
            # oficial sí lo sabe, y el cruce por principio + dosis lo devuelve como
            # alternativa. Se consulta para las COMBINACIONES (≥2 principios) y se AÑADE.
            #
            # Caso real (provider 36, 2026-12-11): «Amoxicilina con ácido clavulánico» listaba
            # CLAVUTRIM ($7) y CALOX ($20) pero no FULGRAM ($40), que también está.
            if len(_farmacos_pedido) >= 2 and self._provider_id:
                try:
                    eq = await self._ctx.crm.get_equivalente(self._provider_id, nombre)
                except Exception:  # noqa: BLE001 — nunca rompe la búsqueda
                    eq = {}
                oficiales = self._normalizar_equivalentes(eq)
                if oficiales:
                    # El endpoint garantiza set de principios idéntico y misma dosis, pero el
                    # REGISTRO puede resolver mal el término y devolver otro fármaco. Caso
                    # real (provider 36, 2026-12-12 20:22): «ácido fólico» resolvía a
                    # PRINCIPIO ['acido acetilsalicilico'] y el cruce añadía tres ASPIRINAS
                    # (Cardipirina, Coratab, Caloxpirina) a la lista del ácido fólico.
                    # Se exige que los principios de la alternativa CONTENGAN todos los
                    # tokens de fármaco del término: FULGRAM (amoxicilina + ac. clavulánico)
                    # sigue entrando; la aspirina ya no.
                    _tokens_term = [_normalizar_tildes(t) for t in tokens_farmaco(nombre)]
                    oficiales = [
                        x for x in oficiales
                        if all(
                            t in _normalizar_tildes(
                                " ".join(x.get("principiosActivos") or []).lower()
                            )
                            for t in _tokens_term
                        )
                    ] or []
                if oficiales:
                    faltan = {
                        _normalizar_tildes(str(x.get("producto") or "").lower())
                        for x in products
                    }
                    nuevos = [
                        x for x in oficiales
                        if _normalizar_tildes(str(x.get("producto") or "").lower()) not in faltan
                    ]
                    if nuevos:
                        logger.info(
                            "buscar_medicamento: '%s' — el cruce por principio añade %d "
                            "producto(s) cuyo título no nombra el fármaco: %s",
                            nombre, len(nuevos),
                            [str(x.get("producto"))[:40] for x in nuevos],
                        )
                        products = _dedupe_por_presentacion(
                            _dedupe_por_nombre(list(products) + nuevos)
                        )

        if not products:
            # PASADA SIN LA DOSIS. «Seretide 25/250» → el sinónimo lo deja en
            # «salmeterol 25/250», y el CRM devuelve 0 porque el catálogo lo llama
            # «SALMETEROL-FLUTICASONA X 120 DOSIS». Se reintenta sin números ni unidades.
            # Caso real (provider 04, 2026-12-10 19:23): con el inhalador en catálogo a
            # $27,70 el cliente recibió «no tenemos» y un «Anoté la entrega en esa
            # dirección» que no venía a cuento.
            _sin_dosis = _sin_dosis_ni_unidades(nombre)
            if _sin_dosis and _sin_dosis != nombre:
                data_d = await self._ctx.crm.get_products(
                    self._provider_id, q=_sin_dosis, limit=20
                )
                candidatos_d = _dedupe_por_nombre(data_d.get("products") or [])
                products = filtrar_relevantes(
                    nombre, candidatos_d, permitir_typo=not es_alias
                )
                if products:
                    logger.info(
                        "buscar_medicamento: '%s' sin resultados — encontrado sin la dosis "
                        "('%s', %d productos)",
                        nombre, _sin_dosis, len(products),
                    )
                    self.last_term = _sin_dosis
                    data = data_d
        if not products:
            # ── PASADA POR LA CABEZA DEL TÉRMINO ────────────────────────────────────────
            #
            # «Analper forte» no existe en el catálogo (hay ANALPER NAX y ANALPER PLUS) y el
            # buscador devolvía solo cosas con «FORTE» en el título: ALIVET, TERAGRIP… El
            # cliente se quedó SIN RESPUESTA (provider 36, 2026-12-12 12:28). Con el fármaco
            # solo («analper») sí hay productos, así que se ofrecen con el aviso de que la
            # variante pedida no está.
            # CÓDIGOS DE VITAMINA/FÓRMULA UNIDOS POR «+»: el catálogo titula «VITAMINA D3 + K2»
            # y la consulta «d3 k2» (AND) devuelve CERO. El cliente pedía precio y presentación
            # de D3+K2 y el agente decía «No tengo D3 K2» con el producto en catálogo a $7,00
            # (provider 36, 2026-12-19 15:40).
            _codigos = [
                w for w in (nombre or "").split()
                if re.fullmatch(r"[a-z]{1,4}\d{1,3}", _normalizar_tildes(w.lower()))
            ]
            if len(_codigos) >= 2:
                _con_mas = " + ".join(_codigos)
                try:
                    _d_mas = await self._ctx.crm.get_products(
                        self._provider_id, q=_con_mas, limit=20
                    )
                except Exception:  # noqa: BLE001
                    _d_mas = {}
                _prods_mas = filtrar_relevantes(
                    _con_mas, _dedupe_por_nombre(_d_mas.get("products") or []),
                    permitir_typo=not es_alias,
                )
                if _prods_mas:
                    logger.info(
                        "buscar_medicamento: '%s' sin resultados — recuperado como '%s' "
                        "(%d productos)", nombre, _con_mas, len(_prods_mas),
                    )
                    products = _prods_mas
                    data = _d_mas
                    self.last_term = _con_mas
            _cabeza = (_termino_sin_forma(nombre) or nombre).split()[0] if nombre else ""
            _cabeza_limpia = _limpiar_termino_medicamento(_cabeza) or _cabeza
            if (
                _cabeza_limpia
                and len(_cabeza_limpia) >= 4
                and _cabeza_limpia.lower() != nombre.lower()
                # ANTES exigía que la consulta completa hubiera devuelto ALGO. Con
                # «tensiometro de brazo» el CRM devuelve CERO y el agente se rendía, aunque
                # «tensiometro» sí tiene productos (TENSIOMETRO DIGITAL PREMIUM BIALY,
                # provider 36, 2026-12-19 11:55: dijo «no me aparece ningún tensiómetro»).
                and self._dentro_del_presupuesto()
            ):
                data_c = await self._ctx.crm.get_products(
                    self._provider_id, q=_cabeza_limpia, limit=20
                )
                candidatos_c = _dedupe_por_nombre(data_c.get("products") or [])
                encontrados = filtrar_relevantes(
                    _cabeza_limpia, candidatos_c, permitir_typo=not es_alias
                )
                if encontrados:
                    logger.info(
                        "buscar_medicamento: '%s' sin resultados — se ofrece el fármaco solo "
                        "('%s', %d productos)", nombre, _cabeza_limpia, len(encontrados),
                    )
                    products = encontrados
                    data = data_c
                    # El aviso nombra lo que PIDIÓ el cliente («ANALPER FORTE»), no lo que
                    # quedó del término tras el troceo («FORTE»).
                    self.aviso_variante = (
                        f"⚠️ No tengo {nombre_pedido.strip().upper()}. De "
                        f"{_cabeza_limpia.strip().upper()} tengo:"
                    )
                    self.last_term = _cabeza_limpia
        if not products:
            # SEGUNDA PASADA por variantes de escritura ANTES de rendirse.
            # El catálogo matchea Levenshtein ≤1; esto cubre distancia 2 y las
            # grafías alternativas ("diclofencao"→"diclofenaco",
            # "omeprasol"→"omeprazol"). Se prueban en orden y se para en la
            # primera que dé resultados; nunca se inventa un producto, solo se
            # reformula la consulta. El término encontrado se guarda como
            # `last_term` para que el refinamiento posterior ("de 500 mg") siga
            # funcionando sobre la grafía correcta.
            _variantes = (
                _variantes_typo(nombre)
                if self._rescates_caros_permitidos() and self._dentro_del_presupuesto()
                else []
            )
            if not _variantes and not self._rescates_caros_permitidos():
                logger.info(
                    "buscar_medicamento: '%s' — sin rescates (consulta de varios medicamentos)",
                    nombre,
                )
            for variante in _variantes:
                data_v = await self._ctx.crm.get_products(
                    self._provider_id, q=variante, limit=20
                )
                # RE-FILTRAR la variante. Una variante de typo cambia el término, así
                # que su relevancia hay que re-evaluarla contra el término ORIGINAL.
                # Sin esto: 'dovilin jarabe adulto' (DOVILIN no existe) prueba la
                # variante 'dovilin jarabe aulto', el catálogo la resuelve por fuzzy a
                # los mismos 4 jarabes ajenos, y se le mostrarían al cliente como si
                # fueran su DOVILIN.
                candidatos = _dedupe_por_nombre(data_v.get("products") or [])
                products = filtrar_relevantes(nombre, candidatos, permitir_typo=not es_alias)
                if products:
                    logger.info(
                        "buscar_medicamento: '%s' sin resultados — encontrado con la "
                        "variante '%s' (%d productos)",
                        nombre, variante, len(products),
                    )
                    self.corregido_desde = nombre
                    self.corregido_a = variante
                    self.last_term = variante
                    data = data_v
                    break
        if not products:
            # TERCERA PASADA: typos LARGOS (distancia 3+), usando el CATÁLOGO como
            # diccionario. `_variantes_typo` genera variantes a ciegas y solo alcanza
            # distancia ≤2; estos dos casos reales se le escapan:
            #     'hidrocoticida' → hidroclorotiazida   (distancia 5)
            #     'cardevidol'    → carvedilol          (distancia 3)
            # El cliente los escribió así y recibió "no disponibles" aunque el
            # medicamento SÍ estaba (provider 27, conv 2824).
            #
            # CÓMO: se sondea el catálogo con prefijos decrecientes del término y se
            # busca el TOKEN REAL más parecido (difflib). NUNCA se inventa: el término
            # con el que se reintenta es un token que EXISTE en el catálogo.
            #
            # POR QUÉ CON PREFIJOS: el catálogo no tiene endpoint de listado, solo
            # búsqueda. En 'cardevidol' el error está en la posición 4, así que el
            # prefijo 'card' NO trae CARVEDILOL; hace falta bajar hasta 'car'.
            nucleo_typo = nombre.strip().lower().split()[-1] if nombre.strip() else ""
            prefijo_typo = " ".join(nombre.strip().split()[:-1])
            # PRESUPUESTO PROPIO para esta pasada. La búsqueda directa se comía los 6 s y el
            # sondeo se cortaba antes de empezar: 'ALPRAN' (la marca que el cliente lee en la
            # caja) no llegaba a ALPRAM aunque el catálogo lo tiene, y la respuesta era «No
            # tengo ALPRAN» (provider 36, 2026-12-18 13:35). El sondeo de prefijos son 2-3
            # llamadas: vale la pena el margen.
            tokens_cat = await _tokens_catalogo_por_prefijos(
                self._ctx.crm,
                self._provider_id,
                nucleo_typo,
                time.monotonic() + 3.0,
            )
            token_ok, ratio_t, margen_t = _mejor_token_catalogo(nucleo_typo, tokens_cat)
            if (
                token_ok
                and ratio_t >= _UMBRAL_TYPO_CATALOGO
                # UN RATIO BAJO NO ES UN TYPO, ES OTRO MEDICAMENTO. 'caricel' se «recuperó»
                # como 'carbatil' (ratio 0.667, margen 0.042) y al cliente se le habló de una
                # carbamazepina que no pidió (provider 36, 2026-12-18 16:44). Con el margen
                # se exige que el candidato GANHE con claridad al siguiente.
                and (ratio_t >= 0.78 or margen_t >= 0.12)
                and margen_t >= 0.05
                and _correccion_por_largo_plausible(nucleo_typo, token_ok)
                # F14 — TERCERA puerta de corrección (typos largos). El ratio del
                # catálogo no basta: 'vivacina' → 'vitamina' puntúa 0.75 y colaba las
                # vitaminas con un «Asumí que buscas VITAMINA». Se exige la regla C2.
                # Sus casos documentados siguen pasando: 'hidrocoticida' →
                # 'hidroclorotiazida' (prefijo 6) y 'cardevidol' → 'carvedilol' (3).
                and correccion_creible(nucleo_typo, token_ok)
                # Y NO SE «CORRIGE» HACIA ALGO QUE NO ES UN MEDICAMENTO. «gotas carmen» se
                # recuperó como «gotas CARETA» (ratio 0.667) y el agente buscó una careta en
                # el catálogo de medicamentos (provider 36, Blanca Obando, 2026-12-13).
                and token_ok.lower() not in _NUNCA_CORREGIR_A
                and token_ok.lower() not in _MULETILLAS_CONVERSACION
                # UN TYPO CONSERVA EL ARRANQUE: 'tiamina' → 'vitamina' puntúa 0.800 y colaba
                # tres VITAMINA B12 bajo un encabezado TIAMINA B1 (provider 36, 2026-12-16).
                # Los casos legítimos conservan prefijo: 'hidrocoticida'→'hidroclorotiazida',
                # 'cardevidol'→'carvedilol'.
                and nucleo_typo[:3] == token_ok.lower()[:3]
            ):
                term_corregido = (
                    f"{prefijo_typo} {token_ok}".strip() if prefijo_typo else token_ok
                )
                logger.info(
                    "buscar_medicamento: '%s' sin resultados — recuperado por catálogo: "
                    "'%s' (ratio %.3f, margen %.3f, %d tokens)",
                    nombre, term_corregido, ratio_t, margen_t, len(tokens_cat),
                )
                data_c = await self._ctx.crm.get_products(
                    self._provider_id, q=term_corregido, limit=20
                )
                # RE-FILTRAR contra el término CORREGIDO (no contra el escrito): el
                # token ya es del catálogo, así que la relevancia debe evaluarse sobre él.
                candidatos_c = _dedupe_por_nombre(data_c.get("products") or [])
                products = filtrar_relevantes(term_corregido, candidatos_c)
                if products:
                    self.corregido_desde = nombre
                    self.corregido_a = term_corregido
                    self.last_term = term_corregido
                    data = data_c
        if not products:
            # Fallback por principio activo: 'depomedrol' → 'metilprednisolona'.
            # El cliente pregunta por una MARCA que no está, pero su principio
            # activo puede estar en el catálogo (p. ej. ampollas genéricas).
            # SOLO se intenta si el término parece una marca de medicamento
            # real (corto, sin frases del cliente). 'caja cada uno' o
            # 'van responder qué solución' NO son medicamentos → no adivinar.
            alternativas: list[dict[str, Any]] = []
            if _termino_es_medicamento_plausible(nombre):
                alternativas = _dedupe_por_nombre(
                    (await self._buscar_por_principio_activo(nombre))
                    if self._rescates_caros_permitidos()
                    else []
                )
            if alternativas:
                self.med_not_found = False
                self.es_laboratorio = False
                self.busqueda_por_principio = True
                self.last_term = nombre
                self.last_product = alternativas[0]
                self.last_products = alternativas
                self._acumular_productos_turno(alternativas)
                # El principio activo SÍ corresponde a este término (el LLM lo mapeó
                # desde él), así que la lista está en contexto: el guard no la invalida.
                self.last_products_term = nombre
                self.last_options = sorted(
                    alternativas,
                    key=lambda p: (p.get("precio") if isinstance(p.get("precio"), (int, float)) else 0),
                )
                logger.info(
                    "buscar_medicamento: '%s' sin resultados — alternativa por principio activo (%d productos)",
                    nombre, len(alternativas),
                )
                # Si el LLM llamó handoff por un sin_resultados previo (basura),
                # se cancela: ahora SÍ hay productos que ofrecer.
                self._cancelar_handoff_por_no_disponible()
                await self._log_med_query(nombre, alternativas, added_to_cart=False)
                # CÓMO PRESENTARLO. El nivel de match lo decide el cruce por registro oficial
                # (PA + dosis + forma): presentar un jarabe como si fuera la tableta pedida es
                # exactamente el error que el cliente no perdona.
                match = getattr(self, "equivalente_match", None)
                pa = ", ".join(getattr(self, "principio_activo_resuelto", [])) or "el mismo principio activo"
                # ESTE CAMINO HACE RETURN: el bloque de sustitución de más abajo no llega a
                # ejecutarse, así que el aviso se fija aquí. Sin esto el encabezado salía
                # «ACIDO» (la primera palabra del producto sustituto) en vez de «ASAPROL»
                # (provider 36, 2026-12-12 18:41).
                if getattr(self, "principio_activo_resuelto", None) and not self.sustitucion_pa:
                    # MISMO PRINCIPIO ACTIVO NO ES «EQUIVALENTE».
                    #
                    # Si lo que hay es de OTRA MARCA, se dice tal cual: mismo principio
                    # activo, otro producto. Y si es un biológico o un análogo (semaglutida,
                    # insulina, heparina, anticuerpos), el cambio de marca lo tiene que
                    # confirmar quien lo indicó: la intercambiabilidad la declara la agencia
                    # reguladora, no la farmacia.
                    if _es_biologico_sensible(pa):
                        self.sustitucion_pa = (
                            f"⚠️ No tengo {nombre.strip().upper()}. Tengo {pa} de otro "
                            "laboratorio: es el MISMO principio activo, pero NO es el mismo "
                            "producto (otra marca). El cambio de marca en este medicamento "
                            "lo tiene que confirmar quien te lo indicó:"
                        )
                    else:
                        self.sustitucion_pa = (
                            f"⚠️ No tengo {nombre.strip().upper()}. De {pa} tengo, de otra "
                            "marca — mismo principio activo, no es el mismo producto:"
                        )
                if match == "exacto":
                    instruccion = (
                        f"'{nombre}' NO está en el catálogo, pero SÍ hay {pa} con la MISMA "
                        "dosis y la MISMA presentación. Dilo así: 'no tengo <nombre>, pero "
                        "tengo <producto> — mismo principio activo, misma dosis y misma "
                        "presentación'. Ofrece el precio (USD y Bs) y pregunta si le sirve."
                    )
                elif match == "forma_distinta":
                    instruccion = (
                        f"'{nombre}' NO está, pero hay {pa} con la MISMA dosis en OTRA "
                        "presentación. Avísalo explícitamente ('mismo principio activo y "
                        "dosis, pero viene en <forma>') y PREGUNTA si le sirve antes de "
                        "agregar. NUNCA lo presentes como si fuera lo que pidió. PROHIBIDO "
                        "decir 'equivalente': di 'mismo principio activo, otra marca'."
                    )
                else:
                    instruccion = (
                        f"'{nombre}' NO está, pero hay {pa} con la MISMA dosis; el catálogo "
                        "no detalla la presentación. Dilo con esa reserva y ofrece confirmar "
                        "con el auxiliar antes de agregar."
                    )
                return {
                    "ok": True,
                    "products": alternativas,
                    "provider": data.get("provider"),
                    "principio_activo": True,
                    "match": match,
                    "instrucciones": instruccion,
                }
            # ── RESCATE POR EL FÁRMACO QUE NOMBRÓ EL CLIENTE ────────────────────────
            # Si la búsqueda de ESTE término no da nada y el cliente nombró un fármaco en su
            # mensaje, se prueba con el suyo. El caso que lo motivó (provider 04,
            # 2026-12-11): la clienta escribió que se llevó el medicamento equivocado
            # (Cortynase) y que «el que realmente necesito es Fexofenadina»; la capa de
            # comprensión degradó el principio a la MARCA «allegra», el catálogo no tiene
            # ALLEGRA y el agente contestó «De allegra no tengo», con la FEXOFENADINA en
            # inventario.
            #
            # El catálogo es el juez: se prueban (como mucho DOS) tokens del mensaje que
            # parezcan fármaco, del último al primero — lo que el cliente pide suele ir al
            # final de su mensaje. Nunca inventa: solo reformula la consulta con SUS palabras.
            # NO cuando lo que falta es una palabra del NOMBRE: «aceite de romero» → este
            # rescate probaba 'romero' (nada), veía que el cliente nombró «aceite» y el
            # catálogo lo tiene, y volvía a devolver los tres aceites que la regla anterior
            # acababa de descartar (provider 36, 2026-12-14).
            if (
                not getattr(self, "rescate_del_cliente_hecho", False)
                and not self.no_hay_con_ese_nombre
            ):
                self.rescate_del_cliente_hecho = True
                _, rescatados = await self._rescate_con_el_texto_del_cliente(nombre)
                if rescatados:
                    alternativas_cliente = rescatados
                    self.med_not_found = False
                    self.last_product = alternativas_cliente[0]
                    self.last_products = alternativas_cliente
                    self._acumular_productos_turno(alternativas_cliente)
                    self.last_options = sorted(
                        alternativas_cliente,
                        key=lambda p: (
                            p.get("precio") if isinstance(p.get("precio"), (int, float)) else 0
                        ),
                    )
                    await self._log_med_query(nombre, alternativas_cliente, added_to_cart=False)
                    return {
                        "ok": True,
                        "products": alternativas_cliente,
                        "provider": data.get("provider"),
                    }

            self.med_not_found = True
            # LA BÚSQUEDA FALLIDA INVALIDA LA LISTA ANTERIOR. `last_products` guarda la
            # lista de la ÚLTIMA búsqueda CON RESULTADOS, y los backstops de turn.py la
            # usan con `last_term` como TÍTULO. Si este turno buscó un medicamento y no
            # hay nada, dejar la lista vieja produce una respuesta que mezcla DOS
            # consultas distintas.
            #
            # Caso real (provider 05, 2026-10): el cliente mandó una receta de
            # ALPRAZOLAM. En el mismo turno el LLM había buscado 'Ibuprofeno 200 mg'
            # (tradujo la caja BRUGESIC de la imagen anterior) → last_products =
            # [BRUDOL (IBUPROFENO - CAFEINA) 200 MG]. Luego buscó 'alprazolam' → 0.
            # El backstop de contradicción tomó el TÍTULO del término nuevo y la LISTA
            # del viejo:
            #
            #     ALPRAZOLAM
            #     💊 1. BRUDOL (IBUPROFENO - CAFEINA) 200 MG X 20 COMP
            #
            # Un antiinflamatorio con cafeína presentado como el ansiolítico que pidió.
            # Peor que decir "no disponible": el cliente puede comprar el medicamento
            # equivocado. El título y la lista deben venir SIEMPRE del mismo turno.
            #
            # `last_term` NO se limpia a propósito: el backstop de refinamiento construye
            # `f"{last_term} {ref}"` y, sin él, un "el de 50 mg" posterior se buscaría
            # como '50 mg' → fuzzy a cualquier cosa. El prompt también lo cita como
            # "Última búsqueda". Lo que se invalida es la LISTA, nunca el término.
            if self.last_products:
                logger.info(
                    "buscar_medicamento: '%s' sin resultados — invalido last_products "
                    "(%d productos de una búsqueda anterior)",
                    nombre, len(self.last_products),
                )
            self.last_products = []
            self.last_options = []
            self.last_product = None
            await self._log_med_query(nombre, [], added_to_cart=False)
            return {
                "ok": False,
                "error": "sin_resultados",
                "detalle": (
                    f"no encontrado '{nombre}' en el catálogo. Recuérdalo: SI YA has "
                    "respondido un 'no encontrado' en este hilo, NO repitas la misma "
                    "frase. Antes de decir 'no disponible': 1) si el nombre puede tener "
                    "errores de tipeo, reintenta con la grafía más probable (p. ej. "
                    "'lupripiu'→'lopirel'/'lupirad', 'lozartan'→'losartan'); 2) si el "
                    "cliente dio una FORMA (óvulos, crema, jarabe, gotas, vaginal) pero "
                    "no el fármaco, pídele el nombre exacto de la caja o busca por esa "
                    "presentación; 3) aprovecha el DATO NUEVO que el cliente agregó en "
                    "este mensaje ('similar', 'genérico', 'de marca', la forma) y "
                    "reintenta con él. Si NADA matchea, informa honestamente que no lo "
                    "tienes disponible, MUESTRA EMPATÍA, deja el chat abierto y haz UNA "
                    "pregunta NUEVA y distinta a cualquier anterior (p. ej. ¿traes el "
                    "nombre que está en la caja?, ¿te sirve otra presentación?). NO lo "
                    "repitas ni lo pases a un humano automáticamente por un medicamento "
                    "agotado. "
                    # F14.3b — lo que NO se puede afirmar cuando la búsqueda no dio
                    # nada. Medido en el Laboratorio (persona 'errores_modismos'): el
                    # agente decía "el esoz está agotado" y "ya la habías consultado
                    # antes y estaba agotada" — INVENTA estado de inventario y memoria
                    # de turnos que no están en esta conversación. Los guards G6/G10 no
                    # lo cubren (exigen respaldo del catálogo y aquí SÍ se consultó), así
                    # que la regla va donde el modelo tiene el contexto: el resultado de
                    # la herramienta.
                    "PROHIBIDO decir que el medicamento 'está agotado', 'se acabó', "
                    "'no hay existencia' o 'no quedan': no tenemos estado de inventario. "
                    "PROHIBIDO decir que el cliente 'ya lo había consultado antes', "
                    "'la última vez' o 'sigue igual' si eso NO aparece en ESTA "
                    "conversación: no tienes memoria de otros hilos. Di simple y "
                    "honesto: 'no lo tengo en el catálogo'. "
                    # F14.3c — hallazgo de la simulación de CONVERSACIONES (2026-10-30):
                    # con 'vivacina' el modelo, invitado por el punto 1), buscaba por su
                    # cuenta el término GENÉRICO ('vitamina') y le presentaba al cliente
                    # VITAMINA C/K/E como si fuera la respuesta (en el árbol del cliente
                    # pasaba siempre; aquí oscila según el muestreo). Reintentar la grafía
                    # es la MISMA palabra mejor escrita, nunca cambiar de fármaco.
                    "PROHIBIDO mostrar productos de OTRO medicamento porque el nombre "
                    "suene parecido al que pidió el cliente: si escribió 'vivacina' no "
                    "puedes listarle vitaminas, ni decir 'asumí que buscas vitamina'. "
                    "Reintentar la grafía = la MISMA palabra mejor escrita (una letra "
                    "cambiada, transpuesta o de más), NO otro fármaco ni el término "
                    "genérico de la categoría."
                ),
                "busqueda": nombre,
            }
        # ── EL BUSCADOR POR TEXTO SE DEJÓ PRESENTACIONES ────────────────────────────────
        #
        # El motor busca por título; si dos marcas del mismo fármaco y la misma dosis no se
        # parecen en el texto, solo devuelve una. Caso real (provider 36, 2026-12-12):
        # «hidroclorotiazida 12.5 mg» mostraba DI-EUDRIN ($6,00) y se callaba GENVEN ($6,90),
        # que también está. El cruce por principio activo (registro oficial + dosis) sí las
        # conoce, así que se consulta SIEMPRE que el catálogo tenga más de las mostradas.
        # Con CUATRO o más opciones ya no se cruza: sumar más alarga la respuesta y gasta una
        # llamada al CRM por medicamento (con diez medicamentos agotaba el turno).
        if (
            products
            and self._provider_id
            and nombre
            and len(products) < 4
            and self._dentro_del_presupuesto()
        ):
            _info_eq = await self._info_equivalencias(nombre)
            _total_cat = int(_info_eq.get("total") or 0)
            if _total_cat > len(products):
                _oficiales = self._normalizar_equivalentes({"alternativas": _info_eq.get("alternativas") or []})
                _tokens_term = [_normalizar_tildes(t) for t in tokens_farmaco(nombre)]
                _oficiales = [
                    x for x in _oficiales
                    if all(
                        t in _normalizar_tildes(" ".join(x.get("principiosActivos") or []).lower())
                        for t in _tokens_term
                    )
                ]
                _ya = {
                    _normalizar_tildes(str(x.get("producto") or "").lower())
                    for x in products
                }
                _nuevos = [
                    x for x in _oficiales
                    if _normalizar_tildes(str(x.get("producto") or "").lower()) not in _ya
                ]
                if _nuevos:
                    logger.info(
                        "buscar_medicamento: '%s' — el texto devolvió %d de %d del catálogo; "
                        "se añaden %d por cruce de principio activo: %s",
                        nombre, len(products), _total_cat, len(_nuevos),
                        [str(x.get("producto"))[:40] for x in _nuevos],
                    )
                    # SOLO dedupe por NOMBRE, no por presentación: DI-EUDRIN y GENVEN son
                    # dos marcas de 12.5 mg x30 y `_dedupe_por_presentacion` se quedaba con la
                    # más barata —justo la que ya estaba— y el añadido desaparecía.
                    products = _quitar_accesorios_no_pedidos(
                        _dedupe_por_nombre(list(products) + _nuevos), nombre
                    )

        # ACOTAR A LA FORMA QUE PIDIÓ (suspensión, tabletas, gotas, crema…). Va aquí, en
        # el punto único de la búsqueda, para que TODOS los caminos lo hereden: el LLM
        # cuando redacta la lista y los backstops cuando la sustituyen.
        products, self.aviso_forma = _aplicar_forma(
            products, nombre, self._forma_del_pedido(nombre)
        )
        # El aviso de «esa variante no está, esto es lo que hay del fármaco» va DELANTE.
        if self.aviso_variante:
            self.aviso_forma = (self.aviso_variante + " " + self.aviso_forma).strip()
        # La DOSIS pedida acota igual que la forma: «hidroclorotiazida 12.5 mg» no puede
        # devolver la de 25 mg ni una combinación con bisoprolol. Si la herramienta no trajo
        # la dosis, se toma la que el cliente escribió junto al fármaco.
        _dosis_para_filtrar = nombre_pedido
        if not _extraer_dosis(nombre_pedido):
            _dosis_cliente = _dosis_junto_al_farmaco(
                nombre_pedido, getattr(self, "mensajes_turno", None)
            )
            if _dosis_cliente:
                _dosis_para_filtrar = f"{nombre_pedido} {_dosis_cliente}"
        products, _otras_dosis = _solo_la_dosis_pedida(products, _dosis_para_filtrar)
        if _otras_dosis:
            logger.info(
                "buscar_medicamento: '%s' — %d de la dosis pedida, %d de otra "
                "concentración descartados", nombre_pedido, len(products), len(_otras_dosis),
            )
        # ── LA VARIANTE PEDIDA NO ESTÁ EN NINGÚN TÍTULO ─────────────────────────────
        #
        # «Analper forte» devuelve ANALPER NAX y ANALPER PLUS (el buscador es difuso) y el
        # mensaje acababa encabezado «ANALPER FORTE» + «Tengo estas opciones para Analper
        # Forte»: afirmando una variante que no existe (provider 36, 2026-12-12 19:55).
        if products and not self.aviso_variante:
            _titulos_p = " ".join(
                _normalizar_tildes(str(p.get("producto") or p.get("nombre") or "").lower())
                for p in products
            )
            _palabras_pedidas = [
                w
                for w in _normalizar_tildes(
                    (_termino_sin_forma(nombre_pedido) or nombre_pedido).lower()
                ).split()
                if len(w) >= 3
                and w not in _MULETILLAS_CONVERSACION
                and w not in _PRESENTACION
                # La FORMA y el SEGMENTO no son el nombre: «azitromicina pediátrica en
                # suspensión» está en el catálogo como AZITROMICINA 200MG/5ML.
                and not _es_forma_farmaceutica(w)
                and w not in _ATRIBUTOS_NO_PRODUCTO
                and w not in _ORIGEN_NO_PRODUCTO
                and w not in _PALABRAS_DE_CONSULTA_TOOLS
            ]
            # Una palabra del pedido que NO aparece en ningún título (con tolerancia a typos)
            # significa que esa variante no existe: HEPAFOL **B12** → solo hay HEPAFOL a secas,
            # y el modelo improvisaba «⚠️ No tengo B12. De HEPAFOL CAP hay esto».
            # EL LABORATORIO QUE EL CLIENTE ESCRIBE NO ES EL FÁRMACO: «Jelco número 24
            # KX MEDICAL» — 'kx' y 'medical' están en el campo `laboratorio` de lo devuelto,
            # así que no cuentan como palabra ausente (provider 36, 2026-12-17 12:37).
            _palabras_lab: set[str] = set()
            for _p in products:
                for _w in _normalizar_tildes(str(_p.get("laboratorio") or "").lower()).split():
                    if len(_w) >= 2:
                        _palabras_lab.add(_w)
            _faltan_palabras = [
                w
                for w in _palabras_pedidas
                if w not in _palabras_lab
                # LA DOSIS NO ES UN NOMBRE. «azitromicina suspensión 200 mg/5 ml» se marcaba
                # «no está en ningún título: ['200', 'mg/5']» porque el título trae
                # «200MG/5ML» como un solo token; y de ahí se descartaba el producto que SÍ
                # era (provider 36, 2026-12-16 21:00).
                if not re.fullmatch(r"[\d/.]+", w)
                and w not in _TOKENS_DE_DOSIS
                and w not in _UNIDADES_EVIDENCIA
                and not _palabra_en_titulos(w, _titulos_p)
                and not any(
                    difflib.SequenceMatcher(None, w, t).ratio() >= 0.85
                    for t in _titulos_p.split()
                    if len(t) >= 4
                )
            ]
            _saltar_aviso_variante = False
            if _faltan_palabras:
                _cabeza_aviso = " ".join(
                    w.upper() for w in _palabras_pedidas if w not in _faltan_palabras
                ) or (_termino_sin_forma(nombre_pedido) or nombre_pedido).upper()
                # Un conector al final no es parte del nombre: «De ACICLOVIR PARA tengo:»
                # (provider 36, 2026-12-14) es una frase rota.
                _cabeza_aviso = re.sub(
                    r"\s+(?:PARA|DE|DEL|CON|EN|POR|Y|O)\s*$", "", _cabeza_aviso.strip()
                ) or _cabeza_aviso
                # La presentación («cap») no va en el nombre del medicamento.
                _mostrado = re.sub(
                    r"\s+(?:PARA|DE|DEL|CON|EN|POR|Y|O)\s*$",
                    "",
                    # Sin el segmento ni el relleno: «No tengo AZITROMICINA EN PEDIATRICA»
                    # (provider 36, 2026-12-16 16:26).
                    _termino_para_mostrar(
                        _termino_sin_forma(nombre_pedido) or nombre_pedido
                    ).strip().upper(),
                ) or _termino_para_mostrar(
                    _termino_sin_forma(nombre_pedido) or nombre_pedido
                ).strip().upper()
                _par_alias = getattr(self, "alias_usado", None)
                # ── ¿FALTA UNA PALABRA DE NOMBRE O SOLO UNA VARIANTE? ────────────────
                #
                # «Aceite de romero» no está, pero el buscador devolvía ACEITE CREMOSO
                # CHICCO, OZONEPIU ACEITE OZONIZADO y ACEITE DE COCO bajo el título ACEITE:
                # el cliente busca romero (o algo para el cabello) y recibe tres aceites
                # que no tienen nada que ver. Si lo que falta es una palabra del NOMBRE
                # —no una variante comercial (forte, plus, b12) ni una forma ni una dosis—
                # el medicamento NO está y no se lista nada.
                _falta_nombre = _faltan_del_nombre(_faltan_palabras)
                # EL MODELO PUEDE BUSCAR SIN EL CALIFICATIVO: «hierro bisglicinato 65 mg» se
                # buscó como «hierro 65 mg» y el aviso acabó siendo «De HIERRO 65 MG hay esto:»
                # con HIERRO SACAROSA y FERGANIC debajo — otra forma de hierro, ni el mismo
                # producto (provider 36, 2026-12-15). Si el cliente nombró una palabra que no
                # aparece en ningún título, el producto que pidió no está.
                # Solo con mensajes de UN producto: en una lista, las palabras de los demás
                # medicamentos también «faltarían» y vaciarían el grupo equivocado.
                _texto_cli = " ".join(str(getattr(self, "texto_cliente", "") or "").split())
                if len(_texto_cli.split()) <= 8:
                    _faltan_cli = _faltan_del_nombre(
                        [
                            w
                            for w in _normalizar_tildes(_texto_cli.lower()).split()
                            if len(w) >= 5
                            and not re.search(r"\d", w)
                            and w not in _MULETILLAS_CONVERSACION
                            and w not in _PRESENTACION
                            and w not in _ORIGEN_NO_PRODUCTO
                            # La FORMA es cómo viene, no qué es: el catálogo escribe
                            # «AZITROMICINA 200MG/5ML» y el cliente pide «jarabe».
                            and not _es_forma_farmaceutica(w)
                            # «AZITROMICINA PEDIÁTRICA»: el segmento tampoco es el nombre, y
                            # el catálogo la titula «AZITROMICINA 200MG/5ML» (provider 36,
                            # 2026-12-16 16:20: negó una presentación que sí tiene).
                            and w not in _ATRIBUTOS_NO_PRODUCTO
                            and w not in _ORIGEN_NO_PRODUCTO
                            # «Buena TARDE PRECIO de la azitromicina»: las palabras de la
                            # consulta no son del nombre. Sin esto la búsqueda se marcaba
                            # «falta del NOMBRE [tarde, precio]» y se descartaba el producto
                            # que sí estaba (provider 36, 2026-12-16 21:00).
                            and w not in _PALABRAS_DE_CONSULTA_TOOLS
                            and not re.search(
                                rf"(?<![a-z0-9]){re.escape(w)}(?![a-z0-9])", _titulos_p
                            )
                            and not any(
                                difflib.SequenceMatcher(None, w, t).ratio() >= 0.85
                                for t in _titulos_p.split()
                                if len(t) >= 4
                            )
                        ]
                    )
                    if _faltan_cli:
                        _falta_nombre = list(dict.fromkeys(_falta_nombre + _faltan_cli))
                        logger.info(
                            "buscar_medicamento: '%s' — el cliente pidió %s y no está en "
                            "ningún título", nombre_pedido, _faltan_cli,
                        )
                # Lo único que falta es una SAL («acetato») o una variante: el fármaco es el
                # mismo y negarlo es contradecir la lista que viene debajo.
                if not _falta_nombre and not (_par_alias_previo := getattr(self, "alias_usado", None)):
                    logger.info(
                        "buscar_medicamento: '%s' — lo que falta (%s) no es una palabra de "
                        "nombre; no se niega nada", nombre_pedido, _faltan_palabras,
                    )
                    self.aviso_variante = ""
                    _saltar_aviso_variante = True
                _par_alias = getattr(self, "alias_usado", None)
                if _saltar_aviso_variante:
                    pass
                elif _falta_nombre and not (_par_alias and _par_alias[1] != _par_alias[0]):
                    self.aviso_variante = f"⚠️ No tengo {_mostrado}."
                    self.no_hay_con_ese_nombre = True
                    self.nombres_ausentes.add(_clave_busqueda(nombre_pedido))
                    self.nombres_ausentes.add(_clave_busqueda(nombre))
                    logger.info(
                        "buscar_medicamento: '%s' — falta del NOMBRE %s; no se listan "
                        "otros productos que solo comparten '%s'",
                        nombre_pedido, _falta_nombre, _cabeza_aviso.strip(),
                    )
                elif _par_alias and _par_alias[0] and _par_alias[1] != _par_alias[0]:
                    self.aviso_variante = (
                        f"⚠️ No tengo {_par_alias[0]}. Lo tengo como {_par_alias[1]}:"
                    )
                else:
                    self.aviso_variante = (
                        f"⚠️ No tengo {_mostrado}. De {_cabeza_aviso.strip()} tengo:"
                    )
                logger.info(
                    "buscar_medicamento: '%s' — no está en ningún título: %s",
                    nombre_pedido, _faltan_palabras,
                )

        # ── ¿ESTOS PRODUCTOS SON UNA SUSTITUCIÓN POR PRINCIPIO ACTIVO? ────────────────
        #
        # Solo si el registro oficial resolvió el término en ESTA búsqueda y NINGÚN título
        # lleva las palabras del fármaco pedido (ASAPROL → ASPIRINIL, CARDIPIRINA…).
        if products and self.principio_activo_resuelto:
            _palabras = [
                w
                for w in _normalizar_tildes((_termino_sin_forma(nombre_pedido) or "").lower()).split()
                if len(w) >= 4 and w not in _MULETILLAS_CONVERSACION
            ]
            _titulos = " ".join(
                _normalizar_tildes(str(p.get("producto") or p.get("nombre") or "").lower())
                for p in products
            )
            if _palabras and not all(w in _titulos for w in _palabras):
                # SIN LA MULETILLA NI LA FORMA: «No tengo DISPONIBLE BENUTREX AMPOLLA» — el
                # cliente escribió «tendrá disponible Benutrex ampolla» (provider 36,
                # 2026-12-26). La forma ya la cubre `aviso_forma`.
                _nombre_aviso = _termino_para_mostrar(
                    _termino_sin_forma(nombre_pedido) or nombre_pedido
                ).strip().upper() or nombre_pedido.strip().upper()
                self.sustitucion_pa = (
                    f"⚠️ No tengo {_nombre_aviso}. Por principio activo "
                    f"({', '.join(self.principio_activo_resuelto)}) tengo:"
                )
                logger.info(
                    "buscar_medicamento: '%s' → sustitución por principio activo %s",
                    nombre_pedido, self.principio_activo_resuelto,
                )

        # SIN UNIDAD TAMBIÉN ES UNA DOSIS: «tienen eutirox de 100» no tiene «mcg» y se quedaba
        # sin dosis, así que el backstop no avisaba de que la de 100 no existe cuando el catálogo
        # solo tiene 50/75/125/150 mcg (provider 36, 2026-12-21).
        self.dosis_pedida_turno = (
            _extraer_dosis(nombre_pedido) or _dosis_sin_unidad(nombre_pedido) or ""
        )
        self.busqueda_en_turno = True

        # ¿Se están mostrando MENOS opciones de las que el catálogo tiene para esa molécula?
        # Se acumulan en una LISTA del turno: `aviso_forma` es por búsqueda y se pisa en cada
        # medicamento, así que en un mensaje con seis solo sobrevivía el último.
        _aviso_eq = await self._aviso_menos_opciones(nombre_pedido, list(products))
        if _aviso_eq:
            self.avisos_equivalencias.append(_aviso_eq)
        if self.aviso_forma:
            # La forma pedida no está con ese nombre, pero puede estar bajo una MARCA
            # ('metronidazol óvulos' → OVUMET 500MG X 10OVU). Se suman esas
            # presentaciones y el aviso dice de dónde salen.
            por_marca = (
                await self._marcas_en_la_forma(nombre, self._forma_del_pedido(nombre))
                if self._rescates_caros_permitidos()
                else []
            )
            if por_marca:
                familia_ped, etiqueta_ped = self._forma_del_pedido(nombre)
                droga = _termino_sin_forma(nombre).upper()
                nombres = ", ".join(
                    _titulo_de_producto(p).split(" X ")[0][:38] for p in por_marca
                )
                products = list(products) + por_marca
                self.aviso_forma = (
                    f"⚠️ No tengo {droga} en {etiqueta_ped} con ese nombre. "
                    f"En {etiqueta_ped} tengo: {nombres}."
                )
                logger.info(
                    "buscar_medicamento: '%s' — %d presentación(es) de la forma pedida "
                    "encontradas por marca", nombre, len(por_marca),
                )
            _fam_neg, _etq_neg = self._forma_del_pedido(nombre)
            if _fam_neg and _etq_neg and "no tengo" in self.aviso_forma.lower():
                self.formas_negadas.add(_fam_neg)
                logger.info(
                    "buscar_medicamento: '%s' — forma '%s' queda como no disponible en el turno",
                    nombre, _etq_neg,
                )
            logger.info(
                "buscar_medicamento: '%s' — %d productos tras acotar a la forma · %s",
                nombre, len(products), self.aviso_forma,
            )
        # Se cachea TAMBIÉN el aviso de forma: el backstop de receta compone el título y el
        # encabezado con `runtime.aviso_forma`, y al reutilizar solo los productos el aviso
        # se perdía. Caso real (provider 05, 2026-11-07): "y de la buscapina grageas"
        # contestó con la AMPOLLA sin decir que grageas no hay.
        # Bajo las DOS claves: el backstop pide 'buscapina grageas' (con forma) y aquí el
        # término ya es el sustantivo 'buscapina'. Con una sola clave el cache nunca acertaba
        # y la búsqueda se repetía (visto en producción, provider 05, 2026-11-08).
        for _clave_cache in {_clave_busqueda(nombre), _clave_busqueda(nombre_pedido)}:
            if _clave_cache:
                # El aviso de sustitución viaja CON los productos: al reutilizar la lista
                # (backstop de receta) se perdía y el encabezado volvía a «ACIDO»
                # (provider 36, 2026-12-12 18:37).
                self.busquedas_previas[_clave_cache] = (
                    list(products), self.aviso_forma, self.sustitucion_pa,
                    self.aviso_variante,
                )
        logger.info(
            "buscar_medicamento: cache del turno → %s (%d productos, aviso=%r)",
            sorted(self.busquedas_previas),
            len(products),
            self.aviso_forma[:60],
        )
        # Recordar el primer producto (para el backstop de carrito).
        # La lista puede quedar VACÍA aquí: `_aplicar_forma` descarta todo cuando la forma
        # pedida no está y deja la lista en cero con el aviso. `products[0]` reventaba con
        # IndexError y el turno moría EN SILENCIO (medido en vivo, provider 05, 2026-11-07:
        # "el precio de solunoval solución bucal" no recibió respuesta).
        self.last_product = products[0] if products else None
        # Lista completa de productos consultados (para el backstop de
        # contradicción: si el LLM niega disponibilidad pese a haber resultados,
        # reemplazamos su texto con la lista real).
        self.last_products = products
        self._acumular_productos_turno(products)
        # Con qué término se obtuvo esta lista. Los backstops componen el título con
        # `last_term`, así que si `last_term` cambia (búsqueda posterior sin resultados)
        # la lista queda huérfana y hay que invalidarla (ver el `if not products` arriba).
        self.last_products_term = nombre
        # Lista de opciones ORDENADA por precio (menor a mayor), tal como la
        # muestra _formatear_lista_productos: así "opción Z" se resuelve contra
        # el MISMO orden que el cliente vio.
        self.last_options = sorted(
            products,
            key=lambda p: (p.get("precio") if isinstance(p.get("precio"), (int, float)) else 0),
        )
        # Lista recién mostrada: sirve para preguntar por ella en este mismo turno.
        self.opciones_frescas = bool(self.last_options)
        # Si el LLM llamó handoff por un sin_resultados previo (basura), se
        # cancela: ahora SÍ hay productos que ofrecer.
        self._cancelar_handoff_por_no_disponible()
        # ── UNA SOLA PRESENTACIÓN + CANTIDAD DICHA = SE AGREGA, NO SE PREGUNTA ──
        #
        # El cliente escribió "quiero 1 caja de atamel forte": ya eligió producto (solo
        # hay uno) y ya dijo cuántas. Preguntarle "¿cuál de estas?" mostrando una única
        # opción es hacerle repetir lo que dijo; peor: su siguiente "listo" recibía
        # "tu pedido todavía está vacío".
        # Con DOS o más presentaciones NO se adivina: se ofrece la lista.
        _cant_auto = int(getattr(self, "cantidad_de_compra", 0) or 0)
        if _cant_auto and len(self.last_options) == 1:
            _unico = self.last_options[0]
            logger.info(
                "búsqueda '%s': UNA sola presentación y el cliente pidió %d — se agrega "
                "al carrito sin preguntar", nombre, _cant_auto,
            )
            _res_alta = await self._agregar_al_carrito(
                {
                    "productId": _unico.get("productId"),
                    "producto": _unico.get("producto"),
                    "cantidad": _cant_auto,
                }
            )
            if _res_alta.get("ok"):
                _it = _res_alta.get("item") or {}
                self.cantidad_de_compra = 0
                self.last_options = []
                self.auto_agregado_texto = (
                    f"✅ Agregado al carrito: {_it.get('producto')} ×{_it.get('cantidad')}\n\n"
                    "¿Buscas otro medicamento?"
                )
                await self._log_med_query(nombre, products, added_to_cart=True)
                return {
                    "ok": True,
                    "auto_agregado": True,
                    "item": _it,
                    "instrucciones": (
                        "YA se agregó al carrito (no vuelvas a llamar herramientas). "
                        "Responde EXACTAMENTE con este texto, sin agregar ni quitar nada:\n"
                        + self.auto_agregado_texto
                    ),
                }
        # El PROPÓSITO también puede venir solo en el mensaje del cliente: la capa de
        # comprensión devuelve el término ya limpio ('aceite') y sin esto no hay forma de
        # saber para qué lo quiere.
        if products and not self.proposito_pedido and self.texto_cliente:
            _txt_limpio, _prop_cliente = _sin_proposito(self.texto_cliente)
            _base_txt = (_termino_sin_forma(nombre) or nombre).strip().lower()
            if (
                _prop_cliente
                and _base_txt in _BASES_GENERICAS
                and _base_txt in _normalizar_tildes(_txt_limpio.lower())
            ):
                self.proposito_pedido = _prop_cliente
                logger.info(
                    "buscar_medicamento: '%s' — el cliente lo quiere «%s»",
                    nombre, _prop_cliente,
                )
        # «Aceite para hacer crecer el cabello»: si la base es un sustantivo genérico y el
        # cliente pidió un PROPÓSITO que el catálogo no cubre, no se listan productos
        # cualesquiera de esa base.
        if self.proposito_pedido and products:
            _base = (_termino_sin_forma(nombre) or nombre).strip().lower()
            if _base in _BASES_GENERICAS:
                self.aviso_variante = (
                    f"⚠️ No tengo {_base.upper()} {self.proposito_pedido}."
                )
                self.aviso_forma = self.aviso_variante
                self.no_hay_con_ese_nombre = True
                logger.info(
                    "buscar_medicamento: '%s' — base genérica con propósito «%s»: no se "
                    "listan productos sin relación", nombre, self.proposito_pedido,
                )
        # OTRA MOLÉCULA NO ENTRA. Se prefiere la lista vacía a cotizar dapagliflozina bajo el
        # nombre de empagliflozina; si TODAS fueran de otra molécula se dejan (mejor eso que
        # nada) y el guard de encabezados decidirá.
        if products and not es_alias:
            _propias = [
                p for p in products
                if not _es_otra_molecula(
                    nombre, str(p.get("producto") or p.get("nombre") or p.get("title") or "")
                )
            ]
            if _propias and len(_propias) < len(products):
                logger.info(
                    "buscar_medicamento: '%s' — %d producto(s) de OTRA molécula descartados",
                    nombre, len(products) - len(_propias),
                )
                products = _propias
        _ausentes = getattr(self, "nombres_ausentes", set())
        if (
            self.no_hay_con_ese_nombre
            or _clave_busqueda(nombre) in _ausentes
            or _es_subtermino_de_ausente(_clave_busqueda(nombre), _ausentes)
        ) and products and not getattr(self, "sustitucion_pa", ""):
            # LO QUE PIDIÓ NO EXISTE CON ESE NOMBRE: no se devuelve NINGÚN producto.
            #
            # EXCEPCIÓN: si el registro decidió que es una SUSTITUCIÓN POR PRINCIPIO ACTIVO
            # (`sustitucion_pa`), los productos del otro nombre SON la respuesta. Sin esto, los
            # cinco SACUBITRILO/VALSARTAN de «Neblum 50 mg» se descartaban aquí mismo por «solo
            # compartir una palabra genérica» y el turno acababa cotizando NEBIVOLOL, que era
            # una invención del modelo (provider 36, 2026-12-21 17:52).
            # «Aceite de romero» listaba ACEITE DE COCO, OZONEPIU y CHICCO solo por compartir
            # «aceite»; el cliente busca romero, no un aceite cualquiera (provider 36,
            # 2026-12-14). Es preferible «no lo tengo» a tres productos incoherentes.
            logger.info(
                "buscar_medicamento: '%s' — se descartan los %d productos que solo "
                "comparten una palabra genérica", nombre, len(products),
            )
            products = []
        await self._log_med_query(nombre, products, added_to_cart=False)
        instrucciones = self._formatear_instrucciones_busqueda(products, nombre)
        if self.aviso_forma:
            # El LLM tiene que DECIRLO: si no, el cliente ve una lista bajo el nombre de
            # la presentación que pidió, que es el fallo que se está corrigiendo.
            instrucciones = (
                "EMPIEZA tu respuesta EXACTAMENTE con esta línea, tal cual: "
                + self.aviso_forma
                + "\nDespués, la lista de lo que sí hay.\n\n"
                + instrucciones
            )
        return {
            "ok": True,
            "products": products,
            "provider": data.get("provider"),
            "instrucciones": instrucciones,
        }

    def _forma_del_pedido(self, nombre: str) -> tuple[str | None, str | None]:
        """La forma que pidió el cliente para ESTE medicamento.

        Primero en el término y, si ahí no está (el LLM busca solo con el fármaco), en la
        línea del mensaje del cliente donde aparece el medicamento. Se mira línea a línea
        para no aplicar la forma de otro medicamento de una lista.
        """
        familia, etiqueta = _forma_pedida(nombre)
        if familia:
            return familia, etiqueta
        texto = self.texto_cliente or ""
        if not texto:
            return None, None
        clave = _normalizar_tildes((nombre or "").lower()).split()
        if not clave:
            return None, None
        # CADA LÍNEA SIRVE PARA UN SOLO MEDICAMENTO. Con el mismo fármaco dos veces
        # ("precio de la buscapina amp" / "y de la buscapina grageas") la primera línea
        # contestaba por las dos: el segundo medicamento heredaba la forma del primero
        # ('inyectable') y el aviso "no tengo grageas" no salía nunca (medido en vivo,
        # provider 05, 2026-11-08).
        for linea in re.split(r"[\n;,]|\s+y\s+", texto):
            if not _linea_menciona(linea, clave[0]):
                continue
            marca_linea = _normalizar_tildes(linea.strip().lower())
            if marca_linea in self.lineas_forma_usadas:
                continue
            familia, etiqueta = _forma_pedida(linea)
            if familia:
                self.lineas_forma_usadas[marca_linea] = clave[0]
                return familia, etiqueta
        # SEGUNDA VUELTA: la línea que YA usó ESTE MISMO medicamento. Sin esto, la segunda
        # búsqueda del mismo término en el turno se quedaba sin forma pedida: «Diclofenac
        # inyectable» daba 1 ampolla y el siguiente «diclofenac» devolvía las 9 presentaciones
        # —tabletas, gel, crema, colirio— y reemplazaba `last_options` (provider 36,
        # 2026-12-26 17:13). Se prefiere siempre una línea libre, para no romper el caso de dos
        # medicamentos distintos escritos en líneas distintas.
        for linea in re.split(r"[\n;,]|\s+y\s+", texto):
            if not _linea_menciona(linea, clave[0]):
                continue
            marca_linea = _normalizar_tildes(linea.strip().lower())
            if self.lineas_forma_usadas.get(marca_linea) != clave[0]:
                continue
            familia, etiqueta = _forma_pedida(linea)
            if familia:
                return familia, etiqueta
        return None, None

    # CACHÉ DE MARCAS POR PRINCIPIO, COMPARTIDA ENTRE TURNOS.
    #
    # El modelo no contestaba en 4 s y el turno pagaba la espera en cada búsqueda
    # («ácido fólico jarabe» y luego «ácido fólico gotas»: 7 s + 6 s en el mismo turno).
    # Las marcas de un principio activo no cambian de un turno a otro: se guardan una hora.
    _MARCAS_TTL_S = 3600
    _marcas_cache: dict[str, tuple[float, list[str]]] = {}

    # LABORATORIOS QUE APARECEN AL FINAL DE CASI TODO TÍTULO.
    #
    # El modelo los devolvía como «marcas comerciales» de un principio activo
    # (ácido fólico → ['Folacina', 'Foliamin', 'Folvite', 'Calox', 'Genven']) y al buscar
    # 'Genven' en el catálogo entraba CUALQUIER producto de ese laboratorio: a la pregunta
    # «¿tendrán ácido fólico jarabe?» el agente contestó «en jarabe tengo:
    # CETIRIZINA 1MG/ML 60CC JBE GENVEN» — un antialérgico (provider 36, 2026-12-13).
    _LABORATORIOS = {
        "genven", "calox", "leti", "saga", "drotaca", "distrilab", "klinos", "valmorca",
        "farmalab", "siegfried", "biotech", "laproff", "tiaris", "tiaras", "plusandex",
        "rower", "bayer", "pfizer", "novartis", "roche", "mk", "gsk", "sanofi", "elea",
        "pharmalab", "drotafarma", "drotasfar", "blue", "medical", "natural", "systems",
        "elmor", "el", "mor", "farma", "sante", "la", "aless", "felirni", "genfar",
        "tecnoquimicas", "chinoin", "lef", "lemery", "procap", "ifarbo", "elder",
    }

    async def _marcas_comerciales_de(self, principio: str) -> list[str]:
        """Marcas comerciales conocidas de un principio activo (para buscarlas en catálogo).

        Devuelve [] si el modelo no sabe o falla: el silencio es preferible a inventar una
        marca. Las marcas NO se ofrecen por sí solas — `_marcas_en_la_forma` exige que la
        marca exista de verdad en el catálogo y en la forma pedida.
        """
        principio = (principio or "").strip().lower()
        if len(principio) < 4:
            return []
        # CACHÉ POR PRINCIPIO: una sola consulta al modelo por fármaco en el turno.
        cache_marcas = getattr(self, "marcas_principio", None)
        if cache_marcas is None:
            cache_marcas = {}
            self.marcas_principio = cache_marcas
        if principio in cache_marcas:
            return list(cache_marcas[principio])
        guardadas = self._marcas_cache.get(principio)
        if guardadas and time.monotonic() - guardadas[0] < self._MARCAS_TTL_S:
            cache_marcas[principio] = list(guardadas[1])
            return list(guardadas[1])
        try:
            # TOPE DE 4 s: esta consulta es un extra (buscar el fármaco bajo una marca
            # comercial) y costaba 9 s de los 31 s de una pregunta de UN medicamento
            # («ácido fólico jarabe», provider 36, 2026-12-13). Si el modelo no contesta a
            # tiempo se sigue sin marcas: el aviso de formas ya está dado.
            reply = await asyncio.wait_for(
                self._ctx.llm.complete(
                [
                    {
                        "role": "user",
                        "content": (
                            f"Enumera hasta 5 MARCAS COMERCIALES de '{principio}' que se "
                            "vendan en farmacias de Venezuela (por ejemplo, para "
                            "'metronidazol' podría ser 'Ovumet'). Una por línea, SOLO el "
                            "nombre de la marca, sin dosis, sin presentación y sin "
                            "explicaciones. Si no conoces ninguna, responde exactamente "
                            "'NINGUNA'."
                        ),
                    }
                ],
                    tools=None,
                ),
                timeout=2.5,
            )
            crudo = (reply.content or "").strip()
        except asyncio.TimeoutError:
            logger.info("marcas de '%s': el modelo no contestó en 2,5 s — se sigue sin marcas", principio)
            cache_marcas[principio] = []
            return []
        except Exception as exc:  # noqa: BLE001
            logger.warning("marcas de '%s': el LLM falló (%s)", principio, exc)
            return []
        if not crudo or "ninguna" in crudo.lower()[:40]:
            return []
        marcas: list[str] = []
        for linea in crudo.splitlines():
            limpio = re.sub(r"^[\s\-*•\d.)]+", "", linea).strip(" \"'.,;:")
            limpio = re.sub(r"[^A-Za-zÁÉÍÓÚÑáéíóúñ ]+", "", limpio).strip()
            # Solo la marca: si la línea trae explicación ("Ovumet - óvulos de ..."), se
            # queda la primera palabra significativa.
            palabras = [w for w in limpio.split() if len(w) >= 4]
            if not palabras:
                continue
            marca = palabras[0]
            if marca.lower() in {"marca", "generico", "genérico", "ejemplo", "para", "como"}:
                continue
            if marca.lower() in self._LABORATORIOS:
                # Es un laboratorio, no una marca del fármaco.
                continue
            if marca.lower() not in {m.lower() for m in marcas}:
                marcas.append(marca)
        logger.info("marcas comerciales de '%s': %s", principio, marcas[:5])
        cache_marcas[principio] = marcas[:5]
        self._marcas_cache[principio] = (time.monotonic(), marcas[:5])
        return marcas[:5]

    async def _marcas_en_la_forma(
        self, nombre: str, forma: tuple[str | None, str | None] | None
    ) -> list[dict[str, Any]]:
        """Productos de la MISMA forma pedida que son el fármaco bajo una marca comercial.

        Se verifica en el catálogo: la marca tiene que aparecer en el título y el título
        tiene que ser de la forma pedida (óvulos, crema…). Máximo 3, sin repetir.
        """
        if not self._provider_id:
            return []
        familia, _etiqueta = forma or (None, None)
        if not familia:
            return []
        principio = _termino_sin_forma(nombre).strip().lower()
        if not principio:
            return []
        marcas = (
            await self._marcas_comerciales_de(principio)
            if self._dentro_del_presupuesto()
            else []
        )
        if not marcas:
            return []
        dentro: list[dict[str, Any]] = []
        vistos: set[str] = set()
        for marca in marcas:
            try:
                data = await self._ctx.crm.get_products(
                    self._provider_id, q=marca, limit=10
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("marca '%s': fallo consultando el catálogo (%s)", marca, exc)
                continue
            for p in data.get("products") or []:
                titulo = _titulo_de_producto(p)
                titulo_n = _normalizar_tildes(titulo.lower())
                # La marca se busca en el NOMBRE del producto y NO en el laboratorio que va al
                # final del título: 'GENVEN' está en «CETIRIZINA 1MG/ML 60CC JBE GENVEN» pero
                # eso no lo convierte en una presentación de ácido fólico.
                _tokens_titulo = titulo_n.split()
                _nombre_producto = " ".join(_tokens_titulo[:-1]) or titulo_n
                if _normalizar_tildes(marca.lower()) not in _nombre_producto:
                    continue
                if _FAMILIA_DE_FORMA.get(_etiqueta_de_forma(titulo) or "") != familia:
                    continue
                clave = str(p.get("id") or titulo)
                if clave in vistos:
                    continue
                vistos.add(clave)
                dentro.append(p)
                logger.info(
                    "marca del principio activo en la forma pedida: '%s' (%s) → %s",
                    principio, familia, titulo[:50],
                )
            if len(dentro) >= 3:
                break
        return dentro[:3]

    def _normalizar_equivalentes(self, eq: dict[str, Any]) -> list[dict[str, Any]]:
        """Adapta las alternativas del endpoint al contrato interno de productos.

        El endpoint devuelve `{id, nombre, precio, precioBs, principiosActivos, dosis, forma,
        match}`; el resto del turno (lista, carrito, `last_options`) espera
        `{producto, nombre, precio, precioBs, productId}`. Se conserva `match` para que el
        mensaje distinga «mismo PA, dosis y presentación» de «mismo PA y dosis, otra forma».
        """
        salida: list[dict[str, Any]] = []
        for a in (eq.get("alternativas") or []):
            nombre = str(a.get("nombre") or "").strip()
            if not nombre:
                continue
            salida.append(
                {
                    "producto": nombre,
                    "nombre": nombre,
                    "productId": a.get("id"),
                    "precio": a.get("precio"),
                    "precioBs": a.get("precioBs"),
                    "principiosActivos": a.get("principiosActivos") or [],
                    "dosis": a.get("dosis"),
                    "forma": a.get("forma"),
                    "match": a.get("match"),
                }
            )
        return salida

    async def _rescate_con_el_texto_del_cliente(
        self, nombre: str
    ) -> tuple[str | None, list[dict[str, Any]]]:
        """Busca con los fármacos que el CLIENTE nombró en su mensaje (hasta dos intentos).

        Devuelve `(termino_encontrado, productos)`. Solo tokens que parezcan medicamento de
        verdad y que no sean ya el término buscado. El catálogo decide: si con ese token hay
        productos, se usan.
        """
        if not self._provider_id:
            return None, []
        texto = (self.texto_cliente or "").strip()
        if not texto:
            return None, []
        normal = _normalizar_tildes(texto.lower())
        candidatos: list[str] = []
        from app.turn import _ACCESORIOS_DE_APLICACION  # noqa: PLC0415 — import local

        for w in re.findall(r"[a-zñ][a-zñ0-9]{4,}", normal):
            if w in _MULETILLAS_CONVERSACION or w in _PALABRAS_FUNCIONALES:
                continue
            if w in _PRESENTACION or w in _ATRIBUTOS_NO_PRODUCTO or w in _NO_PRODUCTO_COMUN:
                continue
            # EL AGUA NI LA JERINGA RESCATAN UNA BÚSQUEDA VACÍA. «tienen la becentacir en
            # ampolla de 250 mg con el agua la jeringa»: Becentacir no está, el rescate
            # encontraba 'jeringa' en el catálogo y cotizaba seis jeringas (y una semaglutida
            # prellenada) como respuesta a una consulta de penicilina (provider 36,
            # 2026-12-28 12:00).
            if w in _ACCESORIOS_DE_APLICACION:
                continue
            if w in _normalizar_tildes(nombre.lower()):
                continue
            if w not in candidatos:
                candidatos.append(w)
        # del final al principio: lo que el cliente pide suele ir al final
        for token in reversed(candidatos[-6:]):
            if not _termino_es_medicamento_plausible(token):
                continue
            try:
                data = await self._ctx.crm.get_products(self._provider_id, q=token, limit=20)
            except Exception:  # noqa: BLE001
                return None, []
            cand = _dedupe_por_nombre(data.get("products") or [])
            encontrados = filtrar_relevantes(token, cand)
            if encontrados:
                logger.info(
                    "buscar_medicamento: '%s' sin resultados — el cliente nombró '%s' y el "
                    "catálogo SÍ lo tiene (%d productos); se usa ese término",
                    nombre, token, len(encontrados),
                )
                self.last_term = token
                return token, encontrados
        return None, []

    async def _buscar_por_principio_activo(self, nombre: str) -> list[dict[str, Any]]:
        """Si la marca no está en el catálogo, pide al LLM el PRINCIPIO ACTIVO
        (p. ej. 'depomedrol' → 'metilprednisolona') y lo busca en el catálogo.

        Devuelve los productos del principio activo, o [] si no se puede
        mapear/consultar. Nunca alucina: si el LLM no da un principio activo
        plausible, se devuelve vacío (el agente niega honestamente).
        """
        if not self._provider_id:
            return []
        # ── 1) REGISTRO OFICIAL (determinista) ──────────────────────────────────────
        # El CRM resuelve el principio activo en `medicamentos_inhrr` (22.811 registros,
        # 12.341 vigentes) y lo cruza contra el catálogo ENRIQUECIDO del tenant por
        # principio activo + dosis + forma. Mismo dato que se buscaba con el LLM, pero sin
        # adivinar: 'fentioina' (typo) o 'loganil' resuelven igual, y 'vivacina' no resuelve
        # porque no está en el registro.
        #
        # Este camino NO necesita el candado de alias curados: el alias existía porque el
        # LLM inventaba el principio activo ("la misma palabra dio tres principios distintos
        # en tres turnos"). Aquí la fuente es el registro oficial.
        self.equivalente_match = None
        self.principio_activo_resuelto = []
        try:
            eq = await self._ctx.crm.get_equivalente(self._provider_id, nombre)
        except Exception as exc:  # noqa: BLE001 — nunca romper el turno por esto
            logger.warning("principio activo: endpoint equivalente falló (%s)", exc)
            eq = {}
        alternativas_oficiales = self._normalizar_equivalentes(eq)
        # ── LA DOSIS PEDIDA NO ESTÁ, PERO EL FÁRMACO SÍ ────────────────────────────────
        #
        # «tienen Neblum de 50 mg» (provider 36, 2026-12-19): el registro resuelve
        # NEBLUM 50 → sacubitrilo/valsartán, y el cruce devuelve 0 alternativas porque
        # NINGUNA es de 50 mg — pero hay 9 presentaciones de 24,3, 49, 97… mg. Sin esto el
        # agente contestaba «no lo tengo / son cosas distintas» y el cliente se quedaba sin
        # saber ni qué es NEBLUM ni qué hay.
        _pa_eq = [str(x) for x in (eq.get("principioActivo") or []) if str(x).strip()]
        _por_dosis = (eq.get("presentaciones") or {}).get("porDosis") or {}
        if not alternativas_oficiales and _pa_eq and _por_dosis:
            _consulta = " ".join(_pa_eq)
            try:
                _d_pa = await self._ctx.crm.get_products(
                    self._provider_id, q=_consulta, limit=20
                )
            except Exception:  # noqa: BLE001
                _d_pa = {}
            _prods_pa = filtrar_relevantes(
                _consulta,
                _dedupe_por_nombre(_d_pa.get("products") or []),
                permitir_typo=not es_alias,
            )
            # EL CATÁLOGO TITULA «SACUBITRILO/VALSARTAN» CON BARRA y la consulta por texto
            # hace AND de las palabras: «valsartan sacubitrilo» devuelve CERO. Se reintenta
            # token por token y se unen los resultados.
            if not _prods_pa:
                for _tok in _pa_eq[:2]:
                    try:
                        _d_tok = await self._ctx.crm.get_products(
                            self._provider_id, q=_tok, limit=20
                        )
                    except Exception:  # noqa: BLE001
                        continue
                    _cand_tok = filtrar_relevantes(
                        _tok, _dedupe_por_nombre(_d_tok.get("products") or []),
                        permitir_typo=not es_alias,
                    )
                    # Solo sirve si el producto nombra TAMBIÉN el otro componente: si no,
                    # se ofrecería valsartán suelto como si fuera la combinación.
                    for p in _cand_tok:
                        _titulo_p = _normalizar_tildes(
                            str(p.get("producto") or p.get("nombre") or "").lower()
                        )
                        if all(
                            _normalizar_tildes(x) in _titulo_p for x in _pa_eq if len(x) >= 4
                        ) and p not in _prods_pa:
                            _prods_pa.append(p)
            if _prods_pa:
                def _orden_dosis(clave: str) -> float:
                    """«24.3 mg» → 24.3; «sin dosis» → al final. `float("sin")` reventaba el
                    turno ENTERO (silencio para el cliente, medido 2026-12-21 14:48)."""
                    try:
                        return float(str(clave).split()[0].replace(",", "."))
                    except (ValueError, IndexError):
                        return 1e9

                _dosis_disp = ", ".join(sorted(_por_dosis, key=_orden_dosis))
                self.principio_activo_resuelto = _pa_eq
                self.sustitucion_pa = (
                    f"⚠️ No tengo {nombre.strip().upper()}. Es {', '.join(_pa_eq).upper()}; "
                    f"de la dosis que pides no hay, y de eso tengo en: {_dosis_disp}:"
                )
                logger.info(
                    "principio activo: '%s' → %s; la dosis pedida no está, se ofrecen %d "
                    "presentación(es) en %s", nombre, _pa_eq, len(_prods_pa), _dosis_disp,
                )
                return _prods_pa

        if alternativas_oficiales:
            self.equivalente_match = (
                (eq.get("alternativas") or [{}])[0].get("match")
            )
            self.principio_activo_resuelto = list(eq.get("principioActivo") or [])
            logger.info(
                "principio activo: '%s' → %s (%d alternativa(s), match=%s)",
                nombre, self.principio_activo_resuelto, len(alternativas_oficiales),
                self.equivalente_match,
            )
            return alternativas_oficiales

        # ── 2) LEGADO: alias curado + LLM ───────────────────────────────────────────
        # Solo si el registro oficial no reconoció el término. Se mantiene el candado
        # original sin relajarlo.
        from app import aliases as _aliases

        if not _aliases.es_alias(nombre):
            logger.info(
                "principio activo: '%s' no está en la tabla de alias curada — no se adivina",
                nombre,
            )
            return []
        try:
            reply = await self._ctx.llm.complete(
                [
                    {
                        "role": "user",
                        "content": (
                            f"El medicamento '{nombre}' es una MARCA comercial. "
                            "Responde SOLO con el principio activo genérico en "
                            "español (nombre científico, sin marca), en minúsculas "
                            "y sin puntuación. Ejemplo: 'depomedrol' → "
                            "'metilprednisolona'; 'atamel' → 'paracetamol'; "
                            "'buscapina' → 'hioscina'. Si no conoces el principio "
                            "activo, responde exactamente 'desconocido'. "
                            "NO ADIVINES por parecido con otra palabra ni por lo que "
                            "suene: si no estás seguro de que esa marca exista en "
                            "Venezuela, responde exactamente 'desconocido'."
                        ),
                    }
                ],
                tools=None,
            )
            principio = (reply.content or "").strip().lower()
            if not principio or principio == "desconocido":
                return []
            # Limpiar: quitar ruido del modelo.
            principio = re.sub(r"[^a-záéíóúñü ]+", "", principio).strip()
            if len(principio) < 3 or principio == nombre.lower():
                return []
            # CONSERVAR LA DOSIS. El nombre de origen puede traer el mg ("esoz 40
            # mg", "atorvastatina 80 mg") y el LLM devuelve solo el principio
            # activo SIN ella ("omeprazol"). Buscar sin la dosis devolvía TODAS
            # las concentraciones mezcladas (20 y 40 mg en la misma lista — el
            # caso reportado de la receta "ESOZ 40 MG"). Se reinyecta la dosis
            # que el cliente ya pidió; si no traía, se busca igual que antes.
            dosis = _extraer_dosis(nombre)
            # Se anota el mapeo como INFERIDO: la respuesta no podrá afirmar
            # "«X» es <principio>", solo ofrecerlo preguntando.
            self.principio_inferido = (nombre.strip().lower(), principio)
            consulta = f"{principio} {dosis}".strip() if dosis else principio
            data = await self._ctx.crm.get_products(
                self._provider_id, q=consulta, limit=20
            )
            products = data.get("products") or []
            # Filtrar accesorios/insumos (jeringas, agujas, tiras): el principio
            # activo 'insulina' matchea la jeringa, que NO es el fármaco que el
            # cliente pidió. Si solo quedan accesorios, devolver [] para que el
            # agente diga honestamente que el medicamento no está disponible.
            filtrados = _filtrar_accesorios(products)
            # Si al añadir la dosis no queda NADA pero sin ella sí había
            # resultados, se devuelven los del principio activo: mejor ofrecer
            # las concentraciones disponibles (el cliente elige) que negar el
            # medicamento por una dosis que este catálogo no maneja.
            if not filtrados and dosis:
                data = await self._ctx.crm.get_products(
                    self._provider_id, q=principio, limit=20
                )
                filtrados = _filtrar_accesorios(data.get("products") or [])
            return filtrados
        except Exception as exc:
            logger.warning("principio activo: fallo al mapear '%s': %s", nombre, exc)
            return []

    def _formatear_instrucciones_busqueda(
        self, products: list[dict[str, Any]], termino: str = ""
    ) -> str:
        """Instrucciones que guían a la IA: si el principio activo tiene varias
        presentaciones con distinto miligramo/marca, primero pregunta cuál quiere
        (ser más amigable y preciso), en vez de soltar un grupo grande de
        resultados. (Mejora de consultas de medicamentos.)"""
        base = (
            "Cada producto trae 'precio' (USD) y 'precioBs' (bolívares, ya "
            "convertido con la tasa BCV). Presenta SIEMPRE ambos: '$' para "
            "USD y 'Bs' para bolívares. Nunca uses MXN/pesos. 2 decimales. "
            "INVENTA LO MÍNIMO: cita SOLO los productos que están en el catálogo "
            "('products'), con su nombre exacto y su precio EXACTO. NUNCA inventes "
            "el principio activo, laboratorios, marcas, precios ni presentaciones "
            "que no estén en 'products'. Si el catálogo trae UN solo producto, "
            "muestra SOLO ese producto y su precio; no inventes presentaciones ni "
            "composiciones adicionales. "
            # F14.3 — APERTURA SIN CONTRADICCIÓN. Caso real: el agente abría con
            # "No tengo SOLUNOVAL BUCAL" y acto seguido listaba los productos
            # encontrados (SOLUNOVAR, PINVEX). El cliente lee "no hay" y no ve la
            # lista. Si HAY resultados, el mensaje empieza por lo que SÍ tienes.
            "APERTURA: tienes productos ('products' NO está vacío), así que la "
            "respuesta EMPIEZA por ellos ('Lo más parecido que tengo es…' o "
            "'Tengo estas opciones:'). Está PROHIBIDO abrir o cerrar el mensaje "
            "con 'No tengo X', 'no lo tengo', 'no está disponible' o 'no lo "
            "encontré' cuando estos resultados existen: el 'no tengo el exacto' "
            "solo se escribe si NO hay ningún producto que mostrar. Puedes aclarar "
            "la diferencia DESPUÉS de la lista, en una línea (p. ej. \"no manejamos "
            "esa presentación, pero esto es lo mismo\")."
        )
        # Corrección de escritura: el cliente escribió mal el nombre y el
        # catálogo lo encontró con otra grafía. Se lo decimos al LLM para que lo
        # mencione ("asumí que buscabas X") — es lo que evita que el cliente vea
        # una lista de algo que no pidió y desconfíe.
        if self.corregido_desde and self.corregido_a:
            base += (
                f" OJO: el cliente escribió '{self.corregido_desde}' y en el catálogo "
                f"aparece como '{self.corregido_a}'. Empieza la respuesta confirmando "
                "la corrección en UNA línea amable (p. ej. "
                f"\"Asumí que buscas {self.corregido_a.upper()} 👍\") y luego muestra los "
                "productos. NUNCA digas que no lo tienes."
            )
        # Lista ya formateada (ordenada por precio, con 💊) para que el LLM la
        # cite literalmente en vez de inventar formato o datos.
        # EL ENCABEZADO DE UNA SUSTITUCIÓN ES EL PRINCIPIO ACTIVO, NO LA MARCA QUE PIDIÓ EL
        # CLIENTE. «Benutrex ampolla» encabezaba «BENUTREX» una lista de COMPLEJO B; se toma la
        # cabeza del primer título, como ya hace el pre-vuelo.
        _termino_lista = termino or "Resultados"
        if getattr(self, "principio_activo_resuelto", None) and products:
            _cabeza = _cabeza_comun_de_productos(products)
            if _cabeza:
                _termino_lista = _cabeza
        lista = _formatear_lista_productos(products, _termino_lista)
        # FORMATO OBLIGATORIO, con el cierre incluido. El agente corre con modelos
        # distintos (gpt-4o-mini, DeepSeek v4.1 Flash…): los más "creativos" reescribían la
        # lista —numerada con guiones, sin 💊, sin bloque de cierre— y el backstop tenía que
        # reemplazarla (medido: 'backstop formato: el LLM enumeró 5 productos sin el formato
        # canónico'). Se pide el bloque exacto y se prohíbe tocarlo; la frase suelta, si
        # hace falta, va ANTES.
        base += (
            " FORMATO OBLIGATORIO — devuelve este bloque TAL CUAL, sin reescribirlo:\n"
            f"{lista}\n"
            "👉 Para agregar al carrito: quiero X cajas de la opción Z\n"
            "   Ejemplo: quiero 2 cajas de la opción 3\n"
            "🛒 ¿Otro medicamento? Escríbeme el nombre y lo busco.\n"
            "✅ Cuando termines, escribe LISTO y te muestro el resumen de tu pedido.\n"
            "PROHIBIDO: cambiar 💊 por guiones o por '1)', unir el nombre y el precio en una "
            "línea, quitar el bloque de cierre, traducir, resumir o renumerar. Si necesitas "
            "decir algo (una corrección, un aviso), va en UNA línea ANTES del bloque."
        )
        # Extraer miligramos (mg) de cada producto para detectar presentaciones distintas.
        miligramos = _extraer_miligramos(products)
        marcas = _extraer_marcas(products)
        # Caso 1: varias presentaciones con distinto mg → preguntar antes de listar.
        if len(miligramos) >= 2:
            opciones = ", ".join(sorted(miligramos))
            return (
                base
                + " El usuario pidió un PRINCIPIO ACTIVO que existe en varias "
                "presentaciones con distinto miligramo: "
                + opciones
                + ". Abre con UNA línea amigable preguntando qué miligramo "
                "necesita y, DEBAJO, copia el bloque obligatorio completo (el cliente "
                "tiene que ver los precios; no lo sustituyas por la pregunta ni por un "
                "resumen). Cuando te responda, consulta de nuevo filtrando ese miligramo. "
                "Si ya dio el miligramo, no preguntes: muestra directamente lo que encaje."
            )
        # Distinto caso: varias marcas del mismo mg → sugerir elegir marca.
        if len(marcas) >= 2:
            return (
                base
                + " El principio activo está disponible en varias marcas. "
                "PRESENTA SOLO las marcas del catálogo real con su precio EXACTO "
                "(las de arriba). NUNCA inventes una marca o precio que no esté en "
                "el catálogo real."
            )
        return base

    async def _sugerir_generico(self, args: dict[str, Any]) -> dict[str, Any]:
        nombre = str(args.get("nombre") or "").strip()
        if not nombre:
            return {"ok": False, "error": "faltante", "detalle": "indica el medicamento"}
        if not self._provider_id:
            return {"ok": False, "error": "sin_provider", "detalle": "sin catálogo configurado"}
        # F15.1 (hueco nuevo, §1.2 del spec): esta era la SEGUNDA puerta al catálogo sin
        # candado — el modelo podía pedir genéricos de cualquier término que inventara y
        # el listado llegaba al cliente. Misma puerta que `buscar_medicamento`.
        _negado = await self._autorizar_busqueda(nombre)
        if _negado is not None:
            return _negado
        data = await self._ctx.crm.get_products(self._provider_id, q=nombre, limit=8)
        products = data.get("products") or []
        # Genéricos = los que tienen nombre generico distinto del nombre buscado
        genericos = [p for p in products if p.get("generico")]
        if not genericos:
            return {
                "ok": False,
                "error": "sin_generico",
                "detalle": "no encontré alternativas genéricas; ofrece el producto original",
            }
        return {
            "ok": True,
            "genericos": genericos,
            "instrucciones": "ofrece la opción genérica con su precio como alternativa más económica",
        }

    async def _info_provider(self) -> dict[str, Any]:
        if not self._provider_id:
            return {"ok": False, "error": "sin_provider", "detalle": "no hay farmacia configurada"}
        data = await self._ctx.crm.get_providers(self._provider_id)
        provider = data.get("provider") or data or {}
        if not provider:
            return {"ok": False, "error": "sin_provider_info", "detalle": "no hay info de la farmacia"}
        # Cachear las formas de pago del tenant (markdown) para el resumen.
        if provider.get("paymenType"):
            self.paymen_type = str(provider.get("paymenType"))
        if provider.get("hours"):
            self.provider_hours = str(provider.get("hours"))
        return {
            "ok": True,
            "provider": provider,
            "formaDePago": self.paymen_type,
            "horario": self.provider_hours,
            "instrucciones": (
                "responde con dirección, horario y ciudad de la farmacia. Si el "
                "cliente preguntó el HORARIO, cita el valor del campo 'hours' tal "
                "cual (es el horario real de ESTA farmacia) y NO ofrezcas pasar la "
                "consulta a un humano ni digas que no tienes la información. Si el "
                "cliente pregunta las formas de pago, cítalas y compártele la "
                "formaDePago."
            ),
        }

    # ------------------------------------------------------- carrito (FR-8) ---

    async def _agregar_al_carrito(self, args: dict[str, Any]) -> dict[str, Any]:
        # El cliente preguntó precios de varios productos: NO está eligiendo. Si el modelo (o
        # el backstop) intenta agregar, se le dice y no se toca el carrito.
        if getattr(self, "es_pregunta_de_ubicacion", False):
            logger.info("carrito: el cliente pregunta por la UBICACIÓN — no se agrega nada")
            return {
                "ok": False,
                "error": "no_es_una_eleccion",
                "detalle": (
                    "El cliente pregunta por la DIRECCIÓN / ubicación de la farmacia. Contesta "
                    "con la dirección y el horario; no agregues nada al carrito."
                ),
            }
        if getattr(self, "es_consulta_de_precio", False):
            logger.warning(
                "carrito: '%s' es una consulta de precios, no una elección — no se agrega %s",
                str(getattr(self, "texto_cliente", ""))[:40], args.get("producto"),
            )
            return {
                "ok": False,
                "error": "no_es_una_eleccion",
                "detalle": (
                    "el cliente está consultando precios, no eligiendo: dale la lista con "
                    "precios y espera a que pida una opción"
                ),
            }
        product_id = str(args.get("productId") or "").strip()
        producto = str(args.get("producto") or "").strip()
        cantidad_raw = args.get("cantidad")
        try:
            cantidad = max(1, int(cantidad_raw))
        except (TypeError, ValueError):
            return {
                "ok": False,
                "error": "cantidad_invalida",
                "detalle": "indica cuántas cajas/unidades quiere (número entero >= 1)",
            }
        if not product_id or not producto:
            return {
                "ok": False,
                "error": "faltante",
                "detalle": "producto y productId son obligatorios (debe venir de buscar_medicamento)",
            }
        # MULTI-TENANT / DEDUP del carrito: el LLM a veces pasa el NÚMERO DE
        # OPCIÓN como productId ('1','2','3'...) en vez del SKU real del catálogo,
        # y/o omite precioBs. Eso crea filas DUPLICADAS —mismo producto con otro
        # product_id— y subtotales sin Bs en el resumen. Si el productId es un
        # índice contra last_options (la lista real que el cliente vio, ordenada
        # por precio) o un SKU real, lo resolvemos al producto canónico para
        # deduplicar y garantizar precios USD+Bs reales.
        if self.last_options:
            resolved: dict[str, Any] | None = None
            if product_id.isdigit():
                idx = int(product_id) - 1
                if 0 <= idx < len(self.last_options):
                    resolved = self.last_options[idx]
            else:
                resolved = next(
                    (p for p in self.last_options if str(p.get("productId") or "") == product_id),
                    None,
                )
            if resolved is not None:
                sku = str(resolved.get("productId") or "").strip()
                if sku:
                    product_id = sku
                # Precios SIEMPRE del catálogo real (nunca del LLM).
                if resolved.get("precio") is not None:
                    args["precioUsd"] = resolved.get("precio")
                if resolved.get("precioBs") is not None:
                    args["precioBs"] = resolved.get("precioBs")
                if not producto:
                    producto = str(
                        resolved.get("producto")
                        or resolved.get("title")
                        or resolved.get("titulo")
                        or ""
                    )
                if resolved.get("presentacion") is not None:
                    args["presentacion"] = resolved.get("presentacion")
                if resolved.get("laboratorio") is not None:
                    args["laboratorio"] = resolved.get("laboratorio")
        # Idempotencia del backstop: este turno el backstop YA agregó este SKU
        # (con su cantidad correcta). Si el LLM vuelve a llamar agregar_al_carrito
        # con el mismo producto (confirmando la selección), NO lo re-suminamos:
        # cart_add haría ON CONFLICT ... cantidad + 1 y la cantidad saldría
        # doblada (pidió 1 caja y quedan 2). Devolvemos ok sin tocar el carrito.
        sku_final = str(product_id or "").strip()
        if sku_final and sku_final in self.backstop_added_skus:
            # G13: el backstop YA agregó este SKU en el turno → la acción ocurrió.
            self.carrito_agregado_turno = True
            return {
                "ok": True,
                "dedup": True,
                "item": {
                    "productId": sku_final,
                    "producto": producto,
                    "cantidad": cantidad,
                    "precioUsd": args.get("precioUsd"),
                    "precioBs": args.get("precioBs"),
                },
                "instrucciones": (
                    "confirma en una línea que quedó agregado (cantidad + producto). "
                    "Luego pregunta de forma breve si desea buscar otro medicamento "
                    "(SI/NO). No vuelvas a llamar agregar_al_carrito para lo mismo."
                ),
            }
        # IDEMPOTENCIA ENTRE TURNOS: el producto YA está en el carrito con la MISMA
        # cantidad que se pide ahora → el LLM está re-confirmando una selección que ya
        # se hizo, no agregando más unidades. Sin esto la cantidad se DOBLA.
        #
        # Caso real (provider 05, 2026-10): el cliente dijo "si" al resumen y el LLM
        # volvió a llamar agregar_al_carrito + finalizar_pedido en la misma ronda. El
        # carrito ya tenía 1 caja; cart_add (ON CONFLICT cantidad + EXCLUDED.cantidad)
        # la habría dejado en 2 — el cliente veía un resumen de $0,52 y el pedido
        # registrado cobraba $1,04. El `backstop_added_skus` de arriba solo cubre el
        # MISMO turno del backstop, no una re-confirmación en un turno posterior.
        #
        # Solo se deduplica si la cantidad coincide EXACTAMENTE: "quiero 2 más" sí es
        # un aumento legítimo y debe sumar.
        if sku_final:
            existentes = await self._ctx.store.cart_items(
                self._conv.id, session_hours=self._ctx.settings.cart_session_hours
            )
            for ex in existentes:
                if str(ex.product_id or "").strip() == sku_final and ex.cantidad == cantidad:
                    logger.info(
                        "agregar_al_carrito: '%s' ya está en el carrito con la misma "
                        "cantidad (%d) — no se duplica",
                        producto or sku_final, cantidad,
                    )
                    return {
                        "ok": True,
                        "dedup": True,
                        "item": {
                            "productId": sku_final,
                            "producto": ex.producto,
                            "cantidad": ex.cantidad,
                            "precioUsd": ex.precio_usd,
                            "precioBs": ex.precio_bs,
                        },
                        "instrucciones": (
                            "confirma en una línea que quedó agregado (cantidad + producto). "
                            "SI el cliente acaba de confirmar el pedido, llama "
                            "finalizar_pedido; NO vuelvas a llamar agregar_al_carrito "
                            "para lo mismo."
                        ),
                    }
        presentacion = str(args.get("presentacion") or "")
        laboratorio = str(args.get("laboratorio") or "")
        precio_usd = args.get("precioUsd")
        precio_bs = args.get("precioBs")
        # EL Bs FALTANTE SE RECUPERA DEL CATÁLOGO. `precioBs` no es `required` en el
        # schema de la tool, así que el LLM lo omite a menudo: medido en la BD, 7 de 32
        # filas de `bot_cart` quedaron sin Bs (22%), y `ver_carrito` las mostraba como
        # "Bs 0,00" con `(i.precio_bs or 0)`.
        #
        # El dato SÍ existe: el CRM devuelve `precioBs` en el 100% de los productos
        # (verificado: 10/10).
        #
        # DOS INTENTOS, por orden de fiabilidad:
        #   1) por productId — exacto, pero el LLM a veces INVENTA el id
        #      ('COLON VITAL LIFE X 6', 'tilodron-jbe-120ml' en la BD real), así que
        #      este camino puede no encontrar nada.
        #   2) por NOMBRE — el `producto` sí viene del catálogo. Se exige coincidencia
        #      exacta (normalizada) para no colgarle el precio de otro medicamento.
        #
        # Nunca se inventa: sin dato, se deja vacío y el formateador OMITE el monto en
        # vez de mostrar "Bs 0,00".
        if precio_bs is None and self._provider_id and (product_id or producto):
            try:
                data_bs = await self._ctx.crm.get_products(
                    self._provider_id, q=producto or product_id, limit=10
                )
                candidatos = data_bs.get("products") or []
                elegido = None
                # 1) por productId (SKU real del catálogo)
                if product_id:
                    elegido = next(
                        (c for c in candidatos
                         if str(c.get("productId") or "").strip() == str(product_id).strip()),
                        None,
                    )
                # 2) por NOMBRE EXACTO normalizado
                objetivo = _norm(producto) if producto else ""
                if elegido is None and objetivo:
                    elegido = next(
                        (c for c in candidatos
                         if _norm(str(c.get("producto") or c.get("nombre") or "")) == objetivo),
                        None,
                    )
                # 3) por RELEVANCIA ESTRICTA, con DOSIS COINCIDENTE y resultado ÚNICO.
                #
                #    Hace falta un tercer intento porque el CRM busca DIFUSO: al pedirle
                #    un nombre del carrito devuelve productos PARECIDOS pero no idénticos.
                #    Caso real: para 'COLON VITAL LIFE X 60 CAP WALIFE' devolvió FATSLIM,
                #    CASTAÑA DE INDIA, ALCACHOFA… (todos de la marca WALIFE).
                #
                #    PERO LA RELEVANCIA NO BASTA: medido, el matcher estricto acepta
                #    'ACETAMINOFEN 500MG TAB X 20 -ELTER-' como equivalente de
                #    'ACETAMINOFEN 650 MG X 10 TAB ELTER' (mismo fármaco y marca, DISTINTA
                #    concentración). Colgarle ese precio en Bs sería un precio FALSO —
                #    peor que omitirlo, que es el problema que estamos arreglando.
                #
                #    DOS CONDICIONES, ambas necesarias:
                #      a) SI el nombre del carrito trae dosis, el candidato debe traer la
                #         MISMA. Si el carrito no la trae ('TILODRIN JBE'), no se exige —
                #         exigirla ahí descartaba coincidencias correctas.
                #      b) El resultado debe ser ÚNICO. Varios candidatos que pasan el
                #         filtro significa ambigüedad (misma dosis, distinto tamaño de
                #         envase → distinto precio): mejor omitir el Bs que arriesgar.
                if elegido is None and producto:
                    dosis_obj = _extraer_dosis(producto)
                    matches = [
                        c for c in candidatos
                        if es_relevante_estricto(
                            producto, str(c.get("producto") or c.get("nombre") or "")
                        )
                        and (
                            not dosis_obj
                            or _extraer_dosis(
                                str(c.get("producto") or c.get("nombre") or "")
                            ) == dosis_obj
                        )
                    ]
                    if len(matches) == 1:
                        elegido = matches[0]
                    elif len(matches) > 1:
                        logger.info(
                            "agregar_al_carrito: %d candidatos ambiguos para '%s' — "
                            "no recupero el Bs (mejor omitirlo que arriesgar otro precio)",
                            len(matches), producto,
                        )
                if elegido is not None:
                    if elegido.get("precioBs") is not None:
                        precio_bs = elegido.get("precioBs")
                    if precio_usd is None and elegido.get("precio") is not None:
                        precio_usd = elegido.get("precio")
                    # Si el id del LLM era inventado, se guarda el SKU REAL del catálogo:
                    # así el carrito deduplica por producto y no por id alucinado.
                    sku_real = str(elegido.get("productId") or "").strip()
                    if sku_real and sku_real != str(product_id).strip():
                        logger.info(
                            "agregar_al_carrito: productId '%s' (no era un SKU) → '%s'",
                            product_id, sku_real,
                        )
                        product_id = sku_real
                    if precio_bs is not None:
                        logger.info(
                            "agregar_al_carrito: Bs recuperado del catálogo para "
                            "'%s' (Bs %s)", producto or product_id, precio_bs,
                        )
            except Exception as exc:
                # Best-effort: sin Bs el resumen lo omite, pero el carrito funciona.
                logger.warning(
                    "agregar_al_carrito: no pude recuperar el Bs de '%s': %s",
                    producto or product_id, exc,
                )
        item = await self._ctx.store.cart_add(
            self._conv.id,
            product_id,
            producto,
            presentacion,
            laboratorio,
            cantidad,
            float(precio_usd) if precio_usd is not None else None,
            float(precio_bs) if precio_bs is not None else None,
        )
        # G13: la acción de agregar al carrito SÍ ocurrió en este turno.
        self.carrito_agregado_turno = True
        # EL CARRITO CAMBIÓ DESPUÉS DEL RESUMEN: el flag `cart_summary_shown` debe
        # volver a False. Si no, el cliente que ya vio el resumen, agrega otra cosa y
        # dice "LISTO" finalizaría SIN ver el resumen actualizado — cerrando un pedido
        # cuyo detalle nunca vio. El propósito del flag es "el resumen MOSTRADO
        # corresponde al carrito ACTUAL", no "alguna vez se mostró un resumen".
        #
        # Caso real (provider 05, 2026-10): el cliente dijo "no" → vio el resumen →
        # dijo "si" y volvió a ver el MISMO resumen (el guard de finalizar lo exigía
        # porque `cart_summary_text` es por turno). Con el flag persistente, "si"
        # finaliza; pero si entre el resumen y el "si" agrega otra caja, hay que
        # re-resumir para que el detalle refleje lo que realmente va a comprar.
        if self._conv.cart_summary_shown:
            await self._ctx.store.update_conversation(
                self._conv.id, cart_summary_shown=False
            )
            self._conv.cart_summary_shown = False
        return {
            "ok": True,
            "item": {
                "producto": item.producto,
                "cantidad": item.cantidad,
                "precioUsd": item.precio_usd,
                "precioBs": item.precio_bs,
            },
            "instrucciones": (
                "confirma en una línea que quedó agregado (cantidad + producto). "
                "Luego pregunta de forma breve si desea buscar otro medicamento "
                "(SI/NO). No sumes todo el carrito en cada mensaje."
            ),
        }

    async def _actualizar_cantidad(self, args: dict[str, Any]) -> dict[str, Any]:
        product_id = str(args.get("productId") or "").strip()
        cantidad_raw = args.get("cantidad")
        try:
            cantidad = max(1, int(cantidad_raw))
        except (TypeError, ValueError):
            return {
                "ok": False,
                "error": "cantidad_invalida",
                "detalle": "indica cuántas cajas/unidades quiere (número entero >= 1)",
            }
        if not product_id:
            return {
                "ok": False,
                "error": "faltante",
                "detalle": "productId es obligatorio (debe venir de buscar_medicamento)",
            }
        item = await self._ctx.store.cart_set(
            self._conv.id, product_id, cantidad
        )
        if item is None:
            return {
                "ok": False,
                "error": "no_en_carrito",
                "detalle": "ese producto no está en el pedido; usa agregar_al_carrito",
            }
        return {
            "ok": True,
            "item": {
                "producto": item.producto,
                "cantidad": item.cantidad,
                "precioUsd": item.precio_usd,
                "precioBs": item.precio_bs,
            },
            "instrucciones": (
                "confirma en una línea la nueva cantidad del producto. "
                "Luego llama ver_carrito y presenta el resumen actualizado con "
                "los nuevos subtotales y total."
            ),
        }

    async def _ver_carrito(self) -> dict[str, Any]:
        items = await self._ctx.store.cart_items(
            self._conv.id, session_hours=self._ctx.settings.cart_session_hours
        )
        if not items:
            self.cart_summary_text = None
            return {
                "ok": True,
                "empty": True,
                "detalle": "el carrito está vacío; ofrécele buscar un medicamento",
            }
        # El Resumen del Pedido "cierra" este carrito: la siguiente consulta de
        # medicamento arranca uno nuevo (no acumula sobre este). Se persiste el
        # flag para que persista entre turnos (el resumen suele verse en un turno
        # y la consulta nueva llega en otro).
        await self._ctx.store.update_conversation(
            self._conv.id, cart_summary_shown=True
        )
        total_usd = sum((i.precio_usd or 0) * i.cantidad for i in items)
        total_bs = sum((i.precio_bs or 0) * i.cantidad for i in items)
        # ¿Algún ítem SIN Bs? `bot_cart` puede tenerlo en None (el LLM omitió el dato
        # al agregar). Mostrar "Bs 0,00" es un precio FALSO: el cliente creería que el
        # medicamento es gratis en bolívares. Cuando falta, se OMITE el monto en Bs de
        # esa línea (y del total) en vez de inventar un cero.
        hay_bs = all(i.precio_bs is not None for i in items)
        # Resumen determinista: cada producto con cantidad y subtotal en USD y
        # Bs, y el total en ambos. El LLM lo cita literal; turn.py lo usa como
        # backstop para que el monto en Bs y el subtotal por medicamento SIEMPRE
        # aparezcan, aunque el modelo omita el formato.
        bloque = []
        bloque.append("🛒 *Productos:*")
        for i in items:
            sub_usd = (i.precio_usd or 0) * i.cantidad
            bloque.append(f"•⁠  ⁠{i.producto}")
            bloque.append(f"  Cantidad: {i.cantidad}")
            if i.precio_bs is not None:
                sub_bs = i.precio_bs * i.cantidad
                bloque.append(
                    f"  Subtotal: ${_fmt_ve(sub_usd)} | Bs {_fmt_ve(sub_bs)}"
                )
            else:
                bloque.append(f"  Subtotal: ${_fmt_ve(sub_usd)}")
        bloque.append("")
        bloque.append("*Total:*")
        if hay_bs:
            bloque.append(f"${_fmt_ve(total_usd)} | Bs {_fmt_ve(total_bs)}")
        else:
            bloque.append(f"${_fmt_ve(total_usd)}")
        bloque.append("")
        # Formas de pago del tenant (multitenant): OBLIGATORIO mostrarlas en el
        # resumen del pedido. Vienen del campo `paymenType` (markdown) de
        # providers/{id} en Firestore que el dueño edita. Si no quedaron
        # cacheadas en este turno (el resumen suele pedirse en un turno distinto
        # al de la búsqueda), se recargan vía /api/bot/products (que devuelve
        # provider + paymenType + hours).
        pago = self.paymen_type
        if not pago and self._provider_id:
            try:
                data = await self._ctx.crm.get_products(self._provider_id, q="", limit=1)
                pago = str(data.get("paymenType") or "") or None
                if pago:
                    self.paymen_type = pago
                    self.provider_hours = str(data.get("hours")) or self.provider_hours
            except Exception:
                pago = None
        if pago:
            bloque.append("💳 *Formas de pago:*")
            bloque.append(pago)
            bloque.append("")
        # MÉTODO DE ENTREGA: el cliente eligió delivery (con dirección) o retiro en
        # farmacia ANTES de llegar al resumen. Se muestra siempre que haya elección,
        # para que el pedido quede sin ambigüedad sobre cómo se entrega.
        metodo = self._conv.delivery_method
        direccion = self._conv.delivery_address
        if not metodo and self.entrega_cerrada:
            # El pedido se cerró en este mismo turno y el estado ya se limpió: se
            # muestra la entrega con la que se cerró (snapshot), no se omite.
            metodo, direccion = self.entrega_cerrada
        if metodo == "delivery":
            bloque.append("🚚 *MÉTODO DE ENTREGA:*")
            bloque.append(f"Delivery — {direccion or ''}".rstrip(" —"))
            bloque.append("")
        elif metodo == "pickup":
            bloque.append("🏥 *MÉTODO DE ENTREGA:*")
            bloque.append("Retirar en Farmacia")
            bloque.append("")
        bloque.append(
            "¿Confirmas el pedido con un *SI*, o quieres agregar otro medicamento?"
        )
        self.cart_summary_text = "\n".join(bloque)
        # El resumen PREGUNTA "¿Confirmas el pedido con un *SI*, o quieres agregar otro
        # medicamento?". Desde aquí el pedido espera una decisión del cliente, y ese
        # estado tiene que sobrevivir al turno: sin él, el "No" repetía el resumen y el
        # "2" caía en el guard de opciones ("no coinciden con la última lista").
        await self.marcar_confirmacion_pendiente(True)
        return {
            "ok": True,
            "resumen_para_el_cliente": self.cart_summary_text,
            "items": [
                {
                    "producto": i.producto,
                    "cantidad": i.cantidad,
                    "precioUsd": i.precio_usd,
                    "precioBs": i.precio_bs,
                    "subtotalUsd": (i.precio_usd or 0) * i.cantidad,
                    "subtotalBs": (i.precio_bs or 0) * i.cantidad,
                }
                for i in items
            ],
            "totalUsd": total_usd,
            "totalBs": total_bs,
            "instrucciones": (
                "presenta el RESUMEN del pedido EXACTAMENTE como viene en "
                "`resumen_para_el_cliente` (cada producto con cantidad y "
                "subtotal en USD y Bs, y el total en ambos). NO cambies el "
                "formato ni omitas el monto en Bs."
            ),
        }

    async def _finalizar_pedido(self) -> dict[str, Any]:
        items = await self._ctx.store.cart_items(
            self._conv.id, session_hours=self._ctx.settings.cart_session_hours
        )
        if not items:
            return {
                "ok": False,
                "error": "carrito_vacio",
                "detalle": "no hay productos en el pedido; no puedes finalizar sin nada",
            }
        # Paso 7 (ADR-0007): registra el INTENTO de pedido en NEA ANTES de la nota del
        # CRM. Es el registro durable y auditable del pedido — así existe evidencia del
        # pedido aunque la nota best-effort del CRM falle. La confirmación explícita ya
        # ocurrió aguas arriba (backstop `_quiere_finalizar`/`_es_confirmacion_resumen`),
        # por eso el caso de uso se invoca con `confirmacion_explicita=True`. El id es
        # nuevo por cada finalización intencional (escenario C); la reserva es idempotente
        # por si el mismo intento se reintentara. NO afirma aceptación por la farmacia
        # (sostiene G13). Best-effort: no derriba el turno si el store falla.
        try:
            await ConfirmarPedidoUseCase(self._ctx.store).ejecutar(
                conversation_id=self._conv.id,
                items=items,
                order_attempt_id=nuevo_order_attempt_id(),
                confirmacion_explicita=True,
            )
        except Exception as exc:
            logger.warning("tools: no pude registrar el intento de pedido en NEA: %s", exc)
        # Registra el pedido como nota de la conversación en el CRM (FR-9) y
        # notifica a un humano para que lo procese.
        lineas = []
        for i in items:
            total_item = (i.precio_usd or 0) * i.cantidad
            lineas.append(f"- {i.cantidad}x {i.producto} (${total_item:.2f})")
        total = sum((i.precio_usd or 0) * i.cantidad for i in items)
        nota = "PEDIDO LISTO (cargado por el agente farmacéutico):\n" + "\n".join(lineas) + f"\nTotal: ${total:.2f}"
        try:
            await self._ctx.crm.put_ficha(
                self._crm_conv_id, {"resultado": "pedido", "notas": nota}
            )
        except Exception as exc:  # no derribe el turno: best-effort
            logger.warning("tools: no pude registrar pedido en el CRM: %s", exc)
        # G13: el pedido SÍ se finalizó en este turno (había items y se cerró).
        self.pedido_finalizado = True
        await self._ctx.store.cart_clear(self._conv.id)
        # El pedido queda CERRADO: la próxima consulta de medicamento arranca un
        # carrito nuevo en vez de acumular sobre el ya procesado. Esto es lo que
        # distingue "finalicé el pedido" de "solo vi el resumen y quiero seguir
        # agregando" (que mantiene el carrito vivo).
        await self._ctx.store.update_conversation(self._conv.id, cart_closed=True)
        # Si el Resumen del Pedido ya mostró las formas de pago (ver_carrito), NO
        # repetirlas en el mensaje final. SE LEE ANTES DE LIMPIAR EL FLAG: si se lee
        # después, `cart_summary_shown` ya estaría en False y el agente repetiría
        # siempre las formas de pago.
        summary_shown = bool(getattr(self._conv, "cart_summary_shown", False))
        try:
            conv_fresca = await self._ctx.store.get_or_create_conversation(
                self._conv.wa_identity
            )
            summary_shown = bool(conv_fresca.cart_summary_shown)
        except Exception:
            pass
        # EL PEDIDO SE CERRÓ: se limpia TODO el estado del pedido anterior — entrega
        # incluida. El próximo pedido debe volver a preguntar delivery/retiro en vez de
        # heredar la dirección o el "Retirar en Farmacia" del anterior.
        #
        # `cart_summary_shown` TAMBIÉN se limpia (hallazgo de la auditoría de estado):
        # se quedaba en True tras cerrar, y como el paso de entrega exige
        # `not cart_summary_shown`, el pedido NUEVO se SALTABA la pregunta de entrega y
        # su resumen salía sin MÉTODO DE ENTREGA. Medido en la BD: 3 conversaciones
        # cerradas con el flag colgado, listas para reproducir el fallo.
        #
        # Solo se limpia AQUÍ (pedido cerrado): ver el resumen NO cierra nada, el
        # cliente puede seguir agregando.
        # Snapshot ANTES de limpiar: el resumen de este turno (el que confirma el
        # pedido) debe seguir mostrando el método elegido.
        self.entrega_cerrada = (self._conv.delivery_method, self._conv.delivery_address)
        await self._ctx.store.update_conversation(
            self._conv.id,
            delivery_method=None,
            delivery_address=None,
            delivery_pending="",
            cart_summary_shown=False,
            confirmacion_pendiente=False,
        )
        self._conv.delivery_method = None
        self._conv.delivery_address = None
        self._conv.delivery_pending = ""
        self._conv.cart_summary_shown = False
        self._conv.confirmacion_pendiente = False
        # Formas de pago del tenant (multitenant, field `paymenType` de Firestore)
        # para recordarle al cliente cómo puede pagar — SOLO si el resumen no las
        # mostró ya (evitar duplicación del bloque).
        pago = None
        if not summary_shown:
            pago = self.paymen_type
            if not pago and self._provider_id:
                try:
                    data = await self._ctx.crm.get_products(self._provider_id, q="", limit=1)
                    pago = str(data.get("paymenType") or "") or None
                except Exception:
                    pago = None
        return {
            "ok": True,
            "total": total,
            "formaDePago": pago,
            "instrucciones": (
                "agradece, confirma que el pedido quedó registrado y que un "
                "humano lo procesará y despídete con puerta abierta. NO inventes "
                "folios ni tiempos de entrega."
                + (
                    " El Resumen del Pedido ya mostró las formas de pago; NO "
                    "las repitas aquí."
                    if summary_shown
                    else (
                        " Recuérdale las formas de pago disponibles (usa "
                        "formaDePago)."
                    )
                )
            ),
        }
