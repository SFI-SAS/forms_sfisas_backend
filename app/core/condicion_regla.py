"""Condición de una regla de formatos automáticos (16-dic-2026).

Una regla puede crear el destino solo si lo respondido en el origen cumple una
condición, p. ej. «crear DESPACHO solo si ¿ENTREGA A DOMICILIO? es SÍ».

    {"modo": "todas" | "alguna",
     "items": [{"question_id": 53769, "operador": "es", "valor": "SÍ"}, ...]}

Sin condición (None o sin items) la regla aplica siempre, como antes.

Funciones puras: quien llama trae los valores guardados de cada pregunta
({question_id: [textos]}, varios si la pregunta está en un repetidor). En un
repetidor basta con que UNA fila cumpla.
"""
import json
import re
import unicodedata
from typing import Any, Dict, Iterable, List, Optional

OPERADORES = {
    "es": "es",
    "no_es": "no es",
    "contiene": "contiene",
    "lleno": "tiene algo escrito",
    "vacio": "está vacío",
    "mayor": "es mayor que",
    "menor": "es menor que",
}
_SIN_VALOR = {"lleno", "vacio"}
_NUMERICOS = {"mayor", "menor"}


def _norm(s: Any) -> str:
    """Sin tildes, sin mayúsculas y sin espacios de sobra: «SÍ» = «si»."""
    s = unicodedata.normalize("NFKD", str(s or ""))
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    return " ".join(s.lower().split())


def _numero(s: Any) -> Optional[float]:
    """«$ 135.000», «135000», «1.234,5» → número. None si no es un número."""
    t = re.sub(r"[^0-9,.\-]", "", str(s or ""))
    if not t or not re.search(r"\d", t):
        return None
    if "," in t and "." in t:
        # El último separador es el decimal.
        if t.rfind(",") > t.rfind("."):
            t = t.replace(".", "").replace(",", ".")
        else:
            t = t.replace(",", "")
    elif "," in t:
        t = t.replace(",", ".") if len(t.split(",")[-1]) != 3 else t.replace(",", "")
    elif t.count(".") > 1 or (t.count(".") == 1 and len(t.split(".")[-1]) == 3 and len(t.split(".")[0]) <= 3
                              and t.split(".")[0] not in ("", "0", "-")):
        # «135.000» o «1.234.567»: punto de miles.
        t = t.replace(".", "")
    try:
        return float(t)
    except ValueError:
        return None


def _valores(raw: Iterable[Any]) -> List[str]:
    """Los textos guardados, sin vacíos. Una casilla múltiple guardada como lista
    JSON cuenta como varios valores."""
    out: List[str] = []
    for v in raw or []:
        if v is None:
            continue
        s = str(v).strip()
        if s.startswith("[") and s.endswith("]"):
            try:
                lista = json.loads(s)
                if isinstance(lista, list):
                    out.extend(str(x).strip() for x in lista if str(x).strip())
                    continue
            except ValueError:
                pass
        if s:
            out.append(s)
    return out


def _permitidos(valor: Any) -> List[str]:
    return [_norm(v) for v in str(valor or "").split(",") if _norm(v)]


def limpiar(cond: Any) -> Optional[Dict[str, Any]]:
    """La condición como se guarda, o None si no hay ninguna que sirva.
    Lanza ValueError con un texto para la persona si está mal armada."""
    if not cond:
        return None
    if not isinstance(cond, dict):
        raise ValueError("La condición no tiene el formato esperado.")
    items = []
    for it in cond.get("items") or []:
        if not isinstance(it, dict):
            continue
        try:
            qid = int(it.get("question_id"))
        except (TypeError, ValueError):
            raise ValueError("Elige el campo de cada condición.")
        op = str(it.get("operador") or "")
        if op not in OPERADORES:
            raise ValueError("Elige qué debe cumplir cada campo.")
        valor = "" if op in _SIN_VALOR else str(it.get("valor") or "").strip()
        if op not in _SIN_VALOR and not valor:
            raise ValueError("Escribe el valor de cada condición.")
        if op in _NUMERICOS and _numero(valor) is None:
            raise ValueError(f"«{valor}» no es un número: «mayor que» y «menor que» comparan números.")
        items.append({"question_id": qid, "operador": op, "valor": valor[:500]})
    if not items:
        return None
    return {"modo": "alguna" if cond.get("modo") == "alguna" else "todas", "items": items[:10]}


def preguntas(cond: Optional[Dict[str, Any]]) -> List[int]:
    return sorted({int(i["question_id"]) for i in (cond or {}).get("items") or []})


def cumple_item(item: Dict[str, Any], raw: Iterable[Any]) -> bool:
    op = item.get("operador")
    vals = _valores(raw)
    if op == "lleno":
        return bool(vals)
    if op == "vacio":
        return not vals
    if op == "es":
        ok = set(_permitidos(item.get("valor")))
        return any(_norm(v) in ok for v in vals)
    if op == "no_es":
        ok = set(_permitidos(item.get("valor")))
        return not any(_norm(v) in ok for v in vals)
    if op == "contiene":
        buscados = _permitidos(item.get("valor"))
        return any(b in _norm(v) for v in vals for b in buscados)
    if op in _NUMERICOS:
        ref = _numero(item.get("valor"))
        if ref is None:
            return False
        nums = [n for n in (_numero(v) for v in vals) if n is not None]
        return any((n > ref) if op == "mayor" else (n < ref) for n in nums)
    return False


def cumple(cond: Optional[Dict[str, Any]], valores: Dict[int, List[Any]]) -> bool:
    """¿Se crea el destino? Sin condición, siempre."""
    items = (cond or {}).get("items") or []
    if not items:
        return True
    res = [cumple_item(i, valores.get(int(i["question_id"]), [])) for i in items]
    return any(res) if cond.get("modo") == "alguna" else all(res)


def texto(cond: Optional[Dict[str, Any]], etiquetas: Dict[str, str]) -> str:
    """«¿ENTREGA A DOMICILIO?» es SÍ y «TOTAL PEDIDO» es mayor que 100000. '' sin condición."""
    items = (cond or {}).get("items") or []
    partes = []
    for i in items:
        campo = etiquetas.get(str(i["question_id"]), f"Campo {i['question_id']}")
        op = OPERADORES.get(i["operador"], i["operador"])
        partes.append(f"«{campo}» {op}" + ("" if i["operador"] in _SIN_VALOR else f" {i['valor']}"))
    union = " o " if (cond or {}).get("modo") == "alguna" else " y "
    return union.join(partes)
