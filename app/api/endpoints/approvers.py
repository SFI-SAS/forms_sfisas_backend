from datetime import datetime, timezone
import json
import os
from pathlib import Path
from typing import Dict, List, Literal, Optional, Tuple
import uuid
from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile, status
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field as PydanticField
from sqlalchemy import and_
from sqlalchemy.orm import Session, joinedload
from app.crud import get_forms_by_approver, save_form_approvals, update_response_approval_status
from app.database import get_db
from app.core.security import get_current_user, require_roles
from app.core import field_access, response_scope
import pandas as pd
from app.models import Answer, AnswerHistory, ApprovalRequirement, ApprovalStatus, Form, FormApproval, FormApprovalFieldAccess, Question, Response, ResponseApproval, ResponseApprovalRequirement, User, UserType
from app.schemas import ApprovalRequirementsCreateSchema, BulkUpdateFormApprovals, FormApprovalCreateSchema, FormWithApproversResponse, RequiredFormsResponse, ResponseDetailInfo, UpdateResponseApprovalRequest
from fastapi import Form as FastAPIForm 
import logging
logger = logging.getLogger(__name__)

router = APIRouter()

class ResponseApprovalRequirementCreateItem(BaseModel):
    response_id: int
    approval_requirement_id: int
    fulfilling_response_id: Optional[int] = None
    is_fulfilled: bool = False

class ResponseApprovalRequirementsCreateSchema(BaseModel):
    requirements: List[ResponseApprovalRequirementCreateItem]

@router.post("/form-approvals/create")
def create_form_approvals(
    data: FormApprovalCreateSchema,
    db: Session = Depends(get_db),
    # SECURITY (IDOR C-3): configurar el flujo de aprobación es una acción
    # administrativa. Antes solo exigía autenticación; ahora requiere rol
    # admin/creator, igual que los endpoints hermanos de gestión.
    current_user: User = Depends(require_roles([UserType.admin, UserType.creator]))
):
    """
    Crea aprobaciones para un formulario específico.
    
    - Requiere que el usuario actual esté autenticado.
    - Valida la existencia del formulario.
    - Agrega aprobadores si no existen o si el número de secuencia es diferente.
    - Permite configurar formularios requeridos y secuencia de aprobación.
    
    Args:
        data (FormApprovalCreateSchema): Datos del formulario y aprobadores.
            - form_id: ID del formulario principal
            - approvers: Lista de aprobadores con:
                - user_id: ID del usuario aprobador
                - sequence_number: Orden en la secuencia de aprobación
                - is_mandatory: Si la aprobación es obligatoria
                - deadline_days: Días límite para aprobar
                - is_active: Si el aprobador está activo
        db (Session): Sesión de la base de datos inyectada por dependencia.
        current_user (User): Usuario autenticado actual.
    
    Returns:
        dict: Diccionario con los IDs de los nuevos aprobadores agregados y resumen de configuración.
    """
    if current_user is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User does not have permission"
        )

    try:
        new_ids = save_form_approvals(data, db)

        # Información adicional sobre la configuración creada
        total_approvers = len(data.approvers)

        # Quién pidió entrar y NO entró. Pasa cuando esa persona ya ocupa un
        # puesto activo en la cadena de este formato: una sola fila por persona,
        # así que la petición se descarta. Antes se descartaba en silencio y el
        # admin creía haber añadido a alguien que nunca estuvo — y luego el
        # pendiente no le llegaba a nadie.
        pedidos = {a.user_id for a in data.approvers}
        omitidos = [uid for uid in pedidos if uid not in set(new_ids)]
        nombres_omitidos = []
        if omitidos:
            nombres_omitidos = [
                nombre for (nombre,) in db.query(User.name)
                .filter(User.id.in_(omitidos)).all()
            ]

        return {
            "success": True,
            "message": "Aprobaciones creadas exitosamente",
            "new_user_ids": new_ids,
            "summary": {
                "total_approvers_configured": total_approvers,
                "new_approvers_added": len(new_ids),
                "skipped_user_ids": omitidos,
                "skipped_names": nombres_omitidos,
                "form_id": data.form_id
            }
        }
    
    except HTTPException as e:
        # Re-raise HTTP exceptions (como formulario no encontrado)
        raise e
    except Exception as e:
        # Manejo de errores inesperados
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Error interno del servidor"
        )
        

APPROVAL_ATTACHMENTS_FOLDER = "./approval_attachments"
os.makedirs(APPROVAL_ATTACHMENTS_FOLDER, exist_ok=True)
ALLOWED_APPROVALS_DIR = os.path.realpath(APPROVAL_ATTACHMENTS_FOLDER)

# H-BW-002: Seguridad en adjuntos — whitelist MIME + límite de tamaño
MAX_ATTACHMENT_SIZE = 10 * 1024 * 1024  # 10 MB
ALLOWED_ATTACHMENT_MIME = {
    "application/pdf",
    "image/png", "image/jpeg",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",  # .docx
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",        # .xlsx
    "application/vnd.ms-excel",                                                 # .xls
    "text/csv", "text/plain",
    "application/zip",
}


def _secure_filename(filename: str) -> str:
    """H-BW-002: sanitiza el filename del cliente — elimina CRLF, paths, caracteres peligrosos."""
    if not filename:
        return "archivo"
    # Strip CR/LF para prevenir header injection
    name = filename.replace("\r", "").replace("\n", "").strip()
    # Tomar solo el nombre base (sin path)
    name = os.path.basename(name)
    # Truncar a 200 chars máximo
    if len(name) > 200:
        base, ext = os.path.splitext(name)
        name = base[:200 - len(ext)] + ext
    return name or "archivo"


def _validate_attachment_mime(content_type: str | None) -> bool:
    """H-BW-002: valida que el MIME declarado esté en la whitelist."""
    if not content_type:
        return False
    # Tomar solo el tipo base (ignorar charset, boundary, etc.)
    mime = content_type.split(";")[0].strip().lower()
    return mime in ALLOWED_ATTACHMENT_MIME

@router.put("/update-response-approval/{response_id}")
async def update_response_approval(
    request: Request,
    response_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    # Cambiar estos parámetros para que funcionen con FormData
    update_data_json: str = FastAPIForm(...),
    files: List[UploadFile] = File(default=[], description="Archivos adjuntos opcionales")
):
    """
    Actualiza el estado de una aprobación de respuesta asignada a un usuario.
    Ahora con soporte para archivos adjuntos opcionales.
    """
    try:

        # 1. Parsear los datos JSON para crear el objeto UpdateResponseApprovalRequest
        try:
            update_data_dict = json.loads(update_data_json)
            
            # Convertir reviewed_at si viene como string
            if update_data_dict.get('reviewed_at') and isinstance(update_data_dict['reviewed_at'], str):
                try:
                    update_data_dict['reviewed_at'] = datetime.fromisoformat(
                        update_data_dict['reviewed_at'].replace('Z', '+00:00')
                    )
                except ValueError:
                    update_data_dict['reviewed_at'] = datetime.now(timezone.utc)
            
            # Crear el objeto UpdateResponseApprovalRequest
            update_data = UpdateResponseApprovalRequest(**update_data_dict)
            
        except json.JSONDecodeError:
            raise HTTPException(
                status_code=400,
                detail="Invalid JSON format in update_data"
            )
        except ValueError as e:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid data format: {str(e)}"
            )

        # 2. Procesar archivos adjuntos si existen
        uploaded_files_info = []
        if files:
            for file in files:
                if not file.filename or not file.size or file.size == 0:
                    continue

                # H-BW-002: Validar MIME del archivo
                if not _validate_attachment_mime(file.content_type):
                    raise HTTPException(
                        status_code=415,
                        detail=f"Tipo de archivo no permitido: {file.content_type or 'desconocido'}"
                    )

                # H-BW-002: Sanitizar filename del cliente
                safe_name = _secure_filename(file.filename)

                try:
                    # Generar nombre único (UUID + nombre sanitizado, sin CRLF)
                    unique_filename = f"{uuid.uuid4()}_{safe_name}"
                    file_path = os.path.join(APPROVAL_ATTACHMENTS_FOLDER, unique_filename)

                    # H-BW-002: Path traversal check
                    if not os.path.realpath(file_path).startswith(ALLOWED_APPROVALS_DIR + os.sep):
                        raise HTTPException(status_code=400, detail="Nombre de archivo inválido")

                    # H-BW-002: Stream a disco con cap de tamaño (no cargar todo en memoria)
                    size = 0
                    with open(file_path, "wb") as f:
                        while True:
                            chunk = await file.read(8192)  # 8 KB chunks
                            if not chunk:
                                break
                            size += len(chunk)
                            if size > MAX_ATTACHMENT_SIZE:
                                f.close()
                                try:
                                    os.unlink(file_path)
                                except OSError:
                                    pass
                                raise HTTPException(status_code=413, detail="Archivo excede 10 MB")
                            f.write(chunk)

                    # Guardar información del archivo
                    file_info = {
                        "original_name": safe_name,
                        "stored_name": unique_filename,
                        "file_path": file_path,
                        "content_type": file.content_type,
                        "size": size,
                        "uploaded_at": datetime.now(timezone.utc).isoformat(),
                    }
                    uploaded_files_info.append(file_info)

                except HTTPException:
                    raise
                except Exception as e:
                    raise HTTPException(
                        status_code=500,
                        detail=f"Error uploading file {safe_name}"
                    )

        # SECURITY (ID-043): print de update_data eliminado por filtración de PII
        # (mensajes de aprobación/rechazo, payload del cliente, etc.).
        logger.info("Archivos procesados:", len(uploaded_files_info))

        # 3. Llamar a la función original (sin modificar)
        updated_response_approval = await update_response_approval_status(
            response_id=response_id,
            user_id=current_user.id,
            update_data=update_data,
            db=db,
            current_user=current_user,
            request=request
        )

        # 4. Actualizar el campo attachment_files si hay archivos
        if uploaded_files_info:
            # La fila que se acaba de firmar (antes `.first()` del paso: en
            # paralelo los adjuntos caían en la fila de otro aprobador).
            response_approval = db.get(ResponseApproval, updated_response_approval.id)
            
            if response_approval:
                # Actualizar el campo de archivos adjuntos
                response_approval.attachment_files = uploaded_files_info
                db.commit()
                db.refresh(response_approval)
                
                logger.info(f"✅ Se guardaron {len(uploaded_files_info)} archivos adjuntos")

        return {
            "message": "ResponseApproval updated successfully",
            "response_approval": updated_response_approval,
            "uploaded_files": len(uploaded_files_info),
            "files_info": [{"name": f["original_name"], "size": f["size"]} for f in uploaded_files_info] if uploaded_files_info else []
        }

    except HTTPException as e:
        raise e
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail="Unexpected error"
        )

@router.put("/form-approvals/{id}/set-not-is_active")
def set_is_active_false(id: int, db: Session = Depends(get_db), current_user: User = Depends(require_roles([UserType.admin, UserType.creator]))):
    # Buscar el FormApproval por ID
    """
    Desactiva un aprobador (`FormApproval`) estableciendo `is_active = False`.

    Este endpoint permite marcar un aprobador como inactivo, sin eliminar el registro de la base de datos.
    Es útil cuando se desea reemplazar o remover temporalmente un aprobador del flujo de aprobación.

    Parámetros:
    -----------
    id : int
        ID del registro `FormApproval` que se desea desactivar.

    db : Session
        Sesión activa de la base de datos.

    current_user : User
        Usuario autenticado. Se requiere autenticación para ejecutar esta acción.


    Errores:
    --------
    - 403 FORBIDDEN: Si el usuario no está autenticado.
    - 404 NOT FOUND: Si el `FormApproval` no existe.
    """
    # SECURITY (IDOR C-3): desactivar un aprobador es administrativo; el gating
    # de rol lo aplica require_roles en la firma. Se elimina el check muerto.
    form_approval = db.query(FormApproval).filter(FormApproval.id == id).first()

    if not form_approval:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="FormApproval no encontrado")

    form_approval.is_active = False
    db.commit()  # Confirmar la transacción
    db.refresh(form_approval)  # Refrescar el objeto para obtener los datos actualizados

    return {"message": "is_mandatory actualizado a False", "form_approval": form_approval}



@router.post("/approval-requirements/create")
def create_approval_requirements(
    data: ApprovalRequirementsCreateSchema,
    db: Session = Depends(get_db),
    # SECURITY (IDOR C-3): definir requisitos de aprobación es administrativo.
    current_user: User = Depends(require_roles([UserType.admin, UserType.creator]))
):
    """
    Crea requisitos de aprobación para formularios específicos.
    
    - Requiere que el usuario actual esté autenticado.
    - Valida la existencia de formularios y usuarios.
    - Guarda los requisitos de aprobación con la información de:
        - Formulario principal
        - Usuario aprobador
        - Formulario requerido como prerequisito
        - Si debe seguir línea de aprobación
        - Estado de diligenciamiento
    
    Args:
        data (ApprovalRequirementsCreateSchema): Lista de requisitos de aprobación.
            - requirements: Lista con:
                - form_id: ID del formulario principal
                - approver_id: ID del usuario aprobador
                - required_form_id: ID del formulario requerido como prerequisito
                - linea_aprobacion: Si debe seguir secuencia obligatoria (default: True)
        db (Session): Sesión de la base de datos inyectada por dependencia.
        current_user (User): Usuario autenticado actual.
    
    Returns:
        dict: Resultado de la operación con IDs creados y resumen.
    """
    if current_user is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User does not have permission"
        )
    
    try:
        created_ids = save_approval_requirements(data, db)
        
        return {
            "success": True,
            "message": "Requisitos de aprobación creados exitosamente",
            "created_requirement_ids": created_ids,
            "summary": {
                "total_requirements_created": len(created_ids),
                "requirements_with_approval_line": len([
                    req for req in data.requirements if req.linea_aprobacion
                ]),
           
            }
        }
    
    except HTTPException as e:
        # Re-raise HTTP exceptions
        raise e
    except Exception as e:
        # Manejo de errores inesperados
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Error interno del servidor"
        )



@router.put("/form-approvals/bulk-update")
def bulk_update_form_approvals(
    data: BulkUpdateFormApprovals,
    db: Session = Depends(get_db),
    # SECURITY (IDOR C-2): este endpoint reasigna aprobaciones a un user_id
    # arbitrario (podía secuestrarse el flujo hacia el propio ID). Antes solo
    # exigía autenticación; ahora requiere rol admin/creator.
    current_user: User = Depends(require_roles([UserType.admin, UserType.creator]))
):
    """
    Actualiza masivamente registros de aprobación (`FormApproval`) asociados a formularios.

    Este endpoint permite modificar varios aprobadores simultáneamente.
    Si se detecta un cambio en los campos clave (`user_id`, `sequence_number` o `is_mandatory`),
    se inactiva el registro original y se crea uno nuevo con los datos actualizados.

    Además, se actualizan las entradas de `ResponseApproval` pendientes correspondientes
    para reflejar correctamente los nuevos aprobadores o secuencias.

    Parámetros:
    -----------
    data : BulkUpdateFormApprovals
        Contiene una lista de actualizaciones con los campos:
        - `id`: ID del `FormApproval` a actualizar.
        - `user_id`: Nuevo ID del usuario aprobador.
        - `sequence_number`: Número de secuencia del aprobador.
        - `is_mandatory`: Si la aprobación es obligatoria.
        - `deadline_days`: Días límite para aprobar.

    db : Session
        Sesión activa de base de datos.

    Retorna:
    --------
    dict:
        Mensaje de confirmación.
        ```json
        {
            "message": "FormApprovals updated successfully"
        }
        ```

    Errores:
    --------
    - 404 NOT FOUND: Si alguno de los `FormApproval` especificados no existe o está inactivo.

    Consideraciones:
    ----------------
    - Las aprobaciones existentes no se eliminan; se inactivan (`is_active = False`) por trazabilidad.
    - Las respuestas pendientes (`ResponseApproval`) se reasignan al nuevo aprobador automáticamente si aplica.
    """
    for update in data.updates:
        existing = db.query(FormApproval).filter(FormApproval.id == update.id, FormApproval.is_active == True).first()
        if not existing:
            raise HTTPException(status_code=404, detail=f"FormApproval with id {update.id} not found")

        # Lo que no viene se conserva. Sin esto, un update sin user_id "cambiaba" el aprobador a
        # None y la nueva fila reventaba con NotNullViolation → 500 (guion AGO, ETAPA 15 en dairo).
        if getattr(update, "user_id", None) is None:
            update.user_id = existing.user_id
        if getattr(update, "sequence_number", None) is None:
            update.sequence_number = existing.sequence_number
        if getattr(update, "is_mandatory", None) is None:
            update.is_mandatory = existing.is_mandatory

        user_changed = existing.user_id != update.user_id
        seq_changed = existing.sequence_number != update.sequence_number
        mandatory_changed = existing.is_mandatory != update.is_mandatory
        # Resolución de firm_mode: usa lo entrante si vino, si no conserva el actual.
        incoming_firm_mode = getattr(update, "firm_mode", None)
        firm_mode = incoming_firm_mode or (existing.firm_mode or "button")
        firm_changed = (existing.firm_mode or "button") != firm_mode

        # Resolución de firm_source_question_id (igual lógica).
        # Nota: Optional explícito porque None es valor legítimo cuando firm_mode='button'.
        if "firm_source_question_id" in update.model_fields_set:
            firm_source_qid = update.firm_source_question_id
        else:
            firm_source_qid = existing.firm_source_question_id
        firm_source_changed = existing.firm_source_question_id != firm_source_qid

        # Papel en la cadena: aprobador o recibidor. Misma resolución.
        rol = getattr(update, "participant_role", None) or (
            getattr(existing, "participant_role", None) or "approver"
        )
        rol_changed = (getattr(existing, "participant_role", None) or "approver") != rol

        # De quién recibe (solo recibidores). Misma resolución: lo entrante si
        # vino, si no lo que ya tenía.
        if "receives_from_user_ids" in update.model_fields_set:
            recibe_de = update.receives_from_user_ids
        else:
            recibe_de = getattr(existing, "receives_from_user_ids", None)
        recibe_changed = (getattr(existing, "receives_from_user_ids", None) or []) != (recibe_de or [])

        # Cuándo le llega al recibidor suelto. Misma resolución.
        timing = getattr(update, "receive_timing", None) or (
            getattr(existing, "receive_timing", None) or "after_approvals"
        )
        timing_changed = (
            getattr(existing, "receive_timing", None) or "after_approvals"
        ) != timing

        # Coherencia: si el modo final no es 'button', exigir pregunta fuente.
        if firm_mode != "button" and firm_source_qid is None:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"firm_source_question_id es obligatorio cuando firm_mode='{firm_mode}'."
                )
            )

        if user_changed or seq_changed or mandatory_changed or firm_changed or firm_source_changed or rol_changed or recibe_changed or timing_changed:
            # Desactivar el actual
            existing.is_active = False

            # Crear el nuevo FormApproval
            new_approval = FormApproval(
                form_id=existing.form_id,
                user_id=update.user_id,
                sequence_number=update.sequence_number or existing.sequence_number,
                is_mandatory=update.is_mandatory if update.is_mandatory is not None else existing.is_mandatory,
                deadline_days=update.deadline_days if update.deadline_days is not None else existing.deadline_days,
                is_active=True,
                firm_mode=firm_mode,
                firm_source_question_id=firm_source_qid,
                participant_role=rol,
                receives_from_user_ids=recibe_de,
                receive_timing=timing,
            )
            db.add(new_approval)

            # Actualizar ResponseApproval
            pending_responses = (
                db.query(ResponseApproval)
                .join(Response)
                .filter(
                    Response.form_id == existing.form_id,
                    ResponseApproval.user_id == existing.user_id,
                    ResponseApproval.sequence_number == existing.sequence_number,
                    ResponseApproval.status == ApprovalStatus.pendiente
                )
                .all()
            )

            for ra in pending_responses:
                ra.user_id = update.user_id
                ra.sequence_number = update.sequence_number
                ra.is_mandatory = update.is_mandatory
                # Propagar firm_mode y la pregunta fuente a aprobaciones
                # pendientes para que el cambio aplique a aprobadores que aún
                # no actuaron.
                ra.firm_mode = firm_mode
                ra.firm_source_question_id = firm_source_qid
                # El papel también se propaga: si pasa a recibidor, su pendiente
                # se mueve de sección sin tener que reenviar la respuesta.
                ra.participant_role = rol
                ra.receives_from_user_ids = recibe_de
                ra.receive_timing = timing

        else:
            # Si no hubo cambio crítico, solo actualiza campos simples
            if update.sequence_number is not None:
                existing.sequence_number = update.sequence_number
            if update.is_mandatory is not None:
                existing.is_mandatory = update.is_mandatory
            if update.deadline_days is not None:
                existing.deadline_days = update.deadline_days

    # Modo de aprobación del formato. Solo se actualiza si vino en el payload.
    # El form_id se infiere del primer FormApproval del bulk (todos los updates
    # del mismo bulk pertenecen al mismo formato).
    if (data.approval_mode is not None or data.show_approver_answers_to_filler is not None) and data.updates:
        first_id = data.updates[0].id
        anchor = db.query(FormApproval).filter(FormApproval.id == first_id).first()
        if anchor:
            form = db.query(Form).filter(Form.id == anchor.form_id).first()
            if form and data.approval_mode is not None and form.approval_mode != data.approval_mode:
                form.approval_mode = data.approval_mode
            # ¿Quien diligenció ve lo que respondieron aprobadores y recibidores?
            if form is not None and data.show_approver_answers_to_filler is not None:
                form.show_approver_answers_to_filler = data.show_approver_answers_to_filler

    db.commit()
    return {"message": "FormApprovals updated successfully"}



@router.get("/get_form_with_approvers/{form_id}/with-approvers", response_model=FormWithApproversResponse)
def get_form_with_approvers(
    form_id: int,
    db: Session = Depends(get_db),
        current_user: User = Depends(get_current_user)
):
    """
    Obtiene los datos básicos de un formulario junto con la lista de aprobadores activos asignados.

    Este endpoint es útil para mostrar al usuario (usualmente administrador o creador del formulario)
    qué usuarios están asignados como aprobadores y en qué orden.

    Parámetros:
    ----------
    form_id : int
        ID del formulario que se desea consultar.

    db : Session
        Sesión activa de la base de datos.

    current_user : User
        Usuario autenticado que realiza la consulta.

    Retorna:
    --------
    FormWithApproversResponse
        Información básica del formulario y lista de aprobadores activos (ordenados por secuencia).

    Errores:
    --------
    - 403 FORBIDDEN: Si el usuario no está autenticado.
    - 404 NOT FOUND: Si no se encuentra el formulario.
    """
    if current_user is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User does not have permission to get options"
            )
    else: 
        form = db.query(Form).filter(Form.id == form_id).first()
        if not form:
            raise HTTPException(status_code=404, detail="Form not found")

        # Solo autorizadores activos
        approvals = (
            db.query(FormApproval)
            .filter(FormApproval.form_id == form_id, FormApproval.is_active == True)
            .join(FormApproval.user)
            .all()
        )

        form_data = {
            "id": form.id,
            "title": form.title,
            "description": form.description,
            "format_type": form.format_type.value,
            # Modo de aprobación del formato — el frontend lo carga para
            # mostrar el selector en estado actual al editar aprobadores.
            "approval_mode": getattr(form, "approval_mode", "sequential") or "sequential",
            "show_approver_answers_to_filler": bool(
                getattr(form, "show_approver_answers_to_filler", False)
            ),
            "approvers": approvals
        }

        return form_data



@router.get("/users/forms_by_approver")
def get_user_forms_by_approver(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Retorna los formularios donde el usuario autenticado es aprobador activo,
    incluyendo información sobre el proceso de aprobación.
    
    - **Requiere autenticación.**
    - **Código 200**: Lista de formularios con información de aprobación.
    - **Código 403**: Usuario sin permisos (no autenticado).
    - **Código 404**: No se encontraron formularios donde sea aprobador.
    - **Código 500**: Error interno del servidor.
    """
    try:
        
        # Admin/creator: todos los formatos (el diseñador los usa para elegir el
        # formato requerido). Usuario simple: solo los suyos y sin correos ajenos
        # (auditoría 20-nov #10); si no aprueba ninguno, lista vacía, no 404.
        ver_todo = current_user.user_type in (UserType.admin, UserType.creator)
        forms_approval_info = get_forms_by_approver(db, current_user.id, ver_todo=ver_todo)

        if not ver_todo:
            return forms_approval_info

        if not forms_approval_info:
            raise HTTPException(
                status_code=404, 
                detail="No se encontraron formularios donde sea aprobador activo"
            )
        
        return forms_approval_info
        
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail="No se pudo procesar la solicitud")

def save_approval_requirements(data: ApprovalRequirementsCreateSchema, db: Session):
    """
    Guarda los requisitos de aprobación en la base de datos.
    
    - Valida que existan los formularios y usuarios referenciados.
    - Verifica que no existan duplicados activos.
    - Crea nuevos registros en la tabla approval_requirements.
    
    Args:
        data (ApprovalRequirementsCreateSchema): Datos de los requisitos a guardar.
        db (Session): Sesión de la base de datos.
    
    Returns:
        List[int]: Lista de IDs de los requisitos creados.
    """
    created_requirement_ids = []
    
    for requirement in data.requirements:
        # Validar que existe el formulario principal
        main_form = db.query(Form).filter(Form.id == requirement.form_id).first()
        if not main_form:
            raise HTTPException(
                status_code=404, 
                detail=f"Formulario principal con ID {requirement.form_id} no encontrado"
            )
        
        # Validar que existe el usuario aprobador
        approver = db.query(User).filter(User.id == requirement.approver_id).first()
        if not approver:
            raise HTTPException(
                status_code=404, 
                detail=f"Usuario aprobador con ID {requirement.approver_id} no encontrado"
            )
        
        # Validar que existe el formulario requerido
        required_form = db.query(Form).filter(Form.id == requirement.required_form_id).first()
        if not required_form:
            raise HTTPException(
                status_code=404, 
                detail=f"Formulario requerido con ID {requirement.required_form_id} no encontrado"
            )
        
        # Verificar si ya existe un requisito similar (para evitar duplicados)
        existing_requirement = db.query(ApprovalRequirement).filter(
            ApprovalRequirement.form_id == requirement.form_id,
            ApprovalRequirement.approver_id == requirement.approver_id,
            ApprovalRequirement.required_form_id == requirement.required_form_id
        ).first()
        
        if existing_requirement:
            # Si existe, puedes decidir si actualizar o saltar
            # Por ahora saltamos los duplicados
            continue
        
        # Crear nuevo requisito de aprobación
        new_requirement = ApprovalRequirement(
            form_id=requirement.form_id,
            approver_id=requirement.approver_id,
            required_form_id=requirement.required_form_id,
            linea_aprobacion=requirement.linea_aprobacion,
        )
        
        db.add(new_requirement)
        db.flush()  # Para obtener el ID sin hacer commit
        created_requirement_ids.append(new_requirement.id)
    
    db.commit()
    return created_requirement_ids

def save_response_approval_requirements(
    data: ResponseApprovalRequirementsCreateSchema, 
    db: Session
) -> List[int]:
    """
    Guarda los requisitos de aprobación específicos para respuestas.
    Automáticamente aprueba ResponseApproval existentes cuando coincide el usuario.
         
    Args:
        data: Schema con la lista de requisitos de respuesta
        db: Sesión de la base de datos
             
    Returns:
        List[int]: Lista de IDs creados
             
    Raises:
        HTTPException: Si hay errores de validación o guardado
    """
    created_ids = []
         
    try:
        for req_data in data.requirements:
            # Validar que la respuesta existe
            response = db.query(Response).filter(
                Response.id == req_data.response_id
            ).first()
            if not response:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Response with ID {req_data.response_id} not found"
                )
                         
            # Validar que el approval requirement existe
            approval_req = db.query(ApprovalRequirement).filter(
                ApprovalRequirement.id == req_data.approval_requirement_id
            ).first()
            if not approval_req:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Approval requirement with ID {req_data.approval_requirement_id} not found"
                )
                         
            # Validar fulfilling_response_id si se proporciona
            fulfilling_response = None
            if req_data.fulfilling_response_id:
                fulfilling_response = db.query(Response).filter(
                    Response.id == req_data.fulfilling_response_id
                ).first()
                if not fulfilling_response:
                    raise HTTPException(
                        status_code=status.HTTP_404_NOT_FOUND,
                        detail=f"Fulfilling response with ID {req_data.fulfilling_response_id} not found"
                    )
                         
            # Verificar si ya existe este requisito para esta respuesta
            existing = db.query(ResponseApprovalRequirement).filter(
                ResponseApprovalRequirement.response_id == req_data.response_id,
                ResponseApprovalRequirement.approval_requirement_id == req_data.approval_requirement_id
            ).first()
                         
            if existing:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Response approval requirement already exists for response {req_data.response_id} and approval requirement {req_data.approval_requirement_id}"
                )
                         
            # Crear el nuevo registro
            new_requirement = ResponseApprovalRequirement(
                response_id=req_data.response_id,
                approval_requirement_id=req_data.approval_requirement_id,
                fulfilling_response_id=req_data.fulfilling_response_id,
                is_fulfilled=req_data.is_fulfilled
            )
                         
            db.add(new_requirement)
            db.flush()  # Para obtener el ID
            created_ids.append(new_requirement.id)
            
            # DESACTIVADO: los aprobadores siempre deben aprobar manualmente,
            # incluso si son la misma persona que envio la respuesta.
            # if fulfilling_response:
            #     auto_approve_response_approvals(
            #         db=db,
            #         fulfilling_response_id=req_data.fulfilling_response_id,
            #         original_response_user_id=response.user_id
            #     )
                 
        db.commit()
        return created_ids
             
    except HTTPException:
        db.rollback()
        raise
    except Exception as e:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Error saving response approval requirements"
        )

def auto_approve_response_approvals(
    db: Session,
    fulfilling_response_id: int,
    original_response_user_id: int
) -> int:
    """
    Automáticamente aprueba ResponseApproval de la respuesta que cumple el requisito
    cuando el usuario que debe aprobar es el mismo que envió la respuesta original.
    
    Args:
        db: Sesión de la base de datos
        fulfilling_response_id: ID de la respuesta que cumple el requisito
        original_response_user_id: ID del usuario de la respuesta original
        
    Returns:
        int: Número de aprobaciones actualizadas
    """
    try:
        # Buscar ResponseApproval de la fulfilling_response donde el usuario que debe aprobar
        # sea el mismo que envió la respuesta original
        approvals_to_update = db.query(ResponseApproval).filter(
            and_(
                ResponseApproval.response_id == fulfilling_response_id,  # Aprobaciones de la fulfilling_response
                ResponseApproval.user_id == original_response_user_id,   # Usuario que debe aprobar es el de la respuesta original
                ResponseApproval.status == ApprovalStatus.pendiente      # Solo actualizar los pendientes
            )
        ).all()
        
        updated_count = 0
        current_time = datetime.now()
        
        for approval in approvals_to_update:
            approval.status = ApprovalStatus.aprobado
            approval.reviewed_at = current_time
            approval.message = "Auto-aprobado: El usuario que debe aprobar es el mismo que envió la respuesta original"
            updated_count += 1
        
        if updated_count > 0:
            db.flush()  # Asegurar que los cambios se persistan
            
        return updated_count
        
    except Exception as e:
        # Log del error pero no fallar toda la operación
        logger.error(f"Error en auto-aprobación: {str(e)}")
        return 0

# Endpoint
@router.post("/response-approval-requirements/create")
def create_response_approval_requirements(
    data: ResponseApprovalRequirementsCreateSchema,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Crea requisitos de aprobación específicos para respuestas de formularios.
    Automáticamente aprueba ResponseApproval existentes cuando coincide el usuario.
    """
         
    try:
        created_ids = save_response_approval_requirements(data, db)
        
        return {
            "success": True,
            "message": "Requisitos de aprobación de respuestas creados exitosamente",
            "created_requirement_ids": created_ids,
            "summary": {
                "total_requirements_created": len(created_ids),
                "fulfilled_requirements": len([
                    req for req in data.requirements if req.is_fulfilled
                ]),
                "pending_requirements": len([
                    req for req in data.requirements if not req.is_fulfilled
                ]),
            }
        }
         
    except HTTPException as e:
        # Re-raise HTTP exceptions
        raise e
    except Exception as e:
        # Manejo de errores inesperados
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Error interno del servidor"
        )
# Endpoint adicional para actualizar el estado de cumplimiento
@router.put("/response-approval-requirements/{requirement_id}/fulfill")
def fulfill_response_approval_requirement(
    requirement_id: int,
    fulfilling_response_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Marca un requisito de aprobación de respuesta como cumplido.
    
    Args:
        requirement_id: ID del requisito de respuesta a actualizar
        fulfilling_response_id: ID de la respuesta que cumple el requisito
        db: Sesión de la base de datos
        current_user: Usuario autenticado actual
    
    Returns:
        dict: Resultado de la operación
    """
    
    try:
        # Buscar el requisito
        requirement = db.query(ResponseApprovalRequirement).filter(
            ResponseApprovalRequirement.id == requirement_id
        ).first()
        
        if not requirement:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Response approval requirement with ID {requirement_id} not found"
            )
        
        # Validar que la respuesta que cumple el requisito existe
        fulfilling_response = db.query(Response).filter(
            Response.id == fulfilling_response_id
        ).first()
        
        if not fulfilling_response:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Fulfilling response with ID {fulfilling_response_id} not found"
            )
        
        # Actualizar el requisito
        requirement.fulfilling_response_id = fulfilling_response_id
        requirement.is_fulfilled = True
        
        db.commit()
        
        return {
            "success": True,
            "message": "Requisito de aprobación marcado como cumplido exitosamente",
            "requirement_id": requirement_id,
            "fulfilling_response_id": fulfilling_response_id
        }
    
    except HTTPException as e:
        raise e
    except Exception as e:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Error interno del servidor"
        )
        


def get_approval_requirements_by_response(db: Session, response_id: int):
    """
    Obtiene los requisitos de aprobación específicos para una respuesta,
    incluyendo si ya están cumplidos o no.
    """
    response = db.query(Response).filter(Response.id == response_id).first()
    if not response:
        return []

    # Obtener los requisitos base del formulario
    base_requirements = db.query(ApprovalRequirement).filter(
        ApprovalRequirement.form_id == response.form_id
    ).all()

    result = []
    for base_req in base_requirements:
        # Buscar si ya existe un registro específico para esta respuesta
        response_req = db.query(ResponseApprovalRequirement).filter(
            ResponseApprovalRequirement.response_id == response_id,
            ResponseApprovalRequirement.approval_requirement_id == base_req.id
        ).first()

        # Si no existe, crearlo automáticamente
        if not response_req:
            response_req = ResponseApprovalRequirement(
                response_id=response_id,
                approval_requirement_id=base_req.id,
                fulfilling_response_id=None,
                is_fulfilled=False
            )
            db.add(response_req)
            db.flush()

        # Construir la respuesta
        requirement_data = {
            "requirement_id": base_req.id,
            "response_requirement_id": response_req.id,
            "required_form": {
                "form_id": base_req.required_form_id,
                "form_title": base_req.required_form.title,
                "form_description": base_req.required_form.description
            },
            "linea_aprobacion": base_req.linea_aprobacion,
            "form_diligenciado": response_req.is_fulfilled,
            "fulfilling_response_id": response_req.fulfilling_response_id,
            "approver": {
                "user_id": base_req.approver_id,
                "name": base_req.approver.name,
                "email": base_req.approver.email,
                "num_document": base_req.approver.num_document
            }
        }
        result.append(requirement_data)

    db.commit()
    return result


@router.get("/response/{response_id}/approval-details", response_model=ResponseDetailInfo)
async def get_response_approval_details(
    response_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Obtiene información completa de aprobación para una respuesta específica,
    incluyendo estado de aprobadores, requisitos y archivos adjuntos.
    """
    # SECURITY (IDOR H): expone datos del dueño (nombre, email, num_document) y
    # el flujo de aprobación de cualquier respuesta. Se restringe a quien puede
    # ver la respuesta (admin/creator/dueño/aprobador/consultor asignado).
    from app.core.permissions import can_user_view_response
    if not can_user_view_response(current_user, response_id, db):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="No autorizado para ver los detalles de aprobación de esta respuesta"
        )

    current_user_id = current_user.id  # Extraer ID del usuario autenticado
    
    # Consulta principal para obtener la respuesta con toda la información relacionada
    response = db.query(Response).options(
        joinedload(Response.form),
        joinedload(Response.user),
        joinedload(Response.approvals).joinedload(ResponseApproval.user),
        joinedload(Response.approval_requirements_status).joinedload(
            ResponseApprovalRequirement.approval_requirement
        ).joinedload(ApprovalRequirement.required_form),
        joinedload(Response.approval_requirements_status).joinedload(
            ResponseApprovalRequirement.fulfilling_response
        )
    ).filter(Response.id == response_id).first()
    
    if not response:
        raise HTTPException(status_code=404, detail="Response not found")
    
    # Obtener configuración de aprobación del formulario
    form_approvals = db.query(FormApproval).filter(
        FormApproval.form_id == response.form_id,
        FormApproval.is_active == True
    ).order_by(FormApproval.sequence_number).all()
    
    # Construir información de aprobadores
    all_approvers = []
    your_approval_status = None
    
    for form_approval in form_approvals:
        # Buscar si ya existe una aprobación para este aprobador en esta respuesta
        response_approval = db.query(ResponseApproval).filter(
            and_(
                ResponseApproval.response_id == response_id,
                ResponseApproval.user_id == form_approval.user_id,
                ResponseApproval.sequence_number == form_approval.sequence_number
            )
        ).first()
        
        approver_info = {
            "user_id": form_approval.user_id,
            "sequence_number": form_approval.sequence_number,
            "is_mandatory": form_approval.is_mandatory,
            "status": response_approval.status.value if response_approval else "pendiente",
            "reconsideration_requested": response_approval.reconsideration_requested if response_approval else False,
            "reviewed_at": response_approval.reviewed_at if response_approval else None,
            "message": response_approval.message if response_approval else None,
            "attachment_files": response_approval.attachment_files if response_approval else None,
            # Método de firma. Prioriza el de la ResponseApproval (clonado al
            # enviar la respuesta); si no existe aún, usa el de FormApproval.
            "firm_mode": (
                response_approval.firm_mode
                if response_approval and getattr(response_approval, "firm_mode", None)
                else getattr(form_approval, "firm_mode", "button") or "button"
            ),
            # Evidencia: Answer regisfacial usada al firmar (NULL si no aplica).
            "firm_answer_id": (
                response_approval.firm_answer_id
                if response_approval else None
            ),
            # Pregunta regisfacial fuente: prioriza la de ResponseApproval; si
            # no está, cae al template FormApproval.
            "firm_source_question_id": (
                response_approval.firm_source_question_id
                if response_approval and response_approval.firm_source_question_id is not None
                else getattr(form_approval, "firm_source_question_id", None)
            ),
            # Aprobador o recibidor. Prioriza el papel congelado en la
            # ResponseApproval; si la respuesta aún no existe, el de la
            # plantilla. Sin esto el cliente los pinta a todos como aprobadores.
            "participant_role": (
                getattr(response_approval, "participant_role", None)
                if response_approval and getattr(response_approval, "participant_role", None)
                else getattr(form_approval, "participant_role", None) or "approver"
            ),
            "user": {
                "name": form_approval.user.name,
                "email": form_approval.user.email,
                "num_document": form_approval.user.num_document
            }
        }
        
        all_approvers.append(approver_info)
        
        # Si es el usuario actual, guardar su estado de aprobación
        if form_approval.user_id == current_user_id:
            your_approval_status = {
                "status": response_approval.status.value if response_approval else "pendiente",
                "reviewed_at": response_approval.reviewed_at if response_approval else None,
                "message": response_approval.message if response_approval else None,
                "sequence_number": form_approval.sequence_number
            }
    
    # Construir información de requisitos de aprobación
    approval_requirements_info = {
        "has_requirements": len(response.approval_requirements_status) > 0,
        "total_requirements": len(response.approval_requirements_status),
        "fulfilled_requirements": sum(1 for req in response.approval_requirements_status if req.is_fulfilled),
        "pending_requirements": sum(1 for req in response.approval_requirements_status if not req.is_fulfilled),
        "all_requirements_fulfilled": all(req.is_fulfilled for req in response.approval_requirements_status) if response.approval_requirements_status else True,
        "completion_percentage": (
            (sum(1 for req in response.approval_requirements_status if req.is_fulfilled) / len(response.approval_requirements_status) * 100)
            if response.approval_requirements_status else 100.0
        ),
        "requirements": []
    }
    
    # Detallar cada requisito
    for req_status in response.approval_requirements_status:
        req = req_status.approval_requirement
        fulfilling_response = req_status.fulfilling_response
        
        requirement_detail = {
            "requirement_id": req.id,
            "required_form": {
                "form_id": req.required_form.id,
                "form_title": req.required_form.title,
                "form_description": req.required_form.description
            },
            "linea_aprobacion": req.linea_aprobacion,
            "approver": {
                "user_id": req.approver.id,
                "name": req.approver.name,
                "email": req.approver.email,
                "num_document": req.approver.num_document
            },
            "fulfillment_status": {
                "is_fulfilled": req_status.is_fulfilled,
                "fulfilling_response_id": req_status.fulfilling_response_id,
                "fulfilling_response_submitted_at": fulfilling_response.submitted_at if fulfilling_response else None,
                "updated_at": req_status.updated_at,
                "needs_completion": not req_status.is_fulfilled,
                "completion_status": "fulfilled" if req_status.is_fulfilled else "pending"
            }
        }
        
        approval_requirements_info["requirements"].append(requirement_detail)
    
    # Construir respuesta final
    response_info = {
        "response_id": response.id,
        "form_id": response.form.id,
        "form_title": response.form.title,
        "form_description": response.form.description,
        "submitted_by": {
            "user_id": response.user.id,
            "name": response.user.name,
            "email": response.user.email,
            "num_document": response.user.num_document
        },
        "submitted_at": response.submitted_at,
        "your_approval_status": your_approval_status,
        "all_approvers": all_approvers,
        "approval_requirements": approval_requirements_info
    }
    
    return response_info


@router.get("/response/{response_id}/approver/{approver_user_id}/required-forms", 
            response_model=RequiredFormsResponse)
async def get_response_approver_required_forms(
    response_id: int,
    approver_user_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Obtiene los formularios requeridos que un aprobador específico debe haber diligenciado
    para poder aprobar una respuesta, junto con todas las respuestas que ha dado a esos formularios.
    """
    
    # Verificar que la respuesta existe
    response = db.query(Response).filter(Response.id == response_id).first()
    if not response:
        raise HTTPException(status_code=404, detail="Response not found")
    
    # Verificar que el aprobador existe
    approver = db.query(User).filter(User.id == approver_user_id).first()
    if not approver:
        raise HTTPException(status_code=404, detail="Approver user not found")

    # SECURITY (IDOR H): antes la autorización estaba marcada como "opcional" y
    # sin implementar → cualquiera leía las respuestas de otro aprobador. Se
    # restringe a quien puede ver la respuesta principal (admin/creator/dueño/
    # aprobador/consultor asignado).
    from app.core.permissions import can_user_view_response
    if not can_user_view_response(current_user, response_id, db):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="No autorizado para ver los formatos requeridos de esta respuesta"
        )

    required_forms_data = get_approver_required_forms_responses(
        response_id=response_id,
        approver_user_id=approver_user_id,
        db=db
    )
    
    # Convertir enums a strings para serialización JSON
    for form_data in required_forms_data:
        for response_data in form_data["approver_responses"]["responses"]:
            for answer in response_data["answers"]:
                if hasattr(answer["question_type"], "value"):
                    answer["question_type"] = answer["question_type"].value
    
    return {
        "main_response_id": response_id,
        "approver": {
            "user_id": approver.id,
            "name": approver.name,
            "email": approver.email,
            "num_document": approver.num_document
        },
        "required_forms": required_forms_data,
        "summary": {
            "total_required_forms": len(required_forms_data),
            "fulfilled_requirements": sum(1 for form in required_forms_data 
                                        if form["fulfillment_status"]["is_fulfilled"]),
            "pending_requirements": sum(1 for form in required_forms_data 
                                      if not form["fulfillment_status"]["is_fulfilled"]),
            "total_responses_given": sum(form["approver_responses"]["total_responses"] 
                                       for form in required_forms_data)
        }
    }

def get_approver_required_forms_responses(response_id: int, approver_user_id: int, db: Session):
    """
    Obtiene los formularios requeridos que un aprobador específico debe haber diligenciado
    para poder aprobar una respuesta, junto con las respuestas que ha dado a esos formularios.
    
    IMPORTANTE: Solo retorna los requisitos que están registrados en ResponseApprovalRequirement
    para la respuesta específica.

    Parámetros:
    ----------
    response_id : int
        ID de la respuesta que requiere aprobación.
    approver_user_id : int
        ID del usuario aprobador.
    db : Session
        Sesión activa de la base de datos.

    Retorna:
    -------
    List[Dict]
        Lista de formularios requeridos con sus respuestas correspondientes.
    """
    
    # Obtener la respuesta principal para verificar que existe
    main_response = db.query(Response).filter(Response.id == response_id).first()
    if not main_response:
        return []

    # Las filas por respuesta solo se creaban cuando el aprobador abría la aprobación
    # (get_approval_requirements_by_response) o llenaba el formato: antes de eso este
    # endpoint decía "0 formatos requeridos" aunque el requisito existiera (guion AGO,
    # ETAPA 27: Rosa debía llenar VERIFICACION DE EXISTENCIAS y salía que no).
    get_approval_requirements_by_response(db, response_id)
    db.commit()

    # CAMBIO PRINCIPAL: Obtener SOLO los requisitos que están en ResponseApprovalRequirement
    # para esta respuesta específica y que corresponden al aprobador
    response_requirements_status = (
        db.query(ResponseApprovalRequirement)
        .join(ApprovalRequirement, ResponseApprovalRequirement.approval_requirement_id == ApprovalRequirement.id)
        .options(
            joinedload(ResponseApprovalRequirement.approval_requirement)
            .joinedload(ApprovalRequirement.required_form),
            joinedload(ResponseApprovalRequirement.approval_requirement)
            .joinedload(ApprovalRequirement.approver),
            joinedload(ResponseApprovalRequirement.fulfilling_response)
        )
        .filter(
            ResponseApprovalRequirement.response_id == response_id,
            ApprovalRequirement.approver_id == approver_user_id
        )
        .all()
    )
    
    if not response_requirements_status:
        return []
    
    results = []
    
    for req_status in response_requirements_status:
        requirement = req_status.approval_requirement
        required_form = requirement.required_form
        
        # Obtener todas las respuestas del aprobador a este formulario requerido
        approver_responses = (
            db.query(Response)
            .filter(
                Response.form_id == required_form.id,
                Response.user_id == approver_user_id
            )
            .order_by(Response.submitted_at.desc())
            .all()
        )
        
        # Para cada respuesta del aprobador a este formulario
        responses_data = []
        for response in approver_responses:
            
            # Obtener las respuestas con preguntas (excluyendo historial previo)
            # Obtener historial para saber qué respuestas no mostrar individualmente
            histories = db.query(AnswerHistory).filter(AnswerHistory.response_id == response.id).all()
            previous_answer_ids = set()
            history_map = {}
            
            for history in histories:
                history_map[history.current_answer_id] = history
                if history.previous_answer_id:
                    previous_answer_ids.add(history.previous_answer_id)
            
            # Obtener respuestas actuales (excluyendo las que son previous_answer_ids)
            answers = (
                db.query(Answer, Question)
                .join(Question, Answer.question_id == Question.id)
                .filter(
                    Answer.response_id == response.id,
                    ~Answer.id.in_(previous_answer_ids) if previous_answer_ids else True
                )
                .all()
            )
            
            answers_data = []
            for answer, question in answers:
                answer_data = {
                    "question_id": question.id,
                    "question_text": question.question_text,
                    "question_type": question.question_type,
                    "answer_text": answer.answer_text,
                    "file_path": answer.file_path,
                    "answer_id": answer.id,
                    "has_history": answer.id in history_map
                }
                
                # Agregar información del historial si existe
                if answer.id in history_map:
                    history = history_map[answer.id]
                    # Obtener la respuesta anterior
                    previous_answer = None
                    if history.previous_answer_id:
                        previous_answer = (
                            db.query(Answer)
                            .options(joinedload(Answer.question))
                            .filter(Answer.id == history.previous_answer_id)
                            .first()
                        )
                    
                    answer_data["history"] = {
                        "previous_answer": {
                            "answer_text": previous_answer.answer_text if previous_answer else None,
                            "file_path": previous_answer.file_path if previous_answer else None,
                        } if previous_answer else None,
                        "was_modified": True
                    }
                else:
                    answer_data["history"] = {
                        "previous_answer": None,
                        "was_modified": False
                    }
                
                answers_data.append(answer_data)
            
            # Obtener información del aprobador (usuario que respondió)
            approver_user = db.query(User).filter(User.id == response.user_id).first()
            
            response_data = {
                "response_id": response.id,
                "submitted_at": response.submitted_at.isoformat(),
                "status": response.status.value,
                "answers": answers_data,
                "submitted_by": {
                    "user_id": approver_user.id,
                    "name": approver_user.name,
                    "email": approver_user.email,
                    "num_document": approver_user.num_document
                },
                "response_history": {
                    "has_modifications": len(histories) > 0,
                    "total_changes": len(histories),
                    "modified_answers_count": len([a for a in answers_data if a["has_history"]])
                },
                # Indicar si esta respuesta específica cumple el requisito
                "fulfills_requirement": req_status.fulfilling_response_id == response.id if req_status.fulfilling_response_id else False
            }
            
            responses_data.append(response_data)
        
        # Construir la información del formulario requerido
        form_data = {
            "requirement_id": requirement.id,
            "required_form": {
                "form_id": required_form.id,
                "form_title": required_form.title,
                "form_description": required_form.description,
                "form_design": required_form.form_design
            },
            "linea_aprobacion": requirement.linea_aprobacion,
            "approver": {
                "user_id": requirement.approver.id,
                "name": requirement.approver.name,
                "email": requirement.approver.email,
                "num_document": requirement.approver.num_document
            },
            "fulfillment_status": {
                "is_fulfilled": req_status.is_fulfilled,
                "fulfilling_response_id": req_status.fulfilling_response_id,
                "fulfilling_response_submitted_at": req_status.fulfilling_response.submitted_at.isoformat() if req_status.fulfilling_response else None,
                "updated_at": req_status.updated_at.isoformat(),
                "needs_completion": not req_status.is_fulfilled,
                "completion_status": "fulfilled" if req_status.is_fulfilled else "pending"
            },
            "approver_responses": {
                "total_responses": len(responses_data),
                "has_responses": len(responses_data) > 0,
                "responses": responses_data
            }
        }
        
        results.append(form_data)
    
    return results

@router.get("/download-file-approvers/{file_name}")
async def download_file_approvers(
    file_name: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    if current_user is None:
        logger.warning("Unauthenticated user attempt")
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User authentication required"
        )

    # ═══════════════════════════════════════════════════════════════════════════
    # 🔒 VALIDACIÓN CONTRA PATH TRAVERSAL (defensa en capas)
    # ═══════════════════════════════════════════════════════════════════════════

    # 1. Extraer SOLO el nombre (sin rutas). Path(...).name elimina
    #    automáticamente cualquier "../" o directorio prefijado.
    raw = (file_name or "").strip().replace("\\", "/")
    safe_name = Path(raw).name

    # 2. Rechazar nombres peligrosos / vacíos / ocultos / con null-bytes
    if (not safe_name
            or safe_name in (".", "..")
            or safe_name.startswith(".")
            or "/" in safe_name
            or "\\" in safe_name
            or "\x00" in safe_name):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Nombre de archivo no válido"
        )

    # 3. Construir ruta absoluta dentro del directorio permitido
    base = Path(ALLOWED_APPROVALS_DIR).resolve()
    candidate = (base / safe_name).resolve()

    # 4. Verificar que la ruta final sigue dentro del directorio base
    try:
        candidate.relative_to(base)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Acceso denegado"
        )

    # ═══════════════════════════════════════════════════════════════════════════

    # 5. Debe existir y ser un archivo regular (no symlink ni directorio)
    if not candidate.exists():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"File '{safe_name}' not found"
        )
    if candidate.is_symlink() or not candidate.is_file():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid file path"
        )

    original_filename = get_original_filename_sync(safe_name, db)

    file_extension = Path(safe_name).suffix.lower()
    media_type = get_media_type_by_extension(file_extension)

    return FileResponse(
        path=str(candidate),
        filename=original_filename or safe_name,
        media_type=media_type,
        headers={
            "Content-Disposition": f"attachment; filename=\"{original_filename or safe_name}\""
        }
    )

def get_original_filename_sync(stored_name: str, db: Session) -> str:
    """
    Obtiene el nombre original del archivo desde la base de datos.
    
    Args:
        stored_name (str): Nombre almacenado del archivo
        db (Session): Sesión de base de datos
    
    Returns:
        str: Nombre original del archivo o el nombre almacenado si no se encuentra
    """
    try:
        # Buscar en las aprobaciones que tengan este archivo
        # Usando JSONB contains para PostgreSQL o JSON_CONTAINS para MySQL
        response_approval = db.query(ResponseApproval).filter(
            ResponseApproval.attachment_files.isnot(None)
        ).all()
        
        # Buscar manualmente en los archivos (más compatible)
        for approval in response_approval:
            if approval.attachment_files:
                for file_info in approval.attachment_files:
                    if isinstance(file_info, dict) and file_info.get("stored_name") == stored_name:
                        return file_info.get("original_name", stored_name)
        
        return stored_name
        
    except Exception as e:
        return stored_name


# Versión más simple sin búsqueda en BD si tienes problemas
def get_original_filename_simple(stored_name: str) -> str:
    """
    Versión simple que solo devuelve el nombre almacenado.
    Usa esta versión si tienes problemas con la consulta a la BD.
    """
    return stored_name


def get_media_type_by_extension(extension: str) -> str:
    """
    Determina el tipo MIME basado en la extensión del archivo.
    
    Args:
        extension (str): Extensión del archivo (con punto)
    
    Returns:
        str: Tipo MIME correspondiente
    """
    mime_types = {
        '.pdf': 'application/pdf',
        '.doc': 'application/msword',
        '.docx': 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
        '.xls': 'application/vnd.ms-excel',
        '.xlsx': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        '.ppt': 'application/vnd.ms-powerpoint',
        '.pptx': 'application/vnd.openxmlformats-officedocument.presentationml.presentation',
        '.txt': 'text/plain',
        '.csv': 'text/csv',
        '.json': 'application/json',
        '.xml': 'application/xml',
        '.jpg': 'image/jpeg',
        '.jpeg': 'image/jpeg',
        '.png': 'image/png',
        '.gif': 'image/gif',
        '.bmp': 'image/bmp',
        '.svg': 'image/svg+xml',
        '.zip': 'application/zip',
        '.rar': 'application/vnd.rar',
        '.7z': 'application/x-7z-compressed',
    }
    
    return mime_types.get(extension.lower(), 'application/octet-stream')


class ApprovalRequirementResponse(BaseModel):
    id: int
    form_id: int
    approver_id: int
    required_form_id: int
    linea_aprobacion: bool
    required_form_title: str
    approver_name: str
    
    class Config:
        from_attributes = True


# GET - Obtener requisitos de aprobación por formulario y aprobador
@router.get("/approval-requirements/form/{form_id}/approver/{approver_id}",
            response_model=List[ApprovalRequirementResponse])
async def get_approval_requirements_by_approver(
    form_id: int,
    approver_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles([UserType.admin, UserType.creator])),
):
    """
    Obtiene todos los requisitos de aprobación (formatos prerequisito)
    para un aprobador específico en un formulario.

    SECURITY (ID-005): requiere admin o creator.
    """
    try:
        requirements = db.query(ApprovalRequirement).filter(
            ApprovalRequirement.form_id == form_id,
            ApprovalRequirement.approver_id == approver_id
        ).all()
        
        result = []
        for req in requirements:
            # Obtener información del formato requerido
            required_form = db.query(Form).filter(Form.id == req.required_form_id).first()
            approver = db.query(User).filter(User.id == req.approver_id).first()
            
            if required_form and approver:
                result.append({
                    "id": req.id,
                    "form_id": req.form_id,
                    "approver_id": req.approver_id,
                    "required_form_id": req.required_form_id,
                    "linea_aprobacion": req.linea_aprobacion,
                    "required_form_title": required_form.title,
                    "approver_name": approver.name
                })
        
        return result
        
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Error al obtener requisitos de aprobación"
        )


# GET - Obtener todos los requisitos de un formulario
@router.get("/approval-requirements/form/{form_id}",
            response_model=List[ApprovalRequirementResponse])
async def get_all_approval_requirements_by_form(
    form_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles([UserType.admin, UserType.creator])),
):
    """
    Obtiene todos los requisitos de aprobación de un formulario,
    agrupados por aprobador.

    SECURITY (ID-005): requiere admin o creator.
    """
    try:
        requirements = db.query(ApprovalRequirement).filter(
            ApprovalRequirement.form_id == form_id
        ).all()
        
        result = []
        for req in requirements:
            required_form = db.query(Form).filter(Form.id == req.required_form_id).first()
            approver = db.query(User).filter(User.id == req.approver_id).first()
            
            if required_form and approver:
                result.append({
                    "id": req.id,
                    "form_id": req.form_id,
                    "approver_id": req.approver_id,
                    "required_form_id": req.required_form_id,
                    "linea_aprobacion": req.linea_aprobacion,
                    "required_form_title": required_form.title,
                    "approver_name": approver.name
                })
        
        return result
        
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Error al obtener requisitos de aprobación"
        )


# DELETE - Eliminar un requisito de aprobación específico
@router.delete("/approval-requirements/{requirement_id}")
async def delete_approval_requirement(
    requirement_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles([UserType.admin, UserType.creator])),
):
    """
    Elimina un requisito de aprobación específico
    """
    try:
        requirement = db.query(ApprovalRequirement).filter(
            ApprovalRequirement.id == requirement_id
        ).first()
        
        if not requirement:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Requisito de aprobación no encontrado"
            )
        
        db.delete(requirement)
        db.commit()
        
        return {
            "message": "Requisito de aprobación eliminado exitosamente",
            "deleted_id": requirement_id
        }
        
    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Error al eliminar requisito de aprobación"
        )


# DELETE - Eliminar todos los requisitos de un aprobador en un formulario
@router.delete("/approval-requirements/form/{form_id}/approver/{approver_id}")
async def delete_all_requirements_by_approver(
    form_id: int,
    approver_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles([UserType.admin, UserType.creator])),
):
    """
    Elimina todos los requisitos de aprobación de un aprobador específico
    en un formulario
    """
    try:
        deleted_count = db.query(ApprovalRequirement).filter(
            ApprovalRequirement.form_id == form_id,
            ApprovalRequirement.approver_id == approver_id
        ).delete()
        
        db.commit()
        
        return {
            "message": f"Se eliminaron {deleted_count} requisito(s) de aprobación",
            "deleted_count": deleted_count
        }
        
    except Exception as e:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Error al eliminar requisitos de aprobación"
        )


# PUT - Actualizar un requisito de aprobación
@router.put("/approval-requirements/{requirement_id}")
async def update_approval_requirement(
    requirement_id: int,
    linea_aprobacion: bool,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles([UserType.admin, UserType.creator])),
):
    """
    Actualiza si un requisito sigue o no la línea de aprobación
    """
    try:
        requirement = db.query(ApprovalRequirement).filter(
            ApprovalRequirement.id == requirement_id
        ).first()
        
        if not requirement:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Requisito de aprobación no encontrado"
            )
        
        requirement.linea_aprobacion = linea_aprobacion
        db.commit()
        db.refresh(requirement)
        
        return {
            "message": "Requisito de aprobación actualizado exitosamente",
            "requirement_id": requirement_id,
            "linea_aprobacion": linea_aprobacion
        }
        
    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Error al actualizar requisito de aprobación"
        )


@router.get("/pending-responses")
def list_pending_responses(
    approver_user_id: str = "all",
    limit: int = 500,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """SM-CARGO-03 · Respuestas que esperan aprobación, con su fecha de envío
    (antigüedad). Lo consume el Cargo 4 (Seguimiento) para detectar cadenas
    estancadas. ArIA solo LEE. `approver_user_id='all'` = toda la cola (admin)."""
    is_admin = current_user.user_type in (UserType.admin, UserType.creator)
    limit = max(1, min(int(limit), 2000))

    q = (
        db.query(ResponseApproval, Response, Form.title)
        .join(Response, ResponseApproval.response_id == Response.id)
        .join(Form, Response.form_id == Form.id)
        .filter(ResponseApproval.status == ApprovalStatus.pendiente)
    )

    if approver_user_id == "all":
        if not is_admin:
            q = q.filter(ResponseApproval.user_id == current_user.id)
    else:
        try:
            uid = int(approver_user_id)
        except (TypeError, ValueError):
            raise HTTPException(status_code=422, detail="approver_user_id debe ser un id o 'all'")
        if not is_admin and uid != current_user.id:
            raise HTTPException(status_code=403, detail="No podés ver la cola de otro aprobador")
        q = q.filter(ResponseApproval.user_id == uid)

    rows = q.order_by(Response.submitted_at.asc()).limit(limit).all()
    return {
        "data": [
            {
                "response_id": ra.response_id,
                "form_id": resp.form_id,
                "form_name": form_title,
                "submitted_at": resp.submitted_at.isoformat() if resp.submitted_at else None,
                "approver_user_id": ra.user_id,
                "current_step": ra.sequence_number,
                "status": "pending",
            }
            for ra, resp, form_title in rows
        ]
    }

# ═════════════════════════════════════════════════════════════════════════════
# Campos y filas por aprobador
# ─────────────────────────────────────────────────────────────────────────────
# Un formato puede tener campos que NO llena quien lo diligencia sino uno de sus
# aprobadores, y campos que un aprobador no debe ver. Además, cada repetidor
# puede filtrarse por aprobador (ej. "solo las filas de Contado").
#
# La config vive por (formato, usuario aprobador) en form_approval_field_access.
# Se administra desde "Administrar aprobadores" → "Configurar campos".
#
# Default sin config: 'read' (ve todo en solo lectura), que es como se comportó
# el sistema siempre. Solo se persisten las reglas que difieren del default.
# ═════════════════════════════════════════════════════════════════════════════

class FieldAccessRuleSchema(BaseModel):
    element_id: str
    question_id: Optional[int] = None
    mode: Literal["hidden", "read", "edit"]


class RowFilterSchema(BaseModel):
    repeater_id: str
    element_id: str
    question_id: Optional[int] = None
    values: List[str] = PydanticField(default_factory=list)


class ApproverFieldAccessSchema(BaseModel):
    rules: List[FieldAccessRuleSchema] = PydanticField(default_factory=list)
    row_filters: List[RowFilterSchema] = PydanticField(default_factory=list)


class FieldAccessUpdateSchema(BaseModel):
    """Mapa user_id → config. Reemplaza la config completa del formato."""
    access: Dict[int, ApproverFieldAccessSchema] = PydanticField(default_factory=dict)
    # Participantes DINÁMICOS: element_id del campo selector → config. Son los
    # "recibidores aleatorios", que no tienen usuario hasta que alguien los
    # escoge al diligenciar. Opcional: si no viene, las que ya estén guardadas
    # se conservan (a diferencia de `access`, que sí reemplaza por completo).
    dynamic_access: Optional[Dict[str, ApproverFieldAccessSchema]] = None


@router.get("/field-access/form/{form_id}")
def get_form_field_access(
    form_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles([UserType.admin, UserType.creator]))
):
    """Devuelve la config de campos/filas de todos los aprobadores del formato.

    Formato de salida: {"access": {"<user_id>": {"rules": [...], "row_filters": [...]}}}
    Un aprobador sin fila simplemente no aparece: ve todo en solo lectura.
    """
    form = db.query(Form).filter(Form.id == form_id).first()
    if not form:
        raise HTTPException(status_code=404, detail="Formato no encontrado")

    rows = (
        db.query(FormApprovalFieldAccess)
        .filter(FormApprovalFieldAccess.form_id == form_id)
        .all()
    )

    access = {}
    dynamic_access = {}
    for row in rows:
        config = row.config
        # AutoJSON ya deserializa, pero una fila escrita a mano puede traer str.
        if isinstance(config, str):
            try:
                config = json.loads(config)
            except (ValueError, TypeError):
                config = {}
        config = config or {"rules": [], "row_filters": []}

        # Las de participante dinámico van en su propio mapa: no son de un
        # usuario, así que meterlas en `access` las dejaría bajo la clave "None".
        if getattr(row, "dynamic_key", None):
            dynamic_access[str(row.dynamic_key)] = config
        elif row.user_id is not None:
            access[str(row.user_id)] = config

    # Los campos del diseño marcados como "este campo elige al recibidor",
    # para que la pantalla pueda listarlos aunque todavía no tengan config.
    selectores = field_access.receiver_selector_elements(form.form_design)
    # Y los que eligen al aprobador, que funcionan igual pero con otro papel.
    selectores_aprob = field_access.approver_selector_elements(form.form_design)

    return {
        "access": access,
        "dynamic_access": dynamic_access,
        "receiver_selectors": selectores,
        "approver_selectors": selectores_aprob,
    }


@router.put("/field-access/form/{form_id}")
def update_form_field_access(
    form_id: int,
    data: FieldAccessUpdateSchema,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles([UserType.admin, UserType.creator]))
):
    """Reemplaza la config de campos/filas de los aprobadores del formato.

    El payload trae la config completa: los usuarios que no vengan quedan sin
    config (borrados), que es lo que debe pasar al quitar un aprobador o al
    dejarlo en el comportamiento por defecto.
    """
    form = db.query(Form).filter(Form.id == form_id).first()
    if not form:
        raise HTTPException(status_code=404, detail="Formato no encontrado")

    # Solo se acepta config para quien es aprobador activo del formato: evita
    # dejar reglas colgando de usuarios que no participan en el flujo.
    approver_ids = {
        row.user_id
        for row in db.query(FormApproval.user_id)
        .filter(FormApproval.form_id == form_id, FormApproval.is_active == True)
        .all()
    }

    incoming = {}
    for user_id, config in data.access.items():
        if user_id not in approver_ids:
            raise HTTPException(
                status_code=422,
                detail=f"El usuario {user_id} no es aprobador activo de este formato"
            )
        incoming[user_id] = config.model_dump()

    todas = (
        db.query(FormApprovalFieldAccess)
        .filter(FormApprovalFieldAccess.form_id == form_id)
        .all()
    )
    existing = {row.user_id: row for row in todas if not getattr(row, "dynamic_key", None)}
    existing_dynamic = {row.dynamic_key: row for row in todas if getattr(row, "dynamic_key", None)}

    for user_id, config in incoming.items():
        row = existing.get(user_id)
        if row:
            row.config = config
        else:
            db.add(FormApprovalFieldAccess(
                form_id=form_id,
                user_id=user_id,
                config=config
            ))

    for user_id, row in existing.items():
        if user_id not in incoming:
            db.delete(row)

    # ── Participantes dinámicos ──────────────────────────────────────────────
    # Solo se tocan si el payload los trae: la pantalla de aprobadores y la del
    # campo guardan por separado, y omitirlos no puede significar "bórralos".
    if data.dynamic_access is not None:
        # Solo se acepta config para un campo que de verdad esté marcado como
        # selector, para no dejar reglas colgando de campos que ya no lo son.
        # Los DOS tipos cuentan: el que elige recibidor y el que elige
        # aprobador. Antes solo se miraban los de recibidor, así que configurar
        # los campos de un aprobador aleatorio se caía con un 422.
        marcados = {
            s["element_id"]
            for s in field_access.receiver_selector_elements(form.form_design)
        } | {
            s["element_id"]
            for s in field_access.approver_selector_elements(form.form_design)
        }
        # El cliente (FieldApproverAccess.tsx → cambiarModoDinamico) reenvía TODA
        # la config dinámica existente en cada guardado, no solo la que cambió.
        # Si un campo dejó de estar marcado como selector (se desmarcó o se
        # borró) después de tener config, seguía llegando en el payload para
        # SIEMPRE — y antes esto tumbaba la petición COMPLETA con un 422,
        # bloqueando cualquier cambio futuro sobre cualquier otro selector del
        # mismo formato. Ahora se ignora en silencio: como no entra a
        # `entrantes_dyn`, la limpieza de abajo (dynamic_access existente que ya
        # no viene en el payload) lo borra solo, autocurando el dato huérfano.
        entrantes_dyn = {}
        for element_id, config in data.dynamic_access.items():
            if element_id not in marcados:
                continue
            entrantes_dyn[element_id] = config.model_dump()

        for element_id, config in entrantes_dyn.items():
            row = existing_dynamic.get(element_id)
            if row:
                row.config = config
            else:
                db.add(FormApprovalFieldAccess(
                    form_id=form_id,
                    user_id=None,
                    dynamic_key=element_id,
                    config=config
                ))

        for element_id, row in existing_dynamic.items():
            if element_id not in entrantes_dyn:
                db.delete(row)

    db.commit()

    return {"ok": True, "configured_approvers": len(incoming)}


# ─────────────────────────────────────────────────────────────────────────────
# Respuestas del aprobador
# ─────────────────────────────────────────────────────────────────────────────

class ApproverAnswerItem(BaseModel):
    """Una respuesta escrita por el aprobador sobre un campo suyo."""
    element_id: str
    answer_text: Optional[str] = None
    # Fila del repetidor a la que pertenece. Ausente en campos sueltos.
    repeated_id: Optional[str] = None
    repeater_row_index: Optional[int] = None
    # Fila del repetidor PADRE, solo cuando element_id vive dentro de un
    # sub-repetidor. Sin esto, una fila de sub-repetidor que crea el aprobador
    # no queda atada a su fila padre y el renderer solo puede adivinar a cuál
    # pertenece por posición — se rompe en cuanto hay más de una fila padre.
    parent_repeated_id: Optional[str] = None


def _firma_por_codigo_verificada(answer_text: Optional[str], element_id: str) -> Optional[str]:
    """Para las firmas por CODIGO que escriben aprobadores y recibidores.

    Devuelve el texto que hay que guardar, o levanta 400 si el comprobante no
    sirve. Si la respuesta no es una firma por codigo, devuelve None y el
    guardado sigue su curso normal — esto no toca nada mas.

    El comprobante viaja DENTRO del JSON que manda el campo de firma, no en un
    campo aparte: asi no hay que cambiarle la forma al payload del aprobador,
    que lleva muchas respuestas juntas. Se valida y se quita antes de guardar,
    porque `answer_text` es varchar(255) y un JWT no cabe ahi.
    """
    if not answer_text or "firmData" not in answer_text:
        return None

    try:
        datos = json.loads(answer_text)
    except (json.JSONDecodeError, TypeError):
        return None

    firma = datos.get("firmData") if isinstance(datos, dict) else None
    if not isinstance(firma, dict) or firma.get("metodo") != "codigo":
        return None

    from app.api.endpoints.signature_codes import comprobante_valido

    # El formato no viaja en este payload; se valida contra la persona y el
    # campo, que es lo que impide reusar el comprobante en otra firma.
    if not comprobante_valido(
        firma.get("comprobante") or "",
        person_id=firma.get("person_id") or "",
        element_id=element_id,
    ):
        raise HTTPException(
            status_code=400,
            detail=(
                "La firma por codigo no trae un comprobante valido. "
                "Vuelva a digitar el codigo para firmar este campo."
            ),
        )

    return json.dumps(
        {
            "firmData": {
                "success": True,
                "person_id": str(firma.get("person_id", "")),
                "person_name": str(firma.get("person_name", "")),
                "qr_url": "",
                "metodo": "codigo",
                "verificado_en": str(firma.get("verificado_en", "")),
            }
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )[:255]


class ApproverAnswersSchema(BaseModel):
    answers: List[ApproverAnswerItem] = PydanticField(default_factory=list)


@router.post("/field-answers/{response_id}")
def save_approver_field_answers(
    response_id: int,
    data: ApproverAnswersSchema,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Guarda las respuestas que el aprobador escribe sobre SUS campos.

    Van a la misma Response del diligenciador, marcadas con
    `answered_by_user_id` para poder distinguir después quién respondió qué.

    Valida, en el servidor:
      · que quien llama sea aprobador de esta respuesta y siga pendiente
      · que cada campo esté en modo `edit` para él (no puede escribir en los
        campos de otro aprobador ni en los del diligenciador)
      · que la fila del repetidor pase su filtro (no puede responder sobre una
        fila que ni siquiera debería estar viendo)
    """
    response = db.query(Response).filter(Response.id == response_id).first()
    if not response:
        raise HTTPException(status_code=404, detail="Respuesta no encontrada")

    approval = (
        db.query(ResponseApproval)
        .filter(
            ResponseApproval.response_id == response_id,
            ResponseApproval.user_id == current_user.id,
        )
        .first()
    )
    if not approval:
        raise HTTPException(
            status_code=403, detail="No estás en la cadena de esta respuesta"
        )

    # Al recibidor no se le habla de aprobar: él recibe.
    es_recibidor = (getattr(approval, "participant_role", None) or "approver") == "receiver"

    if approval.status != ApprovalStatus.pendiente:
        raise HTTPException(
            status_code=409,
            detail=(
                "Ya confirmaste la recepción de esta respuesta; sus campos quedaron cerrados"
                if es_recibidor
                else "Ya tomaste una decisión sobre esta respuesta; sus campos quedaron cerrados"
            )
        )

    form = db.query(Form).filter(Form.id == response.form_id).first()
    if not form:
        raise HTTPException(status_code=404, detail="Formato no encontrado")

    # La suya, o la del participante dinámico si entró por un campo selector.
    config = field_access.config_for_participant(db, form.id, response.id, current_user.id)
    if not config:
        raise HTTPException(
            status_code=422,
            detail=(
                "No tienes campos asignados en este formato"
                if es_recibidor
                else "Este aprobador no tiene campos asignados en este formato"
            )
        )

    design = field_access.collect_design(form.form_design)
    editable = field_access.elements_with_mode(config, field_access.EDIT)

    # Filas visibles para este participante, calculadas sobre lo que ya está
    # guardado. Un repetidor puede tener VARIOS filtros: los combina
    # passing_rows_by_repeater.
    #
    # Se lee el ÁRBOL completo, no solo la respuesta del diligenciador: hay
    # filtros que miran un campo que llena un aprobador anterior, y esas answers
    # viven en la respuesta hija de ese aprobador. Leyendo solo la padre, el
    # filtro no encontraba nada, `allowed_rows` quedaba vacío y esto rechazaba
    # con 403 filas que la pantalla sí le estaba mostrando.
    existing_answers = (
        db.query(Answer)
        .filter(Answer.response_id.in_(response_scope.response_tree_ids(db, response_id)))
        .all()
    )
    allowed_rows = field_access.passing_rows_by_repeater(existing_answers, config, design)

    # La respuesta PROPIA de este aprobador sobre esta respuesta. Sus datos van
    # ahí, no en la del diligenciador, que queda exactamente como la mandó.
    from app.models import ResponseStatus
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc)
    my_response = response_scope.include_approver_responses(
        db.query(Response).filter(
            Response.parent_response_id == response_id,
            Response.user_id == current_user.id,
        )
    ).first()
    if not my_response:
        # mode_sequence es NOT NULL y se numera por modo, igual que al crear una
        # respuesta normal.
        ultima = (
            db.query(Response)
            .filter(Response.mode == "approver")
            .order_by(Response.mode_sequence.desc())
            .first()
        )
        my_response = Response(
            form_id=form.id,
            user_id=current_user.id,
            mode="approver",
            mode_sequence=(ultima.mode_sequence + 1) if ultima else 1,
            parent_response_id=response_id,
            status=ResponseStatus.submitted,
            submitted_at=now,
        )
        db.add(my_response)
        db.flush()  # necesitamos su id para las answers

    # Lo que ya haya escrito ANTES este aprobador, para corregirlo en vez de
    # duplicarlo. Vive en su propia respuesta.
    my_answers = (
        db.query(Answer).filter(Answer.response_id == my_response.id).all()
        if my_response.id else []
    )

    saved = 0
    for item in data.answers:
        if item.element_id not in editable:
            raise HTTPException(
                status_code=403,
                detail=f"El campo {item.element_id} no te pertenece en este formato"
            )

        question_id = design.question_of_element.get(item.element_id)
        if not question_id:
            raise HTTPException(
                status_code=422,
                detail=f"El campo {item.element_id} ya no existe en el diseño del formato"
            )

        repeater_id = design.repeater_of_element.get(item.element_id)
        if repeater_id and repeater_id in allowed_rows:
            # Misma clave que usa el filtro: el par (repeated_id, índice). El
            # cliente manda `pos-N` como índice cuando la fila se reconstruyó
            # por posición, que es como está guardado casi todo.
            row_key = field_access.row_key(item.repeated_id, item.repeater_row_index)
            if row_key not in allowed_rows[repeater_id]:
                raise HTTPException(
                    status_code=403,
                    detail=(
                        "Esa fila no corresponde a las que te llegan"
                        if es_recibidor
                        else "Esa fila no corresponde a las que puedes revisar"
                    )
                )

        # Upsert sobre lo que ESTE aprobador ya haya escrito en ese campo/fila.
        # Se busca solo dentro de SU respuesta: la del diligenciador no se toca.
        def _same_row(answer) -> bool:
            # La fila son sus dos partes; con `pos-N` solo llega el índice.
            return field_access.row_key(
                answer.repeated_id, answer.repeater_row_index
            ) == field_access.row_key(item.repeated_id, item.repeater_row_index)

        existing = next(
            (
                a for a in my_answers
                if a.form_design_element_id == item.element_id and _same_row(a)
            ),
            None
        )

        # Firma por codigo: se verifica aqui y se guarda ya limpia de comprobante.
        texto_firma = _firma_por_codigo_verificada(item.answer_text, item.element_id)
        texto_a_guardar = texto_firma if texto_firma is not None else item.answer_text

        if existing:
            existing.answer_text = texto_a_guardar
            existing.answered_at = now
        else:
            new_answer = Answer(
                response_id=my_response.id,
                question_id=question_id,
                answer_text=texto_a_guardar,
                form_design_element_id=item.element_id,
                repeated_id=item.repeated_id,
                repeater_row_index=item.repeater_row_index,
                parent_repeated_id=item.parent_repeated_id,
                answered_by_user_id=current_user.id,
                answered_at=now,
            )
            db.add(new_answer)
            my_answers.append(new_answer)
        saved += 1

    db.commit()
    return {
        "ok": True,
        "saved": saved,
        "approver_response_id": my_response.id,
        "answered_at": now.isoformat(),
    }


@router.post("/form-approvals/normalize-sequence/{form_id}")
def normalize_chain_sequence(
    form_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles([UserType.admin, UserType.creator]))
):
    """Renumera la cadena: cada aprobador, y detrás los recibidores que le tocan.

    Un recibidor cuelga de UNO O VARIOS aprobadores
    (`receives_from_user_ids`): recibe lo que ellos aprobaron, así que va
    después del ÚLTIMO de ellos —no puede recibir algo que todavía no han
    aprobado todos—. Un recibidor sin aprobadores queda al final.

        #1 NEIDER (aprobador)
        #2 ANA    (aprobadora)
        #3 YESID    (recibe de NEIDER y de ANA → después de las dos)
        #4 CRISTIAN (recibe de NEIDER)          ← iría en #3 si ANA no existiera

    Se llama al guardar en cualquiera de las pantallas. Es idempotente.
    """
    activos = (
        db.query(FormApproval)
        .filter(FormApproval.form_id == form_id, FormApproval.is_active == True)
        .all()
    )
    if not activos:
        return {"ok": True, "reordenados": 0}

    def es_aprobador(fa) -> bool:
        return (getattr(fa, "participant_role", None) or "approver") == "approver"

    aprobadores = sorted(
        [fa for fa in activos if es_aprobador(fa)],
        key=lambda fa: (fa.sequence_number or 0, fa.id),
    )
    recibidores = [fa for fa in activos if not es_aprobador(fa)]

    # Cada recibidor se engancha detrás del ÚLTIMO de sus aprobadores.
    posicion_de = {a.user_id: i for i, a in enumerate(aprobadores)}
    tras_aprobador = {}
    sueltos = []
    for fa in sorted(recibidores, key=lambda x: (x.sequence_number or 0, x.id)):
        origenes = [
            u for u in (getattr(fa, "receives_from_user_ids", None) or [])
            if u in posicion_de
        ]
        if origenes:
            # El último de sus aprobadores manda: hasta que ese no apruebe, no
            # hay nada que recibir.
            ultimo = max(origenes, key=lambda u: posicion_de[u])
            tras_aprobador.setdefault(ultimo, []).append(fa)
        else:
            # Recibidor sin aprobadores (o cuyos aprobadores ya no están):
            # se queda al final de la cadena.
            sueltos.append(fa)

    # ── Puestos reservados a los aprobadores aleatorios ─────────────────────
    # Un aprobador aleatorio no tiene fila aquí: sale de un campo del diseño y
    # solo se sabe quién es al diligenciar. Pero SÍ ocupa un puesto en la
    # cadena, y renumerar sin contarlo rompía lo que el usuario acababa de
    # pedir: ponía el aprobador fijo en el #2 —para dejarle el #1 al
    # aleatorio—, guardaba, y esta función lo compactaba de vuelta al #1.
    #
    # Se representan con None: consumen número y no se escribe nada en la BD.
    # Su puesto real lo aplica `field_access._reordenar_cadena` cuando la
    # respuesta ya sabe quién es la persona.
    selectores = []
    formato = db.query(Form).filter(Form.id == form_id).first()
    if formato is not None:
        selectores = field_access.approver_selector_elements(
            getattr(formato, "form_design", None)
        )

    puestos = []
    for i, aprobador in enumerate(aprobadores):
        puestos.append(((float(aprobador.sequence_number or 0), 1, i), aprobador))
    for sel in selectores:
        pedida = sel.get("orden")
        # `- 0.5` mete al aleatorio JUSTO ANTES del fijo que ocupa ese puesto,
        # que es lo que se pide al decir "el aleatorio va primero que el fijo".
        # Sin puesto pedido, al final.
        base = (pedida - 0.5) if pedida is not None else float("inf")
        puestos.append(((base, 0, sel.get("orden_diseno", 0)), None))
    puestos.sort(key=lambda x: x[0])

    orden = []
    for _, aprobador in puestos:
        if aprobador is None:
            orden.append(None)  # puesto reservado
            continue
        orden.append(aprobador)
        orden.extend(tras_aprobador.get(aprobador.user_id, []))
    orden.extend(sueltos)

    cambios = 0
    nuevo_por_usuario = {}
    for posicion, fa in enumerate(orden, start=1):
        if fa is None:
            continue
        if fa.sequence_number != posicion:
            fa.sequence_number = posicion
            cambios += 1
        nuevo_por_usuario[fa.user_id] = (
            posicion,
            getattr(fa, "participant_role", None) or "approver",
            getattr(fa, "receives_from_user_ids", None),
            getattr(fa, "receive_timing", None) or "after_approvals",
        )

    # Propagar a las aprobaciones que siguen pendientes, para que el cambio
    # aplique a las respuestas en curso sin tener que reenviarlas.
    pendientes = (
        db.query(ResponseApproval)
        .join(Response, ResponseApproval.response_id == Response.id)
        .filter(
            Response.form_id == form_id,
            ResponseApproval.status == ApprovalStatus.pendiente,
        )
        .all()
    )
    for ra in pendientes:
        destino = nuevo_por_usuario.get(ra.user_id)
        if not destino:
            continue
        secuencia, rol, recibe_de, timing = destino
        ra.sequence_number = secuencia
        ra.participant_role = rol
        ra.receives_from_user_ids = recibe_de
        ra.receive_timing = timing

    db.commit()
    return {"ok": True, "reordenados": cambios, "total": len(activos)}


@router.get("/my-participations")
def get_my_approver_participations(
    limit: int = 100,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Mis respuestas como aprobador: lo que llené sobre respuestas de otros.

    Cada elemento es una respuesta MÍA (`Response` con `parent_response_id`): el
    formato, quién diligenció la respuesta original, cuándo la respondí y qué
    escribí. No devuelve nada del diligenciador ni de los demás aprobadores.

    Alimenta la vista "Lo que respondí como aprobador" de Consultar respuestas.
    """
    participations = response_scope.include_approver_responses(
        db.query(Response)
        .options(
            joinedload(Response.form),
            joinedload(Response.parent_response).joinedload(Response.user),
        )
        .filter(
            Response.user_id == current_user.id,
            Response.parent_response_id.isnot(None),
        )
        .order_by(Response.submitted_at.desc())
        .limit(max(1, min(limit, 500)))
    ).all()
    if not participations:
        return {"participations": []}

    # Mis answers de todas esas respuestas, de una sola consulta.
    my_answers = (
        db.query(Answer)
        .filter(Answer.response_id.in_([p.id for p in participations]))
        .all()
    )
    answers_by_participation: Dict[int, List[Answer]] = {}
    for answer in my_answers:
        answers_by_participation.setdefault(answer.response_id, []).append(answer)

    # Estado de mi aprobación sobre cada respuesta original.
    approvals = (
        db.query(ResponseApproval)
        .filter(
            ResponseApproval.response_id.in_([p.parent_response_id for p in participations]),
            ResponseApproval.user_id == current_user.id,
        )
        .all()
    )
    approval_by_response = {a.response_id: a for a in approvals}

    # Numeración de filas del repetidor: el orden en que aparecen los
    # repeated_id entre TODAS las answers de la respuesta, para que "fila 2"
    # signifique lo mismo que en la tabla que se ve arriba.
    design_cache: Dict[int, object] = {}
    rows_cache: Dict[int, Dict[str, int]] = {}

    def design_of(form) -> object:
        if form.id not in design_cache:
            design_cache[form.id] = field_access.collect_design(form.form_design)
        return design_cache[form.id]

    def row_numbers(parent_id: int, design) -> Dict[Tuple, int]:
        """Nº de fila de cada clave de fila, contando sobre la respuesta COMPLETA
        (la del diligenciador más las de sus aprobadores) para que "fila 2"
        signifique lo mismo que en la tabla que se ve arriba."""
        if parent_id in rows_cache:
            return rows_cache[parent_id]

        todas = (
            db.query(Answer)
            .filter(Answer.response_id.in_(response_scope.response_tree_ids(db, parent_id)))
            .order_by(Answer.id)
            .all()
        )
        numbers: Dict[Tuple, int] = {}
        for repeater in design.repeaters:
            claves = field_access.build_row_keys(todas, repeater["id"], design)
            orden: List[Tuple] = []
            for a in todas:
                key = claves.get(id(a))
                if key is not None and key not in orden:
                    orden.append(key)
                    numbers[key] = len(orden)
        rows_cache[parent_id] = numbers
        return numbers

    result = []
    for participation in participations:
        form = participation.form
        design = design_of(form)
        labels = {f["element_id"]: f["label"] for f in design.fields}
        repeater_labels = {r["id"]: r["label"] for r in design.repeaters}
        numbers = row_numbers(participation.parent_response_id, design)

        items = []
        for answer in sorted(
            answers_by_participation.get(participation.id, []), key=lambda a: a.id
        ):
            element_id = answer.form_design_element_id
            repeater_id = design.repeater_of_element.get(element_id)
            context = None
            if repeater_id:
                name = repeater_labels.get(repeater_id, "Repetidor")
                number = numbers.get(
                    field_access.row_key(answer.repeated_id, answer.repeater_row_index)
                )
                context = f"{name} · fila {number}" if number else name

            items.append({
                "element_id": element_id,
                "question_id": answer.question_id,
                "label": labels.get(element_id) or f"Campo {answer.question_id}",
                "value": answer.answer_text,
                "context": context,
                "answered_at": answer.answered_at.isoformat() if answer.answered_at else None,
            })

        approval = approval_by_response.get(participation.parent_response_id)
        original = participation.parent_response
        # Última corrección: la fecha del dato más reciente que escribí.
        fechas = [a.answered_at for a in answers_by_participation.get(participation.id, []) if a.answered_at]
        ultima = max(fechas) if fechas else None

        result.append({
            "id": participation.id,
            "response_id": participation.parent_response_id,
            "form_id": form.id,
            "form_title": form.title,
            "submitted_at": participation.submitted_at.isoformat(),
            "updated_at": ultima.isoformat() if ultima else None,
            # De quién es la respuesta sobre la que trabajé.
            "response_submitted_by": {
                "user_id": original.user.id,
                "name": original.user.name,
            } if original and original.user else None,
            "response_submitted_at": original.submitted_at.isoformat() if original else None,
            "my_approval_status": approval.status.value if approval else None,
            "answers": items,
        })

    return {"participations": result}


@router.get("/received-from-me")
def get_receipts_of_my_approvals(
    limit: int = 100,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Lo que envié: lo que mandé cadena abajo y quién me lo recibió.

    Salen las DOS caras: lo que ya me recibieron y lo que sigue esperando
    recepción. El campo `status` las distingue ('recibido' | 'sin_recibir').

    Hay dos maneras de haber enviado algo, y `sent_as` dice cuál es cada una:

    - `approver`: aprobé una respuesta y detrás de mí hay un recibidor MÍO.
      "Mío" es literal: solo cuentan los que cuelgan de mí
      (`receives_from_user_ids` incluye mi id). Si un recibidor cuelga de otro
      aprobador de la misma cadena, lo suyo no me aparece — no me recibió a mí.
      Y solo entran las respuestas que YA aprobé: mientras no apruebe, no he
      enviado nada.

    - `filler`: yo diligencié la respuesta y el formato tiene recibidores
      SUELTOS (sin `receives_from_user_ids`), que no cuelgan de ningún aprobador
      sino de mí. Así el diligenciador se entera de que su formato llegó a
      destino, aunque no haya cadena de aprobación de por medio.

    Cada elemento trae el formato, quién lo diligenció, quién lo recibió (o a
    quién le toca) y cuándo. El detalle se abre aparte con
    `/my-participations/{response_id}`, que devuelve la respuesta tal como YO
    la veo (con mis campos y mis filas).
    """
    TOPE = 1000  # techo de seguridad de cada consulta, antes de recortar a `limit`

    # ── 1. Como APROBADOR: las respuestas que ya aprobé acotan todo lo demás ──
    mis_aprobaciones = (
        db.query(ResponseApproval)
        .filter(
            ResponseApproval.user_id == current_user.id,
            ResponseApproval.participant_role == "approver",
            ResponseApproval.status == ApprovalStatus.aprobado,
        )
        .all()
    )
    mi_estado = {ra.response_id: ra for ra in mis_aprobaciones}

    # Los recibidores de esas respuestas, hayan confirmado o no. El filtro de
    # "recibe de mí" va en Python porque la lista se guarda como JSON en texto
    # (AutoJSON), no como columna consultable.
    como_aprobador = []
    if mis_aprobaciones:
        como_aprobador = [
            ra for ra in (
                db.query(ResponseApproval)
                .options(joinedload(ResponseApproval.user))
                .filter(
                    ResponseApproval.response_id.in_([ra.response_id for ra in mis_aprobaciones]),
                    ResponseApproval.participant_role == "receiver",
                )
                .all()
            )
            if current_user.id in (getattr(ra, "receives_from_user_ids", None) or [])
        ]

    # ── 2. Como DILIGENCIADOR: los recibidores sueltos de MIS respuestas ─────
    # El recibidor suelto no cuelga de ningún aprobador: cuelga de quien
    # diligenció, o sea de mí.
    como_diligenciador = [
        ra for ra in (
            db.query(ResponseApproval)
            .options(joinedload(ResponseApproval.user))
            .join(Response, ResponseApproval.response_id == Response.id)
            .filter(
                Response.user_id == current_user.id,
                Response.parent_response_id.is_(None),
                ResponseApproval.participant_role == "receiver",
            )
            .order_by(ResponseApproval.id.desc())
            .limit(TOPE)
            .all()
        )
        if not (getattr(ra, "receives_from_user_ids", None) or [])
    ]

    # Una misma recepción no puede salir dos veces (si diligencié Y aprobé, la
    # cara de aprobador es la que manda: es la que dice desde cuándo espera).
    vistos = {(ra.response_id, ra.user_id) for ra in como_aprobador}
    mias = como_aprobador + [
        ra for ra in como_diligenciador
        if (ra.response_id, ra.user_id) not in vistos
    ]
    if not mias:
        return {"receipts": []}

    # ── 3. Formato y diligenciador de cada respuesta, en una sola consulta ───
    originales = (
        db.query(Response)
        .options(joinedload(Response.form), joinedload(Response.user))
        .filter(Response.id.in_([ra.response_id for ra in mias]))
        .all()
    )
    original_by_id = {r.id: r for r in originales}
    ids_como_aprobador = {(ra.response_id, ra.user_id) for ra in como_aprobador}

    result = []
    for ra in mias:
        original = original_by_id.get(ra.response_id)
        if not original or not original.form:
            continue
        yo = mi_estado.get(ra.response_id)
        recibido = ra.status == ApprovalStatus.aprobado
        como = "approver" if (ra.response_id, ra.user_id) in ids_como_aprobador else "filler"
        result.append({
            "response_id": ra.response_id,
            "form_id": original.form.id,
            "form_title": original.form.title,
            "submitted_by": {
                "user_id": original.user.id,
                "name": original.user.name,
            } if original.user else None,
            "submitted_at": original.submitted_at.isoformat() if original.submitted_at else None,
            # Quién lo recibió, o a quién le toca recibirlo.
            "received_by": {
                "user_id": ra.user.id,
                "name": ra.user.name,
            } if ra.user else None,
            "received_at": ra.reviewed_at.isoformat() if recibido and ra.reviewed_at else None,
            "receipt_message": ra.message if recibido else None,
            # 'recibido' o 'sin_recibir'. Es lo que separa las dos caras.
            "status": "recibido" if recibido else "sin_recibir",
            # Con qué sombrero lo envié: aprobándolo o diligenciándolo.
            "sent_as": como,
            # Desde cuándo está esperando: cuando aprobé yo, o cuando envié la
            # respuesta si lo que hice fue diligenciarla.
            "sent_at": (
                yo.reviewed_at.isoformat() if como == "approver" and yo and yo.reviewed_at
                else (original.submitted_at.isoformat() if original.submitted_at else None)
            ),
            "my_sequence_number": yo.sequence_number if yo else None,
        })

    # Lo más reciente primero. Para lo recibido manda la fecha de recepción;
    # para lo que sigue esperando, desde cuándo espera.
    result.sort(key=lambda x: (x["received_at"] or x["sent_at"] or ""), reverse=True)

    return {"receipts": result[:max(1, min(limit, 500))]}


@router.get("/my-participations/{response_id}")
def get_my_participation_detail(
    response_id: int,
    as_user_id: Optional[int] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """El formato COMPLETO de una respuesta en la que participé como aprobador.

    Devuelve el diseño (sin los campos que no puedo ver) y todas las respuestas
    —las de quien diligenció y las de cada aprobador— con el autor de cada una,
    para poder mostrar en el mismo formato quién respondió qué y qué respondí yo.

    Solo se puede pedir si soy aprobador de esa respuesta, o si la diligencié yo
    (el dueño de la respuesta ve lo suyo).

    `as_user_id`: mirarlo con los ojos de un RECIBIDOR MÍO, o sea ver exactamente
    lo que a él le llegó —sus campos y sus filas— y no todo el registro. Se usa
    desde "Lo que envié", donde cada tarjeta es un recibidor concreto. Solo se
    permite con recibidores que cuelgan de mí: los que me nombran en
    `receives_from_user_ids` si soy aprobador, y los SUELTOS de mi propia
    respuesta si la diligencié yo. La vista de otro no es asunto mío.
    """
    original = db.query(Response).filter(Response.id == response_id).first()
    if not original or original.parent_response_id is not None:
        raise HTTPException(status_code=404, detail="Respuesta no encontrada")

    approval = (
        db.query(ResponseApproval)
        .filter(
            ResponseApproval.response_id == response_id,
            ResponseApproval.user_id == current_user.id,
        )
        .first()
    )
    # El diligenciador no está en la cadena, pero la respuesta es suya: entra
    # para poder ver a quién le llegó lo que envió.
    soy_diligenciador = original.user_id == current_user.id
    if not approval and not soy_diligenciador:
        raise HTTPException(
            status_code=403, detail="No estás en la cadena de esta respuesta"
        )

    form = db.query(Form).filter(Form.id == original.form_id).first()
    if not form:
        raise HTTPException(status_code=404, detail="Formato no encontrado")

    # De quién son los ojos con los que se mira. Por defecto, los míos.
    ojos_de = current_user.id
    visto_como = None

    if as_user_id is not None and as_user_id != current_user.id:
        destino = (
            db.query(ResponseApproval)
            .options(joinedload(ResponseApproval.user))
            .filter(
                ResponseApproval.response_id == response_id,
                ResponseApproval.user_id == as_user_id,
                ResponseApproval.participant_role == "receiver",
            )
            .first()
        )
        if not destino:
            raise HTTPException(
                status_code=404,
                detail="Esa persona no es recibidora de esta respuesta",
            )
        recibe_de = getattr(destino, "receives_from_user_ids", None) or []
        # Recibe de mí si me nombra (soy su aprobador) o si es SUELTO y la
        # respuesta la diligencié yo: el recibidor suelto cuelga de quien envía.
        recibe_de_mi = (
            current_user.id in recibe_de
            or (not recibe_de and soy_diligenciador)
        )
        if not recibe_de_mi:
            raise HTTPException(
                status_code=403,
                detail="Ese recibidor no recibe de ti",
            )
        ojos_de = as_user_id
        visto_como = {
            "user_id": as_user_id,
            "name": destino.user.name if destino.user else None,
            "role": "receiver",
        }

    # La de ese participante, o la del dinámico si lo eligieron en un campo.
    config = field_access.config_for_participant(db, form.id, original.id, ojos_de)
    design = field_access.collect_design(form.form_design)

    # Nombres de todos los que pudieron escribir algo en esta respuesta.
    autores = {
        ra.user_id: ra.user.name
        for ra in db.query(ResponseApproval)
        .options(joinedload(ResponseApproval.user))
        .filter(ResponseApproval.response_id == response_id)
        .all()
        if ra.user
    }

    filas = (
        db.query(Answer, Question)
        .join(Question, Answer.question_id == Question.id)
        .filter(Answer.response_id.in_(response_scope.response_tree_ids(db, response_id)))
        .all()
    )

    answers_data = [{
        "question_id": q.id,
        "question_text": q.question_text,
        "question_type": q.question_type,
        "answer_text": a.answer_text,
        "file_path": a.file_path,
        "answer_id": a.id,
        "form_design_element_id": a.form_design_element_id,
        "repeated_id": a.repeated_id,
        "repeater_row_index": a.repeater_row_index,
        "parent_repeated_id": a.parent_repeated_id,
        "answered_by_user_id": a.answered_by_user_id,
        "answered_by_name": autores.get(a.answered_by_user_id),
        "answered_at": a.answered_at.isoformat() if a.answered_at else None,
    } for a, q in filas]

    visibles = field_access.filter_answers_for_approver(answers_data, config, design)
    veredictos = field_access.condition_visibility_for_approver(
        form.form_design, design, answers_data, visibles, config
    )

    ocultos = field_access.elements_with_mode(config, field_access.HIDDEN)
    diseno = field_access.strip_elements(form.form_design, ocultos)

    return {
        "form": {"id": form.id, "title": form.title, "description": form.description},
        "response": {
            "id": original.id,
            "submitted_at": original.submitted_at.isoformat(),
            "submitted_by": {
                "user_id": original.user.id,
                "name": original.user.name,
            } if original.user else None,
        },
        # Nulo para el diligenciador: no está en la cadena, no aprueba nada.
        "my_approval_status": approval.status.value if approval else None,
        # Mi papel en ESTA respuesta, para que la pantalla me hable de lo mío:
        # el recibidor no tiene "mi aprobación" sino "mi recepción".
        "my_participant_role": (
            (getattr(approval, "participant_role", None) or "approver")
            if approval else None
        ),
        "form_design": diseno,
        "answers": visibles,
        "condition_visibility": veredictos,
        # Presente solo cuando se está mirando con los ojos de otro.
        "viewed_as": visto_como,
    }
