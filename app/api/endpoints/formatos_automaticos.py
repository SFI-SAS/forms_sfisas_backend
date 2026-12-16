"""Formatos automáticos: un registro de un formato crea solo el de otro.

Caso que lo pidió (15-dic-2026): cada PEDIDO enviado debe generar su COMANDA sin
que nadie entre a COMANDA a escoger el número de pedido.

Cómo funciona
-------------
- Una regla (`form_auto_rules`) dice: «cuando se envíe un registro de ORIGEN,
  crear uno de DESTINO».
- Qué valor va en qué campo NO se configura aquí: sale de los vínculos que el
  DESTINO ya tiene hacia el ORIGEN (`question_table_relations`), los mismos que
  usa el autollenado por serial. Se reutiliza `/questions/serial-autofill`, que
  ya resuelve campos sueltos y filas de cada repetidor.
- El registro destino se crea con `post_create_response` (bitácora, aprobadores,
  consecutivo) y cada dato con `save_single_answer`: queda igual que uno hecho a
  mano. Queda a nombre de quien diligenció el origen.
- Una sola vez por registro origen y regla (`form_auto_runs`): si el aviso llega
  dos veces no se duplica. Si después se corrige el origen, el destino no cambia.

Cuándo se dispara
-----------------
El web guarda las answers una por una y en paralelo, así que el servidor no
sabe solo cuándo terminó un envío (mismo problema y misma salida que el
Registro externo). El cliente llama `POST /formatos-automaticos/disparar/{id}`
al terminar de guardar, y al cerrar un borrador. Si el registro no está
enviado, no hace nada.

En cadena: si el destino nace enviado y tiene a su vez reglas, también se
disparan (PEDIDOS → COMANDA → DESPACHO), con tope de profundidad.

Con condición (16-dic-2026): una regla puede pedir que lo respondido en el origen
cumpla algo («crear DESPACHO solo si ¿ENTREGA A DOMICILIO? es SÍ»). Si no se
cumple, no se crea nada y no queda corrida. Ver app/core/condicion_regla.py.

Límites: las columnas de un SUB-repetidor y los campos de cálculo (los calcula
la pantalla) no se llenan. El backend móvil no llama esto todavía.
"""
import json
import logging
from types import SimpleNamespace
from typing import Dict, List, Optional

from fastapi import APIRouter, Body, Depends, HTTPException
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core import condicion_regla as _cond
from app.core.security import get_current_user
from app.database import get_db
from app.models import Form, RelationBitacora, Response, ResponseStatus, User

logger = logging.getLogger(__name__)
router = APIRouter()

_PROFUNDIDAD_MAX = 3
_TIPOS_SIN_VALOR = {"verticalLayout", "horizontalLayout", "repeater", "label", "helpText", "divider",
                    "button", "image", "mathoperations", "firm", "regisfacial"}


def _es_admin(user: User) -> bool:
    return getattr(getattr(user, "user_type", None), "name", None) in ("admin", "creator")


def _mapa_del_diseno(diseno) -> tuple:
    """(sueltos {qid: element_id}, repetidores {rep_id: {qid: element_id}}).

    Solo repetidores de primer nivel; lo que esté dentro de un sub-repetidor no
    entra en ningún mapa."""
    import json
    if isinstance(diseno, str):
        try:
            diseno = json.loads(diseno)
        except (TypeError, ValueError):
            diseno = []
    sueltos: Dict[str, str] = {}
    repetidores: Dict[str, Dict[str, str]] = {}

    def recorrer(items, rep_id: Optional[str], dentro_de_sub: bool):
        for it in items or []:
            if not isinstance(it, dict):
                continue
            tipo = it.get("type")
            if tipo == "repeater":
                if rep_id is None:
                    repetidores.setdefault(it.get("id"), {})
                    recorrer(it.get("children"), it.get("id"), False)
                else:
                    recorrer(it.get("children"), rep_id, True)
                continue
            q = it.get("linkExternalId") or it.get("id_question")
            if q not in (None, "") and tipo not in _TIPOS_SIN_VALOR and not dentro_de_sub:
                if rep_id is None:
                    sueltos[str(q)] = it.get("id")
                else:
                    repetidores[rep_id][str(q)] = it.get("id")
            recorrer(it.get("children"), rep_id, dentro_de_sub)

    recorrer(diseno if isinstance(diseno, list) else [], None, False)
    return sueltos, repetidores


async def _crear_destino(db: Session, regla, origen: Response) -> int:
    """Crea el registro destino de una regla. Devuelve su response_id."""
    from app.crud import post_create_response, save_single_answer
    from app.api.endpoints.questions import get_answers_map_for_serial

    destino = db.query(Form).filter(Form.id == regla.target_form_id).first()
    dueno = db.query(User).filter(User.id == origen.user_id).first()
    if not destino or not dueno:
        raise ValueError("formato destino o usuario no existe")

    try:
        datos = get_answers_map_for_serial(origen.id, destino.id, db, dueno)
    except HTTPException:
        datos = {}
    sueltos, repetidores = _mapa_del_diseno(destino.form_design)

    # (question_id, valor, element_id, repeated_id, fila)
    pendientes: List[tuple] = []
    for qid, valor in (datos.get("answers_by_local_question_id") or {}).items():
        if qid in sueltos and valor not in (None, ""):
            pendientes.append((int(qid), valor, sueltos[qid], None, None))

    llenos = set()
    for bloque in datos.get("repeaters_local") or []:
        rep_id = bloque.get("target_repeater_id")
        columnas = repetidores.get(rep_id)
        if not columnas or rep_id in llenos:
            continue
        llenos.add(rep_id)
        for i, fila in enumerate(bloque.get("rows") or []):
            for qid, valor in fila.items():
                if qid in columnas and valor not in (None, ""):
                    pendientes.append((int(qid), valor, columnas[qid], rep_id, i))

    # Respaldo: filas sin identidad de repetidor (envíos viejos o del móvil).
    filas_sueltas = datos.get("repeater_rows_local") or []
    for rep_id, columnas in repetidores.items():
        if rep_id in llenos or not filas_sueltas:
            continue
        i = 0
        for fila in filas_sueltas:
            propias = {q: v for q, v in fila.items() if q in columnas and v not in (None, "")}
            if not propias:
                continue
            for qid, valor in propias.items():
                pendientes.append((int(qid), valor, columnas[qid], rep_id, i))
            i += 1

    estado = ResponseStatus.submitted if regla.target_status == "submitted" else ResponseStatus.draft
    creado = await post_create_response(
        db=db, form_id=destino.id, user_id=dueno.id, current_user=dueno, request=None,
        mode="online", create_approvals=(estado == ResponseStatus.submitted), status=estado,
    )
    nuevo_id = creado["response_id"]
    bitacora_id = creado.get("id_relation_bitacora") or db.query(RelationBitacora.id).filter(
        RelationBitacora.id_response == nuevo_id).scalar()

    for qid, valor, element_id, rep_id, fila in pendientes:
        save_single_answer(
            SimpleNamespace(response_id=nuevo_id, question_id=qid, answer_text=str(valor)[:255],
                            file_path=None, form_design_element_id=element_id,
                            repeated_id=rep_id, repeater_row_index=fila, parent_repeated_id=None),
            db, bitacora_id, dueno,
        )
    logger.info("Formato automático: regla %s, origen %s → destino %s (%d datos)",
                regla.id, origen.id, nuevo_id, len(pendientes))
    return nuevo_id


async def disparar_reglas(db: Session, response_id: int, profundidad: int = 0,
                         solo_reglas: Optional[set] = None) -> List[dict]:
    """Corre las reglas activas del formato de la respuesta. Nunca levanta.

    `solo_reglas`: ids de las reglas que quien envió dejó en «Sí» en el recuadro
    del envío. Solo filtra el primer nivel: lo que se crea en cadena sigue sus
    propias reglas."""
    salida: List[dict] = []
    if profundidad >= _PROFUNDIDAD_MAX:
        return salida
    origen = db.query(Response).filter(Response.id == response_id).first()
    if not origen or origen.status != ResponseStatus.submitted:
        return salida

    reglas = db.execute(text(
        "SELECT id, target_form_id, target_status, condicion FROM form_auto_rules "
        "WHERE source_form_id = :f AND is_active ORDER BY id"), {"f": origen.form_id}).fetchall()
    for regla in reglas:
        if solo_reglas is not None and regla.id not in solo_reglas:
            continue
        if regla.condicion and not _cond.cumple(regla.condicion, _valores_del_registro(db, origen.id, regla.condicion)):
            logger.info("Formato automático: regla %s no aplica al registro %s (no cumple la condición)",
                        regla.id, origen.id)
            continue
        # Reclama la corrida: si ya existe, otro aviso la hizo (o la está haciendo).
        run_id = db.execute(text(
            "INSERT INTO form_auto_runs (rule_id, source_response_id) VALUES (:r, :s) "
            "ON CONFLICT (rule_id, source_response_id) DO NOTHING RETURNING id"),
            {"r": regla.id, "s": origen.id}).scalar()
        db.commit()
        if not run_id:
            continue
        try:
            nuevo = await _crear_destino(db, regla, origen)
            db.execute(text("UPDATE form_auto_runs SET target_response_id = :t WHERE id = :i"),
                       {"t": nuevo, "i": run_id})
            db.commit()
            salida.append({"rule_id": regla.id, "target_form_id": regla.target_form_id, "response_id": nuevo})
            salida.extend(await disparar_reglas(db, nuevo, profundidad + 1))
        except Exception as e:  # el origen ya se guardó: esto no lo tumba
            db.rollback()
            logger.exception("Formato automático falló (regla %s, origen %s)", regla.id, origen.id)
            db.execute(text("UPDATE form_auto_runs SET error = :e WHERE id = :i"),
                       {"e": str(e)[:1000], "i": run_id})
            db.commit()
            salida.append({"rule_id": regla.id, "target_form_id": regla.target_form_id, "error": str(e)[:200]})
    return salida


@router.post("/disparar/{response_id}")
async def disparar(response_id: int, reglas: Optional[str] = None, db: Session = Depends(get_db),
                   current_user: User = Depends(get_current_user)):
    """Lo llama el web al terminar de guardar un envío (y al cerrar un borrador).

    `reglas`: ids separados por coma. Si viene, solo esas (las que quedaron en
    «Sí» en el recuadro del envío); vacío = ninguna. Si no viene, todas."""
    origen = db.query(Response).filter(Response.id == response_id).first()
    if not origen:
        raise HTTPException(status_code=404, detail="Respuesta no encontrada")
    if origen.user_id != current_user.id and not _es_admin(current_user):
        raise HTTPException(status_code=403, detail="Sin permiso sobre esta respuesta")
    solo = None
    if reglas is not None:
        solo = {int(x) for x in reglas.split(",") if x.strip().isdigit()}
        if not solo:
            return {"ok": True, "creados": []}
    creados = await disparar_reglas(db, response_id, solo_reglas=solo)
    return {"ok": True, "creados": creados}


@router.get("/reglas-de/{form_id}")
def reglas_del_formato(form_id: int, db: Session = Depends(get_db),
                       current_user: User = Depends(get_current_user)):
    """Reglas activas de un formato de origen, para preguntar al enviar si se aplican.
    La ve quien diligencia: solo títulos de destino, nada de datos."""
    filas = db.execute(text(
        "SELECT r.id, r.target_form_id, f.title AS target_title, r.target_status, r.condicion "
        "FROM form_auto_rules r JOIN forms f ON f.id = r.target_form_id "
        "WHERE r.source_form_id = :f AND r.is_active ORDER BY r.id"), {"f": form_id}).mappings().all()
    if not filas:
        return []
    etq = _etiquetas(db.query(Form.form_design).filter(Form.id == form_id).scalar())
    return [{**{k: v for k, v in x.items() if k != "condicion"},
             "condicion_texto": _cond.texto(x["condicion"], etq)} for x in filas]


@router.get("/creados")
def creados_automaticamente(ids: str, db: Session = Depends(get_db),
                            current_user: User = Depends(get_current_user)):
    """De una lista de registros, cuáles nacieron de un formato automático y de cuál.
    Para marcarlos en «Mis respuestas» (prueba de usuario novato, 16-dic): la
    COMANDA salía a nombre de quien hizo el pedido sin decir que se creó sola.
    Solo responde por registros propios (o todos, si es admin/creador)."""
    try:
        lista = [int(x) for x in ids.split(",") if x.strip()][:500]
    except ValueError:
        raise HTTPException(status_code=400, detail="ids debe ser una lista de números separados por coma")
    if not lista:
        return {}
    filtro_dueno = "" if _es_admin(current_user) else " AND t.user_id = :u"
    filas = db.execute(text(
        "SELECT x.target_response_id AS destino, x.source_response_id AS origen, f.title AS formato_origen "
        "FROM form_auto_runs x "
        "JOIN responses t ON t.id = x.target_response_id "
        "JOIN responses s ON s.id = x.source_response_id "
        "JOIN forms f ON f.id = s.form_id "
        "WHERE x.target_response_id = ANY(:ids)" + filtro_dueno),
        {"ids": lista, "u": current_user.id}).mappings().all()
    return {str(r["destino"]): {"origen": r["origen"], "formato_origen": r["formato_origen"]} for r in filas}


def _valores_del_registro(db: Session, response_id: int, condicion) -> Dict[int, List[str]]:
    """{question_id: [textos guardados]} de las preguntas que usa la condición.
    Varios textos si la pregunta está en un repetidor (una por fila)."""
    qids = _cond.preguntas(condicion)
    if not qids:
        return {}
    filas = db.execute(text(
        "SELECT question_id, answer_text FROM answers WHERE response_id = :r AND question_id = ANY(:q)"),
        {"r": response_id, "q": qids}).fetchall()
    out: Dict[int, List[str]] = {}
    for f in filas:
        out.setdefault(int(f.question_id), []).append(f.answer_text)
    return out


def _campos_del_formato(db: Session, form_id: int) -> List[dict]:
    """Campos del formato que pueden ir en una condición: los que guardan un valor
    (incluye los cálculos, que se guardan con su resultado). Con opciones si las tiene."""
    diseno = db.query(Form.form_design).filter(Form.id == form_id).scalar()
    if isinstance(diseno, str):
        try:
            diseno = json.loads(diseno)
        except (TypeError, ValueError):
            diseno = []
    sin_valor = _TIPOS_SIN_VALOR - {"mathoperations"}
    out: List[dict] = []
    vistos = set()

    def rec(items, rep):
        for it in items or []:
            if not isinstance(it, dict):
                continue
            props = it.get("props") or {}
            tipo = it.get("type")
            if tipo == "repeater":
                rec(it.get("children"), props.get("label") or "Repetidor")
                continue
            q = it.get("linkExternalId") or it.get("id_question")
            if q not in (None, "") and tipo not in sin_valor and str(q) not in vistos:
                vistos.add(str(q))
                opciones = props.get("options")
                opciones = [o.get("label") or o.get("value") if isinstance(o, dict) else o
                            for o in opciones] if isinstance(opciones, list) else []
                etiqueta = props.get("label") or f"Campo {q}"
                out.append({"question_id": int(q), "etiqueta": f"{rep} › {etiqueta}" if rep else etiqueta,
                            "tipo": tipo, "opciones": [str(o) for o in opciones if o not in (None, "")][:200],
                            "en_repetidor": bool(rep)})
            rec(it.get("children"), rep)
    rec(diseno if isinstance(diseno, list) else [], None)
    return out


# ── Configuración de reglas (admin/creador) ──────────────────────────────────

@router.get("/reglas")
def listar_reglas(db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    if not _es_admin(current_user):
        raise HTTPException(status_code=403, detail="Solo administradores")
    filas = db.execute(text(
        "SELECT r.id, r.source_form_id, fo.title AS source_title, r.target_form_id, fd.title AS target_title, "
        "r.target_status, r.is_active, r.created_at, r.condicion, fo.form_design AS source_design, "
        "(SELECT count(*) FROM form_auto_runs x WHERE x.rule_id = r.id AND x.target_response_id IS NOT NULL) AS creados, "
        "(SELECT count(*) FROM form_auto_runs x WHERE x.rule_id = r.id AND x.error IS NOT NULL) AS fallidos "
        "FROM form_auto_rules r JOIN forms fo ON fo.id = r.source_form_id JOIN forms fd ON fd.id = r.target_form_id "
        "ORDER BY r.id")).mappings().all()
    salida = []
    for f in filas:
        d = {k: v for k, v in f.items() if k != "source_design"}
        d["condicion_texto"] = _cond.texto(f["condicion"], _etiquetas(f["source_design"])) if f["condicion"] else ""
        salida.append(d)
    return salida


@router.post("/reglas")
def crear_regla(source_form_id: int = Body(...), target_form_id: int = Body(...),
                target_status: str = Body("submitted"), condicion: Optional[dict] = Body(None),
                db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    if not _es_admin(current_user):
        raise HTTPException(status_code=403, detail="Solo administradores")
    try:
        condicion = _cond.limpiar(condicion)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    if condicion:
        propias = {str(c["question_id"]) for c in _campos_del_formato(db, source_form_id)}
        if any(str(q) not in propias for q in _cond.preguntas(condicion)):
            raise HTTPException(status_code=422, detail="La condición usa un campo que no es del formato de origen.")
    if source_form_id == target_form_id:
        raise HTTPException(status_code=422, detail="El formato origen y el destino deben ser distintos")
    if target_status not in ("submitted", "draft"):
        raise HTTPException(status_code=422, detail="Estado no válido")
    vinculos = db.execute(text(
        "SELECT count(*) FROM question_table_relations r "
        "JOIN form_questions fd ON fd.question_id = r.question_id AND fd.form_id = :d "
        "JOIN form_questions fo ON fo.question_id = r.related_question_id AND fo.form_id = :o"),
        {"d": target_form_id, "o": source_form_id}).scalar()
    if not vinculos:
        raise HTTPException(status_code=422, detail=(
            "El formato destino no tiene campos que traigan datos del formato origen: "
            "no habría nada que llenar."))
    rid = db.execute(text(
        "INSERT INTO form_auto_rules (source_form_id, target_form_id, target_status, created_by, condicion) "
        "VALUES (:o, :d, :s, :u, CAST(:c AS jsonb)) ON CONFLICT (source_form_id, target_form_id) "
        "DO UPDATE SET is_active = true, target_status = EXCLUDED.target_status, "
        "condicion = EXCLUDED.condicion RETURNING id"),
        {"o": source_form_id, "d": target_form_id, "s": target_status, "u": current_user.id,
         "c": json.dumps(condicion, ensure_ascii=False) if condicion else None}).scalar()
    db.commit()
    return {"id": rid, "campos_vinculados": vinculos}


@router.patch("/reglas/{rule_id}")
def activar_regla(rule_id: int, is_active: bool = Body(..., embed=True),
                  db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    if not _es_admin(current_user):
        raise HTTPException(status_code=403, detail="Solo administradores")
    n = db.execute(text("UPDATE form_auto_rules SET is_active = :a WHERE id = :i"),
                   {"a": is_active, "i": rule_id}).rowcount
    db.commit()
    if not n:
        raise HTTPException(status_code=404, detail="Regla no encontrada")
    return {"id": rule_id, "is_active": is_active}


@router.delete("/reglas/{rule_id}")
def borrar_regla(rule_id: int, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """Borra la regla y su historial. Los registros que ya creó NO se tocan."""
    if not _es_admin(current_user):
        raise HTTPException(status_code=403, detail="Solo administradores")
    n = db.execute(text("DELETE FROM form_auto_rules WHERE id = :i"), {"i": rule_id}).rowcount
    db.commit()
    if not n:
        raise HTTPException(status_code=404, detail="Regla no encontrada")
    return {"ok": True}


@router.get("/campos-condicion/{form_id}")
def campos_para_condicion(form_id: int, db: Session = Depends(get_db),
                          current_user: User = Depends(get_current_user)):
    """Campos del formato de origen para armar la condición de una regla."""
    if not _es_admin(current_user):
        raise HTTPException(status_code=403, detail="Solo administradores")
    return {"campos": _campos_del_formato(db, form_id), "operadores": _cond.OPERADORES}


@router.get("/formatos")
def formatos_para_reglas(db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """Formatos habilitados, con su carpeta, para los desplegables de la pantalla."""
    if not _es_admin(current_user):
        raise HTTPException(status_code=403, detail="Solo administradores")
    filas = db.execute(text(
        "SELECT f.id, f.title, c.name AS carpeta FROM forms f "
        "LEFT JOIN form_categories c ON c.id = f.id_category "
        "WHERE f.is_enabled ORDER BY upper(f.title)")).mappings().all()
    return [dict(f) for f in filas]


@router.get("/destinos/{source_form_id}")
def destinos_posibles(source_form_id: int, db: Session = Depends(get_db),
                      current_user: User = Depends(get_current_user)):
    """Formatos que tienen campos que traen datos del formato origen: son los únicos
    que una regla puede llenar. Con cuántos campos vinculados tiene cada uno."""
    if not _es_admin(current_user):
        raise HTTPException(status_code=403, detail="Solo administradores")
    filas = db.execute(text(
        "SELECT fd.form_id AS id, f.title, c.name AS carpeta, count(DISTINCT r.question_id) AS campos "
        "FROM question_table_relations r "
        "JOIN form_questions fo ON fo.question_id = r.related_question_id AND fo.form_id = :o "
        "JOIN form_questions fd ON fd.question_id = r.question_id AND fd.form_id <> :o "
        "JOIN forms f ON f.id = fd.form_id AND f.is_enabled "
        "LEFT JOIN form_categories c ON c.id = f.id_category "
        "WHERE r.name_table = 'answers' "
        "GROUP BY fd.form_id, f.title, c.name ORDER BY upper(f.title)"), {"o": source_form_id}).mappings().all()
    return [dict(f) for f in filas]


def _etiquetas(diseno) -> Dict[str, str]:
    """{question_id: etiqueta visible} del diseño (en listados va la etiqueta, no el nombre interno)."""
    import json
    if isinstance(diseno, str):
        try:
            diseno = json.loads(diseno)
        except (TypeError, ValueError):
            return {}
    out: Dict[str, str] = {}

    def rec(items, rep):
        for it in items or []:
            if not isinstance(it, dict):
                continue
            label = (it.get("props") or {}).get("label")
            if it.get("type") == "repeater":
                rec(it.get("children"), label or "Repetidor")
                continue
            q = it.get("linkExternalId") or it.get("id_question")
            if q not in (None, "") and label:
                out[str(q)] = f"{rep} › {label}" if rep else label
            rec(it.get("children"), rep)
    rec(diseno if isinstance(diseno, list) else [], None)
    return out


@router.get("/vista-previa")
def vista_previa(source_form_id: int, target_form_id: int, db: Session = Depends(get_db),
                 current_user: User = Depends(get_current_user)):
    """Qué campo del destino se llena con qué campo del origen."""
    if not _es_admin(current_user):
        raise HTTPException(status_code=403, detail="Solo administradores")
    pares = db.execute(text(
        "SELECT r.question_id AS destino, r.related_question_id AS origen FROM question_table_relations r "
        "JOIN form_questions fd ON fd.question_id = r.question_id AND fd.form_id = :d "
        "JOIN form_questions fo ON fo.question_id = r.related_question_id AND fo.form_id = :o "
        "WHERE r.name_table = 'answers'"), {"d": target_form_id, "o": source_form_id}).fetchall()
    disenos = {f.id: f.form_design for f in db.query(Form.id, Form.form_design)
               .filter(Form.id.in_([source_form_id, target_form_id])).all()}
    eo, ed = _etiquetas(disenos.get(source_form_id)), _etiquetas(disenos.get(target_form_id))
    campos = [{"destino": ed.get(str(p.destino), f"Campo {p.destino}"),
               "origen": eo.get(str(p.origen), f"Campo {p.origen}")} for p in pares
              if str(p.destino) in ed]
    campos.sort(key=lambda c: c["destino"])
    return {"campos": campos}


@router.get("/reglas/{rule_id}/corridas")
def corridas(rule_id: int, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """Últimos 30 registros que creó la regla (o que fallaron)."""
    if not _es_admin(current_user):
        raise HTTPException(status_code=403, detail="Solo administradores")
    filas = db.execute(text(
        "SELECT x.source_response_id, x.target_response_id, x.error, x.created_at, u.name AS usuario "
        "FROM form_auto_runs x LEFT JOIN responses r ON r.id = x.source_response_id "
        "LEFT JOIN users u ON u.id = r.user_id "
        "WHERE x.rule_id = :i ORDER BY x.id DESC LIMIT 30"), {"i": rule_id}).mappings().all()
    return [dict(f) for f in filas]
