"""Consecutivo automático por formato (informe 22-nov, 3.2).

Un campo de texto con `questions.sequence_config` no lo escribe nadie: el
servidor le pone el número cuando el registro pasa a ENVIADO y lo guarda como
una respuesta normal, así que se imprime en el PDF, se filtra y sirve de llave
para las listas de otros formatos.

Reglas:
- Se asigna al enviar, no al guardar el borrador, para no gastar números.
- No se reasigna: si el registro ya tiene número, se conserva (también al
  editar o al reenviar un rechazado).
- La numeración es por formato: si el mismo campo se usa en dos formatos, cada
  uno lleva la suya.
- El contador se toma con FOR UPDATE dentro de la transacción del envío: dos
  envíos simultáneos esperan uno al otro y no repiten número.
- Si la transacción del envío se revierte, el número no se gasta.

Configuración (`sequence_config`):
    prefix        texto antes del número, p. ej. "PED-" (máx. 20)
    digits        cantidad mínima de dígitos, se rellena con ceros (1-10, def. 4)
    with_year     incluye el año: PED-2026-0001
    reset_yearly  vuelve a empezar cada año
    start         primer número (def. 1)
    show_next     al diligenciar, muestra el número que saldría si se envía
                  ahora (solo informativo: no se reserva; si otro envía antes,
                  al enviar se asigna el siguiente libre)
"""
from datetime import datetime
from typing import Optional
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.models import Answer, Form, FormQuestion, FormSequence, Question

_ZONA = ZoneInfo("America/Bogota")


def normalizar_config(cfg) -> Optional[dict]:
    """Valida y completa la configuración. None/{} o enabled=false = sin consecutivo."""
    if not cfg or not isinstance(cfg, dict) or cfg.get("enabled") is False:
        return None
    prefijo = str(cfg.get("prefix") or "")
    if len(prefijo) > 20:
        raise HTTPException(422, "El prefijo del consecutivo puede tener máximo 20 caracteres.")
    try:
        digitos = int(cfg.get("digits") or 4)
        inicio = int(cfg.get("start") or 1)
    except (TypeError, ValueError):
        raise HTTPException(422, "Los dígitos y el número inicial del consecutivo deben ser números enteros.")
    if not 1 <= digitos <= 10:
        raise HTTPException(422, "El consecutivo debe tener entre 1 y 10 dígitos.")
    if inicio < 1:
        raise HTTPException(422, "El número inicial del consecutivo debe ser 1 o mayor.")
    return {
        "prefix": prefijo,
        "digits": digitos,
        "with_year": bool(cfg.get("with_year")),
        "reset_yearly": bool(cfg.get("reset_yearly")),
        "start": inicio,
        "show_next": bool(cfg.get("show_next")),
    }


def formatear(cfg: dict, numero: int, anio: int) -> str:
    cuerpo = str(numero).zfill(int(cfg.get("digits") or 4))
    anio_txt = f"{anio}-" if cfg.get("with_year") else ""
    return f'{cfg.get("prefix") or ""}{anio_txt}{cuerpo}'


def ejemplo(cfg: dict) -> str:
    """Cómo se verá el primer número; para mostrarlo en pantalla."""
    c = normalizar_config(cfg) or {}
    return formatear(c, c.get("start", 1), datetime.now(_ZONA).year) if c else ""


def siguiente(db: Session, form_id: int, question_id: int, cfg: dict) -> str:
    """Toma el siguiente número del contador (con bloqueo). No hace commit."""
    anio = datetime.now(_ZONA).year
    periodo = str(anio) if cfg.get("reset_yearly") else ""
    # Crea la fila si no existe sin chocar con otro envío simultáneo...
    db.execute(
        pg_insert(FormSequence)
        .values(form_id=form_id, question_id=question_id, period=periodo,
                next_value=int(cfg.get("start") or 1))
        .on_conflict_do_nothing(index_elements=["form_id", "question_id", "period"])
    )
    # ...y la bloquea hasta el commit del envío.
    fila = (
        db.query(FormSequence)
        .filter_by(form_id=form_id, question_id=question_id, period=periodo)
        .with_for_update()
        .one()
    )
    numero = fila.next_value
    fila.next_value = numero + 1
    db.flush()
    return formatear(cfg, numero, anio)


def proximo(db: Session, form_id: int, question_id: int, cfg: dict) -> str:
    """El número que saldría si se enviara ahora. Solo lee: no bloquea, no
    crea la fila del contador ni gasta el número."""
    anio = datetime.now(_ZONA).year
    periodo = str(anio) if cfg.get("reset_yearly") else ""
    valor = (
        db.query(FormSequence.next_value)
        .filter_by(form_id=form_id, question_id=question_id, period=periodo)
        .scalar()
    )
    return formatear(cfg, valor if valor is not None else int(cfg.get("start") or 1), anio)


def preguntas_consecutivo(db: Session, form_id: int) -> list:
    """[(question_id, config)] de los campos consecutivos de un formato."""
    filas = (
        db.query(Question.id, Question.sequence_config)
        .join(FormQuestion, FormQuestion.question_id == Question.id)
        .filter(FormQuestion.form_id == form_id, Question.sequence_config.isnot(None))
        .all()
    )
    salida = []
    for qid, cfg in filas:
        try:
            c = normalizar_config(cfg)
        except HTTPException:
            c = None
        if c:
            salida.append((qid, c))
    return salida


def es_consecutivo(db: Session, question_id) -> bool:
    try:
        qid = int(question_id)
    except (TypeError, ValueError):
        return False
    cfg = db.query(Question.sequence_config).filter(Question.id == qid).scalar()
    return bool(cfg) and isinstance(cfg, dict) and cfg.get("enabled") is not False


def _elemento_del_diseño(diseño, question_id: int) -> Optional[str]:
    """id del elemento del diseño que muestra la pregunta (para que el registro
    lo pinte en su sitio, igual que una respuesta escrita a mano)."""
    pendientes = [diseño]
    objetivo = str(question_id)
    while pendientes:
        x = pendientes.pop()
        if isinstance(x, dict):
            if str(x.get("linkExternalId", "")) == objetivo and x.get("id"):
                return str(x["id"])
            pendientes.extend(x.values())
        elif isinstance(x, list):
            pendientes.extend(x)
    return None


def asignar(db: Session, response_id: int, form_id: int) -> dict:
    """Pone el número a cada campo consecutivo del registro que todavía no lo
    tenga. Llamar justo cuando el registro pasa a enviado, ANTES del commit.
    Devuelve {question_id: valor} de lo asignado ahora."""
    campos = preguntas_consecutivo(db, form_id)
    if not campos:
        return {}
    diseño = db.query(Form.form_design).filter(Form.id == form_id).scalar()
    if isinstance(diseño, str):
        import json
        try:
            diseño = json.loads(diseño)
        except ValueError:
            diseño = None
    asignados = {}
    for qid, cfg in campos:
        ya = (
            db.query(Answer.id, Answer.answer_text)
            .filter(Answer.response_id == response_id, Answer.question_id == qid,
                    Answer.repeated_id.is_(None))
            .all()
        )
        if any((t or "").strip() for _, t in ya):
            continue
        # Un vacío que haya quedado de antes se reemplaza, para no dejar dos.
        for aid, _ in ya:
            db.query(Answer).filter(Answer.id == aid).delete(synchronize_session=False)
        valor = siguiente(db, form_id, qid, cfg)
        db.add(Answer(
            response_id=response_id,
            question_id=qid,
            answer_text=valor,
            form_design_element_id=_elemento_del_diseño(diseño, qid) if diseño else None,
        ))
        asignados[qid] = valor
    if asignados:
        db.flush()
    return asignados


def valores_del_registro(db: Session, response_id: int, form_id: int) -> dict:
    """{question_id: valor} de los consecutivos ya puestos en el registro."""
    campos = [qid for qid, _ in preguntas_consecutivo(db, form_id)]
    if not campos:
        return {}
    filas = (
        db.query(Answer.question_id, Answer.answer_text)
        .filter(Answer.response_id == response_id, Answer.question_id.in_(campos))
        .all()
    )
    return {qid: t for qid, t in filas if (t or "").strip()}
