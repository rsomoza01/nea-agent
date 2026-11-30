"""Detección de «el cliente escribió mal la marca pero el producto existe».

Caso real (provider 33, conversación cv_3xywxxlcgwplubp5wlqo, 2026-11-28 12:36):

    cliente: "Me indican precio de budecor" + "Gotas"
    agente : "⚠️ No tengo BUDECOR en gotas con ese nombre…"
             "⚠️ No tengo BUDECOR en gotas."
             "BUDECOR / 💊 1. BUDECORT SOL P. INHAL 15ML"

El producto ESTABA (BUDECORT, $10,42) y el catálogo lo devolvió (`med_queries` registra
result=2 para `budecor gotas`). Lo que falló fue el mensaje: negó algo que tenía.

Este módulo solo decide; el texto lo arma `app/turn.py`.
"""
from __future__ import annotations

import re
import unicodedata

# Afinidad máxima (distancia / longitud del término). Medido:
#   'budecor'  -> 'budecort'  = 1/7 = 0.14  ✓
#   'vivacina' -> 'vitamina'  = 3/8 = 0.375 ✗ (otra categoría, no se ofrece)
_MAX_AFINIDAD = 0.34
# Por debajo de 5 letras cualquier parecido es ruido ('ibu' ~ 'ibe').
_MIN_MARCA = 5


def _norm(s: str) -> str:
    t = unicodedata.normalize("NFD", (s or "").lower())
    t = "".join(c for c in t if unicodedata.category(c) != "Mn")
    return re.sub(r"\s+", " ", t).strip()


def _lev(a: str, b: str) -> int:
    if not a:
        return len(b)
    if not b:
        return len(a)
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def _prefijo_comun(a: str, b: str) -> int:
    n = 0
    for ca, cb in zip(a, b):
        if ca != cb:
            break
        n += 1
    return n


def _sufijo_comun(a: str, b: str) -> int:
    n = 0
    for ca, cb in zip(reversed(a), reversed(b)):
        if ca != cb:
            break
        n += 1
    return n


def _parece_typo(t: str, marca: str, distancia: int) -> bool:
    """¿La diferencia parece un error de tecleo y no otra palabra?

    La distancia sola no alcanza: 'vivacina'→'vitamina' son 2 ediciones (0.25, dentro del
    umbral) pero es OTRA categoría — ofrecer vitaminas a quien pidió un antiviral es el peor
    error posible. Los typos de tecleo conservan un extremo de la palabra:
      · 'budecor'→'budecort'  prefijo común 7 ✓
      · 'lozartan'→'losartan' sufijo común 5 ✓ (transposición)
      · 'omeprasol'→'omeprazol' prefijo común 6 ✓
      · 'vivacina'→'vitamina' prefijo 2, sufijo 3 ✗
    """
    if distancia > 2 or distancia / max(len(t), 1) > _MAX_AFINIDAD:
        return False
    return _prefijo_comun(t, marca) >= 4 or _sufijo_comun(t, marca) >= 4


def _marca_de(producto: dict) -> str:
    """La marca es la PRIMERA palabra del título («BUDECORT GOTAS…» → budecort)."""
    titulo = _norm(str(producto.get("nombre") or producto.get("producto") or ""))
    return titulo.split(" ")[0] if titulo else ""


def casi_coincidencia(termino: str, productos: list[dict]) -> dict | None:
    """¿Hay una marca del catálogo a 1-2 ediciones del término del cliente?

    Devuelve `{marca, distancia, existe_literal, producto}` o None.

    Reglas:
      · la marca es la PRIMERA palabra del título del producto;
      · se exige distancia 1-2 y afinidad ≤ 0.34 sobre la longitud del término;
      · marcas de menos de 5 letras no se adivinan;
      · DECISIÓN DE NEGOCIO: si el término existe LITERAL en el catálogo pero además hay
        otra marca a distancia 1-2, también se devuelve (`existe_literal=True`) para que el
        agente desambigüe — el cliente pudo escribir una marca y querer la otra.
    """
    palabras = _norm(termino).split(" ")
    t = palabras[0] if palabras else ""
    if len(t) < _MIN_MARCA:
        return None

    # DOS PASADAS. Primero los títulos que coinciden LITERALMENTE (distancia 0): su marca
    # ya es la que escribió el cliente. Después las marcas vecinas, ignorando las que
    # aparecen DENTRO de un título literal — ese es el GENÉRICO del mismo producto
    # («BRASARTAN (VALSARTAN) CTDN»), no otra marca que haya que desambiguar.
    #
    # Medido en el replay 33 → 04 (2026-11-30): «Brasartan» producía
    # «¿Escribías *BRASARTAN*?» porque VALSARTAN está a una edición. Preguntar por el
    # nombre que el cliente ya escribió bien es ruido, no desambiguación.
    titulos_literales: list[str] = []
    existe_literal = False
    for producto in productos or []:
        titulo = _norm(str(producto.get("nombre") or producto.get("producto") or ""))
        marca = titulo.split(" ")[0] if titulo else ""
        if marca and marca == t:
            existe_literal = True
            titulos_literales.append(titulo)

    mejor: dict | None = None
    for producto in productos or []:
        marca = _marca_de(producto)
        if len(marca) < _MIN_MARCA or marca == t:
            continue
        if any(re.search(rf"\b{re.escape(marca)}\b", titulo) for titulo in titulos_literales):
            continue
        distancia = _lev(t, marca)
        if _parece_typo(t, marca, distancia):
            if mejor is None or distancia < mejor["distancia"]:
                mejor = {
                    "marca": marca.upper(),
                    "distancia": distancia,
                    "producto": producto,
                }

    if mejor is None:
        return None
    mejor["existe_literal"] = existe_literal
    return mejor


def alternativas_de_marca(termino: str, productos: list[dict], tope: int = 2) -> list[dict]:
    """Productos cuya marca está a ≤2 ediciones del término, ordenados por precio.

    DECISIÓN: cuando el cliente no precisó la presentación se muestran hasta dos (gotas e
    inhalador), de la más barata a la más cara. Si solo hay una, una.
    """
    palabras = _norm(termino).split(" ")
    t = palabras[0] if palabras else ""
    if len(t) < _MIN_MARCA:
        return []

    candidatos: list[dict] = []
    vistos: set[tuple[str, str]] = set()
    for producto in productos or []:
        marca = _marca_de(producto)
        if len(marca) < _MIN_MARCA:
            continue
        distancia = _lev(t, marca)
        if not _parece_typo(t, marca, distancia):
            continue
        titulo = _norm(str(producto.get("nombre") or producto.get("producto") or ""))
        # dedupe por marca + forma: el mismo jarabe repetido en dos SKUs no aporta
        clave = (marca, " ".join(titulo.split(" ")[1:3]))
        if clave in vistos:
            continue
        vistos.add(clave)
        candidatos.append(producto)

    def _precio(p: dict) -> float:
        valor = p.get("precio")
        return float(valor) if isinstance(valor, (int, float)) else float("inf")

    candidatos.sort(key=_precio)
    return candidatos[:tope]
