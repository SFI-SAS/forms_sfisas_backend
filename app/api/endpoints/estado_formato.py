"""Estado completo de un formato en UNA lectura.

Para saber cómo quedó un formato hacía falta juntar form-details (datos y diseño), /questions
(tipos y opciones) y, por CADA campo, su origen de lista y su categoría: más de 40 llamadas para un
formato de 20 campos. ArIA lo necesita antes y después de cada cambio para comparar lo pedido con lo
que de verdad quedó (diseño "estado deseado"); sirve igual a cualquier otro cliente.

Solo lee.
"""
import json

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.core.security import require_roles
from app.database import get_db
from app.models import (Form, FormCategory, FormModerators, FormQuestion, Option, Question, QuestionCategory,
                        QuestionFilterCondition, QuestionTableRelation, User, UserType)

router = APIRouter()


@router.get("/formatos/{form_id}")
def estado_formato(form_id: int, db: Session = Depends(get_db),
                   current_user: User = Depends(require_roles([UserType.admin, UserType.creator]))):
    form = db.query(Form).filter(Form.id == form_id).first()
    if not form:
        raise HTTPException(status_code=404, detail=f"El formato {form_id} no existe.")
    carpeta = db.query(FormCategory).filter(FormCategory.id == form.id_category).first() \
        if form.id_category else None

    qids = [r.question_id for r in db.query(FormQuestion).filter(FormQuestion.form_id == form_id)
            .order_by(FormQuestion.id)]
    preguntas = {q.id: q for q in db.query(Question).filter(Question.id.in_(qids))} if qids else {}
    cats = {c.id: c for c in db.query(QuestionCategory)}
    opciones = {}
    for o in db.query(Option).filter(Option.question_id.in_(qids)).order_by(Option.id) if qids else []:
        opciones.setdefault(o.question_id, []).append(o.option_text)
    origen = {r.question_id: r for r in db.query(QuestionTableRelation)
              .filter(QuestionTableRelation.question_id.in_(qids))} if qids else {}
    filtros = {}
    for c in db.query(QuestionFilterCondition).filter(QuestionFilterCondition.form_id == form_id):
        filtros.setdefault(c.filtered_question_id, []).append({
            "fuente": c.source_question_id, "condicion": c.condition_question_id,
            "operador": c.operator, "valor": c.expected_value, "solo_ultimo": c.use_latest_only,
            "formato_que_cita": c.ref_form_id})

    campos = []
    for qid in qids:
        q = preguntas.get(qid)
        if not q:
            continue
        cat = cats.get(q.id_category)
        padre = cats.get(cat.parent_id) if cat and cat.parent_id else None
        r = origen.get(qid)
        campos.append({
            "id": q.id, "texto": q.question_text, "tipo": q.question_type.value
            if hasattr(q.question_type, "value") else q.question_type,
            "propio": q.id_form == form_id, "obligatorio": bool(q.required), "unico": bool(q.unique_answer),
            "descripcion": q.description,
            "categoria": {"id": cat.id, "nombre": cat.name, "padre": padre.name if padre else None} if cat else None,
            "opciones": opciones.get(qid, []),
            "origen": {"tabla": r.name_table, "campo": r.field_name, "formato": r.related_form_id,
                       "pregunta": r.related_question_id, "usuario_logueado": r.logged_user_part} if r else None,
            "filtros": filtros.get(qid, []),
        })

    diseno = form.form_design
    if isinstance(diseno, str):
        try:
            diseno = json.loads(diseno)
        except ValueError:
            diseno = []
    return {
        "formato": {"id": form.id, "titulo": form.title, "descripcion": form.description,
                    "tipo": form.format_type.value if hasattr(form.format_type, "value") else form.format_type,
                    "publicado": bool(form.is_enabled),
                    # Guía v3: borrador → publicar es POST /forms/publish/{id}; el toggle viejo solo toca is_enabled
                    "estado": getattr(getattr(form, "form_status", None), "value", None),
                    "carpeta": {"id": carpeta.id, "nombre": carpeta.name} if carpeta else None,
                    "modo_aprobacion": form.approval_mode, "creador": form.user_id,
                    # quién puede diligenciarlo: los asignados del formato son sus moderadores
                    "asignados": [{"id": u.id, "nombre": u.name, "email": u.email, "documento": u.num_document}
                                  for u in db.query(User).join(FormModerators, FormModerators.user_id == User.id)
                                  .filter(FormModerators.form_id == form.id).order_by(User.name)]},
        "campos": campos,
        "diseno": diseno or [],
    }


# ─────────────────────────────────────────────────────────────────────────────
# Estado de VARIOS formatos en una llamada (SM-26)
# ─────────────────────────────────────────────────────────────────────────────
# Para la "foto" de toda la estructura ArIA hacía una llamada por formato (190
# viajes). Esta ruta devuelve el mismo estado, formato por formato, en una sola.
# Reutiliza `estado_formato` tal cual: la respuesta de cada uno es IDÉNTICA a la
# de GET /estado/formatos/{id}. Solo lee.

_MAX_LOTE = 500


@router.get("/formatos")
def estado_formatos_lote(ids: str = "", todos: bool = False, sin_diseno: bool = False,
                         db: Session = Depends(get_db),
                         current_user: User = Depends(require_roles([UserType.admin, UserType.creator]))):
    """Estado de varios formatos: `?ids=12,45,78` o `?todos=true`.

    `sin_diseno=true` omite el diseño de cada formato (lo más pesado).
    Los ids que no existen van en `no_encontrados`; no hacen fallar el lote.
    """
    if todos:
        lista = [r.id for r in db.query(Form.id).order_by(Form.id)]
    else:
        lista = []
        for pedazo in ids.split(","):
            pedazo = pedazo.strip()
            if not pedazo:
                continue
            if not pedazo.isdigit():
                raise HTTPException(status_code=400, detail=f"Id de formato no válido: {pedazo!r}")
            if int(pedazo) not in lista:
                lista.append(int(pedazo))
        if not lista:
            raise HTTPException(status_code=400, detail="Indica los formatos con ?ids=1,2,3 o usa ?todos=true.")
    if len(lista) > _MAX_LOTE:
        raise HTTPException(status_code=400,
                            detail=f"Son {len(lista)} formatos; el máximo por llamada es {_MAX_LOTE}.")

    # Todo en pocas consultas (no ~8 por formato). Armado igual que `estado_formato`;
    # la prueba de que da lo mismo está en la nota de SM-26.
    forms = {f.id: f for f in db.query(Form).filter(Form.id.in_(lista))}
    no_encontrados = [i for i in lista if i not in forms]
    presentes = [i for i in lista if i in forms]
    if not presentes:
        return {"cantidad": 0, "formatos": [], "no_encontrados": no_encontrados}

    carpetas = {c.id: c for c in db.query(FormCategory).filter(
        FormCategory.id.in_({f.id_category for f in forms.values() if f.id_category}))}
    qids_por_form = {}
    for r in db.query(FormQuestion).filter(FormQuestion.form_id.in_(presentes)).order_by(FormQuestion.id):
        qids_por_form.setdefault(r.form_id, []).append(r.question_id)
    todos_qids = {q for l in qids_por_form.values() for q in l}
    preguntas = {q.id: q for q in db.query(Question).filter(Question.id.in_(todos_qids))} if todos_qids else {}
    cats = {c.id: c for c in db.query(QuestionCategory)}
    opciones = {}
    if todos_qids:
        for o in db.query(Option).filter(Option.question_id.in_(todos_qids)).order_by(Option.id):
            opciones.setdefault(o.question_id, []).append(o.option_text)
    origen = {r.question_id: r for r in db.query(QuestionTableRelation)
              .filter(QuestionTableRelation.question_id.in_(todos_qids))} if todos_qids else {}
    filtros = {}
    for c in db.query(QuestionFilterCondition).filter(QuestionFilterCondition.form_id.in_(presentes)):
        filtros.setdefault((c.form_id, c.filtered_question_id), []).append({
            "fuente": c.source_question_id, "condicion": c.condition_question_id,
            "operador": c.operator, "valor": c.expected_value, "solo_ultimo": c.use_latest_only,
            "formato_que_cita": c.ref_form_id})
    asignados = {}
    for fm_id, u in (db.query(FormModerators.form_id, User).join(User, FormModerators.user_id == User.id)
                     .filter(FormModerators.form_id.in_(presentes)).order_by(User.name)):
        asignados.setdefault(fm_id, []).append(
            {"id": u.id, "nombre": u.name, "email": u.email, "documento": u.num_document})

    formatos = []
    for form_id in presentes:
        form = forms[form_id]
        carpeta = carpetas.get(form.id_category) if form.id_category else None
        campos = []
        for qid in qids_por_form.get(form_id, []):
            q = preguntas.get(qid)
            if not q:
                continue
            cat = cats.get(q.id_category)
            padre = cats.get(cat.parent_id) if cat and cat.parent_id else None
            r = origen.get(qid)
            campos.append({
                "id": q.id, "texto": q.question_text, "tipo": q.question_type.value
                if hasattr(q.question_type, "value") else q.question_type,
                "propio": q.id_form == form_id, "obligatorio": bool(q.required), "unico": bool(q.unique_answer),
                "descripcion": q.description,
                "categoria": {"id": cat.id, "nombre": cat.name, "padre": padre.name if padre else None} if cat else None,
                "opciones": opciones.get(qid, []),
                "origen": {"tabla": r.name_table, "campo": r.field_name, "formato": r.related_form_id,
                           "pregunta": r.related_question_id, "usuario_logueado": r.logged_user_part} if r else None,
                "filtros": filtros.get((form_id, qid), []),
            })
        estado = {
            "formato": {"id": form.id, "titulo": form.title, "descripcion": form.description,
                        "tipo": form.format_type.value if hasattr(form.format_type, "value") else form.format_type,
                        "publicado": bool(form.is_enabled),
                        "estado": getattr(getattr(form, "form_status", None), "value", None),
                        "carpeta": {"id": carpeta.id, "nombre": carpeta.name} if carpeta else None,
                        "modo_aprobacion": form.approval_mode, "creador": form.user_id,
                        "asignados": asignados.get(form_id, [])},
            "campos": campos,
        }
        if not sin_diseno:
            diseno = form.form_design
            if isinstance(diseno, str):
                try:
                    diseno = json.loads(diseno)
                except ValueError:
                    diseno = []
            estado["diseno"] = diseno or []
        formatos.append(estado)

    return {"cantidad": len(formatos), "formatos": formatos, "no_encontrados": no_encontrados}


# ─────────────────────────────────────────────────────────────────────────────
# Salud de la base (SM-91)
# ─────────────────────────────────────────────────────────────────────────────
# Lo que se encontró a mano el 11-dic (2.133 vínculos campo-formato repetidos,
# registros de bitácora huérfanos…) en UNA lectura, para cualquier instalación.
# Solo lee. Cada revisión devuelve cuántos casos hay y hasta 20 ejemplos.
# Si una revisión falla (tabla que no existe en esa instalación), se informa
# el error en esa revisión y las demás siguen.

_EJEMPLOS = 20

_REVISIONES = [
    {
        "clave": "vinculos_repetidos",
        "titulo": "Campos vinculados dos veces al mismo formato",
        "por_que_importa": "Inflan conteos y créditos. Desde el 11-dic la base no deja crear nuevos.",
        "conteo": """
            SELECT coalesce(sum(n - 1), 0) FROM (
              SELECT count(*) n FROM form_questions GROUP BY form_id, question_id HAVING count(*) > 1) d""",
        "ejemplos": """
            SELECT form_id, question_id, count(*) - 1 AS sobran FROM form_questions
            GROUP BY form_id, question_id HAVING count(*) > 1 ORDER BY 3 DESC LIMIT :lim""",
    },
    {
        "clave": "campos_sin_formato",
        "titulo": "Campos sin uso",
        "por_que_importa": "Mismo criterio que «Campos sin uso» en Construir: sin formato, sin respuestas, "
                           "fuera de todo diseño y sin reglas. Se pueden borrar desde allí.",
        "conteo": r"""
            WITH d AS (
              SELECT DISTINCT (m[1])::bigint AS qid
              FROM forms f, LATERAL regexp_matches(f.form_design, '"id_question"\s*:\s*"?(\d+)"?', 'g') m
              WHERE f.form_design IS NOT NULL)
            SELECT count(*) FROM questions q
            WHERE NOT EXISTS (SELECT 1 FROM form_questions fq WHERE fq.question_id = q.id)
              AND NOT EXISTS (SELECT 1 FROM answers a WHERE a.question_id = q.id)
              AND NOT EXISTS (SELECT 1 FROM relation_question_rule r WHERE r.id_question = q.id)
              AND NOT EXISTS (SELECT 1 FROM d WHERE d.qid = q.id)""",
        "ejemplos": r"""
            WITH d AS (
              SELECT DISTINCT (m[1])::bigint AS qid
              FROM forms f, LATERAL regexp_matches(f.form_design, '"id_question"\s*:\s*"?(\d+)"?', 'g') m
              WHERE f.form_design IS NOT NULL)
            SELECT q.id, q.question_text FROM questions q
            WHERE NOT EXISTS (SELECT 1 FROM form_questions fq WHERE fq.question_id = q.id)
              AND NOT EXISTS (SELECT 1 FROM answers a WHERE a.question_id = q.id)
              AND NOT EXISTS (SELECT 1 FROM relation_question_rule r WHERE r.id_question = q.id)
              AND NOT EXISTS (SELECT 1 FROM d WHERE d.qid = q.id)
            ORDER BY q.id DESC LIMIT :lim""",
    },
    {
        "clave": "opciones_repetidas",
        "titulo": "Opciones repetidas dentro del mismo campo",
        "por_que_importa": "La persona ve la misma opción dos veces en la lista.",
        "conteo": """
            SELECT coalesce(sum(n - 1), 0) FROM (
              SELECT count(*) n FROM options
              GROUP BY question_id, lower(btrim(option_text)) HAVING count(*) > 1) d""",
        "ejemplos": """
            SELECT question_id, min(option_text) AS opcion, count(*) - 1 AS sobran FROM options
            GROUP BY question_id, lower(btrim(option_text)) HAVING count(*) > 1
            ORDER BY 3 DESC LIMIT :lim""",
    },
    {
        "clave": "listas_sin_campo_origen",
        "titulo": "Listas que no dicen de qué campo toman sus valores",
        "por_que_importa": "La lista puede salir vacía al diligenciar.",
        "conteo": "SELECT count(*) FROM question_table_relations WHERE related_question_id IS NULL",
        "ejemplos": """
            SELECT r.question_id, q.question_text, r.name_table FROM question_table_relations r
            JOIN questions q ON q.id = r.question_id
            WHERE r.related_question_id IS NULL ORDER BY r.question_id DESC LIMIT :lim""",
    },
    {
        "clave": "listas_sin_formato_origen",
        "titulo": "Listas que no guardan de qué formato salen",
        "por_que_importa": "Informativo: el formato se deduce del campo de origen. Afecta sobre todo al diseñador.",
        "conteo": """
            SELECT count(*) FROM question_table_relations
            WHERE related_form_id IS NULL AND related_question_id IS NOT NULL""",
        "ejemplos": """
            SELECT r.question_id, q.question_text, r.related_question_id FROM question_table_relations r
            JOIN questions q ON q.id = r.question_id
            WHERE r.related_form_id IS NULL AND r.related_question_id IS NOT NULL
            ORDER BY r.question_id DESC LIMIT :lim""",
    },
    {
        "clave": "diseno_sin_vinculo",
        "titulo": "Campos que están en el diseño pero no vinculados al formato",
        "por_que_importa": "Se ven al diligenciar, pero pueden faltar en descargas, conteos y listas.",
        "conteo": r"""
            WITH d AS (
              SELECT DISTINCT f.id AS form_id, (m[1])::bigint AS qid
              FROM forms f, LATERAL regexp_matches(f.form_design, '"id_question"\s*:\s*"?(\d+)"?', 'g') m
              WHERE f.form_design IS NOT NULL)
            SELECT count(*) FROM d
            WHERE NOT EXISTS (SELECT 1 FROM form_questions fq WHERE fq.form_id = d.form_id AND fq.question_id = d.qid)
              AND EXISTS (SELECT 1 FROM questions q WHERE q.id = d.qid)""",
        "ejemplos": r"""
            WITH d AS (
              SELECT DISTINCT f.id AS form_id, f.title, (m[1])::bigint AS qid
              FROM forms f, LATERAL regexp_matches(f.form_design, '"id_question"\s*:\s*"?(\d+)"?', 'g') m
              WHERE f.form_design IS NOT NULL)
            SELECT d.form_id, d.title, d.qid AS question_id FROM d
            WHERE NOT EXISTS (SELECT 1 FROM form_questions fq WHERE fq.form_id = d.form_id AND fq.question_id = d.qid)
              AND EXISTS (SELECT 1 FROM questions q WHERE q.id = d.qid)
            ORDER BY d.form_id DESC LIMIT :lim""",
    },
    {
        "clave": "bitacora_sin_registro",
        "titulo": "Registros de bitácora que apuntan a respuestas que ya no existen",
        "por_que_importa": "Quedan huérfanos al borrar respuestas; ocupan espacio y no se pueden abrir.",
        "conteo": """
            SELECT count(*) FROM relation_bitacora rb
            WHERE rb.id_response IS NOT NULL
              AND NOT EXISTS (SELECT 1 FROM responses r WHERE r.id = rb.id_response)""",
        "ejemplos": """
            SELECT rb.id, rb.id_response FROM relation_bitacora rb
            WHERE rb.id_response IS NOT NULL
              AND NOT EXISTS (SELECT 1 FROM responses r WHERE r.id = rb.id_response)
            ORDER BY rb.id DESC LIMIT :lim""",
    },
    {
        "clave": "tipos_desconocidos",
        "titulo": "Campos con un tipo que el sistema no reconoce",
        "por_que_importa": "Se muestran como texto sin avisar (una firma dañada se vería como texto).",
        "conteo": """
            SELECT count(*) FROM questions
            WHERE lower(cast(question_type AS varchar)) <> ALL (cast(:tipos AS varchar[]))""",
        "ejemplos": """
            SELECT id, question_text, cast(question_type AS varchar) AS tipo FROM questions
            WHERE lower(cast(question_type AS varchar)) <> ALL (cast(:tipos AS varchar[]))
            ORDER BY id DESC LIMIT :lim""",
    },
]


@router.get("/salud")
def salud_de_la_base(db: Session = Depends(get_db),
                     current_user: User = Depends(require_roles([UserType.admin]))):
    """Problemas de integridad de la base, con conteo y hasta 20 ejemplos de cada uno.

    Solo lee. Pensado para el administrador y para el diagnóstico de ArIA.
    """
    from sqlalchemy import text
    from app.models import QuestionType

    tipos = [t.value for t in QuestionType]
    revisiones = []
    for r in _REVISIONES:
        params = {"lim": _EJEMPLOS, "tipos": tipos}
        item = {"clave": r["clave"], "titulo": r["titulo"], "por_que_importa": r["por_que_importa"]}
        try:
            # SAVEPOINT: si una revisión falla, no deja la transacción abortada
            # para las siguientes.
            with db.begin_nested():
                item["cantidad"] = int(db.execute(text(r["conteo"]), params).scalar() or 0)
                item["ejemplos"] = [dict(f._mapping) for f in
                                    db.execute(text(r["ejemplos"]), params)] if item["cantidad"] else []
        except Exception as e:  # tabla o columna que no existe en esta instalación
            item["cantidad"] = None
            item["ejemplos"] = []
            item["error"] = str(e).splitlines()[0][:200]
        revisiones.append(item)

    return {
        "total_problemas": sum(i["cantidad"] or 0 for i in revisiones),
        "revisiones": revisiones,
        "resumen": {i["clave"]: i["cantidad"] for i in revisiones},
    }
