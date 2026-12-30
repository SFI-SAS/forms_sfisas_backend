import logging
from typing import Any, Dict, List
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
# `Session` de SQLAlchemy. Antes se importaba `from requests import Session`,
# que es la sesión HTTP de la librería `requests`: no tiene nada que ver con
# la base. Funcionaba de casualidad porque el parámetro lo resuelve
# `Depends(get_db)`, pero la anotación mentía.
from sqlalchemy.orm import Session

from app.api.controllers.responsibility_service import ResponsibilityTransferService
from app.core.security import get_current_user, require_roles
from app.database import get_db
from app.models import User, UserType


class TransferRequest(BaseModel):
    from_user_id: int
    to_user_id: int

class SpecificTransferRequest(BaseModel):
    from_user_id: int
    to_user_id: int
    form_ids: List[int]
    # Por defecto, TODO lo transferible. Sin 'pending_approvals' aquí, quien
    # llamara sin indicar tipos se dejaría atrás justo lo que tiene a alguien
    # esperando.
    responsibility_types: List[str] = [
        'schedules', 'approvals', 'notifications', 'moderators', 'pending_approvals'
    ]

class ReceivedTransferRequest(BaseModel):
    from_user_id: int
    to_user_id: int
    # De quién venía lo que se va a pasar.
    original_user_id: int

class BatchTransferRequest(BaseModel):
    transfers: List[Dict[str, Any]]

logger = logging.getLogger(__name__)

router = APIRouter()

@router.post("/transfer-responsibilities")
async def transfer_responsibilities(
    request: TransferRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Transfiere todas las responsabilidades de un usuario a otro
    AUTOMÁTICAMENTE detecta y maneja duplicados sin necesidad de especificar exclusiones
    """
    try:
        if current_user.user_type.name != UserType.admin.name:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="User does not have permission to create forms"
            )
        service = ResponsibilityTransferService(db)
        result = service.transfer_all_responsibilities(
            request.from_user_id,
            request.to_user_id,
            current_user.id,
        )
        return result
    except HTTPException:
        # Los 403/404 que lanza el propio endpoint tienen que salir tal cual:
        # antes se convertían todos en el mismo 400 sin motivo.
        raise
    except ValueError as e:
        # Errores de validación del servicio ("no existe el usuario", "hay que
        # indicar al menos un formato"): son para quien llama, y el mensaje es
        # nuestro, no un detalle interno.
        raise HTTPException(status_code=400, detail=str(e))
    except Exception:
        logger.exception("Falló la transferencia de responsabilidades")
        raise HTTPException(status_code=400, detail="No se pudo procesar la solicitud")

@router.post("/transfer-specific-responsibilities")
async def transfer_specific_responsibilities(
    request: SpecificTransferRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles([UserType.admin])),
):
    """
    Transfiere responsabilidades específicas por formulario.

    SECURITY (ID-005 / ID-020): solo admin puede ejecutar transferencias masivas.

    Ejemplo de uso:
    {
        "from_user_id": 1,
        "to_user_id": 2,
        "form_ids": [1, 3],  // Solo transferir formularios 1 y 3
        "responsibility_types": ["schedules", "notifications"]
    }
    """
    try:
        service = ResponsibilityTransferService(db)
        result = service.transfer_specific_responsibilities(
            request.from_user_id,
            request.to_user_id,
            request.form_ids,
            request.responsibility_types,
            current_user.id,
        )
        return result
    except HTTPException:
        # Los 403/404 que lanza el propio endpoint tienen que salir tal cual:
        # antes se convertían todos en el mismo 400 sin motivo.
        raise
    except ValueError as e:
        # Errores de validación del servicio ("no existe el usuario", "hay que
        # indicar al menos un formato"): son para quien llama, y el mensaje es
        # nuestro, no un detalle interno.
        raise HTTPException(status_code=400, detail=str(e))
    except Exception:
        logger.exception("Falló la transferencia de responsabilidades")
        raise HTTPException(status_code=400, detail="No se pudo procesar la solicitud")

@router.post("/transfer-received-responsibilities")
def transfer_received_responsibilities(
    request: ReceivedTransferRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles([UserType.admin])),
):
    """Pasa solo lo que una persona había recibido de otra. Lo suyo se queda con ella."""
    try:
        return ResponsibilityTransferService(db).transfer_received_responsibilities(
            request.from_user_id, request.to_user_id, request.original_user_id, current_user.id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception:
        logger.exception("Falló la transferencia de lo recibido")
        raise HTTPException(status_code=400, detail="No se pudo procesar la solicitud")

@router.get("/user-responsibilities/{user_id}")
async def get_user_responsibilities(
    user_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Obtiene todas las responsabilidades de un usuario
    """
    try:
        
        if current_user.user_type.name != UserType.admin.name:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="User does not have permission to create forms"
            )
        service = ResponsibilityTransferService(db)
        result = service.get_user_responsibilities(user_id)
        return result
    except HTTPException:
        # Los 403/404 que lanza el propio endpoint tienen que salir tal cual:
        # antes se convertían todos en el mismo 400 sin motivo.
        raise
    except ValueError as e:
        # Errores de validación del servicio ("no existe el usuario", "hay que
        # indicar al menos un formato"): son para quien llama, y el mensaje es
        # nuestro, no un detalle interno.
        raise HTTPException(status_code=400, detail=str(e))
    except Exception:
        logger.exception("Falló la transferencia de responsabilidades")
        raise HTTPException(status_code=400, detail="No se pudo procesar la solicitud")

