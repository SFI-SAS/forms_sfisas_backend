"""Campos de respuesta única (`questions.unique_answer`).

Hasta el informe del 22-nov (4.1) solo la pantalla lo revisaba, consultando
GET /questions/{id}/answer-exists antes de guardar. El API, la app móvil sin
conexión o dos personas a la vez podían guardar el repetido. Este módulo es la
única regla, y la usan la consulta de la pantalla, la creación y la edición de
respuestas.

Alcance: por formato. Si el mismo campo se comparte entre formatos, el valor
puede repetirse en formatos distintos, pero no dentro del mismo. Los borradores
no cuentan, porque un borrador abandonado no debe bloquear el valor para siempre.
"""
import json
from typing import Optional

from fastapi import HTTPException, status
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models import Answer, Question, Response, ResponseStatus


def normalizar(valor) -> str:
    """Recorta, colapsa espacios y pasa a minúsculas (sin quitar tildes)."""
    if valor is None:
        return ""
    return " ".join(str(valor).strip().lower().split())


def _texto_normalizado_sql(columna):
    # Lo mismo que normalizar(), del lado de Postgres.
    return func.regexp_replace(func.lower(func.trim(columna)), r"\s+", " ", "g")


def buscar_repetido(
    db: Session,
    question_id: int,
    valor,
    form_id: Optional[int],
    excluir_response_id: Optional[int] = None,
) -> Optional[int]:
    """Id de otra respuesta (no borrador) del formato que ya tiene ese valor, o None.
    Con form_id None el alcance es toda la instalación."""
    norm = normalizar(valor)
    if not norm:
        return None
    q = (
        db.query(Answer.response_id)
        .join(Response, Response.id == Answer.response_id)
        .filter(
            Answer.question_id == question_id,
            Response.status != ResponseStatus.draft,
            _texto_normalizado_sql(Answer.answer_text) == norm,
        )
    )
    if form_id is not None:
        q = q.filter(Response.form_id == form_id)
    if excluir_response_id is not None:
        q = q.filter(Answer.response_id != excluir_response_id)
    fila = q.first()
    return fila[0] if fila else None


def exigir_unico(
    db: Session,
    question_id: int,
    valor,
    form_id: int,
    response_id: Optional[int],
) -> None:
    """409 si la pregunta es de respuesta única y el valor ya está en otra respuesta."""
    pregunta = (
        db.query(Question.unique_answer, Question.question_text)
        .filter(Question.id == question_id)
        .first()
    )
    if not pregunta or not pregunta.unique_answer:
        return
    if buscar_repetido(db, question_id, valor, form_id, response_id) is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"«{pregunta.question_text}» ya tiene el valor «{str(valor).strip()}» "
                   "en otro registro de este formato y no admite repetidos.",
        )


def exigir_unico_en_payload(db: Session, answer, form_id: int) -> None:
    """Igual que exigir_unico, para el cuerpo de /save-answers/: question_id entero
    (una respuesta) o texto con un JSON {question_id: valor} (varias)."""
    qid = getattr(answer, "question_id", None)
    if isinstance(qid, int):
        exigir_unico(db, qid, answer.answer_text, form_id, answer.response_id)
        return
    if isinstance(qid, str):
        try:
            varias = json.loads(answer.answer_text or "")
        except (TypeError, ValueError):
            return  # create_answer_in_db ya responde 400 con este cuerpo
        if isinstance(varias, dict):
            for k, v in varias.items():
                try:
                    exigir_unico(db, int(k), v, form_id, answer.response_id)
                except (TypeError, ValueError):
                    continue
