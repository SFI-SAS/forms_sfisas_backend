"""Filas de repetidor separadas por repetidor, para el autollenado entre formatos.

`/questions/serial-autofill` arma las filas contando cuántas veces aparece cada
pregunta en el envío y las junta todas en un único bloque `__repeater__`. Eso
falla en dos casos que se ven a diario:

  1. El formato de origen tiene DOS o más repetidores (p. ej. productos y otros
     costos): las filas de los dos se mezclan por número de fila y el destino
     recibe una sola tabla con columnas de ambos.
  2. Un repetidor con UNA sola fila: cada pregunta aparece una vez, se toma por
     campo suelto y la fila nunca llega como fila.

Aquí se agrupa por `repeated_id` (el id de la instancia del repetidor que
guarda el diligenciar en cada answer) y, dentro de cada uno, por
`repeater_row_index`. Es aditivo: el endpoint sigue devolviendo lo de antes y
suma `repeaters_source` / `repeaters_local`, una entrada por repetidor.
"""
from collections import defaultdict
from typing import Any, Dict, Iterable, List, Optional


def _texto_util(a) -> bool:
    txt = getattr(a, "answer_text", None)
    if txt is None or not str(txt).strip():
        return False
    return not str(txt).strip().startswith(("{", "["))


def _pk(a) -> int:
    for attr in ("id", "id_answer", "pk"):
        v = getattr(a, attr, None)
        if v is not None:
            try:
                return int(v)
            except (TypeError, ValueError):
                pass
    return 0


def _vacio(v) -> bool:
    return v is None or str(v).strip() in ("", "null", "None")


def agrupar_por_repetidor(answers: Iterable[Any]) -> List[Dict[str, Any]]:
    """[{repeated_id, rows: [{question_id: valor}, ...]}, ...] solo de repetidores de primer nivel.

    Las answers de un sub-repetidor (traen `parent_repeated_id`) no entran: el
    endpoint ya las maneja aparte."""
    grupos: Dict[str, list] = defaultdict(list)
    for a in answers:
        if not _texto_util(a):
            continue
        rep = getattr(a, "repeated_id", None)
        if _vacio(rep) or not _vacio(getattr(a, "parent_repeated_id", None)):
            continue
        grupos[str(rep)].append(a)

    salida = []
    # Orden estable: el repetidor cuya primera answer se guardó antes va primero.
    for rep_id, lista in sorted(grupos.items(), key=lambda kv: min(_pk(a) for a in kv[1])):
        if all(getattr(a, "repeater_row_index", None) is not None for a in lista):
            por_fila: Dict[int, dict] = defaultdict(dict)
            for a in lista:
                por_fila[int(a.repeater_row_index)][str(a.question_id)] = a.answer_text
            filas = [por_fila[i] for i in sorted(por_fila) if por_fila[i]]
        else:
            por_q: Dict[Any, list] = defaultdict(list)
            for a in lista:
                por_q[a.question_id].append(a)
            for q in por_q:
                por_q[q].sort(key=_pk)
            total = max((len(v) for v in por_q.values()), default=0)
            filas = []
            for i in range(total):
                fila = {str(q): l[i].answer_text for q, l in por_q.items() if i < len(l)}
                if fila:
                    filas.append(fila)
        if filas:
            salida.append({"repeated_id": rep_id, "rows": filas})
    return salida


def repetidores_del_diseno(diseno: Any) -> List[Dict[str, Any]]:
    """[{design_id, label, question_ids: set(str)}] de cada repetidor del diseño (primer nivel y anidados)."""
    import json
    if isinstance(diseno, str):
        try:
            diseno = json.loads(diseno)
        except (TypeError, ValueError):
            return []
    out: List[Dict[str, Any]] = []

    def qids_de(items) -> set:
        acc = set()
        for it in items or []:
            if not isinstance(it, dict):
                continue
            if it.get("type") == "repeater":
                continue          # las columnas de un repetidor anidado son suyas
            q = it.get("linkExternalId") or it.get("id_question")
            if q not in (None, ""):
                acc.add(str(q))
            acc |= qids_de(it.get("children"))
        return acc

    def recorrer(items):
        for it in items or []:
            if not isinstance(it, dict):
                continue
            if it.get("type") == "repeater":
                out.append({"design_id": it.get("id"),
                            "label": (it.get("props") or {}).get("label"),
                            "question_ids": qids_de(it.get("children"))})
            recorrer(it.get("children"))

    recorrer(diseno if isinstance(diseno, list) else [])
    return out


def a_destino(bloques: List[Dict[str, Any]], rel_map: Dict[str, str], form_q_ids: set,
              diseno_destino: Any = None) -> List[Dict[str, Any]]:
    """Traduce cada bloque a ids del formato destino y le asigna el repetidor del destino que lo recibe.

    rel_map: pregunta de origen -> pregunta del destino (question_table_relations).
    El repetidor destino es el que comparte más columnas con el bloque; si ninguno
    comparte, `target_repeater_id` queda en None y el cliente decide."""
    destinos = repetidores_del_diseno(diseno_destino) if diseno_destino is not None else []
    usados: set = set()
    salida = []
    for b in bloques:
        filas = []
        for fila in b["rows"]:
            local = {}
            for q, v in fila.items():
                lq = rel_map.get(q) or (q if q in form_q_ids else None)
                if lq:
                    local[lq] = v
            if local:
                filas.append(local)
        if not filas:
            continue
        columnas = set().union(*[set(f) for f in filas])
        mejor, puntos = None, 0
        for d in destinos:
            if d["design_id"] in usados:
                continue
            p = len(columnas & d["question_ids"])
            if p > puntos:
                mejor, puntos = d, p
        if mejor:
            usados.add(mejor["design_id"])
        salida.append({"source_repeated_id": b["repeated_id"],
                       "target_repeater_id": mejor["design_id"] if mejor else None,
                       "target_repeater_label": mejor["label"] if mejor else None,
                       "rows": filas})
    return salida
