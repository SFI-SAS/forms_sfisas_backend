"""Una respuesta aprobada no se edita (auditoría 18-nov, A13 opción A).

`responses.status` nunca pasa a 'approved': la aprobación vive en
`response_approvals`, una fila por participante, y el resto del sistema (vistas
conjuntas, móvil, ArIA) filtra por `status == submitted`. Por eso la regla
«aprobada = inmutable», que preguntaba por ese estado, nunca se cumplía y el
dueño podía editar una respuesta ya aprobada.

Aquí «aprobada» se calcula igual que la pantalla (`computeApprovalStatus` en
ResponsesModal): tiene aprobadores y todos aprobaron. Los recibidores no
cuentan: recibir no es aprobar.

Excepciones:
- un permiso de edición que el administrador aprobó y todavía no se usó
  (`response_edit_requests`, el flujo pensado justo para corregir algo así);
- un administrador.
"""
from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from app.models import ApprovalStatus, ResponseApproval, ResponseEditRequest, UserType


def esta_aprobada(db: Session, response_id: int) -> bool:
    estados = [
        s for (s,) in db.query(ResponseApproval.status).filter(
            ResponseApproval.response_id == response_id,
            ResponseApproval.participant_role == "approver",
        ).all()
    ]
    return bool(estados) and all(s == ApprovalStatus.aprobado for s in estados)


def tiene_permiso_de_edicion(db: Session, response_id: int, user_id: int) -> bool:
    return db.query(ResponseEditRequest.id).filter(
        ResponseEditRequest.response_id == response_id,
        ResponseEditRequest.requester_id == user_id,
        ResponseEditRequest.status == "approved",
    ).first() is not None


def exigir_editable(db: Session, response_id: int, user) -> None:
    """403 si la respuesta ya está aprobada y el usuario no tiene con qué editarla."""
    if not esta_aprobada(db, response_id):
        return
    if getattr(getattr(user, "user_type", None), "value", None) == UserType.admin.value:
        return
    if tiene_permiso_de_edicion(db, response_id, user.id):
        return
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Esta respuesta ya fue aprobada y no se puede editar. "
               "Para corregirla, pide un permiso de edición al administrador.",
    )
