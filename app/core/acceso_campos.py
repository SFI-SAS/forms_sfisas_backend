"""¿Puede este usuario leer las respuestas que alimentan un campo con relación?

Auditoría 18-nov, A4: GET /questions/question-table-relation/answers/{id}
devolvía las respuestas de otro formato (las opciones de la lista, el mapa del
autocompletado) a cualquiera con sesión, para cualquier campo. Quien llena,
aprueba o consulta un formato SÍ lo necesita, así que no se cierra por rol: se
exige que el campo esté en un formato con el que el usuario tenga relación.

Relación con el formato (la misma que usa el listado de «mis formatos»,
`crud.get_forms_by_user_summary`, más los papeles que también lo abren):
  - dueño;
  - asignado a diligenciar (FormModerators);
  - miembro de un perfil activo con el formato o con su carpeta;
  - diligenciador en un servicio (actividad genérica) activo;
  - aprobador o recibidor (FormApproval), o con un paso en una respuesta
    (ResponseApproval, incluye el recibidor aleatorio);
  - editor de respuestas (FormAnswerEditor);
  - ya tiene una respuesta propia en ese formato.
Admin y creator siempre pasan; un consultor (usuario con asignaciones de
consulta activas) también
(sus reglas pueden colgar de un usuario o de un valor, no de un formato).

El campo se busca primero en form_questions y, si no está, en el diseño del
formato: en producción (27-nov) 17 de 1.134 campos con relación estaban solo en
el diseño (los creados desde el Plano antes del arreglo A14).
"""

import json
import re

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.models import (
    ConsultantAssignment,
    Form,
    FormAnswerEditor,
    FormApproval,
    FormModerators,
    FormQuestion,
    GenericActivity,
    GenericActivityForm,
    Profile,
    ProfileCategory,
    ProfileForm,
    ProfileUser,
    Response,
    ResponseApproval,
    User,
    UserType,
)


def _formatos_del_usuario(user_id: int):
    """Select de los ids de formato con los que el usuario tiene relación."""
    perfiles = (
        select(ProfileUser.profile_id)
        .join(Profile, Profile.id == ProfileUser.profile_id)
        .where(ProfileUser.user_id == user_id, Profile.is_active.is_(True))
    )
    return (
        select(Form.id).where(Form.user_id == user_id)
        .union(
            select(FormModerators.form_id).where(FormModerators.user_id == user_id),
            select(ProfileForm.form_id).where(ProfileForm.profile_id.in_(perfiles)),
            select(Form.id).where(Form.id_category.in_(
                select(ProfileCategory.category_id).where(ProfileCategory.profile_id.in_(perfiles))
            )),
            select(GenericActivityForm.form_id)
            .join(GenericActivity, GenericActivity.id == GenericActivityForm.activity_id)
            .where(GenericActivityForm.user_id == user_id, GenericActivity.is_active.is_(True)),
            select(FormApproval.form_id).where(FormApproval.user_id == user_id),
            select(Response.form_id)
            .join(ResponseApproval, ResponseApproval.response_id == Response.id)
            .where(ResponseApproval.user_id == user_id),
            select(FormAnswerEditor.form_id).where(FormAnswerEditor.user_id == user_id),
            select(Response.form_id).where(Response.user_id == user_id),
        )
    )


def puede_leer_campo_relacionado(user: User, question_id: int, db: Session) -> bool:
    if user is None:
        return False
    if user.user_type in (UserType.admin, UserType.creator):
        return True
    # Consultor = usuario con asignaciones de consulta activas (no es un rol).
    if db.query(ConsultantAssignment.id).filter(
        ConsultantAssignment.consultant_id == user.id,
        ConsultantAssignment.is_active.is_(True),
    ).first():
        return True

    mis_formatos = _formatos_del_usuario(user.id).subquery()

    # 1. Lo normal: el campo está vinculado a uno de sus formatos.
    if db.query(FormQuestion.id).filter(
        FormQuestion.question_id == question_id,
        FormQuestion.form_id.in_(select(mis_formatos.c[0])),
    ).first():
        return True

    # 2. Respaldo: el campo está en el diseño de uno de sus formatos.
    patron = re.compile(
        r'"(?:id_question|questionId|question_id|id)"\s*:\s*"?%d(?!\d)' % int(question_id)
    )
    disenos = db.query(Form.form_design).filter(
        Form.id.in_(select(mis_formatos.c[0])),
        Form.form_design.isnot(None),
    )
    for (diseno,) in disenos:
        texto = diseno if isinstance(diseno, str) else json.dumps(diseno)
        if patron.search(texto):
            return True
    return False
