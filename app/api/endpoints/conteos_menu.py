"""Contadores del menú lateral (AsideMenu.astro): Aprobar, Recibir, Bitácora y Aprobar formatos.

El menú los pedía a /approvals/pending/count, /receivers/pending/count y
/bitacora/pending/count, que no existían: siempre daban 404 y nadie veía que
tenía pendientes (prueba de usuario novato, 16-dic-2026).

No se calcula nada nuevo: se cuentan las MISMAS listas que muestran esas
pantallas, para que el número del menú y lo que aparece al entrar coincidan.
  · Aprobar / Recibir: crud.get_forms_pending_approval_for_user (la lista de
    /forms/user/assigned-forms-with-responses), separada por
    my_participant_role y con your_approval_status = 'pendiente', igual que
    ApprovalFormtos.tsx.
  · Bitácora: la lista de /home/pending-bitacora-events.
Solo lectura; no toca el motor de aprobaciones.
"""
import logging
from typing import Any, Dict, List

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.core.security import get_current_user
from app.crud import get_forms_pending_approval_for_user
from app.database import get_db
from app.models import User

logger = logging.getLogger(__name__)
router = APIRouter()


def _pendientes_por_rol(db: Session, user: User, rol: str) -> int:
    try:
        lista: List[Dict[str, Any]] = get_forms_pending_approval_for_user(user.id, db) or []
    except Exception as e:  # el menú no se rompe por un contador
        logger.warning(f"[conteos_menu] aprobaciones de {user.id}: {e}")
        return 0
    return sum(
        1 for f in lista
        if isinstance(f, dict)
        and (f.get("my_participant_role") or "approver") == rol
        and (f.get("your_approval_status") or {}).get("status") == "pendiente"
    )


@router.get("/approvals/pending/count")
def aprobaciones_pendientes(db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    return {"count": _pendientes_por_rol(db, current_user, "approver")}


@router.get("/receivers/pending/count")
def recepciones_pendientes(db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    return {"count": _pendientes_por_rol(db, current_user, "receiver")}


@router.get("/bitacora/pending/count")
def bitacora_pendiente(db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    from app.api.endpoints.home_dashboard import list_pending_bitacora_events_for_me
    try:
        eventos = list_pending_bitacora_events_for_me(db=db, current_user=current_user) or []
    except Exception as e:
        logger.warning(f"[conteos_menu] bitácora de {current_user.id}: {e}")
        return {"count": 0}
    return {"count": len(eventos)}


@router.get("/form-approvals/pending/count")
def formatos_por_aprobar(db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """Construir › Aprobar formatos: formatos que su creador envió a aprobación.

    La misma lista que /forms/pending-approval (form_status = 'enviado'), que
    solo ve el administrador: a los demás se les responde 0."""
    from app.models import Form, FormStatus
    if getattr(getattr(current_user, "user_type", None), "name", None) != "admin":
        return {"count": 0}
    try:
        n = db.query(Form.id).filter(Form.form_status == FormStatus.enviado).count()
    except Exception as e:  # el menú no se rompe por un contador
        logger.warning(f"[conteos_menu] formatos por aprobar: {e}")
        n = 0
    return {"count": n}
