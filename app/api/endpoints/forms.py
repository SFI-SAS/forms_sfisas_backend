
import logging
import re
import os
from collections import defaultdict
from pathlib import Path
import shutil

logger = logging.getLogger(__name__)

# ── Aviso por correo al asignar un formato ───────────────────────────────────
# Modulo aparte: no toca mail.py, aunque reusa sus ayudantes de plantilla y envio.
from app.core.aviso_asignacion import avisar_formato_asignado


def _tiene_estructura(formato) -> bool:
    """¿El formato ya tiene campos, o sigue siendo una cascara?

    Un formato recien creado existe pero no tiene form_design: no se puede
    diligenciar. El aviso de asignacion depende de esto, no de que la fila
    exista, porque avisar antes seria mandar a llenar algo que no esta.
    """
    if formato is None:
        return False
    diseno = getattr(formato, "form_design", None)
    if isinstance(diseno, str):
        import json as _json
        try:
            diseno = _json.loads(diseno)
        except (ValueError, TypeError):
            return False
    return bool(diseno)


import uuid
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, UploadFile, Query, File, status, Form as FastAPIForm
from sqlalchemy import func, select
from sqlalchemy.orm import Session, joinedload, defer, selectinload
from typing import List, Optional
from app.api.controllers.excel_form_exporter import generate_form_excel
from app.api.controllers.mail import send_response_answers_email
from app.redis_client import redis_client
from app.database import get_db
from app.models import Answer, AnswerHistory, ApprovalStatus, CategoryApproval, FormatType, Form, FormAnswer, FormAnswerEditor, FormApproval, FormApprovalNotification, FormCategory, FormCloseConfig, FormModerators, FormMovimientos, FormQuestion, FormSchedule, FormTemplate, GenericActivity, GenericActivityForm, GenericActivityFormLink, PalabrasClave, Profile, ProfileCategory, ProfileForm, ProfileUser, Question, QuestionTableRelation, QuestionType, RelationQuestionRule, Response, ResponseApproval, ResponseStatus, TemplateScope, User, UserType
from app.crud import (
    _extract_style_config,
    _serialize_answers,
    add_category_approver,
    analyze_form_relations,
    apply_template_service,
    bulk_save_category_approvers,
    check_form_data,
    create_form,
    add_questions_to_form,
    create_form_category,
    create_form_movimiento,
    create_form_schedule,
    create_template_service,
    delete_form,
    delete_form_category,
    delete_template_service,
    fetch_completed_forms_by_user,
    fetch_completed_forms_with_all_responses,
    fetch_form_questions,
    fetch_form_users,
    generate_excel_with_repeaters,
    get_all_categories_with_approvers,
    get_all_form_movimientos_basic,
    get_all_forms,
    get_all_forms_paginated,
    get_all_user_responses_by_form_id_improved,
    get_categories_by_parent,
    get_category_approvals,
    get_category_tree,
    get_form,
    get_form_id_users,
    get_form_responses_data,
    get_form_with_full_responses,
    get_forms,
    get_forms_by_approver,
    get_forms_by_user,
    get_forms_by_user_summary,
    get_forms_pending_approval_for_user,
    get_next_mandatory_approver,
    get_notifications_for_form,
    get_questions_and_answers_by_form_id,
    get_questions_and_answers_by_form_id_and_user,
    get_response_approval_status,
    get_response_details_logic,
    get_template_detail_service,
    get_unanswered_forms_by_user,
    get_user_responses_data,
    invalidate_form_cache,
    link_moderator_to_form,
    link_question_to_form,
    list_templates_service,
    move_category,
    process_regisfacial_answer,
    remove_category_approver,
    remove_moderator_from_form,
    remove_question_from_form,
    save_form_approvals,
    search_forms_by_user,
    send_rejection_email_to_all,
    sync_form_approvals_from_category,
    toggle_form_status,
    update_category_approver,
    update_form_category_1,
    update_form_design_service,
    update_notification_status,
    update_response_approval_status,
    update_template_service,
    update_form_movimiento,
)
from app.schemas import AlertMessageRequest, AnswerEditorsConfigOut, AnswerEditorsConfigUpdate, AnswerEditorUserOut, CategoryApprovalBulkSave, CategoryApprovalCreate, CategoryApprovalResponse, CategoryApprovalUpdate, FormAnswerCreate, FormBaseUser, FormCategoryCreate, FormCategoryMove, FormCategoryResponse, FormCategoryTreeResponse, FormCategoryUpdate, FormCategoryWithFormsResponse, FormCloseConfigCreate, FormCloseConfigOut, FormCreate, FormDesignUpdate, FormDraftUpdate, FormMovimientoBase, FormMovimientoResponse, FormResponse, FormResponseBitacora, FormScheduleCreate, FormScheduleOut, FormStatusUpdate, FormTemplateCreate, FormTemplateDetail, FormTemplateResponse, FormTemplateUpdate, NotificationCreate, NotificationsByFormResponse_schema, QuestionAdd, FormBase, QuestionIdsRequest, RelatedAnswerRequest, SendResponseEmailRequest, UpdateFormBasicInfo, UpdateFormCategory, UpdateNotifyOnSchema, UpdateResponseApprovalRequest
from app.core.security import get_current_user, require_roles
from app.core import cache_listas
from app.core.uploads import UPLOAD_HEAD, detect_upload_type, save_upload_limited
from app.core import field_access, response_scope
from io import BytesIO
import pandas as pd
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse

router = APIRouter()

# Registrar endpoint de audit trail (archivo separado para evitar conflictos con endpoints duplicados)
from app.api.endpoints._audit_trail_endpoint import register_audit_trail_route
register_audit_trail_route(router)

# Registrar endpoint de exportar respuestas como plantilla reimportable
from app.api.endpoints._export_template_endpoint import register_export_template_route
register_export_template_route(router)
from app.api.endpoints._import_template_endpoint import register_import_template_route
register_import_template_route(router)

# Versiones de un formato publicado: archivar la vigente al aprobar, consultar obsoletas
from app.api.endpoints._form_versions_endpoint import (
    register_form_versions_routes, archivar_version, aplicar_borrador, copiar_configuracion,
)
register_form_versions_routes(router)

MAX_APPROVALS_PER_FORM = 15


# ═══════════════════════════════════════════════════════════════════════════════
# 🔒 HELPER: Control de acceso a formularios (IDOR — S1-6)
# ───────────────────────────────────────────────────────────────────────────────
# Determina si `user` tiene permiso para VER el formulario `form`.
# Reglas:
#   - admin/creator → acceso total
#   - dueño (form.user_id == user.id) → acceso
#   - moderador asignado al formulario (FormModerators) → acceso
#   - aprobador activo del formulario (FormApproval) → acceso
#   - respondiente (tiene al menos una Response en ese form) → acceso
# Cualquier otro usuario autenticado recibe 403.
# ═══════════════════════════════════════════════════════════════════════════════
def user_has_access_to_form(db: Session, user: User, form: Form) -> bool:
    """Devuelve True si `user` tiene permiso para ver `form`, False en caso contrario."""
    if user is None or form is None:
        return False

    # admin / creator ven todo
    try:
        if user.user_type and user.user_type.name in (UserType.admin.name, UserType.creator.name):
            return True
    except Exception:
        pass

    # Dueño del formulario
    if form.user_id == user.id:
        return True

    # Moderador asignado
    is_moderator = db.query(FormModerators).filter(
        FormModerators.form_id == form.id,
        FormModerators.user_id == user.id,
    ).first()
    if is_moderator:
        return True

    # Aprobador activo
    is_approver = db.query(FormApproval).filter(
        FormApproval.form_id == form.id,
        FormApproval.user_id == user.id,
        FormApproval.is_active == True,
    ).first()
    if is_approver:
        return True

    # Respondiente — tiene al menos una Response en este formulario
    has_responded = db.query(Response).filter(
        Response.form_id == form.id,
        Response.user_id == user.id,
    ).first()
    if has_responded:
        return True

    # Miembro de un Profile activo que tiene este formato asignado directamente
    in_profile = (
        db.query(ProfileForm.id)
        .join(Profile, Profile.id == ProfileForm.profile_id)
        .join(ProfileUser, ProfileUser.profile_id == Profile.id)
        .filter(
            ProfileForm.form_id == form.id,
            ProfileUser.user_id == user.id,
            Profile.is_active == True,
        )
        .first()
    )
    if in_profile:
        return True

    # Miembro de un Profile activo cuya categoria coincide con la del formato
    if form.id_category is not None:
        in_profile_category = (
            db.query(ProfileCategory.id)
            .join(Profile, Profile.id == ProfileCategory.profile_id)
            .join(ProfileUser, ProfileUser.profile_id == Profile.id)
            .filter(
                ProfileCategory.category_id == form.id_category,
                ProfileUser.user_id == user.id,
                Profile.is_active == True,
            )
            .first()
        )
        if in_profile_category:
            return True

    return False


def ensure_access_to_form(db: Session, user: User, form: Form) -> None:
    """Lanza 403 si el usuario no tiene acceso al formulario. 404 si no existe."""
    if form is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Form not found")
    if not user_has_access_to_form(db, user, form):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="No tienes acceso a este formulario",
        )


@router.post("/", response_model=FormResponse, status_code=status.HTTP_201_CREATED)
def create_form_endpoint(
    form: FormBaseUser,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Crear un nuevo formulario.

    Este endpoint permite a los usuarios con el rol de `creator` o `admin` crear
    un nuevo formulario. Los usuarios que no tengan estos permisos recibirán
    un error HTTP 403 (Prohibido).

    Args:
        form (FormBaseUser): Los datos del formulario que se va a crear.
        db (Session): Sesión de base de datos proporcionada por la dependencia.
        current_user (User): Usuario autenticado extraído del token JWT.

    Returns:
        FormResponse: Objeto con la información del formulario creado.

    Raises:
        HTTPException: Si el usuario no tiene permisos adecuados para crear formularios.
    """
    if current_user.user_type.name not in [UserType.creator.name, UserType.admin.name]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User does not have permission to create forms"
        )

    creado = create_form(db=db, form=form, user_id=current_user.id)
    # Los listados de formatos en caché cambiaron.
    cache_listas.invalidar()
    return creado


# ── F2 (SM-F2-02): creación ATÓMICA de formato ──────────────────────────────
from pydantic import BaseModel as _BaseModel, Field as _Field
from app.crud import create_form_atomic as _create_form_atomic


class AtomicFormField(_BaseModel):
    label: str
    question_type: str = "text"
    required: bool = True
    options: Optional[List[str]] = None
    description: Optional[str] = None


class AtomicFormElement(_BaseModel):
    """Grupo del diseño: 'field' (campo suelto), 'row' (fila horizontal),
    'repeater' (repetidor) o 'conditional' (campos que se muestran según el valor
    de otro campo). Sus 'fields' generan las preguntas."""
    kind: str = "field"  # field | row | repeater | conditional
    title: Optional[str] = None          # label del repeater / título de la fila
    min_items: Optional[int] = None      # repeater
    max_items: Optional[int] = None      # repeater
    source_label: Optional[str] = None   # conditional: label del campo fuente (controlador)
    expected_value: Optional[str] = None # conditional: valor que activa los campos
    operator: Optional[str] = None       # conditional: operador (default ==)
    fields: List[AtomicFormField] = _Field(default_factory=list)


class AtomicFormCreate(_BaseModel):
    title: str
    description: Optional[str] = None
    format_type: str = "abierto"
    id_category: Optional[int] = None
    assign_user: List[int] = _Field(default_factory=list)
    fields: List[AtomicFormField] = _Field(default_factory=list)   # camino simple (1 por línea)
    elements: Optional[List[AtomicFormElement]] = None             # estructura: filas/repetidores
    activate: bool = True  # False => borrador (deshabilitado pero con preguntas vinculadas)
    reuse_existing: bool = False  # True => reutiliza preguntas del pool (texto norm.+tipo) en vez de duplicar


@router.post("/create-atomic")
def create_form_atomic_endpoint(
    payload: AtomicFormCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """F2 (SM-F2-02): crea un formato COMPLETO en UNA transacción —
    form (deshabilitado) -> questions -> options -> form_questions ->
    form_design -> habilitar AL FINAL. Cualquier fallo => ROLLBACK total
    (mata el 'formato fantasma'). Devuelve respuesta rica con conteos
    calculados DENTRO de la tx. Si falla, error ESTRUCTURADO con HTTP 422
    (EMPTY_SECTIONS, INSUFFICIENT_FIELDS, SLUG_COLLISION, LINK_FAILED,
    TX_ROLLED_BACK)."""
    if current_user.user_type.name not in [UserType.creator.name, UserType.admin.name]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User does not have permission to create forms",
        )
    data = payload.dict()
    if not data.get("assign_user"):
        data["assign_user"] = [current_user.id]
    result = _create_form_atomic(db=db, payload=data, user_id=current_user.id)
    if result.get("status") != "ok":
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=result.get("error"),
        )
    return result


class FieldConditionsBody(_BaseModel):
    source_label: str                       # label del campo controlador
    expected_value: str                     # valor que activa los condicionales
    conditional_labels: List[str] = _Field(default_factory=list)  # campos a mostrar
    operator: str = "=="


@router.post("/{form_id}/field-conditions")
def add_field_conditions_endpoint(
    form_id: int,
    body: FieldConditionsBody,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """F2 (layout condicional): agrega condiciones de visibilidad a un form
    EXISTENTE por LABEL. Cada campo de conditional_labels se muestra solo si la
    respuesta de source_label cumple operator/expected_value. Idempotente."""
    if current_user.user_type.name not in [UserType.creator.name, UserType.admin.name]:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail="User does not have permission to edit forms")
    from app.crud import add_field_conditions as _afc
    result = _afc(db=db, form_id=form_id, source_label=body.source_label,
                  expected_value=body.expected_value,
                  conditional_labels=body.conditional_labels, operator=body.operator)
    if result.get("status") != "ok":
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                            detail=result.get("error"))
    return result


@router.get("/category-approvals", summary="Todas las categorías con sus aprobadores")
def list_all_categories_with_approvers(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Devuelve todas las categorías con sus aprobadores asignados."""
    return get_all_categories_with_approvers(db)


@router.put("/category-approvals/approver/{approval_id}", response_model=CategoryApprovalResponse)
def update_approver(
    approval_id: int,
    payload: CategoryApprovalUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles([UserType.admin, UserType.creator]))
):
    """Actualiza un aprobador (secuencia, obligatoriedad, plazo)."""
    return update_category_approver(db, approval_id, payload)


@router.delete("/category-approvals/approver/{approval_id}", status_code=200)
def delete_approver(
    approval_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles([UserType.admin, UserType.creator]))
):
    """Elimina un aprobador de una categoría."""
    remove_category_approver(db, approval_id)
    return {"message": "Aprobador eliminado correctamente"}


# ⚠️ RUTAS DINÁMICAS DESPUÉS

@router.get("/category-approvals/{category_id}", response_model=List[CategoryApprovalResponse])
def get_approvers_by_category(
    category_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Obtiene los aprobadores activos de una categoría específica."""
    return get_category_approvals(db, category_id)

@router.get("/categories/{category_id}/has-approvers")
def check_category_approvers(
    category_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Verifica si una categoría tiene aprobadores definidos."""
    approvers = db.query(CategoryApproval).options(
        joinedload(CategoryApproval.user)
    ).filter(
        CategoryApproval.category_id == category_id,
        CategoryApproval.is_active == True
    ).order_by(CategoryApproval.sequence_number).all()

    return {
        "has_approvers": len(approvers) > 0,
        "count": len(approvers),
        "approvers": [
            {
                "user_id": a.user_id,
                "user_name": a.user.name if a.user else f"Usuario #{a.user_id}",
                "sequence_number": a.sequence_number,
                "is_mandatory": a.is_mandatory,
            }
            for a in approvers
        ]
    }

@router.post("/category-approvals/{category_id}", response_model=CategoryApprovalResponse, status_code=201)
def add_approver_to_category(
    category_id: int,
    payload: CategoryApprovalCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles([UserType.admin, UserType.creator]))
):
    """Agrega un aprobador a una categoría."""
    return add_category_approver(db, category_id, payload)


@router.put("/category-approvals/{category_id}/bulk", response_model=List[CategoryApprovalResponse])
def bulk_save_approvers(
    category_id: int,
    payload: CategoryApprovalBulkSave,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles([UserType.admin, UserType.creator]))
):
    """Guarda toda la lista de aprobadores de una categoría (reemplaza existentes)."""
    return bulk_save_category_approvers(
        db, category_id, payload.approvers, approval_mode=payload.approval_mode
    )


@router.post("/form-templates", response_model=FormTemplateResponse, status_code=201)
def create_template(
    payload: FormTemplateCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Crea una nueva plantilla de formulario."""
    return create_template_service(db, current_user.id, payload)


@router.get("/form-templates", response_model=List[FormTemplateResponse])
def list_templates(
    id_category: Optional[int] = Query(None, description="Filtrar por ID de categoría"),
    search: Optional[str] = Query(None, description="Buscar por nombre o descripción"),
    scope: Optional[str] = Query(None, description="Filtrar por alcance: private, company, public"),
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=100),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Lista plantillas accesibles para el usuario actual."""
    return list_templates_service(db, current_user.id, id_category, search, scope, skip, limit)


@router.get("/form-templates/{template_id}", response_model=FormTemplateDetail)
def get_template(
    template_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Obtiene el detalle completo de una plantilla incluyendo su diseño."""
    return get_template_detail_service(db, template_id, current_user.id)


@router.post("/form-templates/{template_id}/apply")
def apply_template(
    template_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Aplica una plantilla: devuelve diseño con UUIDs frescos."""
    design = apply_template_service(db, template_id, current_user.id)
    return {"template_design": design}


@router.put("/form-templates/{template_id}", response_model=FormTemplateResponse)
def update_template(
    template_id: int,
    payload: FormTemplateUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Actualiza metadatos o diseño de una plantilla propia."""
    return update_template_service(db, template_id, current_user.id, payload)


@router.delete("/form-templates/{template_id}", status_code=200)
def delete_template(
    template_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Elimina (soft-delete) una plantilla propia."""
    delete_template_service(db, template_id, current_user.id)
    return {"message": "Template deleted successfully"}


@router.post("/{form_id}/questions", response_model=FormResponse)
def add_questions_to_form_endpoint(
    form_id: int,
    questions: QuestionAdd,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Agrega preguntas a un formulario existente.

    Este endpoint permite agregar una o más preguntas a un formulario específico.
    Solo los usuarios con rol `creator` o `admin` tienen permiso para realizar esta acción.

    Args:
        form_id (int): ID del formulario al cual se desean agregar las preguntas.
        questions (QuestionAdd): Objeto que contiene una lista de IDs de preguntas a agregar.
        db (Session): Sesión activa de la base de datos, inyectada por dependencia.
        current_user (User): Usuario autenticado actual, obtenido desde el token JWT.

    Returns:
        FormResponse: Objeto que representa el formulario actualizado con las nuevas preguntas.

    Raises:
        HTTPException: Error 403 si el usuario no tiene permisos suficientes para modificar el formulario.
    """
    if current_user.user_type.name not in [UserType.creator.name, UserType.admin.name]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User does not have permission to create forms"
        )
    return add_questions_to_form(db, form_id, questions.question_ids)

@router.get("/all")
def get_all_forms_endpoint(
    detalle: bool = Query(False, description="true = respuesta completa de antes (preguntas, diseño y respuestas de cada formato)"),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Obtener todos los formularios del usuario autenticado.

    Este endpoint recupera la información completa de todos los formularios 
    asociados al usuario autenticado, incluyendo preguntas, opciones y respuestas.

    Args:
        db (Session): Sesión activa de la base de datos, inyectada como dependencia.
        current_user (User): Usuario autenticado, obtenido desde el token JWT.

    Returns:
        list: Lista de objetos con los datos de todos los formularios del usuario.
    """
    # Auditoría 20-nov #13: la versión completa arma, por cada formato, su
    # diseño, sus preguntas con opciones y las respuestas del usuario (10 s y
    # 4 MB con SFI). Ningún listado de la web la usa y sus clientes (ArIA)
    # solo leen id y título, así que por defecto va la versión liviana, en una
    # sola consulta. `?detalle=true` conserva la respuesta de siempre.
    if not detalle:
        filas = (
            db.query(Form.id, Form.description, Form.created_at, Form.user_id,
                     Form.title, Form.format_type)
            .filter(Form.user_id == current_user.id)
            .order_by(Form.id)
            .all()
        )
        return [
            {
                "id": f.id,
                "description": f.description,
                "created_at": f.created_at.isoformat() if f.created_at else None,
                "user_id": f.user_id,
                "title": f.title,
                "format_type": f.format_type.name if f.format_type else None,
            }
            for f in filas
        ]

    # Obtener todos los form_ids del usuario
    user_forms = db.query(Form.id).filter(Form.user_id == current_user.id).all()
    
    if not user_forms:
        return []
    
    # Obtener los detalles completos de cada formulario
    forms_data = []
    for form_tuple in user_forms:
        form_id = form_tuple[0]
        form_detail = get_form(db, form_id, current_user.id)
        if form_detail:
            forms_data.append(form_detail)
    
    return forms_data

@router.get("/list")
def get_forms_list(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Obtener solo id y título de los formatos del usuario autenticado.
    """
    
    forms = (
        db.query(Form.id, Form.title)
        .order_by(Form.created_at.desc())
        .all()
    )

    return [
        {
            "id": form.id,
            "title": form.title
        }
        for form in forms
    ]


# ═══════════════════════════════════════════════════════════════════════════════
# MAPA DE DEPENDENCIAS ENTRE FORMATOS
# Debe estar ANTES de /{form_id} para que FastAPI no capture "dependency-map"
# como un form_id.
# ═══════════════════════════════════════════════════════════════════════════════


@router.get("/dependency-map/full")
def get_dependency_map_full(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles([UserType.admin, UserType.creator])),
):
    """
    Extractor completo — guía v3.

    Devuelve la estructura enriquecida con campos por formato, fuente de
    cada arista, y estadísticas. Para el mapa v2 y la mesa de creación.
    """
    from app.services.relation_extractor import extract_relations
    result = extract_relations(db)

    # Procesos (activos) de cada formato, para filtrar las relaciones del mapa
    # por proceso. Un formato está en un proceso si tiene vínculo o asignación.
    filas = (
        db.query(GenericActivity.id, GenericActivity.name, GenericActivity.category_id)
        .filter(GenericActivity.is_active.is_(True))
        .all()
    )
    procesos = {pid: nombre for pid, nombre, _ in filas}
    por_formato: dict = {}
    for modelo in (GenericActivityFormLink, GenericActivityForm):
        for fid, aid in db.query(modelo.form_id, modelo.activity_id).filter(
            modelo.activity_id.in_(procesos.keys())
        ).all():
            por_formato.setdefault(fid, set()).add(aid)
    for n in result["nodes"]:
        n["process_ids"] = sorted(por_formato.get(n["id"], ()))
    result["processes"] = procesos
    # Carpeta donde vive cada proceso: el listado del mapa lo pinta dentro de ella.
    result["process_categories"] = {pid: cid for pid, _, cid in filas}
    return result


@router.get("/dependency-map/form/{form_id}")
def get_single_form_map(
    form_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Mini-mapa de un solo formato: de quién depende y a quién alimenta.
    Con los campos que viajan en cada relación.
    """
    from app.services.relation_extractor import extract_relations

    result = extract_relations(db)
    form_map = {n["id"]: n for n in result["nodes"]}
    target = form_map.get(form_id)
    if not target:
        raise HTTPException(status_code=404, detail="Formato no encontrado")

    edges_in = [e for e in result["edges"] if e["a"] == form_id]
    edges_out = [e for e in result["edges"] if e["de"] == form_id]

    depends_on = []
    for did in sorted(set(e["de"] for e in edges_in)):
        node = form_map.get(did)
        if not node:
            continue
        campos = list(set(c for e in edges_in if e["de"] == did for c in e["campos"]))
        depends_on.append({**node, "campos": campos, "relation_class": next((e["clase"] for e in edges_in if e["de"] == did), "dato")})

    feeds = []
    for fid in sorted(set(e["a"] for e in edges_out)):
        node = form_map.get(fid)
        if not node:
            continue
        campos = list(set(c for e in edges_out if e["a"] == fid for c in e["campos"]))
        feeds.append({**node, "campos": campos, "relation_class": next((e["clase"] for e in edges_out if e["a"] == fid), "dato")})

    return {
        "form": target,
        "depends_on": depends_on,
        "feeds": feeds,
        "fields": result["fields"].get(form_id, []),
        "alerts": [
            {"type": "dead", "message": f"Lee de #{d['id']} «{d['title']}» que está desactivado.", "form_id": d["id"]}
            for d in depends_on if not d.get("is_enabled", True)
        ],
    }


@router.post("/submit-for-approval/{form_id}")
def submit_for_approval(
    form_id: int,
    comment: str = FastAPIForm(default=""),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles([UserType.admin, UserType.creator])),
):
    """
    Envía un borrador a aprobación del admin — Guía v3 §5.5.

    El creador lo edita las veces que quiera mientras está en 'borrador'.
    Cuando está listo, lo envía. El admin lo ve en la cola de pendientes.
    Si el admin lo rechaza, vuelve a 'borrador' y el creador lo reenvía
    cuando lo corrija: ese reenvío deja la nota «[ENVIADO] …» para que deje
    de figurar como rechazado (ver _estado_revision).
    """
    from app.models import FormStatus, FormApprovalNote

    form = db.query(Form).filter(Form.id == form_id).first()
    if not form:
        raise HTTPException(status_code=404, detail="Formato no encontrado")
    if form.form_status == FormStatus.enviado:
        # Ya estaba en la bandeja del admin: los cambios nuevos se sumaron al
        # mismo borrador, no hay nada más que hacer.
        return {"message": f"Formato #{form_id} ya está enviado a aprobación", "form_id": form_id, "form_status": "enviado"}
    if form.form_status != FormStatus.borrador:
        raise HTTPException(
            status_code=400,
            detail=f"Solo se pueden enviar borradores. Este formato está en estado '{form.form_status.value}'.",
        )

    es_admin = current_user.user_type.name == UserType.admin.name
    if form.user_id != current_user.id and not es_admin:
        raise HTTPException(status_code=403, detail="Solo el autor o el admin pueden enviar este formato a aprobación")

    from datetime import datetime, timezone
    form.form_status = FormStatus.enviado
    form.sent_at = datetime.now(timezone.utc)
    if comment.strip() or _estado_revision(db, [form_id])[form_id]["review_status"] == "rechazado":
        texto = f"{_MARCA_ENVIO} " + (comment.strip() or "El autor corrigió el borrador y lo envía a revisión.")
        db.add(FormApprovalNote(form_id=form_id, user_id=current_user.id, note_text=texto))
    db.commit()

    return {
        "message": f"Formato #{form_id} enviado a aprobación",
        "form_id": form_id,
        "form_status": "enviado",
    }


@router.post("/publish/{form_id}")
def publish_form(
    form_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles([UserType.admin])),
    background_tasks: BackgroundTasks = BackgroundTasks(),
):
    """
    Publica un formato borrador — Guía v3 §5.2.

    Solo admin puede aprobar/publicar. El formato pasa de borrador a publicado,
    se habilita, y queda disponible para diligenciar.
    """
    from app.models import FormStatus
    from sqlalchemy import func

    form = db.query(Form).filter(Form.id == form_id).first()
    if not form:
        raise HTTPException(status_code=404, detail="Formato no encontrado")
    if form.form_status not in (FormStatus.borrador, FormStatus.enviado):
        raise HTTPException(status_code=400, detail=f"El formato está en estado '{form.form_status.value}', no se puede publicar")

    from app.models import DraftClass

    # ── Si es versión nueva: la vigente queda OBSOLETA y toma lo del borrador ──
    original = None
    if form.draft_class == DraftClass.version and form.lineage_id:
        original = (
            db.query(Form)
            .filter(
                Form.id == form.lineage_id,
                Form.form_status == FormStatus.publicado,
            )
            .first()
        ) or (
            db.query(Form)
            .filter(
                Form.lineage_id == form.lineage_id,
                Form.form_status == FormStatus.publicado,
                Form.id != form_id,
            )
            .first()
        )

    if original:
        draft = form  # renombrar para claridad

        # 1. Congelar cómo está hoy: queda como versión obsoleta, consultable
        #    con sus respuestas pero ya no se diligencia.
        archivar_version(db, original, current_user.id, draft.version)

        # 2. El vigente (mismo id: nada de lo que lo nombra se rompe) toma
        #    diseño, campos, participantes, cierre, fórmulas...
        aplicar_borrador(db, draft, original, current_user.id)

        # 3. Borrar el borrador temporal. Limpiar auto-referencias primero.
        draft.lineage_id = None
        draft.replaced_by_id = None
        db.flush()
        from app.crud import delete_form
        delete_form(db, draft.id)
        db.commit()
        invalidate_form_cache(original.id)

        return_form_id = original.id
        msg = f"Versión {original.version} aplicada al formato #{original.id}"
    else:
        # Formato nuevo (sin original): publicar normalmente
        form.form_status = FormStatus.publicado
        form.is_enabled = True
        form.published_by = current_user.id
        form.published_at = func.now()
        form.valid_from = func.now()
        form.draft_class = None
        db.commit()
        return_form_id = form_id
        msg = f"Formato #{form_id} publicado correctamente"

    # Avisar al creador por correo (en segundo plano, nunca bloquea)
    try:
        from app.core.aviso_formato import avisar_formato_aprobado
        published_form = db.query(Form).filter(Form.id == return_form_id).first()
        creator = db.query(User).filter(User.id == (published_form.user_id if published_form else form.user_id)).first()
        if creator and creator.email:
            background_tasks.add_task(
                avisar_formato_aprobado,
                nombre_creador=creator.name or "",
                correo_creador=creator.email,
                titulo_formato=published_form.title if published_form else form.title,
                form_id=return_form_id,
                aprobado_por=current_user.name or "Admin",
                categoria=published_form.category.name if published_form and published_form.category else None,
            )
    except Exception:
        pass  # Avisar nunca impide publicar

    return {
        "message": msg,
        "form_id": return_form_id,
        "form_status": "publicado",
    }


@router.post("/reject/{form_id}")
def reject_form(
    form_id: int,
    reason: str = FastAPIForm(default=""),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles([UserType.admin])),
    background_tasks: BackgroundTasks = BackgroundTasks(),
):
    """
    Rechaza un borrador — Guía v3 §5.5.

    No elimina el formato: registra la observación de rechazo y avisa
    al creador por correo. El creador decide si lo corrige o lo descarta.
    """
    from app.models import FormStatus, FormApprovalNote

    form = db.query(Form).filter(Form.id == form_id).first()
    if not form:
        raise HTTPException(status_code=404, detail="Formato no encontrado")
    if form.form_status not in (FormStatus.borrador, FormStatus.enviado):
        raise HTTPException(status_code=400, detail="Solo se pueden rechazar borradores o formatos enviados a aprobación")

    # Registrar observación de rechazo
    motivo = reason.strip() or "Sin motivo especificado"
    note = FormApprovalNote(
        form_id=form_id,
        user_id=current_user.id,
        note_text=f"[RECHAZADO] {motivo}",
    )
    db.add(note)

    # Devolver a borrador para que el creador lo corrija
    form.form_status = FormStatus.borrador
    db.commit()

    # Avisar al creador por correo
    try:
        from app.core.aviso_formato import avisar_formato_rechazado
        creator = db.query(User).filter(User.id == form.user_id).first()
        if creator and creator.email:
            background_tasks.add_task(
                avisar_formato_rechazado,
                nombre_creador=creator.name or "",
                correo_creador=creator.email,
                titulo_formato=form.title,
                form_id=form_id,
                rechazado_por=current_user.name or "Admin",
                motivo=motivo,
                categoria=form.category.name if form.category else None,
            )
    except Exception:
        pass

    return {
        "message": f"Formato #{form_id} rechazado. Se notificó al autor.",
        "form_id": form_id,
    }


# ── Estado de revisión de un borrador ────────────────────────────────────────
# Sin columna propia: se deduce de la última nota de aprobación que marca un
# paso de la revisión. «[RECHAZADO] …» la deja POST /forms/reject (el borrador
# vuelve al autor) y «[ENVIADO] …» POST /forms/submit-for-approval (el autor lo
# corrigió y lo reenvía). Sin ninguna de las dos, el borrador nunca se revisó.
_MARCA_RECHAZO = "[RECHAZADO]"
_MARCA_ENVIO = "[ENVIADO]"


def _estado_revision(db: Session, form_ids: list) -> dict:
    """form_id → {review_status, rejection_reason, rejected_at, rejected_by, resubmitted_at}.

    review_status: 'sin_revisar' | 'rechazado' | 'reenviado'.
    """
    from app.models import FormApprovalNote
    from sqlalchemy import or_

    estado = {fid: {"review_status": "sin_revisar", "rejection_reason": None,
                    "rejected_at": None, "rejected_by": None, "resubmitted_at": None}
              for fid in form_ids}
    if not form_ids:
        return estado
    notas = (
        db.query(FormApprovalNote)
        .options(joinedload(FormApprovalNote.user))
        .filter(
            FormApprovalNote.form_id.in_(form_ids),
            or_(FormApprovalNote.note_text.like(f"{_MARCA_RECHAZO}%"),
                FormApprovalNote.note_text.like(f"{_MARCA_ENVIO}%")),
        )
        .order_by(FormApprovalNote.created_at.asc(), FormApprovalNote.id.asc())
        .all()
    )
    for n in notas:  # en orden: la última marca de cada borrador manda
        e = estado[n.form_id]
        if n.note_text.startswith(_MARCA_RECHAZO):
            e["review_status"] = "rechazado"
            e["rejection_reason"] = n.note_text[len(_MARCA_RECHAZO):].strip() or None
            e["rejected_at"] = n.created_at.isoformat() if n.created_at else None
            e["rejected_by"] = n.user.name if n.user else None
            e["resubmitted_at"] = None
        else:
            e["review_status"] = "reenviado"
            e["resubmitted_at"] = n.created_at.isoformat() if n.created_at else None
    return estado


@router.get("/pending-approval")
def get_pending_approval(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles([UserType.admin])),
):
    """
    Lista formatos enviados a aprobación — Guía v3 §5.5.
    Solo muestra los que el creador envió (estado 'enviado'), no los que
    todavía están en construcción ('borrador').
    """
    from app.models import FormStatus
    from datetime import datetime, timezone

    drafts = (
        db.query(Form)
        .filter(Form.form_status == FormStatus.enviado)
        .order_by(Form.created_at.desc())
        .all()
    )

    now = datetime.now(timezone.utc)
    revision = _estado_revision(db, [f.id for f in drafts])
    result = []
    for f in drafts:
        q_count = db.query(FormQuestion).filter(FormQuestion.form_id == f.id).count()
        desde = f.sent_at or f.created_at
        age = (now - desde).days if desde else 0

        # Si es versión, encontrar el formato publicado anterior
        prev_id = None
        if f.draft_class and f.draft_class.value == 'version' and f.lineage_id:
            from sqlalchemy import or_ as _or
            prev = (
                db.query(Form.id)
                .filter(_or(Form.id == f.lineage_id, Form.lineage_id == f.lineage_id),
                        Form.id != f.id, Form.form_status == FormStatus.publicado)
                .order_by((Form.id == f.lineage_id).desc())
                .first()
            )
            if prev:
                prev_id = prev[0]

        result.append({
            "id": f.id,
            "title": f.title,
            "description": f.description,
            "format_type": f.format_type.value if f.format_type else "abierto",
            "user_id": f.user_id,
            "user_name": f.user.name if f.user else None,
            "created_at": f.created_at.isoformat() if f.created_at else None,
            "category_name": f.category.name if f.category else None,
            "draft_class": f.draft_class.value if f.draft_class else "nuevo",
            "version": f.version or 1,
            "lineage_id": f.lineage_id,
            "age_days": age,
            "question_count": q_count,
            "has_design": _tiene_estructura(f),
            "previous_version_id": prev_id,
            "responsible_name": f.responsible.name if f.responsible_id and hasattr(f, 'responsible') and f.responsible else None,
            **revision[f.id],
        })

    return result


@router.post("/release/{form_id}")
def release_format(
    form_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles([UserType.admin, UserType.creator])),
):
    """
    Liberación documental de formato nuevo — Guía v3 §5.2.

    Solo para draft_class=nuevo. El responsable de la carpeta (o admin si no hay)
    libera con un clic. No es una revisión y no puede objetar.
    """
    from app.models import FormStatus, DraftClass
    from sqlalchemy import func as sqlfunc
    import hashlib, json

    form = db.query(Form).filter(Form.id == form_id).first()
    if not form:
        raise HTTPException(status_code=404, detail="Formato no encontrado")
    if form.form_status != FormStatus.borrador:
        raise HTTPException(status_code=400, detail="Solo se pueden liberar borradores")
    if form.draft_class and form.draft_class != DraftClass.nuevo:
        raise HTTPException(status_code=400, detail="Solo formatos nuevos pueden ser liberados. Las versiones requieren aprobación del admin.")

    # Determinar quién puede liberar: responsable de la categoría o admin
    es_admin = current_user.user_type.name == UserType.admin.name
    puede_liberar = es_admin

    if form.id_category and not puede_liberar:
        cat_approver = (
            db.query(CategoryApproval)
            .filter(
                CategoryApproval.category_id == form.id_category,
                CategoryApproval.is_active == True,
            )
            .order_by(CategoryApproval.sequence_number)
            .first()
        )
        if cat_approver and cat_approver.user_id == current_user.id:
            puede_liberar = True

    # El autor también puede liberar si no hay responsable de carpeta
    if form.user_id == current_user.id:
        if not form.id_category:
            puede_liberar = True
        else:
            cat_approver = (
                db.query(CategoryApproval)
                .filter(CategoryApproval.category_id == form.id_category, CategoryApproval.is_active == True)
                .first()
            )
            if not cat_approver:
                puede_liberar = True

    if not puede_liberar:
        raise HTTPException(status_code=403, detail="No tiene autoridad para liberar este formato. Solo el responsable de la carpeta o el admin pueden hacerlo.")

    # Generar hash del contenido para auditoría
    design_str = json.dumps(form.form_design or {}, sort_keys=True, default=str)
    content_hash = hashlib.sha256(design_str.encode()).hexdigest()[:16]

    # Publicar
    form.form_status = FormStatus.publicado
    form.is_enabled = True
    form.published_by = current_user.id
    form.published_at = sqlfunc.now()
    form.valid_from = sqlfunc.now()
    form.draft_class = None
    form.change_note = f"Liberado por {current_user.name} [hash:{content_hash}]"
    db.commit()

    return {
        "message": f"Formato #{form_id} liberado y publicado",
        "form_id": form_id,
        "form_status": "publicado",
        "released_by": current_user.name,
        "content_hash": content_hash,
    }


@router.post("/approval-notes/{form_id}")
def add_approval_note(
    form_id: int,
    note_text: str = FastAPIForm(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles([UserType.admin])),
):
    """
    Agregar observación a un borrador — Guía v3 §5.5.
    Solo-adición: no se editan ni borran.
    """
    from app.models import FormApprovalNote

    form = db.query(Form).filter(Form.id == form_id).first()
    if not form:
        raise HTTPException(status_code=404, detail="Formato no encontrado")

    note = FormApprovalNote(
        form_id=form_id,
        user_id=current_user.id,
        note_text=note_text.strip(),
    )
    db.add(note)
    db.commit()
    db.refresh(note)

    return {
        "id": note.id,
        "form_id": form_id,
        "user_name": current_user.name,
        "note_text": note.note_text,
        "created_at": note.created_at.isoformat() if note.created_at else None,
    }


@router.get("/approval-notes/{form_id}")
def get_approval_notes(
    form_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles([UserType.admin, UserType.creator])),
):
    """
    Listar observaciones de un borrador — Guía v3 §5.5.
    """
    from app.models import FormApprovalNote

    notes = (
        db.query(FormApprovalNote)
        .filter(FormApprovalNote.form_id == form_id)
        .order_by(FormApprovalNote.created_at.asc())
        .all()
    )

    return [
        {
            "id": n.id,
            "user_name": n.user.name if n.user else None,
            "note_text": n.note_text,
            "created_at": n.created_at.isoformat() if n.created_at else None,
        }
        for n in notes
    ]


@router.get("/approval-history")
def get_approval_history(
    days: int = Query(default=90, ge=1, le=365),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles([UserType.admin])),
):
    """
    Historial de formatos aprobados/publicados — Guía v3 §5.5.
    """
    from app.models import FormStatus
    from datetime import datetime, timezone, timedelta

    since = datetime.now(timezone.utc) - timedelta(days=days)
    published = (
        db.query(Form)
        .filter(Form.form_status.in_([FormStatus.publicado, FormStatus.obsoleto]))
        .filter(Form.published_at != None)
        .filter(Form.published_at >= since)
        .order_by(Form.published_at.desc())
        .limit(200)
        .all()
    )

    return [
        {
            "id": f.id,
            "title": f.title,
            "version": f.version or 1,
            "form_status": f.form_status.value if f.form_status else None,
            "published_at": f.published_at.isoformat() if f.published_at else None,
            "published_by_name": f.published_by_user.name if f.published_by and hasattr(f, 'published_by_user') and f.published_by_user else None,
            "change_note": f.change_note,
            "user_name": f.user.name if f.user else None,
            "category_name": f.category.name if f.category else None,
            "lineage_id": f.lineage_id,
        }
        for f in published
    ]


@router.get("/my-drafts")
def get_my_drafts(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles([UserType.admin, UserType.creator])),
):
    """
    Lista los borradores del usuario actual — Guía v3 §5.1.

    Incluye los ya ENVIADOS que el administrador aún no revisa (también los
    cambios a un formato publicado): siguen siendo borradores hasta que él
    los apruebe o los rechace. Esos salen con review_status 'reenviado'
    (en revisión).
    """
    from app.models import FormStatus
    from datetime import datetime, timezone

    drafts = (
        db.query(Form)
        .filter(Form.form_status.in_([FormStatus.borrador, FormStatus.enviado]), Form.user_id == current_user.id)
        .order_by(Form.created_at.desc())
        .all()
    )

    now = datetime.now(timezone.utc)
    revision = _estado_revision(db, [f.id for f in drafts])
    result = []
    for f in drafts:
        q_count = db.query(FormQuestion).filter(FormQuestion.form_id == f.id).count()
        desde = f.sent_at or f.created_at
        age = (now - desde).days if desde else 0
        estado = dict(revision[f.id])
        if f.form_status == FormStatus.enviado:
            estado["review_status"] = "reenviado"  # en la bandeja del admin
        result.append({
            "id": f.id,
            "title": f.title,
            "description": f.description,
            "format_type": f.format_type.value if f.format_type else "abierto",
            "form_status": f.form_status.value,
            # Cambios a un formato publicado: cuál (el linaje conserva su id).
            "replaces_id": f.lineage_id if f.draft_class and f.draft_class.value == "version" else None,
            "draft_class": f.draft_class.value if f.draft_class else "nuevo",
            "version": f.version or 1,
            "created_at": f.created_at.isoformat() if f.created_at else None,
            "category_name": f.category.name if f.category else None,
            "age_days": age,
            "question_count": q_count,
            "has_design": _tiene_estructura(f),
            **estado,
        })
    return result


@router.post("/create-version/{form_id}")
def create_version(
    form_id: int,
    change_note: str = FastAPIForm(default=""),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles([UserType.admin, UserType.creator])),
):
    """
    Clona un formato publicado como borrador de versión nueva — Guía v3 §4, §6.5.

    El nuevo borrador hereda questions, design, approvals y relaciones.
    Se vincula al linaje y versión+1.
    """
    from app.models import FormStatus, DraftClass, QuestionFilterCondition
    from sqlalchemy import func as sqlfunc

    source = db.query(Form).filter(Form.id == form_id).first()
    if not source:
        raise HTTPException(status_code=404, detail="Formato no encontrado")
    if source.form_status != FormStatus.publicado:
        raise HTTPException(status_code=400, detail="Solo se puede versionar un formato publicado")

    lineage = source.lineage_id or source.id

    # Verificar que no exista otro borrador del mismo linaje (en edición o ya
    # enviado al admin): los cambios nuevos se suman a ese, no se abre otro.
    existing_draft = (
        db.query(Form)
        .filter(
            Form.lineage_id == lineage,
            Form.id != source.id,
            Form.draft_class == DraftClass.version,
            Form.form_status.in_([FormStatus.borrador, FormStatus.enviado]),
        )
        .first()
    )
    if existing_draft:
        raise HTTPException(
            status_code=409,
            detail=f"Ya existe un borrador (#{existing_draft.id}) para este linaje. Edítelo o descártelo primero.",
        )

    # Clonar el formato
    new_form = Form(
        user_id=current_user.id,
        title=source.title,
        description=source.description,
        format_type=source.format_type,
        id_category=source.id_category,
        form_design=source.form_design,
        is_enabled=False,
        form_status=FormStatus.borrador,
        draft_class=DraftClass.version,
        version=(source.version or 1) + 1,
        lineage_id=lineage,
        responsible_id=source.responsible_id or current_user.id,
        approval_mode=source.approval_mode,
        answer_editors_mode=source.answer_editors_mode,
        show_approver_answers_to_filler=source.show_approver_answers_to_filler,
        change_note=change_note.strip() or None,
        instructivo_url=source.instructivo_url,
        alert_message=source.alert_message,
        project_id=source.project_id,
    )
    db.add(new_form)
    db.flush()  # para obtener new_form.id

    # Clonar FormQuestion (vincular mismas preguntas)
    # Sin repetir el par campo↔formato aunque el origen lo tenga duplicado.
    source_questions = db.query(FormQuestion).filter(FormQuestion.form_id == source.id).order_by(FormQuestion.id).all()
    for qid in dict.fromkeys(fq.question_id for fq in source_questions):
        db.add(FormQuestion(form_id=new_form.id, question_id=qid))

    # Participantes, campos por aprobador, registro externo, condiciones y
    # fórmulas: al aprobarse, lo que tenga el borrador reemplaza a lo del vigente.
    copiar_configuracion(db, source.id, new_form.id)

    db.commit()

    return {
        "message": f"Borrador de versión {new_form.version} creado a partir de #{source.id}",
        "draft_id": new_form.id,
        "source_id": source.id,
        "version": new_form.version,
    }


@router.get("/version-history/{lineage_id}")
def get_version_history(
    lineage_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles([UserType.admin, UserType.creator])),
):
    """
    Historial de versiones de un linaje — Guía v3 §4.
    """
    from app.models import FormStatus

    from sqlalchemy import or_ as _or

    # El formato raíz del linaje (lineage_id nulo o apuntando a sí mismo) y sus
    # borradores de versión. Antes el raíz solo salía si no tenía borradores, y
    # con uno pendiente el editor dejaba de saber que el formato está publicado.
    versions = (
        db.query(Form)
        .filter(_or(Form.lineage_id == lineage_id, Form.id == lineage_id))
        .order_by(Form.version.desc(), Form.id.desc())
        .all()
    )

    return [
        {
            "id": f.id,
            "version": f.version or 1,
            "form_status": f.form_status.value if f.form_status else "publicado",
            "draft_class": f.draft_class.value if f.draft_class else None,
            "title": f.title,
            "published_at": f.published_at.isoformat() if f.published_at else None,
            "published_by_name": f.published_by_user.name if f.published_by and hasattr(f, 'published_by_user') and f.published_by_user else None,
            "change_note": f.change_note,
            "valid_from": f.valid_from.isoformat() if f.valid_from else None,
            "valid_until": f.valid_until.isoformat() if f.valid_until else None,
            "created_at": f.created_at.isoformat() if f.created_at else None,
            "user_name": f.user.name if f.user else None,
        }
        for f in versions
    ]


@router.delete("/discard-draft/{form_id}")
def discard_draft(
    form_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles([UserType.admin, UserType.creator])),
):
    """
    Descarta un borrador propio — Guía v3 §5.1.

    Más simple que delete_form_endpoint: solo funciona con borradores,
    y verifica que sea del usuario actual (o admin).
    """
    from app.models import FormStatus
    from app.services.integrity import check_can_delete_form

    form = db.query(Form).filter(Form.id == form_id).first()
    if not form:
        raise HTTPException(status_code=404, detail="Formato no encontrado")
    # Enviado y sin revisar también: el autor retira sus cambios.
    if form.form_status not in (FormStatus.borrador, FormStatus.enviado):
        raise HTTPException(status_code=400, detail="Solo se pueden descartar borradores")

    es_admin = current_user.user_type.name == UserType.admin.name
    if form.user_id != current_user.id and not es_admin:
        raise HTTPException(status_code=403, detail="Solo el autor o el admin pueden descartar este borrador")

    # Un borrador de VERSIÓN comparte los campos del formato vigente, así que
    # "otros formatos lo leen" siempre salía verdadero y no se podía descartar.
    # Lo que esos formatos leen son las preguntas, que siguen en el vigente:
    # borrar el borrador no les quita nada.
    from app.models import DraftClass
    if form.draft_class != DraftClass.version:
        check = check_can_delete_form(db, form_id)
        if not check["allowed"]:
            raise HTTPException(status_code=409, detail={"message": check["message"], "consumers": check["consumers"]})

    delete_form(db, form_id)
    return {"message": "Borrador descartado", "form_id": form_id}


@router.get("/{form_id}")
def get_form_endpoint(
    form_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):   

    """
    Obtener un formulario específico por su ID.

    Este endpoint recupera la información de un formulario asociado al usuario autenticado.
    Si el formulario no existe o no pertenece al usuario, se devuelve un error 404.

    Args:
        form_id (int): ID del formulario que se desea consultar.
        db (Session): Sesión activa de la base de datos, inyectada como dependencia.
        current_user (User): Usuario autenticado, obtenido desde el token JWT.

    Returns:
        dict: Objeto con los datos del formulario solicitado.

    Raises:
        HTTPException: Error 404 si el formulario no se encuentra o no pertenece al usuario.
    """
    form = get_form_id_users(db, form_id)
    if not form:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Form not found")

    # 🔒 S1-6: validar acceso — dueño / admin / moderador / aprobador / respondiente.
    # get_form_id_users puede devolver un dict; buscamos la entidad Form real para
    # pasársela al helper de acceso.
    _form_entity = db.query(Form).filter(Form.id == form_id).first()
    ensure_access_to_form(db, current_user, _form_entity)

    return form


@router.get("/{form_id}/form_design")
def get_form_design(
    form_id: int,
    audience: Optional[str] = None,
    response_id: Optional[int] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Obtener solo el diseño visual de un formulario (sin respuestas).

    Este endpoint es ultra-ligero y usa caché de Redis con TTL de 1 hora.
    Ideal para renderizar la UI del formulario sin cargar respuestas.

    `audience` recorta el diseño según quién lo va a usar (ver
    app/core/field_access.py). Sin el parámetro NO cambia nada:

        None / "design" → diseño completo (diseñador, admin, config de aprobadores)
        "fill"          → sin los campos que llenan los aprobadores
        "approve"       → sin los campos ocultos para el aprobador actual, y con
                          `field_access` diciendo cuáles puede editar
        "view"          → ver una respuesta enviada: recorta según QUIÉN mira
                          (admin/creador ven todo)

    El caché de Redis es por form_id, así que se cachea SIEMPRE el diseño
    completo y el recorte se aplica a la salida, nunca antes de guardar.

    Returns:
        dict: Diseño del formulario (id, title, description, version, form_design)
    """

    # 🔒 S1-6: validar acceso ANTES del cache (el cache es por form_id,
    # no por usuario, así que debemos verificar permisos siempre).
    _form_for_auth = db.query(Form).filter(Form.id == form_id).first()
    ensure_access_to_form(db, current_user, _form_for_auth)

    # PASO 1: Verificar caché Redis
    cache_key = f"form_design:{form_id}"
    cached = redis_client.get(cache_key)  # Ahora usa tu método .get()
    
    if cached:
        logger.info(f"✅ Cache HIT: {cache_key}")
        design_response = cached  # Ya viene deserializado por tu método
    else:
        # PASO 2: Cache MISS - Consultar BD
        logger.error(f"❌ Cache MISS: {cache_key}")
        form = db.query(Form).filter(Form.id == form_id).first()

        if not form:
            raise HTTPException(status_code=404, detail="Form not found")

        # PASO 3: Extraer solo el diseño
        design_response = {
            "id": form.id,
            "title": form.title,
            "description": form.description,
            "created_at": form.created_at.isoformat() if hasattr(form, 'created_at') and form.created_at else None,
            "format_type": form.format_type.name if hasattr(form, 'format_type') else None,
            "form_design": form.form_design  # Componentes visuales
        }

        # PASO 4: Guardar en Redis (TTL: 1 hora = 3600 segundos)
        redis_client.set(cache_key, design_response, ttl=3600)  # Usa tu método .set()

    # PASO 5: Recorte por audiencia. Se hace SIEMPRE después del caché para que
    # nunca se guarde una versión recortada bajo la llave global del formato.
    return _apply_design_audience(db, form_id, design_response, audience,
                                 current_user, response_id)


def _config_de_participante(db, form_id: int, user_id: int,
                            response_id: Optional[int]) -> Optional[dict]:
    """Config de campos de quien mira, sea fijo o elegido al diligenciar.

    Un participante ALEATORIO no tiene config propia: no es un usuario del
    formato, entró a la cadena porque alguien lo escogió en un campo. La suya
    cuelga de ESE campo (`dynamic_key`). Sin esto, al abrir la respuesta no se
    le ofrecía ni un campo para llenar —ni la firma que le tocaba— porque el
    diseño salía sin `field_access`.

    Con `response_id` se sabe exactamente por qué campo entró. Sin él (la
    pantalla de aprobación carga el diseño por formato, no por respuesta) se
    busca su participación más reciente en este formato.
    """
    propia = field_access.load_field_access(db, form_id).get(user_id)
    if propia:
        return propia

    if response_id:
        return field_access.config_for_participant(db, form_id, response_id, user_id)

    participacion = (
        db.query(ResponseApproval)
        .join(Response, ResponseApproval.response_id == Response.id)
        .filter(
            Response.form_id == form_id,
            ResponseApproval.user_id == user_id,
            ResponseApproval.dynamic_source_element_id.isnot(None),
        )
        .order_by(ResponseApproval.id.desc())
        .first()
    )
    if not participacion:
        return None
    return field_access.load_dynamic_field_access(db, form_id).get(
        participacion.dynamic_source_element_id
    )


def _apply_design_audience(db, form_id: int, design_response: dict,
                           audience: Optional[str], current_user: User,
                           response_id: Optional[int] = None) -> dict:
    """Recorta el diseño según quién lo va a usar. Ver get_form_design."""
    if audience not in ("fill", "approve", "view"):
        return design_response

    configs = field_access.load_field_access(db, form_id)
    # Los participantes ALEATORIOS (los que se eligen en un campo al diligenciar)
    # no cuelgan de un usuario: su config va contra el campo que los define. Sin
    # esto, un campo que llena un aprobador aleatorio le llegaba al diligenciador
    # como suyo —lo podía escribir, escoger o firmar—, al revés de lo que pasa
    # con un aprobador fijo. Y si el formato SOLO tenía participantes aleatorios,
    # `configs` venía vacío y el diseño salía entero, sin recortar nada.
    dinamicas = field_access.load_dynamic_field_access(db, form_id)
    if not configs and not dinamicas:
        return design_response

    def campos_de_los_aprobadores() -> set:
        """Campos que llena algún participante, fijo o aleatorio."""
        return (field_access.owned_element_ids(configs)
                | field_access.owned_element_ids(dinamicas))

    result = dict(design_response)

    if audience == "view":
        # Ver una respuesta ya enviada. Un campo que este usuario no puede ver
        # no debe aparecer NI VACÍO: el hueco también dice cosas.
        #   · admin/creador → ven todo, que para eso auditan;
        #   · aprobador     → sin los campos que tiene en "No lo ve";
        #   · quien diligencia → sin los campos que llenan los aprobadores.
        if getattr(current_user.user_type, "name", "") in ("admin", "creator"):
            return design_response

        config = _config_de_participante(db, form_id, current_user.id, response_id)
        if config is not None:
            # Es aprobador o recibidor: no ve los campos que tiene en "No lo ve".
            recortar = field_access.elements_with_mode(config, field_access.HIDDEN)
        else:
            # Quien diligencia: no ve los campos de los aprobadores... salvo los
            # que se marcaron en el diseñador ("Quien diligencia puede ver lo
            # que respondan aquí"), o todos si el formato tiene activada la
            # opción global.
            form = db.query(Form).filter(Form.id == form_id).first()
            if form is not None and getattr(form, "show_approver_answers_to_filler", False):
                recortar = set()
            else:
                diseno = design_response.get("form_design")
                recortar = campos_de_los_aprobadores() - field_access.elements_visible_to_filler(diseno)
        result["form_design"] = field_access.strip_elements(
            design_response.get("form_design"), recortar
        )
        return result

    if audience == "fill":
        # Quien diligencia no ve los campos que llena algún aprobador, sea fijo
        # o de los que se eligen al diligenciar.
        owned = campos_de_los_aprobadores()
        result["form_design"] = field_access.strip_elements(
            design_response.get("form_design"), owned
        )
        return result

    # audience == "approve"
    config = _config_de_participante(db, form_id, current_user.id, response_id)
    if not config:
        return design_response

    hidden = field_access.elements_with_mode(config, field_access.HIDDEN)
    result["form_design"] = field_access.strip_elements(
        design_response.get("form_design"), hidden
    )

    # Solo se ofrecen como editables los campos que SÍ tienen pregunta: sin
    # pregunta no se puede guardar una respuesta, y pintarlos como escribibles
    # solo consigue que el aprobador escriba algo que se pierde.
    design = field_access.collect_design(design_response.get("form_design"))
    editables = [
        element_id
        for element_id in field_access.elements_with_mode(config, field_access.EDIT)
        if design.question_of_element.get(element_id)
    ]

    result["field_access"] = {
        "editable_element_ids": sorted(editables),
        "row_filters": field_access.row_filters(config),
    }
    return result


@router.get("/{form_id}/consecutivos/proximo")
def get_consecutivos_proximo(
    form_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Número que tendría cada campo consecutivo con «mostrar el próximo» si
    el registro se enviara ahora. Solo informativo: no reserva el número
    (al enviar se asigna el siguiente libre). Sin caché: cambia con cada envío.

    Devuelve {"proximos": {"<question_id>": "PED-0005", ...}}."""
    from app.core import consecutivos

    form = db.query(Form).filter(Form.id == form_id).first()
    ensure_access_to_form(db, current_user, form)
    proximos = {
        str(qid): consecutivos.proximo(db, form_id, qid, cfg)
        for qid, cfg in consecutivos.preguntas_consecutivo(db, form_id)
        if cfg.get("show_next")
    }
    return {"proximos": proximos}


@router.post("/{form_id}/consecutivos/reservar")
def reservar_consecutivos(
    form_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Aparta el número de cada campo consecutivo al abrir el formato para
    diligenciar (3-dic-2026). El número se muestra dentro del campo, bloqueado,
    y es el que queda guardado al enviar si se manda con su `token`.

    Si no se envía, el número se pierde (salto en la numeración): es el costo
    aceptado de mostrar el número definitivo desde el principio.

    Devuelve {"reservas": {"<question_id>": {"valor": "PED-0058", "token": "..."}}}.
    """
    from app.core import consecutivos

    form = db.query(Form).filter(Form.id == form_id).first()
    ensure_access_to_form(db, current_user, form)
    if not form.is_enabled:
        return {"reservas": {}}
    reservas = consecutivos.reservar(db, form_id, current_user.id)
    db.commit()
    return {"reservas": {str(q): r for q, r in reservas.items()}}


@router.get("/{form_id}/questions")
def get_form_questions(
    form_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Obtener solo la metadata de preguntas (sin respuestas).
    
    Incluye: id, texto, tipo, opciones, validaciones, orden.
    Caché de 1 hora en Redis.
    
    Returns:
        dict: Metadata de todas las preguntas del formulario
    """

    # 🔒 S1-6: validar acceso ANTES del cache
    _form_for_auth = db.query(Form).filter(Form.id == form_id).first()
    ensure_access_to_form(db, current_user, _form_for_auth)

    # PASO 1: Verificar caché Redis
    # v2: el payload ahora incluye "label" (etiqueta del campo en el form_design).
    cache_key = f"form_questions:v2:{form_id}"
    cached = redis_client.get(cache_key)
    
    if cached:
        logger.info(f"✅ Cache HIT: {cache_key}")
        return cached

    # PASO 2: Consultar BD (solo questions)
    logger.info(f"⚠️ Cache MISS: {cache_key}")
    
    # Obtener el formulario primero
    form = db.query(Form).filter(Form.id == form_id).first()
    if not form:
        raise HTTPException(status_code=404, detail="Form not found")
    
    # Obtener preguntas asociadas al formulario
    form_questions = (
        db.query(FormQuestion)
        .filter(FormQuestion.form_id == form_id)
        .all()
    )
    
    if not form_questions:
        raise HTTPException(status_code=404, detail="No questions found for this form")
    
    # Obtener los IDs de las preguntas
    question_ids = [fq.question_id for fq in form_questions]
    
    # Obtener las preguntas con sus opciones
    questions = (
        db.query(Question)
        .filter(Question.id.in_(question_ids))
        .options(joinedload(Question.options))
        .all()
    )
    
    if not questions:
        raise HTTPException(status_code=404, detail="Questions not found") 
    form = db.query(Form).filter(Form.id == form_id).first()
    if not form:
        raise HTTPException(status_code=404, detail="Form not found")
    
    # Obtener preguntas asociadas al formulario
    form_questions = (
        db.query(FormQuestion)
        .filter(FormQuestion.form_id == form_id)
        .all()
    )
    
    if not form_questions:
        # Si no hay FormQuestion, intentar obtener directamente de Question
        questions = (
            db.query(Question)
            .join(FormQuestion, FormQuestion.question_id == Question.id)
            .filter(FormQuestion.form_id == form_id)
            .options(joinedload(Question.options))
            .all()
        )
        
        if not questions:
            raise HTTPException(status_code=404, detail="No questions found for this form")
        
        questions_map = {q.id: q for q in questions}
    else:
        # Obtener los IDs de las preguntas
        question_ids = [fq.question_id for fq in form_questions]
        
        # Obtener las preguntas con sus opciones
        questions = (
            db.query(Question)
            .filter(Question.id.in_(question_ids))
            .options(joinedload(Question.options))
            .all()
        )
        
        # Crear un mapa de preguntas por ID
        questions_map = {q.id: q for q in questions}
    
    # PASO 3: Obtener globalConfig para resolver optionSets
    global_config = {}
    if hasattr(form, 'global_config') and form.global_config:
        global_config = form.global_config
    option_sets = global_config.get("optionSets", {})
    
    # PASO 4: Preparar respuesta (resolver referencias a optionSets)
    # Etiquetas del campo según el form_design (la que se pone al asignar la
    # pregunta al formato). Es por-formato, distinta del question_text original.
    question_labels = get_question_labels_from_form_design(form.form_design or [])

    questions_response = {
        "form_id": form_id,
        "optionSets": option_sets,
        "questions": []
    }

    # Procesar cada pregunta
    for question in questions:
        question_data = {
            "id": question.id,
            "question_text": question.question_text,
            # 👇 etiqueta del campo en este formato (cae al texto original si no hay)
            "label": question_labels.get(question.id, question.question_text),
            "question_type": question.question_type,
            "required": question.required,
            "unique_answer": getattr(question, "unique_answer", False),
            # Consecutivo automático: la pantalla no deja escribirlo (3.2).
            "sequence_config": getattr(question, "sequence_config", None),
            "root": question.root if hasattr(question, 'root') else False,
            "options": [
                {"id": opt.id, "option_text": opt.option_text}
                for opt in question.options
            ]
        }
        questions_response["questions"].append(question_data)
    
    # PASO 5: Guardar en Redis (TTL: 1 hora)
    redis_client.set(cache_key, questions_response, ttl=3600)
    
    return questions_response


@router.get("/{form_id}/has-responses")
def check_form_responses(form_id: int, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """
    Verifica si un formulario tiene respuestas asociadas y retorna sus datos completos.

    Este endpoint permite obtener información detallada sobre un formulario específico,
    incluyendo si tiene respuestas, las respuestas en sí, los usuarios que respondieron
    y las preguntas con sus respectivas respuestas. Solo los usuarios autenticados
    pueden acceder a esta información.

    Args:
        form_id (int): ID del formulario a consultar.
        db (Session): Sesión de la base de datos SQLAlchemy, proporcionada automáticamente.
        current_user (User): Usuario autenticado, inyectado desde el token de sesión.

    Returns:
        dict: Objeto con los datos del formulario, su creador, proyecto, preguntas y respuestas.

    Raises:
        HTTPException: 
            - 403 si el usuario no está autenticado.
            - 404 si el formulario no existe.
    """

    # 🔒 S1-6: validar acceso al formulario
    _form_for_auth = db.query(Form).filter(Form.id == form_id).first()
    ensure_access_to_form(db, current_user, _form_for_auth)

    return check_form_data(db, form_id)


@router.get("/{form_id}/eligible-users")
def list_eligible_users_for_form(
    form_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles([UserType.admin, UserType.creator])),
):
    """Usuarios que pueden diligenciar este formato, agregados desde los perfiles
    activos que lo tienen asignado directamente. Cada usuario incluye los profile_ids
    de origen para trazabilidad. Usado por el editor de Actividades Genéricas."""
    form = db.query(Form).filter(Form.id == form_id).first()
    if not form:
        raise HTTPException(status_code=404, detail="Formato no encontrado")

    rows = (
        db.query(
            User.id.label("user_id"),
            User.name.label("user_name"),
            User.email.label("user_email"),
            Profile.id.label("profile_id"),
            Profile.name.label("profile_name"),
        )
        .join(ProfileUser, ProfileUser.user_id == User.id)
        .join(Profile, Profile.id == ProfileUser.profile_id)
        .join(ProfileForm, ProfileForm.profile_id == Profile.id)
        .filter(
            ProfileForm.form_id == form_id,
            Profile.is_active == True,
        )
        .order_by(User.name.asc(), Profile.name.asc())
        .all()
    )

    by_user: dict = {}
    for r in rows:
        u = by_user.get(r.user_id)
        if not u:
            u = {
                "user_id": r.user_id,
                "user_name": r.user_name,
                "user_email": r.user_email,
                "profile_ids": [],
                "profile_names": [],
            }
            by_user[r.user_id] = u
        u["profile_ids"].append(r.profile_id)
        u["profile_names"].append(r.profile_name)

    return list(by_user.values())


# ────────────────────────────────────────────────────────────────────────────
# Editores de respuestas (formatos cerrados)
# ────────────────────────────────────────────────────────────────────────────

@router.get("/{form_id}/answer-editors-config", response_model=AnswerEditorsConfigOut)
def get_answer_editors_config(
    form_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles([UserType.admin, UserType.creator])),
):
    """Devuelve la configuración de editores de respuestas para un formato:
    el modo (none|all|list) y la lista de usuarios autorizados cuando mode='list'.
    Solo admin/creator pueden consultarla."""
    form = db.query(Form).filter(Form.id == form_id).first()
    if not form:
        raise HTTPException(status_code=404, detail="Formato no encontrado")

    users: List[AnswerEditorUserOut] = []
    if form.answer_editors_mode == 'list':
        rows = (
            db.query(User)
            .join(FormAnswerEditor, FormAnswerEditor.user_id == User.id)
            .filter(FormAnswerEditor.form_id == form_id)
            .order_by(User.name.asc())
            .all()
        )
        users = [
            AnswerEditorUserOut(
                id=u.id,
                name=u.name,
                email=u.email,
                num_document=u.num_document,
            )
            for u in rows
        ]

    return AnswerEditorsConfigOut(
        form_id=form.id,
        format_type=form.format_type.value if hasattr(form.format_type, 'value') else str(form.format_type),
        mode=form.answer_editors_mode,  # type: ignore[arg-type]
        users=users,
    )


@router.put("/{form_id}/answer-editors-config", response_model=AnswerEditorsConfigOut)
def set_answer_editors_config(
    form_id: int,
    payload: AnswerEditorsConfigUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles([UserType.admin, UserType.creator])),
):
    """Actualiza el modo y la lista de editores de respuestas del formato.
    - Solo aplica a formatos cerrados; en otros la config se guarda pero se ignora en runtime.
    - Si mode='list', valida que todos los user_ids existan.
    - Si mode != 'list', vacía la lista form_answer_editors para mantener consistencia."""
    form = db.query(Form).filter(Form.id == form_id).first()
    if not form:
        raise HTTPException(status_code=404, detail="Formato no encontrado")

    user_ids = list({uid for uid in payload.user_ids if uid})

    if payload.mode == 'list' and user_ids:
        found = {u.id for u in db.query(User.id).filter(User.id.in_(user_ids)).all()}
        missing = set(user_ids) - found
        if missing:
            raise HTTPException(
                status_code=404,
                detail=f"Usuarios no encontrados: {sorted(missing)}",
            )

    form.answer_editors_mode = payload.mode

    # Borra los registros existentes y reinserta los nuevos si aplica.
    db.query(FormAnswerEditor).filter(FormAnswerEditor.form_id == form_id).delete()
    if payload.mode == 'list':
        for uid in user_ids:
            db.add(FormAnswerEditor(form_id=form_id, user_id=uid))

    db.commit()
    db.refresh(form)

    return get_answer_editors_config(form_id, db, current_user)  # reusa la lectura


@router.get("/{form_id}/can-edit-answers")
def can_edit_answers(
    form_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Indica si el usuario actual puede editar SUS PROPIAS respuestas en este formato.
    No considera el estado approved (eso se chequea por response). El frontend lo usa
    para decidir si muestra/oculta el botón "Editar respuesta"."""
    form = db.query(Form).filter(Form.id == form_id).first()
    if not form:
        raise HTTPException(status_code=404, detail="Formato no encontrado")

    if form.format_type != FormatType.cerrado:
        return {"can_edit_own": True, "reason": "non_closed"}

    mode = (form.answer_editors_mode or 'none').lower()
    if mode == 'all':
        return {"can_edit_own": True, "reason": "all"}
    if mode == 'list':
        in_list = db.query(FormAnswerEditor.id).filter(
            FormAnswerEditor.form_id == form.id,
            FormAnswerEditor.user_id == current_user.id,
        ).first()
        return {"can_edit_own": bool(in_list), "reason": "list"}
    return {"can_edit_own": False, "reason": "none"}


@router.put("/{form_id}/questions")
async def update_form_questions(
    form_id: int,
    request: QuestionIdsRequest,  # { "question_ids": [1, 2, 3] }
    current_user: User = Depends(require_roles([UserType.admin, UserType.creator])),
    db: Session = Depends(get_db)
):
    """
    Actualiza las relaciones de preguntas para un formulario (reemplaza las existentes)
    Útil para modo edición del formulario
    """
    try:
        # Verificar que el formulario existe
        form = db.query(Form).filter(Form.id == form_id).first()
        
        if not form:
            raise HTTPException(status_code=404, detail="Formulario no encontrado")
        
        # Eliminar todas las relaciones existentes
        db.query(FormQuestion).filter(FormQuestion.form_id == form_id).delete()
        
        # Filtrar solo las preguntas que existen
        valid_question_ids = []
        invalid_question_ids = []
        
        if request.question_ids and len(request.question_ids) > 0:
            # Sin repetidos (en el orden en que llegan): un mismo campo dos
            # veces en la lista creaba dos vínculos iguales al mismo formato.
            for question_id in dict.fromkeys(request.question_ids):
                # Verificar que la pregunta existe
                question = db.query(Question).filter(Question.id == question_id).first()
                
                if question:
                    # Crear la relación solo si la pregunta existe
                    form_question = FormQuestion(
                        form_id=form_id,
                        question_id=question_id
                    )
                    db.add(form_question)
                    valid_question_ids.append(question_id)
                else:
                    # Registrar las preguntas inválidas para informar al usuario
                    invalid_question_ids.append(question_id)
        
        db.commit()
        
        # 🔥 INVALIDAR CACHÉ DE REDIS
        invalidate_form_cache(form_id)
        
        response = {
            "success": True,
            "message": "Preguntas actualizadas correctamente",
            "form_id": form_id,
            "valid_question_ids": valid_question_ids
        }
        
        # Informar si hubo preguntas que no se pudieron agregar
        if invalid_question_ids:
            response["warning"] = f"Las siguientes preguntas no existen y fueron omitidas: {invalid_question_ids}"
            response["invalid_question_ids"] = invalid_question_ids
        
        return response
        
    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail="No se pudo procesar la solicitud")
    
    


@router.post("/form_schedules/")
def register_form_schedule(
    schedule_data: FormScheduleCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):

    """
    Registra o actualiza la programación de un formulario.

    Este endpoint permite crear o actualizar la programación automática de envío o visualización 
    de un formulario para un usuario específico. Si ya existe una programación con la misma 
    combinación de `form_id` y `user_id`, se actualizará con los nuevos valores. De lo contrario, 
    se creará un nuevo registro.

    Args:
        schedule_data (FormScheduleCreate): Datos para registrar o actualizar la programación del formulario.
        db (Session): Sesión de base de datos proporcionada por FastAPI.

    Returns:
        FormSchedule: Objeto de programación recién creado o actualizado.

    """
    return create_form_schedule(
        db=db,
        form_id=schedule_data.form_id,
        user_id=schedule_data.user_id,
        frequency_type=schedule_data.frequency_type,
        repeat_days=schedule_data.repeat_days,
        interval_days=schedule_data.interval_days,
        specific_date=schedule_data.specific_date,
        status=schedule_data.status
    )

import json

@router.get("/responses/")
def get_responses_with_answers(
    form_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Obtiene todas las respuestas completadas por el usuario autenticado para un formulario específico,
    incluyendo sus respuestas, aprobaciones y estado de revisión.
    Maneja el historial de respuestas para mostrar solo las más recientes.

    Args:
        form_id (int): ID del formulario del cual se desean obtener las respuestas.
        db (Session): Sesión activa de la base de datos.
        current_user (User): Usuario autenticado.

    Returns:
        List[dict]: Lista de respuestas con sus respectivos detalles de aprobación y respuestas a preguntas.

    Raises:
        HTTPException: 403 si no hay un usuario autenticado.
        HTTPException: 404 si no se encuentran respuestas.
    """

    stmt = (
        select(Response)
        .where(Response.form_id == form_id, Response.user_id == current_user.id)
        .options(
            joinedload(Response.answers).joinedload(Answer.question),
            # El serial del archivo se pide de una vez: es uno por answer y
            # buscarlo al pintar sería una consulta por cada una.
            joinedload(Response.answers).selectinload(Answer.file_serial),
            joinedload(Response.approvals).joinedload(ResponseApproval.user)
        )
    )

    responses = db.execute(stmt).unique().scalars().all()

    if not responses:
        raise HTTPException(status_code=404, detail="No se encontraron respuestas")

    # Función auxiliar para procesar respuestas de reconocimiento facial
    def process_regisfacial_answer(answer_text, question_type):
        """
        Procesa las respuestas de tipo regisfacial para mostrar un texto descriptivo
        del registro facial guardado en lugar del JSON completo de faceData
        """
        if question_type != "regisfacial" or not answer_text:
            return answer_text
        
        try:
            # Intentar parsear el JSON
            face_data = json.loads(answer_text)
            
            # Buscar en diferentes estructuras posibles
            person_name = "Usuario"
            success = False
            
            # Estructura 1: {"faceData": {"success": true, "personName": "..."}}
            if isinstance(face_data, dict) and "faceData" in face_data:
                face_info = face_data["faceData"]
                if isinstance(face_info, dict):
                    success = face_info.get("success", False)
                    person_name = face_info.get("personName", "Usuario")
            
            # Estructura 2: directamente {"success": true, "personName": "..."}
            elif isinstance(face_data, dict):
                success = face_data.get("success", False)
                person_name = face_data.get("personName", face_data.get("person_name", "Usuario"))
            
            # Buscar también otras variantes de nombres
            if person_name == "Usuario":
                person_name = face_data.get("name", face_data.get("user_name", "Usuario"))
            
            if success:
                return f"Datos biométricos de {person_name} registrados"
            else:
                return f"Error en el registro de datos biométricos de {person_name}"
            
        except (json.JSONDecodeError, KeyError, TypeError):
            # Si hay error al parsear JSON, devolver un mensaje genérico
            return "Datos biométricos procesados"

    # Obtener todos los response_ids para buscar el historial
    response_ids = [response.id for response in responses]
    
    # Obtener historiales de respuestas
    histories = db.query(AnswerHistory).filter(AnswerHistory.response_id.in_(response_ids)).all()
    
    # Obtener todos los IDs de respuestas (previous y current) del historial
    all_answer_ids = set()
    for history in histories:
        if history.previous_answer_id:
            all_answer_ids.add(history.previous_answer_id)
        all_answer_ids.add(history.current_answer_id)
    
    # Obtener todas las respuestas del historial con sus preguntas
    historical_answers = {}
    if all_answer_ids:
        historical_answer_list = (
            db.query(Answer)
            .options(joinedload(Answer.question))
            .filter(Answer.id.in_(all_answer_ids))
            .all()
        )
        
        # Crear mapeo de answer_id -> Answer
        for answer in historical_answer_list:
            historical_answers[answer.id] = answer
    
    # Crear mapeo de current_answer_id -> history
    history_map = {}
    # Crear conjunto de previous_answer_ids para saber cuáles no mostrar individualmente
    previous_answer_ids = set()
    
    for history in histories:
        history_map[history.current_answer_id] = history
        if history.previous_answer_id:
            previous_answer_ids.add(history.previous_answer_id)

    # ¿El formato deja que quien diligenció vea lo que respondieron sus
    # aprobadores y recibidores? Por defecto NO: su respuesta muestra solo lo
    # suyo. Se configura por formato en "Administrar aprobadores".
    form = db.query(Form).filter(Form.id == form_id).first()
    mostrar_de_aprobadores = bool(
        getattr(form, "show_approver_answers_to_filler", False)
    ) if form else False
    # Campos sueltos marcados en el diseñador para que su autor los vea.
    visibles_para_diligenciador = (
        field_access.elements_visible_to_filler(form.form_design) if form else set()
    )

    result = []
    for r in responses:
        approval_result = get_response_approval_status(r.approvals)

        # Obtener respuestas actuales (excluyendo las que son previous_answer_ids)
        current_answers = []
        for answer in r.answers:
            # Solo incluir respuestas que no sean previous_answer_ids (es decir, las más recientes)
            if answer.id not in previous_answer_ids:
                current_answers.append(answer)

        # Con la opción activada se agregan las respuestas que escribieron los
        # aprobadores y recibidores, que viven en SUS propias responses colgadas
        # de esta. Cada una llega con su autor, así que en el formato se ve
        # quién respondió qué.
        if mostrar_de_aprobadores or visibles_para_diligenciador:
            hijas = response_scope.response_tree_ids(db, r.id)[1:]
            if hijas:
                de_ellos = (
                    db.query(Answer)
                    .options(joinedload(Answer.question))
                    .filter(
                        Answer.response_id.in_(hijas),
                        ~Answer.id.in_(previous_answer_ids) if previous_answer_ids else True,
                    )
                    .all()
                )
                # Con la opción global entran todas; si no, solo las de los
                # campos marcados uno por uno en el diseñador.
                if not mostrar_de_aprobadores:
                    de_ellos = [
                        a for a in de_ellos
                        if a.form_design_element_id in visibles_para_diligenciador
                    ]
                current_answers = current_answers + de_ellos

        result.append({
            "response_id": r.id,
            "status": r.status,
            "is_private": bool(getattr(r, "is_private", False)),
            "submitted_at": r.submitted_at,
            "approval_status": approval_result["status"],
            "message": approval_result["message"],
            "answers": [
                {
                    "id_answer": a.id,
                    # OJO: este `repeated_id` es el de la RESPUESTA (modo repetido),
                    # no el de la fila del repetidor. Se deja como estaba para no
                    # cambiar lo que ya renderiza el cliente; la fila real va en
                    # `answer_repeated_id`.
                    "repeated_id": r.repeated_id,
                    "answer_repeated_id": a.repeated_id,
                    "repeater_row_index": a.repeater_row_index,
                    "question_id": a.question.id,
                    "question_text": a.question.question_text,
                    "question_type": a.question.question_type,
                    "answer_text": process_regisfacial_answer(a.answer_text, a.question.question_type),
                    "file_path": a.file_path,
                    # Serial que se le generó al archivo al diligenciar, para
                    # poder cotejar el documento con lo que quedó guardado.
                    "file_serial": a.file_serial.serial if a.file_serial else None,
                    "form_design_element_id": a.form_design_element_id,
                    # Autoría: NULL = lo escribió quien diligenció el formato.
                    # Solo los aprobadores escriben con autor, así que el nombre
                    # sale de la propia cadena de aprobación de esta respuesta.
                    "answered_by_user_id": a.answered_by_user_id,
                    "answered_by_name": next(
                        (ap.user.name for ap in r.approvals
                         if ap.user and ap.user_id == a.answered_by_user_id),
                        None
                    ) if a.answered_by_user_id else None,
                    # Qué papel cumplía quien lo escribió: 'approver' o
                    # 'receiver'. Con el nombre solo no se distingue, y en una
                    # misma cadena hay de los dos.
                    "answered_by_role": next(
                        ((getattr(ap, "participant_role", None) or "approver")
                         for ap in r.approvals
                         if ap.user_id == a.answered_by_user_id),
                        None
                    ) if a.answered_by_user_id else None,
                    # Cuándo lo escribió el aprobador (NULL en lo del diligenciador).
                    "answered_at": a.answered_at.isoformat() if a.answered_at else None,
                }
                for a in current_answers
            ],
            "approvals": [
                {
                    "approval_id": ap.id,
                    "sequence_number": ap.sequence_number,
                    "is_mandatory": ap.is_mandatory,
                    "reconsideration_requested": ap.reconsideration_requested,
                    "status": ap.status.value,
                    "reviewed_at": ap.reviewed_at,
                    "message": ap.message,
                    # Método de firma + evidencia facial (para que el dueño de
                    # la respuesta vea cómo van sus aprobaciones).
                    "firm_mode": getattr(ap, "firm_mode", "button") or "button",
                    "firm_answer_id": getattr(ap, "firm_answer_id", None),
                    "firm_source_question_id": getattr(ap, "firm_source_question_id", None),
                    # Aprobador o recibidor: en la misma cadena van los dos, y a
                    # quien recibe no se le dice que "aprobó".
                    "participant_role": getattr(ap, "participant_role", None) or "approver",
                    "user": {
                        "id": ap.user.id,
                        "name": ap.user.name,
                        "email": ap.user.email,
                        "nickname": ap.user.nickname,
                        "num_document": ap.user.num_document
                    }
                }
                for ap in r.approvals
            ]
        })

    return result


@router.get("/users/completed_forms_with_responses")
def get_completed_forms_with_responses(
    db: Session = Depends(get_db), 
    current_user: User = Depends(get_current_user)
):
    """
    Retorna los formularios completados por el usuario autenticado junto con 
    todas sus respuestas y aprobaciones en una sola llamada.
    
    Combina la información de:
    - Lista de formularios completados
    - Resumen de todas las respuestas de cada formulario con sus aprobaciones

    - **Autenticación requerida**
    - **Código 200**: Lista de formularios con sus respuestas y aprobaciones
    - **Código 403**: Usuario no autenticado o sin permisos
    - **Código 404**: No se encontraron formularios completados
    """

    completed_forms_data = fetch_completed_forms_with_all_responses(db, current_user.id)
    
    if not completed_forms_data:
        raise HTTPException(
            status_code=404, 
            detail="No completed forms found for this user"
        )
    
    return completed_forms_data

# Endpoint para las estadisticas resumidas de las respuestas
@router.get("/responses/summary")
def get_responses_summary(
    form_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Obtiene un resumen de las respuestas del usuario autenticado para un formulario específico.
    Solo devuelve campos básicos: información del formulario, estado de aprobación y datos mínimos.
    
    Ideal para listados rápidos donde no se necesitan las respuestas completas a las preguntas.

    Args:
        form_id (int): ID del formulario del cual se desean obtener las respuestas.
        db (Session): Sesión activa de la base de datos.
        current_user (User): Usuario autenticado.

    Returns:
        List[dict]: Lista resumida de respuestas con información básica de aprobación.

    Raises:
        HTTPException: 403 si no hay un usuario autenticado.
        HTTPException: 404 si no se encuentran respuestas.
    """

    # Query optimizado: solo traemos lo necesario
    stmt = (
        select(Response)
        .where(Response.form_id == form_id, Response.user_id == current_user.id)
        .options(
            joinedload(Response.form).load_only(
                Form.id,
                Form.title,
                Form.description
            ),
            joinedload(Response.approvals).joinedload(ResponseApproval.user).load_only(
                User.id,
                User.name,
                User.email,
                User.nickname,
                User.num_document
            )
        )
    )

    responses = db.execute(stmt).unique().scalars().all()

    if not responses:
        raise HTTPException(status_code=404, detail="No se encontraron respuestas")

    result = []
    for r in responses:
        approval_result = get_response_approval_status(r.approvals)

        result.append({
            "form_id": r.form.id,
            "form_title": r.form.title,
            "form_description": r.form.description,
            "response_id": r.id,
            "submitted_at": r.submitted_at,
            "approvals": [
                {
                    "approval_id": ap.id,
                    "sequence_number": ap.sequence_number,
                    "is_mandatory": ap.is_mandatory,
                    "user": {
                        "id": ap.user.id,
                        "name": ap.user.name

                    }
                }
                for ap in r.approvals
            ]
        })

    return result

@router.get("/all/list", response_model=List[dict])
def get_forms_endpoint(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Retorna una lista de todos los formularios registrados en la base de datos.

    - **Retorna**: Lista de diccionarios con la información de cada formulario.
    - **Código 200**: Éxito, formularios encontrados.
    - **Código 404**: No se encontraron formularios.
    - **Código 500**: Error interno del servidor.
    """

    try:
        forms = get_all_forms(db)
        if not forms:
            raise HTTPException(status_code=404, detail="No se encontraron formularios")
        return forms
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail="No se pudo procesar la solicitud")
    
@router.get("/all/list/paginated")
def get_forms_paginated_endpoint(
    page: int = 1,
    page_size: int = 30,
    sort_by: str = "id",
    sort_dir: str = "desc",
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    category_id: Optional[int] = None,
    format_type: Optional[str] = None,
    is_enabled: Optional[bool] = None,
    search: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Lista paginada de formularios con filtros avanzados.
    Incluye conteos de respuestas y usuarios asignados.
    """
    try:
        if page_size > 100:
            page_size = 100

        forms_data = get_all_forms_paginated(
            db, page, page_size,
            sort_by=sort_by, sort_dir=sort_dir,
            date_from=date_from, date_to=date_to,
            category_id=category_id, format_type=format_type,
            is_enabled=is_enabled, search=search,
        )

        return forms_data
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail="No se pudo procesar la solicitud")

@router.get("/users/form_by_user")
def get_user_forms(
    page: int = 1,  # Número de página (empieza en 1)
    page_size: int = 30,  # Cantidad de registros por página
    profile_id: Optional[int] = None,  # Si se pasa, filtra a los formatos de ese perfil
    activity_id: Optional[int] = None,  # Si se pasa, filtra a los formatos del usuario en esa actividad
    sin_carpeta: bool = False,  # Solo los formatos que no están en ninguna carpeta (Inicio del explorador)
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Retorna los formularios asignados al usuario autenticado con paginación.

    - **page**: Número de página (por defecto 1)
    - **page_size**: Cantidad de registros por página (por defecto 30, máximo 100)
    - **profile_id**: opcional, restringe el resultado a los formatos del perfil
      indicado. Solo aplica si el usuario es miembro activo de ese perfil; si no,
      devuelve lista vacía.
    - **Requiere autenticación.**
    - **Código 200**: Lista de formularios paginados.
    - **Código 403**: Usuario sin permisos.
    - **Código 404**: No se encontraron formularios.
    - **Código 500**: Error interno del servidor.
    """
    try:

        # Validar page_size máximo
        if page_size > 100:
            page_size = 100

        # Obtener formularios paginados
        forms_data = get_forms_by_user(db, current_user.id, page, page_size, profile_id=profile_id, activity_id=activity_id, sin_carpeta=sin_carpeta)

        if not forms_data["items"]:
            raise HTTPException(
                status_code=404,
                detail="No se encontraron formularios para este usuario"
            )

        return forms_data
        
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail="No se pudo procesar la solicitud")

@router.get("/users/form_by_user/summary")
def get_user_forms_summary(
    db: Session = Depends(get_db), 
    current_user: User = Depends(get_current_user)
):
    """
    Retorna un resumen de los formularios asignados al usuario autenticado.
    Solo devuelve campos básicos: id, title, description, created_at, user_id
    
    Ideal para listados rápidos donde no se necesita información completa.
    
    - **Requiere autenticación.**
    - **Código 200**: Lista resumida de formularios.
    - **Código 403**: Usuario sin permisos.
    - **Código 404**: No se encontraron formularios.
    - **Código 500**: Error interno del servidor.
    """
    
    try:
        forms = get_forms_by_user_summary(db, current_user.id)
        if not forms:
            raise HTTPException(
                status_code=404, 
                detail="No se encontraron formularios para este usuario"
            )
        return forms
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail="No se pudo procesar la solicitud")


@router.get("/users/completed_forms")
def get_completed_forms_for_user(
    page: int = 1,
    page_size: int = 30,
    activity_id: int = None,
    date_from: str = None,
    date_to: str = None,
    sin_carpeta: bool = False,  # Solo los formatos que no están en ninguna carpeta (Inicio del explorador)
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Retorna los formularios que han sido completados por el usuario autenticado con paginación.

    - **page**: Número de página (por defecto 1)
    - **page_size**: Cantidad de registros por página (por defecto 30, máximo 100)
    - **date_from**: Fecha/hora inicio (ISO 8601, ej: 2026-01-01T00:00:00)
    - **date_to**: Fecha/hora fin (ISO 8601, ej: 2026-12-31T23:59:59)
    - **Autenticación requerida**
    - **Código 200**: Lista paginada de formularios completados
    - **Código 403**: Usuario no autenticado o sin permisos
    - **Código 404**: No se encontraron formularios completados
    """

    # Validar page_size máximo
    if page_size > 100:
        page_size = 100

    # Validar que page sea mayor a 0
    if page < 1:
        page = 1

    completed_forms_data = fetch_completed_forms_by_user(db, current_user.id, page, page_size, activity_id, date_from, date_to, sin_carpeta=sin_carpeta)

    if not completed_forms_data["items"]:
        raise HTTPException(status_code=404, detail="No completed forms found for this user")
    
    return completed_forms_data


@router.get("/{form_id}/questions_associated_and_unassociated")
def get_form_questions(form_id: int, db: Session = Depends(get_db),current_user: User = Depends(get_current_user)):
    """
    Endpoint para obtener las preguntas asociadas y no asociadas a un formulario dado su ID.

    Solo los usuarios con tipo 'creator' o 'admin' pueden acceder a esta funcionalidad.

    Args:
        form_id (int): ID del formulario.
        db (Session): Sesión de base de datos proporcionada por FastAPI.
        current_user (User): Usuario autenticado obtenido a través del sistema de dependencias.

    Returns:
        dict: Diccionario con dos listas: 'associated_questions' y 'unassociated_questions'.

    Raises:
        HTTPException: Si el usuario no tiene permisos o si el formulario no existe.
    """
    if current_user.user_type.name not in [UserType.creator.name, UserType.admin.name]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User does not have permission to create forms"
        )

    return fetch_form_questions(form_id, db)


@router.post("/{form_id}/questions/{question_id}")
def add_question_to_form(form_id: int, question_id: int, db: Session = Depends(get_db),current_user: User = Depends(get_current_user)):
    """
    Asocia una pregunta existente a un formulario específico.
    Solo los usuarios con rol 'creator' o 'admin' pueden realizar esta acción.
    Args:
        form_id (int): ID del formulario.
        question_id (int): ID de la pregunta a asociar.
        db (Session): Sesión de base de datos proporcionada por FastAPI.
        current_user (User): Usuario autenticado.

    Returns:
        dict: Mensaje de éxito y ID de la relación creada.

    """
    if current_user.user_type.name not in [UserType.creator.name, UserType.admin.name]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User does not have permission to create forms"
        )
        
    return link_question_to_form(form_id, question_id, db)

@router.get("/{form_id}/users_associated_and_unassociated")
def get_form_users(form_id: int, db: Session = Depends(get_db),current_user: User = Depends(get_current_user) ):
    """
    Obtiene los usuarios asociados y no asociados como moderadores a un formulario.

    Solo los usuarios con rol 'creator' o 'admin' pueden acceder.

    Args:
        form_id (int): ID del formulario.
        db (Session): Sesión de base de datos proporcionada por FastAPI.
        current_user (User): Usuario autenticado.

    Returns:
        dict: Diccionario con dos listas: 'associated_users' y 'unassociated_users'.

    Raises:
        HTTPException:
            - 403: Si el usuario no tiene permisos.
            - 404: Si el formulario no existe.
    """
    if current_user.user_type.name not in [UserType.creator.name, UserType.admin.name]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User does not have permission to create forms"
        )
    return fetch_form_users(form_id, db)

@router.post("/{form_id}/form_moderators/{user_id}")
def add_user_to_form_schedule(form_id: int, user_id: int, background_tasks: BackgroundTasks, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """
    Asocia un usuario como moderador de un formulario.
    Solo los usuarios con rol 'creator' o 'admin' pueden acceder.
    Args:
        form_id (int): ID del formulario.
        user_id (int): ID del usuario a asociar como moderador.
        db (Session): Sesión de base de datos proporcionada por FastAPI.
        current_user (USer): Usuario autenticado.

    Returns:
        dict: Mensaje de éxito con el ID de la relación creada.
    Raises:
        HTTPException:
            - 403: Si el usuario no tiene permisos.
            - 404: Si el formulario o el usuario no existen.
            - 400: Si ya existe la relación.
    """ 
    if current_user.user_type.name not in [UserType.creator.name, UserType.admin.name]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User does not have permission to create forms"
        )

    resultado = link_moderator_to_form(form_id, user_id, db)

    # ── Aviso por correo ────────────────────────────────────────────────────
    #
    # Va DESPUES de que la asignacion quedo guardada, y en segundo plano: el
    # correo no puede demorar la respuesta ni, mucho menos, impedir la
    # asignacion si el servidor SMTP no contesta.
    #
    # Se lee aqui y no dentro de link_moderator_to_form para no tocar crud.py.
    try:
        usuario = db.query(User).filter(User.id == user_id).first()
        formato = db.query(Form).filter(Form.id == form_id).first()
        # Solo si el formato YA tiene estructura. Si todavia es un borrador sin
        # campos, el aviso sale despues, cuando se guarde el diseno (ver
        # update_form_design): avisar antes seria mandar a diligenciar algo
        # que aun no existe.
        if usuario and formato and getattr(usuario, "email", None) and _tiene_estructura(formato):
            categoria = formato.category.name if getattr(formato, "category", None) else None
            background_tasks.add_task(
                avisar_formato_asignado,
                nombre_usuario=usuario.name,
                correo_usuario=usuario.email,
                titulo_formato=formato.title,
                descripcion_formato=formato.description,
                categoria=categoria,
                asignado_por=current_user.name,
                form_design=formato.form_design,
            )
    except Exception:
        # Ni siquiera preparar el aviso puede romper la asignacion.
        logger.warning(
            "No se pudo preparar el aviso de asignacion",
            extra={"event": "aviso_asignacion_preparacion"},
        )

    return resultado


@router.delete("/{form_id}/questions/{question_id}/delete")
def delete_question_from_form(form_id: int, question_id: int, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """
    Elimina la relación entre una pregunta y un formulario.

    Solo accesible para usuarios con rol 'creator' o 'admin'.

    Args:
        form_id (int): ID del formulario.
        question_id (int): ID de la pregunta a desvincular.
        db (Session): Sesión de base de datos proporcionada por FastAPI.
        current_user (User): Usuario autenticado.

    Returns:
        dict: Mensaje de éxito.
    """ 
    if current_user.user_type.name not in [UserType.creator.name, UserType.admin.name]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User does not have permission to create forms"
        )
    return remove_question_from_form(form_id, question_id, db)

@router.delete("/{form_id}/moderators/{user_id}/delete")
def delete_moderator_from_form(form_id: int, user_id: int, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """
    Elimina la relación entre una pregunta y un formulario.
    Solo accesible para usuarios con rol 'creator' o 'admin'.
    Args:
        form_id (int): ID del formulario.
        question_id (int): ID de la pregunta a desvincular.
        db (Session): Sesión de base de datos proporcionada por FastAPI.
        current_user (User): Usuario autenticado.

    Returns:
        dict: Mensaje de éxito.
    """
    if current_user.user_type.name not in [UserType.creator.name, UserType.admin.name]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User does not have permission to create forms"
        )
    return remove_moderator_from_form(form_id, user_id, db)

@router.post("/form-answers/")
def create_form_answer(
    payload: FormAnswerCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):

    """
    Crea una nueva relación entre un formulario y una pregunta en la tabla FormAnswer.
    Esta relación se usa para definir si una pregunta está repetida en un formulario.
    Args:
        payload (FormAnswerCreate): Datos requeridos para crear la relación, incluyendo:
            - form_id (int): ID del formulario.
            - question_id (int): ID de la pregunta.
            - is_repeated (bool): Indicador si la pregunta se repite.

        db (Session): Sesión de base de datos proporcionada por FastAPI.

    Returns:
        dict: Mensaje de confirmación y datos de la relación creada.
    """
    
    form_answer = FormAnswer(
        form_id=payload.form_id,
        question_id=payload.question_id,
        is_repeated=payload.is_repeated
    )
    db.add(form_answer)
    db.commit()
    db.refresh(form_answer)
    return {
        "message": "FormAnswer created successfully",
        "data": {
            "id": form_answer.id,
            "form_id": form_answer.form_id,
            "question_id": form_answer.question_id,
            "is_repeated": form_answer.is_repeated
        }
    }


@router.get("/{form_id}/questions-answers/excel")
def download_questions_answers_excel(
    form_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    
    """
    Genera un archivo Excel con las preguntas y respuestas de un formulario específico.
    """
    # SECURITY (IDOR H): exporta TODAS las respuestas del formato. Antes solo
    # exigía autenticación → cualquiera exportaba datos ajenos. Ahora se exige
    # gestión del formato (admin/creator/dueño).
    from app.core.permissions import can_user_manage_form
    if not can_user_manage_form(current_user, form_id, db):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="No autorizado para exportar las respuestas de este formato"
        )
    data = get_questions_and_answers_by_form_id(db, form_id)
    if not data:
        raise HTTPException(status_code=404, detail="Formulario no encontrado")

    df = pd.DataFrame(data["data"])
    output = BytesIO()
    df.to_excel(output, index=False, sheet_name="Respuestas")
    output.seek(0)

    return StreamingResponse(
        output,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename=Formulario_{form_id}_respuestas.xlsx"}
    )


@router.get("/export/list-excel")
def download_forms_list_excel(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles([UserType.admin])),
):
    """
    Listado en Excel de TODOS los formatos creados. Solo administradores.

    Columnas: serial (id del formato), nombre, quién lo creó, fecha de creación
    y si está activo o no.
    """
    rows = (
        db.query(
            Form.id,
            Form.title,
            User.name,
            Form.created_at,
            Form.is_enabled,
        )
        .outerjoin(User, Form.user_id == User.id)
        .order_by(Form.id.asc())
        .all()
    )

    data = [
        {
            "Serial": fid,
            "Nombre del formato": title,
            "Creado por": uname or "—",
            "Fecha de creación": created.strftime("%Y-%m-%d %H:%M") if created else "",
            "Estado": "Activo" if enabled else "Inactivo",
        }
        for fid, title, uname, created, enabled in rows
    ]

    df = pd.DataFrame(
        data,
        columns=[
            "Serial",
            "Nombre del formato",
            "Creado por",
            "Fecha de creación",
            "Estado",
        ],
    )
    output = BytesIO()
    df.to_excel(output, index=False, sheet_name="Formatos")
    output.seek(0)

    return StreamingResponse(
        output,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename=listado_formatos.xlsx"},
    )


@router.get("/{form_id}/questions-answers/excel/user")
def download_user_responses_excel(
    form_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Exporta las respuestas del usuario a Excel.
    Si el formulario tiene form_design, replica el diseño visual completo.
    Si no, hace fallback al formato simple con pandas.

    v3.0: Reconstruye repeated_id desde form_design + FormAnswer.is_repeated
    """
    from sqlalchemy.orm import joinedload
    import json

    # 1. Obtener el formulario
    form = db.query(Form).filter(Form.id == form_id).first()
    if not form:
        raise HTTPException(status_code=404, detail="Formulario no encontrado")

    # 2. Verificar si tiene form_design
    form_design = form.form_design

    if isinstance(form_design, str):
        try:
            form_design = json.loads(form_design)
        except json.JSONDecodeError:
            form_design = None

    # 3. Si tiene form_design → generar Excel con diseño
    if form_design and isinstance(form_design, list) and len(form_design) > 0:

        responses = (
            db.query(Response)
            .filter(Response.form_id == form_id, Response.user_id == current_user.id)
            .order_by(Response.submitted_at.desc())
            .all()
        )

        if not responses:
            raise HTTPException(
                status_code=404,
                detail="No se encontraron respuestas para este usuario"
            )

        latest = responses[0]

        answers_orm = (
            db.query(Answer)
            .options(joinedload(Answer.question))
            .filter(Answer.response_id == latest.id)
            .all()
        )

        # ✅ Serializar CON reconstrucción de repeated_id
        answers = _serialize_answers(answers_orm, db, form_id, form_design)

        style_config = _extract_style_config(form_design)

        output = generate_form_excel(
            form_design=form_design,
            answers=answers,
            style_config=style_config,
            form_title=form.title,
            response_id=latest.id,
        )

        filename = f"Formato_{form.title.replace(' ', '_')}_{form_id}.xlsx"

        return StreamingResponse(
            output,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'}
        )

    # 4. Fallback: formato simple con pandas
    data = get_questions_and_answers_by_form_id_and_user(db, form_id, current_user.id)
    if not data or not data["data"]:
        raise HTTPException(
            status_code=404,
            detail="No se encontraron respuestas para este usuario en el formulario"
        )

    df = pd.DataFrame(data["data"])
    output = BytesIO()
    df.to_excel(output, index=False, sheet_name="Respuestas del Usuario")
    output.seek(0)

    return StreamingResponse(
        output,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": f"attachment; filename=Respuestas_usuario_{current_user.id}_formulario_{form_id}.xlsx"
        }
    )
                                                                                                                                                                                                                                     
                      
@router.get("/{form_id}/responses_data_forms")
def get_form_responses(form_id: int, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """
    Obtiene todas las respuestas asociadas a un formulario específico.

    - **form_id**: ID del formulario a consultar.
    - **current_user**: Usuario autenticado que realiza la solicitud.
    - **db**: Sesión de base de datos.

    Retorna los datos del formulario incluyendo:
    - Información del formulario.
    - Respuestas enviadas por los usuarios.
    - Información del usuario que respondió.
    - Preguntas y respuestas (texto y archivos si aplica).

    Requiere que el usuario tenga tipo `creator` o `admin`.
    """
    if current_user.user_type.name not in [UserType.creator.name, UserType.admin.name]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User does not have permission to create forms"
        )
    data = get_form_responses_data(form_id, db)
    if not data:
        raise HTTPException(status_code=404, detail="Formulario no encontrado")
    return data                                                                              

@router.get("/{user_id}/responses_data_users")
def get_user_responses(user_id: int, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """
    Obtiene todas las respuestas asociadas a un usuario específico.

    - **user_id**: ID del usuario a consultar.
    - **current_user**: Usuario autenticado que realiza la solicitud.
    - **db**: Sesión de base de datos.

    Requiere permisos de tipo `creator` o `admin`.

    Retorna un diccionario con:
    - Información del usuario.
    - Todas las respuestas que ha enviado.
    - Información del formulario relacionado.
    - Preguntas y sus respectivas respuestas.
    """
    
    if current_user.user_type.name not in [UserType.creator.name, UserType.admin.name]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User does not have permission to create forms"
        )
    data = get_user_responses_data(user_id, db)
    if not data:
        raise HTTPException(status_code=404, detail="User or responses not found")
    return data

@router.get("/{form_id}/questions-answers/excel/user/{id_user}")
def download_user_responses_excel(
    form_id: int,
    id_user: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Descarga en formato Excel las respuestas de un usuario específico.
    Si tiene form_design → replica el diseño visual completo.
    Si no → fallback al formato simple con pandas.
    """
    from sqlalchemy.orm import joinedload
    from copy import copy
    from openpyxl import Workbook, load_workbook


    # Validar permisos
    if current_user.user_type.name not in [UserType.creator.name, UserType.admin.name]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User does not have permission to create forms"
        )

    # 1. Obtener el formulario
    form = db.query(Form).filter(Form.id == form_id).first()
    if not form:
        raise HTTPException(status_code=404, detail="Formulario no encontrado")

    # 2. Obtener form_design
    form_design = form.form_design

    if isinstance(form_design, str):
        import json
        try:
            form_design = json.loads(form_design)
        except json.JSONDecodeError:
            form_design = None

    # 3. Si tiene form_design → generar Excel con diseño
    if form_design and isinstance(form_design, list) and len(form_design) > 0:

        # Consultar respuestas del usuario específico
        all_responses = (
            db.query(Response)
            .filter(Response.form_id == form_id, Response.user_id == id_user)
            .order_by(Response.submitted_at.desc())
            .all()
        )

        if not all_responses:
            raise HTTPException(
                status_code=404,
                detail="No se encontraron respuestas para este usuario"
            )

        # Extraer style_config
        style_config = None
        for item in form_design:
            props = item.get("props") or {}
            if props.get("styleConfig"):
                style_config = props["styleConfig"]
                break
            if item.get("headerTable") and not item.get("type"):
                style_config = item
                break

        # Nombre del usuario
        target_user = db.query(User).filter(User.id == id_user).first()
        user_name = target_user.name if target_user else f"Usuario_{id_user}"
        safe_name = "".join(c for c in user_name if c.isalnum() or c in " _-")[:15]

        # Si solo hay 1 respuesta → una sola hoja
        if len(all_responses) == 1:
            resp = all_responses[0]
            answers_orm = (
                db.query(Answer)
                .options(joinedload(Answer.question))
                .filter(Answer.response_id == resp.id)
                .all()
            )

            answers = []
            for ans in answers_orm:
                answers.append({
                    "id_answer":               ans.id,
                    "question_id":             ans.question_id,
                    "question_text":           ans.question.question_text if ans.question else "",
                    "question_type":           ans.question.question_type.value if (
                                                   ans.question and ans.question.question_type
                                               ) else "text",
                    "answer_text":             ans.answer_text or "",
                    "file_path":               ans.file_path or "",
                    "repeated_id":             getattr(ans, "repeated_id", None),
                    "form_design_element_id":  getattr(ans, "form_design_element_id", None),
                })

            output = generate_form_excel(
                form_design=form_design,
                answers=answers,
                style_config=style_config,
                form_title=form.title,
                response_id=resp.id,
            )

            filename = f"Respuestas_{safe_name}_{form.title.replace(' ', '_')}_{form_id}.xlsx"

            return StreamingResponse(
                output,
                media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                headers={"Content-Disposition": f'attachment; filename="{filename}"'}
            )

        # Si hay múltiples respuestas → una hoja por cada una
        wb_final = Workbook()
        wb_final.remove(wb_final.active)

        for resp in all_responses:
            answers_orm = (
                db.query(Answer)
                .options(joinedload(Answer.question))
                .filter(Answer.response_id == resp.id)
                .all()
            )

            answers = []
            for ans in answers_orm:
                answers.append({
                    "id_answer":               ans.id,
                    "question_id":             ans.question_id,
                    "question_text":           ans.question.question_text if ans.question else "",
                    "question_type":           ans.question.question_type.value if (
                                                   ans.question and ans.question.question_type
                                               ) else "text",
                    "answer_text":             ans.answer_text or "",
                    "file_path":               ans.file_path or "",
                    "repeated_id":             getattr(ans, "repeated_id", None),
                    "form_design_element_id":  getattr(ans, "form_design_element_id", None),
                })

            single_output = generate_form_excel(
                form_design=form_design,
                answers=answers,
                style_config=style_config,
                form_title=form.title,
                response_id=resp.id,
            )

            temp_wb = load_workbook(single_output)
            temp_ws = temp_wb.active

            sheet_name = f"R{resp.id}"[:31]
            existing_names = wb_final.sheetnames
            if sheet_name in existing_names:
                counter = 2
                while f"{sheet_name[:28]}_{counter}" in existing_names:
                    counter += 1
                sheet_name = f"{sheet_name[:28]}_{counter}"

            new_ws = wb_final.create_sheet(title=sheet_name)

            # Copiar celdas con copy() para evitar StyleProxy error
            for row in temp_ws.iter_rows():
                for cell in row:
                    new_cell = new_ws.cell(
                        row=cell.row,
                        column=cell.column,
                        value=cell.value
                    )
                    if cell.has_style:
                        new_cell.font = copy(cell.font)
                        new_cell.fill = copy(cell.fill)
                        new_cell.alignment = copy(cell.alignment)
                        new_cell.border = copy(cell.border)
                        new_cell.number_format = cell.number_format

            for col_letter, dim in temp_ws.column_dimensions.items():
                new_ws.column_dimensions[col_letter].width = dim.width
            for row_num, dim in temp_ws.row_dimensions.items():
                new_ws.row_dimensions[row_num].height = dim.height
            for merge_range in temp_ws.merged_cells.ranges:
                new_ws.merge_cells(str(merge_range))

        output = BytesIO()
        wb_final.save(output)
        output.seek(0)

        filename = f"Respuestas_{safe_name}_{form.title.replace(' ', '_')}_{form_id}.xlsx"

        return StreamingResponse(
            output,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'}
        )

    # 4. Fallback: formato simple con pandas
    data = get_questions_and_answers_by_form_id_and_user(db, form_id, id_user)

    if not data or not data["data"]:
        raise HTTPException(
            status_code=404,
            detail="No se encontraron respuestas para este usuario en el formulario"
        )

    df = pd.DataFrame(data["data"])
    output = BytesIO()
    df.to_excel(output, index=False, sheet_name="Respuestas del Usuario")
    output.seek(0)

    return StreamingResponse(
        output,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": f"attachment; filename=Respuestas_usuario_{id_user}_formulario_{form_id}.xlsx"
        }
    )
@router.get("/form-schedules_table/", response_model=List[FormScheduleOut], )
def get_form_schedules(form_id: int, user_id: int, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """
    Devuelve las programaciones (`FormSchedule`) asociadas a un formulario y usuario específicos.

    - **form_id**: ID del formulario del cual se desea obtener las programaciones.
    - **user_id**: ID del usuario al que están asociadas las programaciones.
    - **current_user**: Usuario autenticado (verificado).
    - **db**: Sesión de base de datos proporcionada por la dependencia `get_db`.

    Retorna:
    - Lista de objetos `FormScheduleOut` que contienen la información de las programaciones.

    Errores posibles:
    - **403**: Si no hay usuario autenticado.
    - **404**: Si no se encuentran programaciones para ese formulario y usuario.
    """ 
    if current_user is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User does not have permission"
        )
    else:
        schedules = db.query(FormSchedule).filter(
            FormSchedule.form_id == form_id,
            FormSchedule.user_id == user_id
        ).all()

        if not schedules:
            raise HTTPException(status_code=404, detail="No se encontraron programaciones para ese formulario y usuario.")

        return schedules


@router.get("/{form_id}/questions-answers/excel/all-users")
def download_all_user_responses_excel(
    form_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles([UserType.admin, UserType.creator])),
):
    """
    Descarga TODAS las respuestas de TODOS los usuarios para un formulario.
    Si tiene form_design → genera un Excel con una hoja por respuesta, replicando el diseño.
    Si no → fallback al formato simple.
    """
    from sqlalchemy.orm import joinedload
    from openpyxl import Workbook, load_workbook
    from copy import copy

    # 1. Obtener el formulario
    form = db.query(Form).filter(Form.id == form_id).first()
    if not form:
        raise HTTPException(status_code=404, detail="Formulario no encontrado")

    # 2. Obtener form_design
    form_design = form.form_design

    if isinstance(form_design, str):
        import json
        try:
            form_design = json.loads(form_design)
        except json.JSONDecodeError:
            form_design = None

    # 3. Si tiene form_design → generar Excel con diseño
    if form_design and isinstance(form_design, list) and len(form_design) > 0:

        all_responses = (
            db.query(Response)
            .filter(Response.form_id == form_id)
            .order_by(Response.submitted_at.desc())
            .all()
        )

        if not all_responses:
            raise HTTPException(
                status_code=404,
                detail="No se encontraron respuestas para este formulario"
            )

        style_config = _extract_style_config(form_design)

        # Crear workbook final
        wb_final = Workbook()
        wb_final.remove(wb_final.active)

        for resp in all_responses:
            # Obtener answers
            answers_orm = (
                db.query(Answer)
                .options(joinedload(Answer.question))
                .filter(Answer.response_id == resp.id)
                .all()
            )

            # Nombre del usuario
            user = db.query(User).filter(User.id == resp.user_id).first()
            user_name = user.name if user else f"Usuario_{resp.user_id}"
            safe_name = "".join(c for c in user_name if c.isalnum() or c in " _-")[:15]

            # ✅ CORREGIDO: Usar _serialize_answers para reconstruir repeated_id
            answers = _serialize_answers(answers_orm, db, form_id, form_design)

            # Generar Excel individual
            single_output = generate_form_excel(
                form_design=form_design,
                answers=answers,
                style_config=style_config,
                form_title=form.title,
                response_id=resp.id,
            )

            # Cargar el workbook temporal
            temp_wb = load_workbook(single_output)
            temp_ws = temp_wb.active

            # Nombre de hoja único
            sheet_name = f"R{resp.id}_{safe_name}"[:31]
            existing_names = wb_final.sheetnames
            if sheet_name in existing_names:
                counter = 2
                while f"{sheet_name[:28]}_{counter}" in existing_names:
                    counter += 1
                sheet_name = f"{sheet_name[:28]}_{counter}"

            new_ws = wb_final.create_sheet(title=sheet_name)

            # Copiar celdas con estilos
            for row in temp_ws.iter_rows():
                for cell in row:
                    new_cell = new_ws.cell(
                        row=cell.row,
                        column=cell.column,
                        value=cell.value
                    )
                    if cell.has_style:
                        new_cell.font = copy(cell.font)
                        new_cell.fill = copy(cell.fill)
                        new_cell.alignment = copy(cell.alignment)
                        new_cell.border = copy(cell.border)
                        new_cell.number_format = cell.number_format

            # Copiar anchos de columna
            for col_letter, dim in temp_ws.column_dimensions.items():
                new_ws.column_dimensions[col_letter].width = dim.width

            # Copiar alturas de fila
            for row_num, dim in temp_ws.row_dimensions.items():
                new_ws.row_dimensions[row_num].height = dim.height

            # Copiar merges
            for merge_range in temp_ws.merged_cells.ranges:
                new_ws.merge_cells(str(merge_range))

        # Guardar
        output = BytesIO()
        wb_final.save(output)
        output.seek(0)

        filename = f"Todas_Respuestas_{form.title.replace(' ', '_')}_{form_id}.xlsx"

        return StreamingResponse(
            output,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'}
        )

    # 4. Fallback: formato simple
    data = get_all_user_responses_by_form_id_improved(db, form_id)

    if not data or not data["data"]:
        raise HTTPException(
            status_code=404,
            detail="No se encontraron respuestas para este formulario"
        )

    output = generate_excel_with_repeaters(data)

    return StreamingResponse(
        output,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": f"attachment; filename=Respuestas_formulario_{form_id}_usuarios.xlsx"
        }
    )
@router.get("/users/unanswered_forms",
    summary="Obtener formularios no respondidos",
    description="Retorna los formularios asignados al usuario autenticado que aún no han sido respondidos."
)
def get_unanswered_forms(
    db: Session = Depends(get_db), 
    current_user: User = Depends(get_current_user)
):
    try:

        forms = get_unanswered_forms_by_user(db, current_user.id)

        if not forms:
            raise HTTPException(status_code=404, detail="No hay formularios sin responder para este usuario")

        return forms

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail="No se pudo procesar la solicitud")


@router.get("/user/assigned-forms-with-responses")
def get_forms_to_approve( db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """
    Obtiene los formularios asignados al usuario actual que tienen respuestas pendientes de aprobación.

    Este endpoint retorna una lista de formularios con sus respuestas correspondientes que requieren 
    la aprobación del usuario autenticado, respetando el orden de secuencia y verificando si es su turno 
    de aprobar según las reglas definidas.

    Parámetros:
    ----------
    db : Session
        Sesión activa de la base de datos (inyectada por FastAPI).
    current_user : User
        Usuario autenticado (inyectado por el sistema de autenticación).

    Retorna:
    -------
    List[Dict]
        Lista de formularios con información detallada de las respuestas, 
        aprobaciones y el estado de cada aprobador.
    """
    return get_forms_pending_approval_for_user(current_user.id, db)

@router.post("/create_notification")
def create_notification(notification: NotificationCreate, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """
    Crea una notificación para eventos de aprobación de formularios.

    Este endpoint permite registrar una notificación que se activará cuando se cumpla la condición 
    especificada (por ejemplo, una nueva respuesta o aprobación).

    Parámetros:
    ----------
    notification : NotificationCreate
        Objeto con los datos necesarios para crear la notificación. Contiene:
        - form_id: ID del formulario al cual aplica la notificación.
        - user_id: ID del usuario que debe recibir la notificación.
        - notify_on: Evento que dispara la notificación (por ejemplo: "on_submit", "on_approval").

    db : Session
        Sesión de base de datos (inyectada por FastAPI).
    
    current_user : User
        Usuario autenticado. Se utiliza para validar si tiene permisos.

    Validaciones:
    ------------
    - Si el usuario no está autenticado, se retorna un error 403.
    - Si ya existe una notificación con los mismos datos (formulario, usuario y tipo de evento),
      se retorna un error 400 para evitar duplicados.

    Retorna:
    -------
    dict
        Mensaje de éxito con el ID de la notificación creada:
        {
            "message": "Notificación creada correctamente",
            "id": <id_notificación>
        }

    Errores:
    -------
    - 403 FORBIDDEN: Si el usuario no tiene permisos.
    - 400 BAD REQUEST: Si la notificación ya existe.
    """
    
    # Verifica si ya existe una notificación similar (opcional)
    existing = db.query(FormApprovalNotification).filter_by(
        form_id=notification.form_id,
        user_id=notification.user_id,
        notify_on=notification.notify_on
    ).first()
    if existing:
        raise HTTPException(status_code=400, detail="Esta notificación ya existe.")

    new_notification = FormApprovalNotification(
        form_id=notification.form_id,
        user_id=notification.user_id,
        notify_on=notification.notify_on
    )
    db.add(new_notification)
    db.commit()
    db.refresh(new_notification)
    return {"message": "Notificación creada correctamente", "id": new_notification.id}

 
@router.get("/form-details/{form_id}")
def get_form_details(form_id: int, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    
    """
    Retorna los detalles completos de un formulario, incluidas preguntas, respuestas y estado de aprobación.

    Este endpoint recupera:
    - Información básica del formulario (ID, título, descripción).
    - Preguntas asociadas al formulario.
    - Respuestas completas con información del usuario que respondió.
    - Historial de respuestas (si las respuestas fueron editadas).
    - Estado de aprobación por respuesta.

    Requiere autenticación.

    Parámetros:
    ----------
    form_id : int
        ID del formulario a consultar.

    db : Session
        Sesión activa de la base de datos.

    current_user : User
        Usuario autenticado (obligatorio).

    Retorna:
    -------
    dict
        Objeto con la estructura del formulario, preguntas, respuestas, aprobaciones e historial.

    Errores:
    -------
    - 403 FORBIDDEN: Si el usuario no está autenticado.
    - 404 NOT FOUND: Si el formulario no existe.
    """
    
    # SECURITY (IDOR H): devuelve respuestas completas de TODOS los usuarios del
    # formato (nombre, email, num_document, historial). Antes solo autenticaba.
    # Ahora se exige gestión del formato (admin/creator/dueño).
    from app.core.permissions import can_user_manage_form
    if not can_user_manage_form(current_user, form_id, db):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="No autorizado para ver los detalles de este formato"
        )

    result = get_form_with_full_responses(form_id, db)

    if not result:
        raise HTTPException(status_code=404, detail="Formulario no encontrado")

    return result
    
    
@router.put("/{form_id}/design", status_code=200)
def update_form_design(
    form_id: int,
    payload: FormDesignUpdate,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Actualiza el diseño visual del formulario especificado.

    Este endpoint permite modificar el diseño personalizado de un formulario,
    reemplazando completamente su estructura `form_design` con la nueva proporcionada.

    Parámetros:
    -----------
    form_id : int
        ID del formulario a actualizar.

    payload : FormDesignUpdate
        Datos del nuevo diseño a aplicar. Contiene:
        - `form_design`: una lista de objetos/diccionarios con la estructura del diseño.

    db : Session
        Sesión activa de la base de datos.

    current_user : User
        Usuario autenticado que realiza la acción.

    Retorna:
    --------
    list[dict]
        Lista con un mensaje de confirmación y el ID del formulario actualizado:
        ```json
        [
            {
                "message": "Form design updated successfully",
                "form_id": 123
            }
        ]
        ```

    Errores:
    --------
    - 403 FORBIDDEN: Si el usuario no está autenticado.
    - 404 NOT FOUND: Si el formulario no existe.
    """
    # SECURITY (IDOR H): antes solo exigía autenticación (`current_user is None`
    # es código muerto) → cualquiera podía sobrescribir el diseño de cualquier
    # formato. Ahora se exige gestión del formato (admin/creator/dueño).
    from app.core.permissions import can_user_manage_form
    if not can_user_manage_form(current_user, form_id, db):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="No autorizado para modificar este formato"
        )

    # ¿Tenia estructura ANTES de este guardado? De eso depende si hay que
    # avisar: el aviso sale una sola vez, cuando el formato deja de ser una
    # cascara y pasa a ser diligenciable. Se lee antes de sobrescribir.
    formato_previo = db.query(Form).filter(Form.id == form_id).first()
    tenia_estructura = _tiene_estructura(formato_previo)

    updated_form = update_form_design_service(db, form_id, payload.form_design)

    # 🔥 INVALIDAR CACHÉ DE REDIS
    invalidate_form_cache(form_id)

    # ── Aviso a los asignados ───────────────────────────────────────────────
    #
    # Solo en la TRANSICION de "sin estructura" a "con estructura". Sin esa
    # condicion, cada Ctrl+S del disenador dispararia una tanda de correos.
    if not tenia_estructura and _tiene_estructura(updated_form):
        try:
            asignados = (
                db.query(User)
                .join(FormModerators, FormModerators.user_id == User.id)
                .filter(FormModerators.form_id == form_id)
                .all()
            )
            categoria = updated_form.category.name if getattr(updated_form, "category", None) else None
            for u in asignados:
                if getattr(u, "email", None):
                    background_tasks.add_task(
                        avisar_formato_asignado,
                        nombre_usuario=u.name,
                        correo_usuario=u.email,
                        titulo_formato=updated_form.title,
                        descripcion_formato=updated_form.description,
                        categoria=categoria,
                        asignado_por=current_user.name,
                        form_design=updated_form.form_design,
                    )
        except Exception:
            logger.warning(
                "No se pudieron preparar los avisos al terminar la estructura",
                extra={"event": "aviso_asignacion_estructura"},
            )

    return [{
        "message": "Form design updated successfully",
        "form_id": updated_form.id
    }]


@router.get("/{form_id}/notifications", response_model=NotificationsByFormResponse_schema)
def get_notifications_by_form(form_id: int, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    # Llamamos a la función para obtener las notificaciones
    """
    Obtiene todas las notificaciones configuradas para un formulario específico.

    Este endpoint devuelve una lista de notificaciones que han sido definidas para
    el formulario identificado por `form_id`. Cada notificación incluye información
    del tipo de notificación y del usuario al que se notificará.

    Solo usuarios autenticados pueden acceder a esta información.

    Parámetros:
    -----------
    form_id : int
        ID del formulario para el cual se desean obtener las notificaciones.

    db : Session
        Sesión activa de la base de datos proporcionada por FastAPI.

    current_user : User
        Usuario autenticado que realiza la solicitud.

    Retorna:
    --------
    NotificationsByFormResponse_schema
        Objeto con el ID del formulario y la lista de notificaciones asociadas.

    Lanza:
    ------
    HTTPException 403:
        Si el usuario no está autenticado o no tiene permisos para ver las notificaciones.
    
    HTTPException 404:
        Si el formulario no existe (lanzado desde la función auxiliar `get_notifications_for_form`).
    """
    if current_user is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User does not have permission to get options"
            )
    else: 
        notifications = get_notifications_for_form(form_id, db)

        # Preparamos la respuesta con las notificaciones
        return NotificationsByFormResponse_schema(
            form_id=form_id,
            notifications=notifications
        )
        
@router.put("/notifications/update-status/{notification_id}", response_model=UpdateNotifyOnSchema)
def update_notify_status_endpoint(notification_id: int, request: UpdateNotifyOnSchema, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """
    Actualiza el tipo de notificación ('notify_on') de una notificación específica.

    Este endpoint permite cambiar el tipo de evento que desencadenará la notificación,
    como "cada_aprobacion" o "aprobacion_final", para una notificación ya existente
    asociada a un formulario.

    Requiere autenticación.

    Parámetros:
    -----------
    notification_id : int
        ID de la notificación a actualizar.

    request : UpdateNotifyOnSchema
        Objeto que contiene el nuevo valor del campo `notify_on`.

    db : Session
        Sesión activa de base de datos proporcionada por FastAPI.

    current_user : User
        Usuario autenticado que realiza la solicitud.

    Retorna:
    --------
    UpdateNotifyOnSchema:
        Datos actualizados de la notificación.

    Lanza:
    ------
    HTTPException 403:
        Si el usuario no está autenticado o no tiene permisos.

    HTTPException 400:
        Si el valor de `notify_on` no es válido.

    HTTPException 404:
        Si la notificación no existe.
    """
    if current_user is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User does not have permission to get options"
            )
    else: 
        return update_notification_status(notification_id, request.notify_on, db)
    

@router.delete("/notifications/{notification_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_notification(notification_id: int, db: Session = Depends(get_db),  current_user: User = Depends(get_current_user)):
    """
    Elimina una notificación específica de un formulario.

    Este endpoint permite eliminar una notificación creada previamente que
    está asociada a un formulario de aprobación. Solo usuarios autenticados
    con permisos pueden realizar esta acción.

    Parámetros:
    -----------
    notification_id : int
        ID de la notificación que se desea eliminar.

    db : Session
        Sesión activa de la base de datos proporcionada por FastAPI.

    current_user : User
        Usuario autenticado que realiza la solicitud.

    Retorna:
    --------
    dict:
        Mensaje de confirmación de eliminación (aunque el status sea 204).

    Lanza:
    ------
    HTTPException 403:
        Si el usuario no tiene permisos o no está autenticado.

    HTTPException 404:
        Si la notificación no existe.
    """
    if current_user is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User does not have permission to get options"
            )
    else: 
        notification = db.query(FormApprovalNotification).filter(FormApprovalNotification.id == notification_id).first()

        if not notification:
            # Si no existe, lanzar un error 404
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Notificación no encontrada")
        
        # Eliminar la notificación
        db.delete(notification)
        db.commit()

        return {"message": "Notificación eliminada correctamente"}
    
@router.delete("/notifications/bulk/delete", status_code=status.HTTP_204_NO_CONTENT)
def delete_notifications_bulk(
    notification_ids: List[int],
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Elimina múltiples notificaciones de una sola vez.
    
    Este endpoint permite eliminar varios notificadores de forma masiva,
    mejorando el rendimiento cuando hay muchos registros.
    
    Parámetros:
    -----------
    notification_ids : List[int]
        Lista de IDs de notificaciones a eliminar
        Ejemplo: [1, 2, 3, 4, 5]
    
    db : Session
        Sesión de base de datos
    
    current_user : User
        Usuario autenticado
    
    Retorna:
    --------
    dict:
        Mensaje de confirmación con cantidad eliminada
    """
    
    # Validar que la lista no esté vacía
    if not notification_ids or len(notification_ids) == 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="La lista de notificaciones no puede estar vacía"
        )
    
    # Contar cuántas existen antes de eliminar
    existing_count = db.query(FormApprovalNotification).filter(
        FormApprovalNotification.id.in_(notification_ids)
    ).count()
    
    if existing_count == 0:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No se encontraron notificaciones para eliminar"
        )
    
    # ⭐ ELIMINAR TODO DE UNA SOLA VEZ
    db.query(FormApprovalNotification).filter(
        FormApprovalNotification.id.in_(notification_ids)
    ).delete(synchronize_session=False)
    
    db.commit()
    
    return {
        "message": f"{existing_count} notificaciones eliminadas correctamente",
        "deleted_count": existing_count
    }

@router.delete("/forms/{form_id}")
def delete_form_endpoint(form_id: int, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """
    Endpoint para eliminar un formulario.
    """
    if current_user.user_type.name not in [UserType.creator.name, UserType.admin.name]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User does not have permission to create forms"
        )
    # Guía v3 §6.4: formato consumido no se borra
    from app.services.integrity import check_can_delete_form
    check = check_can_delete_form(db, form_id)
    if not check["allowed"]:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail={"message": check["message"], "consumers": check["consumers"]})
    return delete_form(db, form_id)

@router.get("/forms/{form_id}/relations")
def get_form_relations_endpoint(form_id: int, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """
    Endpoint para obtener las relaciones de un formulario sin eliminarlo.
    """
    if current_user.user_type.name not in [UserType.creator.name, UserType.admin.name]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User does not have permission to view form relations"
        )
    
    form = db.query(Form).filter(Form.id == form_id).first()
    if not form:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Formulario no encontrado."
        )
    
    relations_info = analyze_form_relations(db, form_id)
    
    return relations_info


@router.post("/create_form_close_config", response_model=FormCloseConfigOut)
def create_form_close_config(
    config: FormCloseConfigCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles([UserType.admin, UserType.creator])),
):
    """SECURITY (ID-005): requiere admin o creator (mutación de configuración)."""
    existing = db.query(FormCloseConfig).filter(FormCloseConfig.form_id == config.form_id).first()
    if existing:
        raise HTTPException(status_code=400, detail="Ya existe una configuración para este formulario.")

    if config.send_download_link and not config.download_link_recipients:
        raise HTTPException(status_code=400, detail="Se requiere al menos un destinatario para enviar enlace de descarga.")
    if config.send_pdf_attachment and not config.email_recipients:
        raise HTTPException(status_code=400, detail="Se requiere al menos un destinatario para enviar PDF como adjunto.")
    if config.generate_report and not config.report_recipients:
        raise HTTPException(status_code=400, detail="Se requiere al menos un destinatario para generar reporte.")
    if config.send_custom_template and not config.custom_template_recipients:
        raise HTTPException(status_code=400, detail="Se requiere al menos un destinatario para la plantilla personalizada.")

    config_dict = config.dict()
    config_dict['download_link_recipients'] = json.dumps(config.download_link_recipients or [])
    config_dict['email_recipients'] = json.dumps(config.email_recipients or [])
    config_dict['report_recipients'] = json.dumps(config.report_recipients or [])
    config_dict['custom_template_recipients'] = json.dumps(config.custom_template_recipients or [])

    new_config = FormCloseConfig(**config_dict)
    db.add(new_config)
    db.commit()
    db.refresh(new_config)
    return new_config

@router.get("/form_close_config/{form_id}", response_model=FormCloseConfigOut)
def get_form_close_config(form_id: int, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """
    Obtiene la configuración de cierre de un formulario específico
    """

    config = db.query(FormCloseConfig).filter(FormCloseConfig.form_id == form_id).first()
    
    if not config:
        raise HTTPException(status_code=404, detail="No se encontró configuración de cierre para este formulario")
    
    return config


@router.put("/form_close_config/{form_id}", response_model=FormCloseConfigOut)
def update_form_close_config(
    form_id: int,
    config: FormCloseConfigCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles([UserType.admin, UserType.creator])),
):
    """SECURITY (ID-005): requiere admin o creator (mutación de configuración)."""
    existing_config = db.query(FormCloseConfig).filter(FormCloseConfig.form_id == form_id).first()
    if not existing_config:
        raise HTTPException(status_code=404, detail="No existe configuración de cierre para este formulario")

    if config.send_download_link and not config.download_link_recipients:
        raise HTTPException(status_code=400, detail="Se requiere al menos un destinatario para enviar enlace de descarga.")
    if config.send_pdf_attachment and not config.email_recipients:
        raise HTTPException(status_code=400, detail="Se requiere al menos un destinatario para enviar PDF como adjunto.")
    if config.generate_report and not config.report_recipients:
        raise HTTPException(status_code=400, detail="Se requiere al menos un destinatario para generar reporte.")
    if config.send_custom_template and not config.custom_template_recipients:
        raise HTTPException(status_code=400, detail="Se requiere al menos un destinatario para la plantilla personalizada.")

    config_dict = config.dict()
    config_dict['download_link_recipients'] = json.dumps(config.download_link_recipients or [])
    config_dict['email_recipients'] = json.dumps(config.email_recipients or [])
    config_dict['report_recipients'] = json.dumps(config.report_recipients or [])
    config_dict['custom_template_recipients'] = json.dumps(config.custom_template_recipients or [])

    for key, value in config_dict.items():
        setattr(existing_config, key, value)

    db.commit()
    db.refresh(existing_config)
    return existing_config


@router.delete("/form_close_config/{form_id}")
def delete_form_close_config(
    form_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles([UserType.admin, UserType.creator])),
):
    """
    Elimina la configuración de cierre de un formulario.

    SECURITY (ID-005): requiere admin o creator (mutación destructiva).
    """
    config = db.query(FormCloseConfig).filter(FormCloseConfig.form_id == form_id).first()
    
    if not config:
        raise HTTPException(status_code=404, detail="No existe configuración de cierre para este formulario")
    
    db.delete(config)
    db.commit()
    
    return {"message": "Configuración de cierre eliminada exitosamente"}


@router.patch("/form_close_config/{form_id}/custom_template")
def set_custom_template_id(
    form_id: int,
    body: dict,  # { "custom_template_id": int }
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles([UserType.admin, UserType.creator])),
):
    """Vincula o actualiza solo el custom_template_id sin tocar el resto de la config"""
    config = db.query(FormCloseConfig).filter(FormCloseConfig.form_id == form_id).first()
    
    if not config:
        # Si no existe config, crear una mínima con do_nothing=True
        config = FormCloseConfig(
            form_id=form_id,
            do_nothing=True,
            send_download_link=False,
            send_pdf_attachment=False,
            generate_report=False,
            send_custom_template=False,
            custom_template_include_pdf=False,
            custom_template_id=body.get("custom_template_id")
        )
        db.add(config)
    else:
        config.custom_template_id = body.get("custom_template_id")
    
    db.commit()
    db.refresh(config)  
    return {"custom_template_id": config.custom_template_id, "form_id": form_id}


UPLOAD_FOLDER = "logo"
ALLOWED_EXTENSIONS = {"png", "jpg", "jpeg"}
MAX_LOGO_SIZE = 2 * 1024 * 1024  # H-BW-001: 2 MB máximo

# Magic bytes para formatos permitidos (H-BW-001: validación real, no solo extensión)
_LOGO_MAGIC_BYTES = {
    b"\x89PNG\r\n\x1a\n": "png",
    b"\xff\xd8\xff": "jpg",
}

# Asegurar que la carpeta exista
os.makedirs(UPLOAD_FOLDER, exist_ok=True)

# ============================================================
# Helper compartido para los endpoints que sirven el logo.
# SECURITY (ID-017): hardcodea la lista de candidatos permitidos en lugar
# de servir os.listdir()[0]. Cierra el vector XSS via SVG (un .svg que
# llegara a la carpeta por error sería servido como image/svg+xml y
# podría llevar JavaScript embebido).
# ============================================================

# Solo extensiones que también permite /upload-logo/ (consistencia).
_LOGO_ALLOWED_EXTENSIONS = ("png", "jpg", "jpeg")

# MIME por extensión — explícito, sin gif/webp/svg.
_LOGO_MIME_BY_EXT = {
    "png":  "image/png",
    "jpg":  "image/jpeg",
    "jpeg": "image/jpeg",
}


def _resolve_logo_path():
    """Busca el logo en el orden estricto png > jpg > jpeg.

    Returns:
        (filepath, filename, media_type) si encuentra el archivo,
        None si no existe ningún candidato válido.
    """
    if not os.path.isdir(UPLOAD_FOLDER):
        return None
    for ext in _LOGO_ALLOWED_EXTENSIONS:
        filename = f"logo.{ext}"
        filepath = os.path.join(UPLOAD_FOLDER, filename)
        if os.path.isfile(filepath):
            return filepath, filename, _LOGO_MIME_BY_EXT[ext]
    return None


@router.post("/upload-logo/")
async def upload_logo(file: UploadFile = File(...),current_user: User = Depends(get_current_user)):
    # H-BW-015: usar `is None` en lugar de `== None`

    # H-BW-001: Validar tamaño antes de procesar
    head = await file.read(MAX_LOGO_SIZE + 1)
    if len(head) > MAX_LOGO_SIZE:
        raise HTTPException(status_code=413, detail="El logo no debe exceder 2 MB")

    # H-BW-001: Validar magic bytes (no confiar solo en extensión)
    detected_ext = None
    for magic, ext in _LOGO_MAGIC_BYTES.items():
        if head.startswith(magic):
            detected_ext = ext
            break

    if detected_ext is None:
        raise HTTPException(status_code=400, detail="Tipo de archivo no permitido. Solo se permiten imágenes PNG o JPEG.")

    # Normalizar a .jpg si es jpeg
    extension = "jpg" if detected_ext == "jpg" else detected_ext
    tmp_path = os.path.join(UPLOAD_FOLDER, f".tmp_logo.{extension}")
    final_path = os.path.join(UPLOAD_FOLDER, f"logo.{extension}")

    # H-BW-001: Escribir a archivo temporal y renombrar atómicamente (evita race condition)
    try:
        with open(tmp_path, "wb") as out:
            out.write(head)
        os.replace(tmp_path, final_path)  # atómico en mismo filesystem
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise HTTPException(status_code=500, detail="Error al guardar el logo")

    # H-BW-001: Limpiar extensiones antiguas diferentes (solo después de subir el nuevo)
    for ext in _LOGO_ALLOWED_EXTENSIONS:
        if ext != extension:
            old = os.path.join(UPLOAD_FOLDER, f"logo.{ext}")
            if os.path.isfile(old):
                try:
                    os.unlink(old)
                except OSError:
                    pass

    return JSONResponse(content={"message": "Imagen subida correctamente", "path": final_path})


# ============================================================
# SECURITY EXCEPTION (ID-005) — Endpoints PÚBLICOS sin auth.
# Cubre: GET /public-logo/, GET /public-logo/exists, HEAD /public-logo/
# Justificación:
#   El logo es un recurso visualmente público, similar a un favicon.
#   Es consumido por:
#     - Pantallas previas al login (no hay token disponible).
#     - Plantillas de email de notificación (renderizado server-side
#       sin sesión de usuario).
#   No expone PII ni datos privados.
# Decisión documentada en AUDITORIA_PROGRESO.md (sección "Excepciones documentadas").
# Hardening aplicado:
#   - ID-017 (cerrado): _resolve_logo_path() arriba, solo sirve logo.{png,jpg,jpeg}.
# Endurecimientos pendientes (no parte de esta excepción):
#   - ID-013: validar magic bytes / MIME real al subir el logo.
# ============================================================

# Endpoint principal para obtener el logo
@router.get("/public-logo/")
def get_public_logo():
    # SECURITY (ID-017): usar helper que solo sirve logo.{png,jpg,jpeg}.
    # Cierra vector XSS via SVG y MIME inferred.
    resolved = _resolve_logo_path()
    if resolved is None:
        raise HTTPException(status_code=404, detail="Logo no encontrado.")
    filepath, _filename, media_type = resolved

    # Headers para mejor manejo de cache y CORS
    headers = {
        "Cache-Control": "public, max-age=300",  # Cache por 5 minutos
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS",
        "Access-Control-Allow-Headers": "*"
    }

    return FileResponse(
        filepath,
        media_type=media_type,
        headers=headers
    )

# Endpoint adicional para verificar existencia (opcional pero recomendado)
@router.get("/public-logo/exists")
def check_logo_exists():
    """Verifica si existe un logo sin descargar el archivo"""
    # SECURITY (ID-017): solo reportar existencia para logo.{png,jpg,jpeg}.
    resolved = _resolve_logo_path()
    if resolved is None:
        return {"exists": False}
    _filepath, filename, _media_type = resolved
    return {
        "exists": True,
        "filename": filename,
        "url": "/forms/public-logo/",
    }
    
# Soporte para HEAD requests
@router.head("/public-logo/")
def head_public_logo():
    """HEAD request para verificar existencia sin descargar"""
    # SECURITY (ID-017): solo confirmar 200 si existe logo.{png,jpg,jpeg}.
    if _resolve_logo_path() is None:
        raise HTTPException(status_code=404, detail="Logo no encontrado.")

    from fastapi import Response
    return Response(status_code=200, headers={
        "Cache-Control": "public, max-age=300",
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS",
        "Access-Control-Allow-Headers": "*"
    })

@router.put("/update_form_category/{form_id}/category")
def update_form_category(
    form_id: int,
    category_data: UpdateFormCategory,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles([UserType.admin, UserType.creator]))
):

    form = db.query(Form).filter(Form.id == form_id).first()
    if not form:
        raise HTTPException(status_code=404, detail="Formulario no encontrado")

    old_category_id = form.id_category

    if category_data.id_category is not None:
        category = db.query(FormCategory).filter(FormCategory.id == category_data.id_category).first()
        if not category:
            raise HTTPException(status_code=404, detail="Categoría no encontrada")

    form.id_category = category_data.id_category
    db.commit()
    db.refresh(form)

    # ✅ SOLO sincronizar si el usuario lo aceptó
    if (form.id_category != old_category_id 
        and form.id_category is not None 
        and category_data.sync_approvers):
        sync_form_approvals_from_category(
            db=db,
            form_id=form.id,
            category_id=form.id_category,
            replace=True
        )

    return {
        "message": "Categoría actualizada correctamente",
        "form_id": form.id,
        "new_category_id": form.id_category,
        "approvers_synced": category_data.sync_approvers and form.id_category is not None
    }

# Endpoints para categorías de formularios
@router.post("/categories/", response_model=FormCategoryResponse, status_code=status.HTTP_201_CREATED)
def create_category_endpoint(
    category: FormCategoryCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles([UserType.admin, UserType.creator]))
):
    return create_form_category(db, category)

# Obtener árbol completo
@router.get("/categories/tree", response_model=List[FormCategoryTreeResponse])
def get_tree_endpoint(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    return get_category_tree(db)

# Obtener categorías de un nivel
def _categories_with_user_responses(db: Session, user_id: int) -> set[int]:
    """
    Devuelve el set de IDs de categorías que contienen al menos un formato
    con respuesta del usuario, incluyendo todos sus ancestros (para que el
    árbol navegable desde la raíz siga estando completo).
    """
    rows = (
        db.query(Form.id_category)
        .join(Response, Response.form_id == Form.id)
        .filter(Response.user_id == user_id, Form.id_category.isnot(None))
        .distinct()
        .all()
    )
    direct_cats = {r[0] for r in rows if r[0] is not None}
    if not direct_cats:
        return set()

    parent_map = {
        cid: pid
        for cid, pid in db.query(FormCategory.id, FormCategory.parent_id).all()
    }
    result: set[int] = set()
    for cid in direct_cats:
        current = cid
        while current is not None and current not in result:
            result.add(current)
            current = parent_map.get(current)
    return result


@router.get("/categories/by-parent", response_model=List[FormCategoryResponse])
def get_by_parent_endpoint(
    parent_id: Optional[int] = Query(None),
    only_with_user_responses: bool = Query(
        False,
        description="Si True, solo retorna categorías donde el usuario actual tiene al menos una respuesta (recursivo).",
    ),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    categories = get_categories_by_parent(db, parent_id)

    allowed: Optional[set[int]] = None
    if only_with_user_responses:
        allowed = _categories_with_user_responses(db, current_user.id)

    result = []
    for cat in categories:
        if allowed is not None and cat.id not in allowed:
            continue

        if only_with_user_responses:
            # Contar solo formatos con respuesta del usuario actual.
            forms_count = (
                db.query(func.count(func.distinct(Form.id)))
                .join(Response, Response.form_id == Form.id)
                .filter(
                    Form.id_category == cat.id,
                    Response.user_id == current_user.id,
                )
                .scalar()
            )
            children_count = sum(1 for child in cat.children if child.id in (allowed or set()))
        else:
            forms_count = (
                db.query(func.count(Form.id))
                .filter(Form.id_category == cat.id)
                .scalar()
            )
            children_count = len(cat.children)

        cat_dict = FormCategoryResponse.from_orm(cat).dict()
        cat_dict['forms_count'] = forms_count
        cat_dict['children_count'] = children_count
        result.append(cat_dict)

    return result

# Actualizar categoría
@router.put("/categories/{category_id}", response_model=FormCategoryResponse)
def update_category_endpoint(
    category_id: int,
    category_update: FormCategoryUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles([UserType.admin, UserType.creator]))
):
    return update_form_category_1(db, category_id, category_update)

@router.get("/users/form_by_user/search")
def search_user_forms(
    search: str,
    filter_type: str = Query("all", pattern="^(all|user|response_user)$"),
    page: int = 1,
    page_size: int = 30,
    include_drafts: bool = Query(False, description="Incluir borradores (is_enabled=false). Solo la pantalla de editar formatos."),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    if not search or search.strip() == "":
        raise HTTPException(status_code=400, detail="El término de búsqueda no puede estar vacío")
    if page_size > 100:
        page_size = 100

    # Llamar a la función de servicio
    result = search_forms_by_user(db, current_user.id, search.strip(), filter_type, page, page_size,
                                  include_drafts=include_drafts)
    return result


# Mover categoría
@router.patch("/categories/{category_id}/move", response_model=FormCategoryResponse)
def move_category_endpoint(
    category_id: int,
    move_data: FormCategoryMove,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles([UserType.admin, UserType.creator]))
):
    return move_category(db, category_id, move_data)

# Eliminar categoría
@router.delete("/categories/{category_id}")
def delete_category_endpoint(
    category_id: int,
    force: bool = Query(False, description="Eliminar incluyendo subcategorías"),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles([UserType.admin, UserType.creator]))
):
    return delete_form_category(db, category_id, force)

# Obtener formularios de una categoría
@router.get("/categories/{category_id}/forms")
def get_forms_by_category_endpoint(
    category_id: int,
    page: int = 1,
    page_size: int = 30,
    include_subcategories: bool = Query(False),
    exclude_service_forms: bool = Query(False),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    if page_size > 100:
        page_size = 100
    
    offset = (page - 1) * page_size
    
    if not include_subcategories:
        base_query = db.query(Form).filter(Form.id_category == category_id)
    else:
        def get_all_descendant_ids(cat_id):
            ids = [cat_id]
            children = db.query(FormCategory).filter(FormCategory.parent_id == cat_id).all()
            for child in children:
                ids.extend(get_all_descendant_ids(child.id))
            return ids
        
        all_ids = get_all_descendant_ids(category_id)
        base_query = db.query(Form).filter(Form.id_category.in_(all_ids))
    
    if exclude_service_forms:
        # Los formatos de un servicio que vive en esta carpeta se muestran dentro
        # del servicio, no sueltos (el explorador pinta el servicio aparte).
        en_servicio = (
            select(GenericActivityFormLink.form_id)
            .join(GenericActivity, GenericActivity.id == GenericActivityFormLink.activity_id)
            .where(GenericActivity.category_id == category_id, GenericActivity.is_active.is_(True))
        )
        base_query = base_query.filter(~Form.id.in_(en_servicio))

    total_count = base_query.count()
    forms = base_query.order_by(Form.id.asc()).offset(offset).limit(page_size).all()  # orden fijo: sin él, OFFSET/LIMIT repite o salta formatos entre páginas
    total_pages = (total_count + page_size - 1) // page_size
    
    # Convertir a diccionarios manualmente
    items = []
    for form in forms:
        form_dict = {
            "id": form.id,
            "title": form.title,
            "format_type": form.format_type.value if hasattr(form.format_type, 'value') else form.format_type,
            "is_enabled": form.is_enabled,
            "user_id": form.user_id,
            "description": form.description,
            "created_at": form.created_at.isoformat() if form.created_at else None,
            "id_category": form.id_category,
            
        }
        items.append(form_dict)
    
    return {
        "items": items,
        "total": total_count,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages,
        "category_id": category_id,
        "include_subcategories": include_subcategories
    }

@router.get("/categories/{category_id}/user_forms")
def get_user_forms_by_category_endpoint(
    category_id: int,
    page: int = 1,
    page_size: int = 30,
    include_subcategories: bool = Query(False),
    exclude_service_forms: bool = Query(False),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Retorna los formularios de una categoría que están ASIGNADOS al usuario autenticado.

    - **category_id**: ID de la categoría
    - **page**: Número de página (por defecto 1)
    - **page_size**: Cantidad de registros por página (por defecto 30, máximo 100)
    - **include_subcategories**: Incluir formularios de subcategorías (por defecto False)
    - **Requiere autenticación.**
    """
    
    if page_size > 100:
        page_size = 100
    
    offset = (page - 1) * page_size
    
    # Determinar IDs de categorías a buscar
    if not include_subcategories:
        category_ids = [category_id]
    else:
        def get_all_descendant_ids(cat_id):
            ids = [cat_id]
            children = db.query(FormCategory).filter(FormCategory.parent_id == cat_id).all()
            for child in children:
                ids.extend(get_all_descendant_ids(child.id))
            return ids
        
        category_ids = get_all_descendant_ids(category_id)
    
    # Query base: Formularios asignados al usuario Y en la categoría
    base_query = (
        db.query(Form)
        .join(FormModerators, Form.id == FormModerators.form_id)
        .options(
            defer(Form.form_design),
            joinedload(Form.category)
        )
        .filter(FormModerators.user_id == current_user.id)  # ← Solo asignados al usuario
        .filter(Form.id_category.in_(category_ids))  # ← Y en la categoría
    )
    
    if exclude_service_forms:
        # Los formatos de un servicio que vive en esta carpeta se muestran dentro
        # del servicio, no sueltos (el explorador pinta el servicio aparte).
        en_servicio = (
            select(GenericActivityFormLink.form_id)
            .join(GenericActivity, GenericActivity.id == GenericActivityFormLink.activity_id)
            .where(GenericActivity.category_id == category_id, GenericActivity.is_active.is_(True))
        )
        base_query = base_query.filter(~Form.id.in_(en_servicio))

    total_count = base_query.count()
    forms = base_query.order_by(Form.id.asc()).offset(offset).limit(page_size).all()  # orden fijo: sin él, OFFSET/LIMIT repite o salta formatos entre páginas
    total_pages = (total_count + page_size - 1) // page_size
    
    # Convertir a diccionarios
    items = []
    for form in forms:
        form_dict = {
            "id": form.id,
            "title": form.title,
            "format_type": form.format_type.value if hasattr(form.format_type, 'value') else str(form.format_type),
            "is_enabled": form.is_enabled,
            "user_id": form.user_id,
            "description": form.description,
            "created_at": form.created_at.isoformat() if form.created_at else None,
            "id_category": form.id_category,
            "category": {
                "id": form.category.id,
                "parent_id": form.category.parent_id,
                "is_expanded": form.category.is_expanded,
                "color": form.category.color,
                "updated_at": form.category.updated_at.isoformat() if form.category.updated_at else None,
                "name": form.category.name,
                "description": form.category.description,
                "order": form.category.order,
                "icon": form.category.icon,
                "created_at": form.category.created_at.isoformat()
            } if form.category else None
        }
        items.append(form_dict)
    
    return {
        "items": items,
        "total": total_count,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages,
        "category_id": category_id,
        "include_subcategories": include_subcategories
    }
   
@router.get("/categories/{category_id}/user_completed_forms")
def get_user_completed_forms_by_category_endpoint(
    category_id: int,
    page: int = 1,
    page_size: int = 30,
    include_subcategories: bool = Query(False),
    exclude_service_forms: bool = Query(False),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Retorna los formularios de una categoría que han sido COMPLETADOS/RESPONDIDOS por el usuario autenticado.

    - **category_id**: ID de la categoría
    - **page**: Número de página (por defecto 1)
    - **page_size**: Cantidad de registros por página (por defecto 30, máximo 100)
    - **include_subcategories**: Incluir formularios de subcategorías (por defecto False)
    - **Requiere autenticación.**
    """
    
    if page_size > 100:
        page_size = 100
    
    offset = (page - 1) * page_size
    
    # Determinar IDs de categorías a buscar
    if not include_subcategories:
        category_ids = [category_id]
    else:
        def get_all_descendant_ids(cat_id):
            ids = [cat_id]
            children = db.query(FormCategory).filter(FormCategory.parent_id == cat_id).all()
            for child in children:
                ids.extend(get_all_descendant_ids(child.id))
            return ids
        
        category_ids = get_all_descendant_ids(category_id)
    
    # Query base: Formularios respondidos por el usuario Y en la categoría
    base_query = (
        db.query(Form)
        .join(Response, Form.id == Response.form_id)  # ← Join con Response en lugar de FormModerators
        .options(
            defer(Form.form_design),
            joinedload(Form.category)
        )
        .filter(Response.user_id == current_user.id)  # ← Solo respondidos por el usuario
        .filter(Form.id_category.in_(category_ids))  # ← Y en la categoría
        .distinct()  # ← Evitar duplicados si tiene múltiples respuestas al mismo form
    )
    
    if exclude_service_forms:
        # Los formatos de un servicio que vive en esta carpeta se muestran dentro
        # del servicio, no sueltos (el explorador pinta el servicio aparte).
        en_servicio = (
            select(GenericActivityFormLink.form_id)
            .join(GenericActivity, GenericActivity.id == GenericActivityFormLink.activity_id)
            .where(GenericActivity.category_id == category_id, GenericActivity.is_active.is_(True))
        )
        base_query = base_query.filter(~Form.id.in_(en_servicio))

    total_count = base_query.count()
    forms = base_query.order_by(Form.id.asc()).offset(offset).limit(page_size).all()  # orden fijo: sin él, OFFSET/LIMIT repite o salta formatos entre páginas
    total_pages = (total_count + page_size - 1) // page_size
    
    # Convertir a diccionarios (mismo formato que user_forms)
    items = []
    for form in forms:
        form_dict = {
            "id": form.id,
            "title": form.title,
            "format_type": form.format_type.value if hasattr(form.format_type, 'value') else str(form.format_type),
            "is_enabled": form.is_enabled,
            "user_id": form.user_id,
            "description": form.description,
            "created_at": form.created_at.isoformat() if form.created_at else None,
            "id_category": form.id_category,
            "category": {
                "id": form.category.id,
                "parent_id": form.category.parent_id,
                "is_expanded": form.category.is_expanded,
                "color": form.category.color,
                "updated_at": form.category.updated_at.isoformat() if form.category.updated_at else None,
                "name": form.category.name,
                "description": form.category.description,
                "order": form.category.order,
                "icon": form.category.icon,
                "created_at": form.category.created_at.isoformat()
            } if form.category else None
        }
        items.append(form_dict)
    
    return {
        "items": items,
        "total": total_count,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages,
        "category_id": category_id,
        "include_subcategories": include_subcategories
    }
    
@router.get("/api/forms/{form_id}/response/{response_id}/details")
async def get_response_details_json(
    form_id: int,
    response_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Endpoint API que devuelve los detalles de una respuesta en formato JSON.
    Para ser consumido por el frontend Astro.

    SECURITY: requiere autenticación y que el usuario tenga visibilidad sobre
    la respuesta (dueño, admin/creator, aprobador asignado o consultor con
    asignación que la cubra). Antes era público.
    """
    from app.core.permissions import can_user_view_response

    if not can_user_view_response(current_user, response_id, db):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="No tiene permiso para ver esta respuesta",
        )

    try:
        # Obtener la respuesta específica
        stmt = (
            select(Response)
            .where(
                Response.id == response_id,
                Response.form_id == form_id
            )
            .options(
                joinedload(Response.answers).joinedload(Answer.question),
                joinedload(Response.approvals).joinedload(ResponseApproval.user),
                joinedload(Response.form),
                joinedload(Response.user)  # ✅ AGREGAR ESTA LÍNEA
            )
        )
        
        response = db.execute(stmt).unique().scalar_one_or_none()
        
        if not response:
            raise HTTPException(status_code=404, detail="Respuesta no encontrada")
        
        # Obtener el estado de aprobación
        approval_result = get_response_approval_status(response.approvals)
        
        # Procesar las aprobaciones
        processed_approvals = []
        for approval in response.approvals:
            user_info = approval.user
            processed_approvals.append({
                'approval_id': approval.id,
                'sequence_number': approval.sequence_number,
                'is_mandatory': approval.is_mandatory,
                'reconsideration_requested': approval.reconsideration_requested,
                'status': approval.status.value,
                'reviewed_at': approval.reviewed_at.isoformat() if approval.reviewed_at else None,
                'message': approval.message,
                'user': {
                    'name': user_info.name,
                    'email': user_info.email,
                    'nickname': user_info.nickname,
                    'num_document': user_info.num_document
                }
            })
        
        # Ordenar aprobaciones por sequence_number
        processed_approvals.sort(key=lambda x: x.get('sequence_number', 0))
        
        # Procesar respuestas del formulario
        form_answers = []
        for answer in response.answers:
            form_answers.append({
                'question_text': answer.question.question_text,
                'answer_text': answer.answer_text,
                'question_type': answer.question.question_type,
                'file_path': answer.file_path
            })
        
        # ✅ NUEVA SECCIÓN: Procesar información del usuario que respondió
        responded_by = None
        if response.user:
            responded_by = {
                'id': response.user.id,
                'name': response.user.name,
                'email': response.user.email,
                'nickname': response.user.nickname,
                'num_document': response.user.num_document
            }
        
        # Preparar respuesta JSON
        response_data = {
            'response_id': response.id,
            'submitted_at': response.submitted_at.isoformat() if response.submitted_at else None,
            'approval_status': approval_result["status"],
            'message': approval_result["message"],
            'responded_by': responded_by,  # ✅ AGREGAR ESTA LÍNEA
            'form': {
                'id': response.form.id,
                'title': response.form.title,
                'description': response.form.description
            },
            'approvals': processed_approvals,
            'answers': form_answers
        }
        
        return response_data
        
    except HTTPException:
        raise
    except Exception as e:
        logging.error(f"Error al obtener detalles de respuesta: {e}", exc_info=True)
        raise HTTPException(
            status_code=500,
            detail="Error interno del servidor"
        )

@router.put("/forms/{form_id}/basic-info")
def update_form_basic_info(
    form_id: int,
    form_data: UpdateFormBasicInfo,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Actualiza el título, descripción y/o tipo de formato de un formulario.
    Solo el propietario del formulario puede realizar esta acción.
    """
    # SECURITY (IDOR H): el docstring decía "Solo el propietario" pero el código
    # nunca lo comprobaba (`current_user is None` es código muerto). Ahora se
    # exige gestión del formato (admin/creator/dueño).
    from app.core.permissions import can_user_manage_form
    if not can_user_manage_form(current_user, form_id, db):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="No tienes permiso para actualizar este formulario"
        )

    # Buscar el formulario
    form = db.query(Form).filter(Form.id == form_id).first()
    if not form:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Formulario no encontrado"
        )

    # Validar que al menos un campo esté presente
    if form_data.title is None and form_data.description is None and form_data.format_type is None and form_data.project_id is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Debe proporcionar al menos un campo para actualizar"
        )

    # Actualizar los campos proporcionados
    if form_data.title is not None:
        new_title = form_data.title.strip()
        if not new_title:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="El título del formato no puede estar vacío",
            )
        # Nombre único: ningún OTRO formato puede tener el mismo título
        # (case-insensitive, sin espacios sobrantes).
        clash = (
            db.query(Form.id)
            .filter(
                func.lower(func.trim(Form.title)) == new_title.lower(),
                Form.id != form_id,
            )
            .first()
        )
        if clash:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Ya existe otro formato con ese nombre",
            )
        form.title = new_title.upper().strip()

    if form_data.description is not None:
        form.description = form_data.description.upper().strip() if form_data.description else form_data.description
    
    if form_data.format_type is not None:
        form.format_type = form_data.format_type

    if form_data.project_id is not None:
        form.project_id = form_data.project_id

    db.commit()
    db.refresh(form)
    cache_listas.invalidar()

    return {
        "message": "Información del formulario actualizada correctamente",
        "form_id": form.id,
        "title": form.title,
        "description": form.description,
        "format_type": form.format_type.value
    }


@router.patch("/forms/{form_id}/status")
def update_form_status(
    form_id: int,
    status_update: FormStatusUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Endpoint para habilitar o deshabilitar un formulario.
    Solo usuarios con rol ADMIN pueden usar este endpoint.
    """
    # Validar que el usuario sea administrador
    if current_user.user_type.name != UserType.admin.name:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only administrators can enable or disable forms"
        )
    
    # Guía v3 §6.4: desactivar formato consumido no se puede
    if not status_update.is_enabled:
        from app.services.integrity import check_can_delete_form
        check = check_can_delete_form(db, form_id)
        if not check["allowed"]:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail={"message": check["message"], "consumers": check["consumers"]})

    resultado = toggle_form_status(db, form_id, status_update.is_enabled)
    cache_listas.invalidar()
    return resultado


@router.get("/{form_id}/draft")
def get_form_draft(
    form_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """¿Este formato está en borrador?

    Consulta barata para pintar el interruptor sin traerse el formato entero.
    """
    form = db.query(Form).filter(Form.id == form_id).first()
    if not form:
        raise HTTPException(status_code=404, detail="Formato no encontrado")
    return {
        "id": form.id,
        "is_draft": not form.is_enabled,
        "is_enabled": bool(form.is_enabled),
        # Solo el dueño (o un admin) puede cambiarlo, así el cliente sabe si
        # mostrar el interruptor o solo el estado.
        "can_edit": (
            form.user_id == current_user.id
            or current_user.user_type.name == UserType.admin.name
        ),
    }


@router.patch("/{form_id}/draft")
def set_form_draft(
    form_id: int,
    payload: FormDraftUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Dejar el formato en BORRADOR, o sacarlo de borrador.

    Borrador = `is_enabled = false`: el formato existe y se puede seguir
    diseñando, pero nadie lo puede diligenciar. Es el estado en el que el
    creador lo deja mientras espera que el administrador le cree los campos que
    solicitó.

    A diferencia de `/forms/{id}/status` —que es una acción administrativa sobre
    cualquier formato—, aquí el CREADOR puede hacerlo sobre lo SUYO, que es la
    única forma de que el flujo de solicitud de campos funcione sin depender del
    administrador para cada paso.
    """
    form = db.query(Form).filter(Form.id == form_id).first()
    if not form:
        raise HTTPException(status_code=404, detail="Formato no encontrado")

    es_admin = current_user.user_type.name == UserType.admin.name
    if form.user_id != current_user.id and not es_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Solo el creador del formato (o un administrador) puede dejarlo en borrador"
        )

    form.is_enabled = not payload.is_draft
    db.commit()
    db.refresh(form)

    return {
        "id": form.id,
        "title": form.title,
        "is_draft": not form.is_enabled,
        "is_enabled": form.is_enabled,
        "message": (
            "El formato quedó en borrador: nadie puede diligenciarlo por ahora"
            if not form.is_enabled
            else "El formato salió de borrador y ya se puede diligenciar"
        ),
    }


@router.get("/by-question/{question_id}", response_model=List[FormResponseBitacora])
def get_forms_by_question(question_id: int, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """
    Devuelve todos los formularios que contienen la pregunta con el ID especificado.
    """
    if str(current_user.user_type.value) not in ["admin", "creator"]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="No tienes permisos para acceder a las palabras clave."
        )

    # Buscar la pregunta
    question = db.query(Question).filter(Question.id == question_id).first()
    if not question:
        raise HTTPException(status_code=404, detail="Pregunta no encontrada.")

    # Acceder a los formularios relacionados (gracias a la relación many-to-many)
    forms = question.forms

    if not forms:
        raise HTTPException(status_code=404, detail="Esta pregunta no pertenece a ningún formulario.")

    return forms


INSTRUCTIVOS_FOLDER = "./form_instructivos"
MAX_INSTRUCTIVO_SIZE = 50 * 1024 * 1024  # 50 MB: los instructivos pueden ser video
os.makedirs(INSTRUCTIVOS_FOLDER, exist_ok=True)
ALLOWED_UPLOAD_DIR = os.path.realpath(INSTRUCTIVOS_FOLDER)
# ==================== SUBIR INSTRUCTIVO ====================
@router.put("/{form_id}/upload-instructivos")
async def upload_form_instructivos(
    form_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    files: List[UploadFile] = File(..., description="Archivos de instructivos (cualquier tipo)"),
    descriptions: str = FastAPIForm(..., description="JSON array con descripciones para cada archivo")
):
    """
    Sube múltiples archivos de instructivos para un formulario.
    Acepta cualquier tipo de archivo (PDF, DOC, imágenes, videos, etc.) sin límite de tamaño.
    
    - **form_id**: ID del formulario
    - **files**: Lista de archivos
    - **descriptions**: JSON string con array de descripciones (una por archivo)
    
    Ejemplo de descriptions:
    ["Guía de llenado en PDF", "Video tutorial", "Ejemplo en imagen"]
    """
    try:
        # Verificar que el usuario está autenticado

        # 1. Buscar el formulario
        form = db.query(Form).filter(Form.id == form_id).first()
        
        if not form:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Form with id {form_id} not found"
            )
        
        # 2. Verificar que el usuario es el dueño del formulario
        if form.user_id != current_user.id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You don't have permission to modify this form"
            )

        # 3. Parsear las descripciones
        try:
            descriptions_list = json.loads(descriptions)
            if not isinstance(descriptions_list, list):
                raise ValueError("Descriptions must be a JSON array")
        except json.JSONDecodeError:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid JSON format for descriptions"
            )

        # 4. Validar que hay la misma cantidad de archivos y descripciones
        if len(files) != len(descriptions_list):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Number of files ({len(files)}) must match number of descriptions ({len(descriptions_list)})"
            )

        # 5. Obtener la lista existente de instructivos (si hay)
        existing_instructivos = []
        if form.instructivo_url:
            try:
                # Si ya existe, intentar parsear como JSON
                if isinstance(form.instructivo_url, str):
                    existing_instructivos = json.loads(form.instructivo_url)
                elif isinstance(form.instructivo_url, list):
                    existing_instructivos = form.instructivo_url
            except:
                # Si falla, empezar con lista vacía
                existing_instructivos = []

        # 6. Procesar cada archivo
        new_instructivos = []
        uploaded_files_info = []
        rejected_files = []

        for idx, (file, description) in enumerate(zip(files, descriptions_list)):
            # Validar que el archivo no esté vacío
            if not file.filename:
                continue

            # Auditoría 20-nov #9: tipo real por magic bytes (documentos, imágenes,
            # Office y video), la extensión sale de ahí y no del nombre del
            # cliente, y se escribe por trozos con tope de 50 MB.
            head = await file.read(UPLOAD_HEAD)
            detected = detect_upload_type(head, file.filename, extras=True)
            if detected is None:
                rejected_files.append({"name": file.filename, "reason": "Tipo de archivo no permitido"})
                continue
            mime, file_extension = detected

            try:
                # Generar nombre único para el archivo
                unique_filename = f"instructivo_{form_id}_{uuid.uuid4()}{file_extension}"
                file_path = os.path.join(INSTRUCTIVOS_FOLDER, unique_filename)

                # Guardar el archivo
                try:
                    size = await save_upload_limited(file, file_path, head, MAX_INSTRUCTIVO_SIZE)
                except HTTPException as he:
                    rejected_files.append({"name": file.filename, "reason": he.detail})
                    continue

                # Crear objeto de instructivo
                instructivo_obj = {
                    "url": file_path,
                    "description": description.strip() if description else "Sin descripción",
                    "original_name": file.filename,
                    "file_type": mime,
                    "size": size
                }

                new_instructivos.append(instructivo_obj)
                uploaded_files_info.append({
                    "name": file.filename,
                    "size": size,
                    "type": mime
                })
                
                logger.info(f"✅ Archivo {idx + 1} guardado: {file_path}")
                
            except Exception as e:
                # Si falla la subida de un archivo, continuar con los demás
                logger.error(f"⚠️ Error al subir archivo {file.filename}: {str(e)}")
                continue

        if rejected_files and not new_instructivos:
            raise HTTPException(
                status_code=415,
                detail="No se subió ningún instructivo: "
                + "; ".join(f"{r['name']} ({r['reason']})" for r in rejected_files),
            )

        # 7. Combinar instructivos existentes con los nuevos
        all_instructivos = existing_instructivos + new_instructivos

        # 8. Guardar en la base de datos como JSON
        form.instructivo_url = json.dumps(all_instructivos, ensure_ascii=False)
        db.commit()
        db.refresh(form)

        return {
            "message": f"{len(new_instructivos)} instructivo(s) uploaded successfully",
            "form_id": form_id,
            "uploaded_count": len(new_instructivos),
            "total_instructivos": len(all_instructivos),
            "uploaded_files": uploaded_files_info,
            "rejected_files": rejected_files,
            "all_instructivos": all_instructivos
        }

    except HTTPException as e:
        raise e
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Unexpected error"
        )

# ==================== OBTENER INSTRUCTIVOS ====================

@router.get("/{form_id}/instructivos")
async def get_form_instructivos(
    form_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Obtiene la lista de instructivos de un formulario.

    SECURITY (ID-005): requiere autenticación (lectura para diligenciamiento).
    """
    try:
        form = db.query(Form).filter(Form.id == form_id).first()
        
        if not form:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Form with id {form_id} not found"
            )

        instructivos = []
        if form.instructivo_url:
            try:
                if isinstance(form.instructivo_url, str):
                    instructivos = json.loads(form.instructivo_url)
                elif isinstance(form.instructivo_url, list):
                    instructivos = form.instructivo_url
            except:
                instructivos = []

        return {
            "form_id": form_id,
            "instructivos": instructivos,
            "count": len(instructivos)
        }

    except HTTPException as e:
        raise e
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Unexpected error"
        )


# ==================== ENDPOINT 2: GUARDAR MENSAJE DE ALERTA ====================

@router.put("/{form_id}/update-alert-message")
async def update_form_alert_message(
    form_id: int,
    request: AlertMessageRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Actualiza el mensaje de alerta de un formulario.
    
    - **form_id**: ID del formulario
    - **alert_message**: Texto del mensaje de alerta
    """
    try:
        # Verificar que el usuario está autenticado

        # 1. Buscar el formulario
        form = db.query(Form).filter(Form.id == form_id).first()
        
        if not form:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Form with id {form_id} not found"
            )
        
        # 2. Verificar que el usuario es el dueño del formulario
        if form.user_id != current_user.id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You don't have permission to modify this form"
            )

        # 3. Validar que el mensaje no esté vacío (opcional, puedes quitarlo si quieres permitir vacío)
        if not request.alert_message or request.alert_message.strip() == "":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Alert message cannot be empty"
            )

        # 4. Actualizar el mensaje de alerta
        form.alert_message = request.alert_message.strip()
        db.commit()
        db.refresh(form)

        logger.info(f"✅ Mensaje de alerta actualizado para el form {form_id}")

        return {
            "message": "Alert message updated successfully",
            "form_id": form_id,
            "alert_message": form.alert_message
        }

    except HTTPException as e:
        raise e
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Unexpected error"
        )

@router.get("/files/download-instructivo")
async def download_instructivo(
    file_path: str = Query(..., description="Ruta o nombre del archivo instructivo"),
    current_user: User = Depends(get_current_user)
):
    """
    Descarga un archivo instructivo.

    🔒 Seguridad:
    - Solo se permite descargar archivos dentro de ALLOWED_UPLOAD_DIR.
    - Se reduce la entrada al nombre del archivo (basename) para evitar
      ataques de path traversal (ej. '/app/crud.py', '../../etc/passwd').
    - Se resuelve la ruta absoluta y se valida con pathlib.is_relative_to().
    - Se rechazan symlinks, directorios y rutas no regulares.
    """
    try:

        # ═══════════════════════════════════════════════════════════════════════
        # 🔒 VALIDACIÓN CONTRA PATH TRAVERSAL
        # ═══════════════════════════════════════════════════════════════════════

        # 1. Nombre sanitizado: solo basename, sin rutas absolutas, sin ".."
        #    Esto reduce la superficie de ataque: el cliente no puede elegir
        #    dónde buscar el archivo, solo qué archivo buscar dentro del
        #    directorio permitido.
        raw = (file_path or "").strip().replace("\\", "/")
        if not raw:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="file_path es requerido"
            )

        filename = os.path.basename(raw)

        # 2. Bloquear componentes peligrosos (por si el basename los contuviera)
        if (not filename
                or filename in ("", ".", "..")
                or "/" in filename
                or "\\" in filename
                or filename.startswith(".")
                or "\x00" in filename):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Nombre de archivo inválido"
            )

        # 3. Construir ruta candidata dentro del directorio permitido y
        #    resolverla a absoluta.
        base = Path(ALLOWED_UPLOAD_DIR).resolve()
        candidate = (base / filename).resolve()

        # 4. Confirmar que la ruta resuelta SIGUE dentro del directorio base
        #    (protege contra symlinks o casos extremos).
        try:
            candidate.relative_to(base)
        except ValueError:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Acceso denegado: ruta fuera del directorio permitido"
            )

        # 5. Debe existir y ser un archivo regular (no symlink ni directorio).
        if not candidate.exists():
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="File not found"
            )
        if candidate.is_symlink() or not candidate.is_file():
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="El recurso solicitado no es un archivo válido"
            )

        # ═══════════════════════════════════════════════════════════════════════

        return FileResponse(
            path=str(candidate),
            filename=filename,
            media_type='application/octet-stream',
            headers={"Content-Disposition": f'attachment; filename="{filename}"'}
        )

    except HTTPException:
        raise
    except Exception:
        # No filtrar detalles internos al cliente
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Error al descargar archivo"
        )
        
@router.get("/{form_id}/alert-message")
async def get_form_alert_message(
    form_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Obtiene el mensaje de alerta de un formulario.
    
    - **form_id**: ID del formulario
    """
    try:
        # Verificar que el usuario está autenticado

        # Buscar el formulario
        form = db.query(Form).filter(Form.id == form_id).first()
        
        if not form:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Form with id {form_id} not found"
            )

        # Retornar el mensaje de alerta (puede ser None o vacío)
        return {
            "form_id": form_id,
            "alert_message": form.alert_message,
            "has_alert": bool(form.alert_message and form.alert_message.strip())
        }

    except HTTPException as e:
        raise e
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Unexpected error"
        )
        
# ==================== OBTENER UN FORMULARIO (para ver detalles) ====================

@router.get("/get_form_details/{form_id}")
async def get_form_details(
    form_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Obtiene los detalles de un formulario específico.
    Incluyendo: título, descripción, instructivos, alert_message, etc.
    """
    try:
        form = db.query(Form).filter(Form.id == form_id).first()
        
        if not form:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Form with id {form_id} not found"
            )

        # Parsear instructivos si existen
        instructivos = []
        if form.instructivo_url:
            try:
                if isinstance(form.instructivo_url, str):
                    instructivos = json.loads(form.instructivo_url)
                elif isinstance(form.instructivo_url, list):
                    instructivos = form.instructivo_url
            except:
                instructivos = []

        return {
            "id": form.id,
            "title": form.title,
            "description": form.description,
            "alert_message": form.alert_message or "",
            "instructivos": instructivos,
            "created_at": form.created_at,
            "user_id": form.user_id,
            "is_enabled": form.is_enabled,
            "format_type": form.format_type
        }

    except HTTPException as e:
        raise e
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Unexpected error"
        )


# ==================== ELIMINAR UN INSTRUCTIVO ESPECÍFICO ====================

@router.delete("/{form_id}/instructivos/{instructivo_index}")
async def delete_instructivo(
    form_id: int,
    instructivo_index: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Elimina un instructivo específico de un formulario.
    
    - **form_id**: ID del formulario
    - **instructivo_index**: Índice del instructivo a eliminar (0, 1, 2, etc.)
    """
    try:
        # Verificar que el usuario está autenticado

        # 1. Buscar el formulario
        form = db.query(Form).filter(Form.id == form_id).first()
        
        if not form:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Form with id {form_id} not found"
            )
        
        # 2. Verificar que el usuario es el dueño
        if form.user_id != current_user.id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You don't have permission to modify this form"
            )

        # 3. Obtener instructivos actuales
        instructivos = []
        if form.instructivo_url:
            try:
                if isinstance(form.instructivo_url, str):
                    instructivos = json.loads(form.instructivo_url)
                elif isinstance(form.instructivo_url, list):
                    instructivos = form.instructivo_url
            except:
                instructivos = []

        # 4. Validar índice
        if instructivo_index < 0 or instructivo_index >= len(instructivos):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Instructivo index {instructivo_index} out of range"
            )

        # 5. Obtener el archivo a eliminar
        instructivo_to_delete = instructivos[instructivo_index]
        file_path = instructivo_to_delete.get("url")

        # 6. Eliminar el archivo del servidor (si existe)
        if file_path and os.path.exists(file_path):
            try:
                os.remove(file_path)
                logger.info(f"✅ Archivo eliminado del servidor: {file_path}")
            except Exception as e:
                logger.error(f"⚠️ Error al eliminar archivo: {str(e)}")
                # No interrumpimos si falla la eliminación del archivo

        # 7. Eliminar de la lista
        instructivos.pop(instructivo_index)

        # 8. Guardar cambios
        form.instructivo_url = json.dumps(instructivos, ensure_ascii=False)
        db.commit()
        db.refresh(form)

        logger.info(f"✅ Instructivo {instructivo_index} eliminado del form {form_id}")

        return {
            "message": "Instructivo eliminado correctamente",
            "form_id": form_id,
            "instructivos_restantes": instructivos,
            "total_instructivos": len(instructivos)
        }

    except HTTPException as e:
        raise e
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Unexpected error"
        )


# ==================== ELIMINAR MENSAJE DE ALERTA ====================

@router.delete("/{form_id}/alert-message")
async def delete_alert_message(
    form_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Elimina el mensaje de alerta de un formulario.
    
    - **form_id**: ID del formulario
    """
    try:
        # Verificar que el usuario está autenticado

        # 1. Buscar el formulario
        form = db.query(Form).filter(Form.id == form_id).first()
        
        if not form:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Form with id {form_id} not found"
            )
        
        # 2. Verificar que el usuario es el dueño
        if form.user_id != current_user.id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You don't have permission to modify this form"
            )

        # 3. Verificar que existe un mensaje
        if not form.alert_message:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="No alert message to delete"
            )

        # 4. Eliminar el mensaje
        form.alert_message = None
        db.commit()
        db.refresh(form)

        logger.info(f"✅ Mensaje de alerta eliminado del form {form_id}")

        return {
            "message": "Alert message deleted successfully",
            "form_id": form_id,
            "alert_message": ""
        }

    except HTTPException as e:
        raise e
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Unexpected error"
        )
        
@router.post(
    "/movimientos",
    response_model=FormMovimientoResponse,
    status_code=status.HTTP_201_CREATED
)
def create_form_movimiento_endpoint(
    movimiento: FormMovimientoBase,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Crear un nuevo movimiento.

    Solo usuarios con rol `creator` o `admin` pueden crear movimientos.
    """
    if current_user.user_type.name not in [UserType.creator.name, UserType.admin.name]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User does not have permission to create movimientos"
        )

    return create_form_movimiento(
        db=db,
        movimiento=movimiento,
        user_id=current_user.id
    )


def _user_can_view_movimiento(user: User, mov) -> bool:
    """Reglas de visibilidad de un movimiento:
    - admin: ve todos
    - dueño (creador del movimiento): ve el suyo
    - usuario en la lista de visores (allowed_user_ids): ve ese
    """
    if user.user_type.name == UserType.admin.name:
        return True
    if mov.user_id == user.id:
        return True
    return user.id in (mov.allowed_user_ids or [])


@router.get("/movimientos/all", response_model=List[dict])
def get_form_movimientos_endpoint(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Lista los movimientos que el usuario actual puede VER.

    - admin: todos
    - dueño: los que creó
    - cualquier usuario asignado como visor: solo esos
    """
    is_admin = current_user.user_type.name == UserType.admin.name

    rows = (
        db.query(
            FormMovimientos.id,
            FormMovimientos.title,
            FormMovimientos.description,
            FormMovimientos.user_id,
            FormMovimientos.allowed_user_ids,
        )
        .filter(FormMovimientos.is_enabled == True)
        .order_by(FormMovimientos.created_at.desc())
        .all()
    )

    return [
        {
            "id": m.id,
            "title": m.title,
            "description": m.description,
            # Solo el creador (dueño) puede editar/eliminar; el frontend usa esto
            # para mostrar Editar/Eliminar. Los visores solo ven "Visualizar".
            "is_owner": m.user_id == current_user.id,
        }
        for m in rows
        if is_admin
        or m.user_id == current_user.id
        or current_user.id in (m.allowed_user_ids or [])
    ]
def get_question_labels_from_form_design(form_design: list) -> dict:
    labels = {}

    if not form_design:
        return labels

    def extract(elements):
        for element in elements:
            if not isinstance(element, dict):
                continue

            question_id = element.get("id_question")
            props = element.get("props", {})

            if question_id and "label" in props:
                labels[question_id] = props["label"]

            # 👈 entrar en children (repeaters)
            children = element.get("children", [])
            if children:
                extract(children)

    extract(form_design)
    return labels
# ─────────────────────────────────────────────────────────────────────────────
# Helpers para el modo paginado del consolidado de movimientos.
# La consolidación (filas planas, columnas fusionadas por alias, totales) se
# arma en el SERVIDOR para que al cliente solo le llegue la página pedida + los
# totales calculados sobre TODO el conjunto filtrado (no solo la página visible).
# ─────────────────────────────────────────────────────────────────────────────
def _movimiento_to_number(value):
    """Convierte un answer_text a número para totalizar columnas numéricas.

    Mismas reglas que el lector de la web (parseNumeroFormateado):
    "COP $ 12.000" → 12000, "12.000" → 12000 (punto de miles solo si separa
    grupos de tres), "1.234,56" → 1234.56, "41.5" → 41.5, "30 %" → 0.3.
    Devuelve None si el valor no es numérico (se ignora en la suma).
    """
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value).strip().upper()
    if s == "":
        return None
    es_porcentaje = "%" in s
    s = s.replace("%", "")
    # Un código de moneda son 3 letras solas ("COP $ 12.000", "12000COP"). Otras letras,
    # o un guion después, son un código ("PED-1001"), no una cifra: antes daba -1001.
    if re.search(r"[A-Z]", re.sub(r"(?<![A-Z])[A-Z]{3}(?![A-Z-])", "", s)):
        return None
    s = re.sub(r"[A-Z]{3}", "", s)
    s = re.sub(r"[$€£¥₹\s]", "", s)
    if s == "":
        return None
    negativo = s.startswith("-")
    if negativo:
        s = s[1:]
    if "," in s:
        s = s.replace(".", "").replace(",", ".")
    elif re.fullmatch(r"[1-9]\d{0,2}(\.\d{3})+", s):
        s = s.replace(".", "")
    try:
        n = float(s)
    except (TypeError, ValueError):
        return None
    if negativo:
        n = -n
    return n / 100 if es_porcentaje else n


def _build_movimiento_consolidado(result, page, page_size, date_from, date_to,
                                   search, alias, last_only, cap=200,
                                   orden_preguntas=None):
    """Aplana, filtra, totaliza y pagina el consolidado de un movimiento.

    `result` es la estructura anidada forms->responses->answers ya construida.
    Devuelve columns (con type/totalize), rows de la página, totals del conjunto
    filtrado completo, aliases disponibles y metadatos de paginación.
    """
    from datetime import datetime

    # 1) Aplanar: una fila por respuesta
    flat_rows = []
    alias_names = set()
    for form in result:
        for resp in form["responses"]:
            flat_rows.append({
                "form_id": form["form_id"],
                "form_title": form["form_title"],
                "form_alias": form.get("form_alias"),
                "response_id": resp["response_id"],
                "submitted_at": resp["submitted_at"],
                "answers": resp["answers"],
            })
            for a in resp["answers"]:
                if a.get("alias") and a["alias"].get("name"):
                    alias_names.add(a["alias"]["name"])

    # 2) Construir columnas (los campos del mismo alias se fusionan en una sola).
    #    Si hay filtro de alias, solo se muestra esa columna (mismo criterio que
    #    usaba el cliente).
    columns = []
    alias_index = {}
    seen_question = set()
    col_types = {}  # key -> set de question_type
    for row in flat_rows:
        for a in row["answers"]:
            alias_name = a["alias"]["name"] if a.get("alias") else None
            if alias and alias_name != alias:
                continue
            qtype = (a.get("question_type") or "text")
            if alias_name:
                if alias_name in alias_index:
                    col = columns[alias_index[alias_name]]
                    if a["question_id"] not in col["question_ids"]:
                        col["question_ids"].append(a["question_id"])
                else:
                    alias_index[alias_name] = len(columns)
                    key = f"alias:{alias_name}"
                    columns.append({
                        "key": key,
                        "label": alias_name,
                        "is_alias": True,
                        "form_id": None,
                        "form_title": None,
                        "question_ids": [a["question_id"]],
                    })
                    col_types[key] = set()
                col_types[f"alias:{alias_name}"].add(qtype)
            else:
                if a["question_id"] in seen_question:
                    continue
                seen_question.add(a["question_id"])
                key = f"q:{a['question_id']}"
                columns.append({
                    "key": key,
                    "label": a["question_text"],
                    "is_alias": False,
                    "form_id": row["form_id"],
                    "form_title": row["form_title"],
                    "question_ids": [a["question_id"]],
                })
                col_types[key] = {qtype}


    # ── Orden de las columnas ──────────────────────────────────────────────
    # El de la vista conjunta: el orden en que se eligieron los campos al
    # crearla (`forms_movimientos.question_ids`). Antes las columnas salian en
    # el orden en que la base devolvia las answers —que no es ninguno en
    # particular—, asi que "nombre, apellido, celular" se veia revuelto.
    #
    # Una columna de alias fusiona varios campos: se ubica en la posicion del
    # primero de ellos. Lo que no este en la lista queda al final, y el sort es
    # estable, asi que entre iguales se conserva el orden de aparicion.
    if orden_preguntas:
        posiciones = {}
        for i, qid in enumerate(orden_preguntas):
            try:
                posiciones[int(qid)] = i
            except (TypeError, ValueError):
                continue

        def _posicion_de_columna(col):
            idxs = [posiciones[q] for q in col["question_ids"] if q in posiciones]
            return min(idxs) if idxs else len(posiciones)

        columns.sort(key=_posicion_de_columna)

    for col in columns:
        types = col_types.get(col["key"], set())
        if types == {"number"}:
            col["type"] = "number"
        elif len(types) > 1:
            col["type"] = "mixed"
        else:
            col["type"] = next(iter(types)) if types else "text"
        col["totalize"] = col["type"] == "number"

    # 3) Filtros sobre las filas
    def _parse_day(s, end_of_day=False):
        if not s:
            return None
        raw = str(s).strip()
        # Intentar formato datetime completo (YYYY-MM-DDTHH:MM o YYYY-MM-DDTHH:MM:SS)
        for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M"):
            try:
                return datetime.strptime(raw, fmt)
            except (TypeError, ValueError):
                continue
        # Fallback: solo fecha (YYYY-MM-DD)
        try:
            d = datetime.strptime(raw[:10], "%Y-%m-%d")
        except (TypeError, ValueError):
            return None
        if end_of_day:
            return d.replace(hour=23, minute=59, second=59, microsecond=999999)
        return d

    dt_from = _parse_day(date_from)
    dt_to = _parse_day(date_to, end_of_day=True)
    # Normalizar a naive para evitar "can't compare offset-naive and offset-aware"
    if dt_from and dt_from.tzinfo is not None:
        dt_from = dt_from.replace(tzinfo=None)
    if dt_to and dt_to.tzinfo is not None:
        dt_to = dt_to.replace(tzinfo=None)
    search_lower = search.lower() if search else None

    def _strip_tz(dt):
        return dt.replace(tzinfo=None) if dt and hasattr(dt, 'tzinfo') and dt.tzinfo is not None else dt

    # "Solo el más reciente" se evalúa sobre el conjunto completo, igual que antes.
    if last_only and flat_rows:
        flat_rows = [max(flat_rows, key=lambda r: _strip_tz(r["submitted_at"]) or datetime.min)]

    def _keep(row):
        sa = _strip_tz(row["submitted_at"])
        if dt_from and sa and sa < dt_from:
            return False
        if dt_to and sa and sa > dt_to:
            return False
        if search_lower:
            hit = any(
                search_lower in str(a.get("answer_text") or "").lower()
                for a in row["answers"]
            )
            if not hit:
                return False
        return True

    filtered = [r for r in flat_rows if _keep(r)]
    filtered.sort(key=lambda r: _strip_tz(r["submitted_at"]) or datetime.min)

    # 4) Totales sobre TODO el conjunto filtrado (no solo la página)
    totals = {}
    for col in columns:
        if not col["totalize"]:
            continue
        acc = 0.0
        any_num = False
        for row in filtered:
            amap = {a["question_id"]: a.get("answer_text") for a in row["answers"]}
            val = None
            for qid in col["question_ids"]:
                if qid in amap:
                    val = amap[qid]
                    break
            num = _movimiento_to_number(val)
            if num is not None:
                acc += num
                any_num = True
        if any_num:
            totals[col["key"]] = acc

    # 5) Paginación
    page = max(1, page or 1)
    page_size = min(cap, max(1, page_size or 50))
    total_rows = len(filtered)
    total_pages = (total_rows + page_size - 1) // page_size if total_rows else 1
    start = (page - 1) * page_size
    page_rows = filtered[start:start + page_size]

    rows_out = []
    for row in page_rows:
        amap = {a["question_id"]: a for a in row["answers"]}
        values = {}
        files = {}
        for col in columns:
            cell_val = None
            cell_file = None
            for qid in col["question_ids"]:
                if qid in amap:
                    cell_val = amap[qid].get("answer_text")
                    cell_file = amap[qid].get("file_path")
                    break
            values[col["key"]] = cell_val
            if cell_file:
                files[col["key"]] = cell_file
        rows_out.append({
            "form_id": row["form_id"],
            "form_title": row["form_title"],
            "form_alias": row.get("form_alias"),
            "response_id": row["response_id"],
            "submitted_at": row["submitted_at"],
            "values": values,
            "files": files,
        })

    return {
        "columns": columns,
        "rows": rows_out,
        "totals": totals,
        "aliases": sorted(alias_names),
        "forms": [{"form_id": f["form_id"], "form_title": f["form_title"], "form_alias": f.get("form_alias")} for f in result],
        "pagination": {
            "page": page,
            "page_size": page_size,
            "total_rows": total_rows,
            "total_pages": total_pages,
        },
    }


def _etiquetas_y_titulos(db: Session, movimiento):
    """Etiquetas de pregunta (las del DISEÑO) y títulos de formato.

    Es lo único que el consolidado en SQL no puede sacar por su cuenta: la
    etiqueta que se ve en la tabla no es `questions.question_text` sino la que el
    diseñador le puso al campo, y esa vive dentro del JSON del diseño.

    Son unas pocas filas (un formato por cada uno de la vista), así que no pesa.
    """
    etiquetas, titulos = {}, {}
    formatos = db.query(Form).filter(Form.id.in_(movimiento.form_ids or [])).all()
    for form in formatos:
        titulos[form.id] = form.title
        for qid, label in get_question_labels_from_form_design(form.form_design or []).items():
            try:
                etiquetas[int(qid)] = label
            except (TypeError, ValueError):
                continue
    return etiquetas, titulos


def _collect_movimiento_result(db: Session, movimiento):
    """Arma la estructura anidada forms->responses->answers de un movimiento.

    Aplica el alias por pregunta (alias_groups) y por formato (form_aliases).
    Reutilizado por la consulta paginada y por la exportación a Excel.
    """
    forms = db.query(Form).filter(Form.id.in_(movimiento.form_ids)).all()

    alias_by_question = {}
    for grupo in (movimiento.alias_groups or []):
        alias_info = {
            "id": None,
            "name": grupo.get("name"),
            "description": grupo.get("description"),
        }
        for qid in (grupo.get("question_ids") or []):
            alias_by_question[qid] = alias_info

    alias_by_form = {}
    for fa in (movimiento.form_aliases or []):
        if fa.get("form_id") is not None and fa.get("alias"):
            alias_by_form[fa["form_id"]] = fa["alias"]

    result = []
    for form in forms:
        question_labels = get_question_labels_from_form_design(form.form_design or [])

        # UNA consulta por formato, no una por respuesta.
        #
        # Antes esto era un N+1 de libro: se traían todas las respuestas del
        # formato y, dentro del bucle, una consulta por cada una para sus
        # answers. Peor todavía, se pedían objetos ORM completos y luego se leía
        # `a.question`, que disparaba OTRA consulta por cada answer. Con un
        # formato de 10.000 envíos eran decenas de miles de consultas y todos
        # esos objetos vivos a la vez: es la vía rápida a quedarse sin RAM.
        #
        # Aquí se piden de una sola vez las columnas que se usan, con la
        # pregunta unida en la misma fila, y el agrupado se hace en Python.
        # El orden es explícito —del envío más viejo al más nuevo— porque antes
        # quedaba al criterio de la base.
        filas = (
            db.query(
                Answer.response_id,
                Answer.question_id,
                Answer.answer_text,
                Answer.file_path,
                Question.question_text,
                Question.question_type,
                Response.submitted_at,
            )
            .join(Question, Question.id == Answer.question_id)
            .join(Response, Response.id == Answer.response_id)
            .filter(
                Response.form_id == form.id,
                Response.status == ResponseStatus.submitted,
                Answer.question_id.in_(movimiento.question_ids),
            )
            .order_by(Response.submitted_at.asc(), Response.id.asc(), Answer.id.asc())
            .all()
        )

        # Una entrada por respuesta, en el orden en que llegaron las filas. Las
        # respuestas sin ninguna answer de las preguntas del movimiento no
        # aparecen, igual que antes (aquí simplemente no producen filas).
        por_respuesta = {}
        for fila in filas:
            entrada = por_respuesta.get(fila.response_id)
            if entrada is None:
                entrada = {
                    "response_id": fila.response_id,
                    "submitted_at": fila.submitted_at,
                    "answers": [],
                }
                por_respuesta[fila.response_id] = entrada
            etiqueta = question_labels.get(fila.question_id, fila.question_text)
            entrada["answers"].append({
                "question_id": fila.question_id,
                "question_text": etiqueta,
                "question_label": etiqueta,
                "question_type": getattr(fila.question_type, "value", fila.question_type),
                "alias": alias_by_question.get(fila.question_id),
                "answer_text": fila.answer_text,
                "file_path": fila.file_path,
            })

        form_responses = list(por_respuesta.values())

        if form_responses:
            result.append({
                "form_id": form.id,
                "form_title": form.title,
                "form_alias": alias_by_form.get(form.id),
                "responses": form_responses,
            })

    return result


# ── Columnas extra de la tabla final: semáforo y observaciones ────────────
#
# La configuración (qué columnas se ven, fila completa o recuadro, al inicio o
# al final) vive en `forms_movimientos.row_marks_config`; el color y la
# observación de cada fila, en `forms_movimiento_row_marks`. Ambas cosas las
# puede cambiar cualquiera que pueda VER la vista conjunta.

_ROW_COLORS = ("rojo", "amarillo", "verde")


def _normalize_row_marks_config(raw) -> dict:
    cfg = raw
    if isinstance(cfg, str):
        try:
            cfg = json.loads(cfg)
        except (ValueError, TypeError):
            cfg = None
    if not isinstance(cfg, dict):
        cfg = {}
    color = cfg.get("color") if isinstance(cfg.get("color"), dict) else {}
    obs = cfg.get("obs") if isinstance(cfg.get("obs"), dict) else {}
    return {
        "color": {
            "enabled": bool(color.get("enabled")),
            "mode": "box" if color.get("mode") == "box" else "row",
            "position": "end" if color.get("position") == "end" else "start",
        },
        "obs": {
            "enabled": bool(obs.get("enabled")),
            "position": "start" if obs.get("position") == "start" else "end",
        },
    }


def _row_marks_of(db: Session, movimiento_id: int) -> dict:
    """{response_id: {"color", "observacion"}} de toda la vista. Son pocas
    filas (solo las que alguien marcó), así que se traen todas de una vez."""
    from app.models import FormMovimientoRowMark
    marks = db.query(FormMovimientoRowMark).filter(
        FormMovimientoRowMark.movimiento_id == movimiento_id
    ).all()
    return {m.response_id: {"color": m.color, "observacion": m.observacion} for m in marks}


def _attach_row_marks(db: Session, movimiento, payload: dict) -> dict:
    payload["row_config"] = _normalize_row_marks_config(movimiento.row_marks_config)
    rows = payload.get("rows") or []
    if rows:
        marks = _row_marks_of(db, movimiento.id)
        for r in rows:
            r["row_mark"] = marks.get(r.get("response_id"))
    return payload


def _get_visible_movimiento(db: Session, movement_id: int, user: User):
    mov = db.query(FormMovimientos).filter(
        FormMovimientos.id == movement_id,
        FormMovimientos.is_enabled == True
    ).first()
    if not mov:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Movimiento no encontrado")
    if not _user_can_view_movimiento(user, mov):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="No tienes permiso para ver este movimiento")
    return mov


class RowMarksConfigIn(_BaseModel):
    color: Optional[dict] = None
    obs: Optional[dict] = None


class RowMarkIn(_BaseModel):
    color: Optional[str] = None
    observacion: Optional[str] = None


@router.put("/movimientos/{movement_id}/row-config", status_code=status.HTTP_200_OK)
def update_movimiento_row_config(
    movement_id: int,
    body: RowMarksConfigIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Activa/configura las columnas de semáforo y observaciones de la vista."""
    mov = _get_visible_movimiento(db, movement_id, current_user)
    cfg = _normalize_row_marks_config({"color": body.color or {}, "obs": body.obs or {}})
    mov.row_marks_config = cfg
    db.commit()
    return {"row_config": cfg}


@router.put("/movimientos/{movement_id}/row-marks/{response_id}", status_code=status.HTTP_200_OK)
def upsert_movimiento_row_mark(
    movement_id: int,
    response_id: int,
    body: RowMarkIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Guarda el color y/o la observación de una fila. Solo se tocan los campos
    que vienen en el cuerpo; color "" o null lo quita."""
    from app.models import FormMovimientoRowMark
    mov = _get_visible_movimiento(db, movement_id, current_user)

    # La fila debe ser un envío de uno de los formatos de la vista.
    resp = db.query(Response.id, Response.form_id).filter(Response.id == response_id).first()
    if not resp or resp.form_id not in (mov.form_ids or []):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="El registro no pertenece a esta vista conjunta")

    sent = body.model_dump(exclude_unset=True) if hasattr(body, "model_dump") else body.dict(exclude_unset=True)
    color = sent.get("color", None)
    if "color" in sent:
        color = (color or "").strip().lower() or None
        if color is not None and color not in _ROW_COLORS:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Color no válido (rojo, amarillo o verde)")
    if "observacion" in sent and sent["observacion"] is not None:
        sent["observacion"] = sent["observacion"].strip()[:5000] or None

    mark = db.query(FormMovimientoRowMark).filter(
        FormMovimientoRowMark.movimiento_id == mov.id,
        FormMovimientoRowMark.response_id == response_id,
    ).first()
    if not mark:
        mark = FormMovimientoRowMark(movimiento_id=mov.id, response_id=response_id)
        db.add(mark)
    if "color" in sent:
        mark.color = color
    if "observacion" in sent:
        mark.observacion = sent["observacion"]
    mark.updated_by = current_user.id

    if mark.color is None and not mark.observacion:
        # Sin nada que guardar: no dejar filas vacías en la tabla.
        if mark.id is not None:
            db.delete(mark)
        else:
            db.expunge(mark)
        db.commit()
        return {"response_id": response_id, "row_mark": None}

    db.commit()
    return {"response_id": response_id, "row_mark": {"color": mark.color, "observacion": mark.observacion}}


@router.get(
    "/movimientos/{movement_id}/answers",
    status_code=status.HTTP_200_OK
)
def get_answers_by_movement(
    movement_id: int,
    page: Optional[int] = Query(None, description="Página (1-based). Si se omite, modo legacy anidado."),
    page_size: int = Query(50, ge=1, le=200),
    date_from: Optional[str] = Query(None, description="YYYY-MM-DD o YYYY-MM-DDTHH:MM inicio del rango"),
    date_to: Optional[str] = Query(None, description="YYYY-MM-DD o YYYY-MM-DDTHH:MM fin del rango"),
    search: Optional[str] = Query(None, description="Texto a buscar en las respuestas"),
    alias: Optional[str] = Query(None, description="Filtrar por un alias específico"),
    last_only: bool = Query(False, description="Solo el registro más reciente"),
    column_filters: Optional[str] = Query(None, description="Filtro por columna estilo Excel: JSON {col_key: [valores...]}"),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Respuestas consolidadas de un movimiento.

    - Sin `page`: modo legacy → estructura anidada {forms:[{responses:[{answers}]}]}.
    - Con `page`: modo paginado → {columns, rows, totals, aliases, pagination}.
      La consolidación, filtros, totales y paginación se calculan en el servidor.
    """
    movimiento = db.query(FormMovimientos).filter(
        FormMovimientos.id == movement_id,
        FormMovimientos.is_enabled == True
    ).first()

    if not movimiento:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Movimiento no encontrado"
        )

    # 🔐 Visibilidad por movimiento (admin / dueño / visor autorizado)
    if not _user_can_view_movimiento(current_user, movimiento):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="No tienes permiso para ver este movimiento"
        )

    paginated = page is not None

    if not movimiento.form_ids or not movimiento.question_ids:
        empty = {
            "movement_id": movimiento.id,
            "title": movimiento.title,
            "description": movimiento.description,
            "forms": [],
        }
        if paginated:
            empty.update({
                "columns": [],
                "rows": [],
                "totals": {},
                "distinct": {},   # consistencia con filtros por columna (movimiento vacio)
                "aliases": [],
                "pagination": {"page": 1, "page_size": page_size, "total_rows": 0, "total_pages": 1},
            })
            _attach_row_marks(db, movimiento, empty)
        return empty

    # ── Modo paginado: el consolidado lo calcula la BASE ───────────────────
    #
    # Va antes de `_collect_movimiento_result` a propósito: esa función trae a
    # memoria todas las respuestas y answers de todos los formatos de la vista
    # (medido: ~47 MB por petición con 60.000 answers), y era lo que dejaba sin
    # RAM al servidor. El camino en SQL no la necesita.
    #
    # Si el consolidado en SQL falla por cualquier motivo, se cae al camino de
    # siempre: es una vista que la gente usa todos los días y preferimos que
    # vaya lenta antes que caída. El fallo queda en el log.
    if paginated:
        try:
            from app.api.controllers.movimiento_sql import ConsolidadoSQL
            etiquetas, titulos = _etiquetas_y_titulos(db, movimiento)
            consolidado = ConsolidadoSQL(
                db, movimiento, etiquetas, titulos,
                page=page, page_size=page_size,
                date_from=date_from, date_to=date_to, search=search,
                alias=alias, last_only=last_only,
                column_filters=_parse_column_filters(column_filters),
            ).calcular()
            return _attach_row_marks(db, movimiento, {
                "movement_id": movimiento.id,
                "title": movimiento.title,
                "description": movimiento.description,
                **consolidado,
            })
        except Exception:
            logger.exception(
                "El consolidado en SQL falló para el movimiento %s; se usa el camino en Python",
                movimiento.id,
            )

    result = _collect_movimiento_result(db, movimiento)

    # Modo legacy: estructura anidada (compatibilidad con MovementDetailView)
    if not paginated:
        return {
            "movement_id": movimiento.id,
            "title": movimiento.title,
            "description": movimiento.description,
            # Orden en que se eligieron los campos al crear la vista conjunta.
            # Esta vista arma las columnas en el cliente y las sacaba en el orden
            # en que llegaban las answers, o sea revueltas.
            "question_ids": movimiento.question_ids or [],
            "forms": result
        }

    # Modo paginado: consolidado armado en el servidor
    consolidado = _build_movimiento_consolidado(
        result, page, page_size, date_from, date_to, search, alias, last_only,
        column_filters=_parse_column_filters(column_filters),
        # Las columnas salen en el orden en que se eligieron los campos.
        orden_preguntas=movimiento.question_ids,
    )
    return _attach_row_marks(db, movimiento, {
        "movement_id": movimiento.id,
        "title": movimiento.title,
        "description": movimiento.description,
        **consolidado,
    })

@router.get("/movimientos/{movement_id}/export", status_code=status.HTTP_200_OK)
def export_movimiento_excel(
    movement_id: int,
    date_from: Optional[str] = Query(None),
    date_to: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    alias: Optional[str] = Query(None),
    last_only: bool = Query(False),
    column_filters: Optional[str] = Query(None, description="Filtro por columna estilo Excel: JSON {col_key: [valores...]}"),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Exporta la tabla COMPLETA del movimiento a Excel (todas las filas que
    pasan los filtros, sin paginar) más una fila de totales."""
    movimiento = db.query(FormMovimientos).filter(
        FormMovimientos.id == movement_id,
        FormMovimientos.is_enabled == True
    ).first()
    if not movimiento:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Movimiento no encontrado")

    # 🔐 Visibilidad por movimiento (admin / dueño / visor autorizado)
    if not _user_can_view_movimiento(current_user, movimiento):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="No tienes permiso para exportar este movimiento"
        )

    # Todas las filas filtradas (sin paginar), calculadas en la BASE.
    #
    # Aquí las filas sí van todas a memoria —el Excel las necesita—, pero se
    # evita el paso intermedio que las duplicaba: antes se armaba primero la
    # estructura anidada con TODAS las answers de TODOS los formatos y después
    # se aplanaba. Si el consolidado en SQL falla, se usa el camino de siempre.
    consolidado = None
    try:
        from app.api.controllers.movimiento_sql import ConsolidadoSQL
        etiquetas, titulos = _etiquetas_y_titulos(db, movimiento)
        consolidado = ConsolidadoSQL(
            db, movimiento, etiquetas, titulos,
            page=1, page_size=10**9, cap=10**9,
            date_from=date_from, date_to=date_to, search=search,
            alias=alias, last_only=last_only,
            column_filters=_parse_column_filters(column_filters),
        ).calcular()
    except Exception:
        logger.exception(
            "El consolidado en SQL falló al exportar el movimiento %s; se usa el camino en Python",
            movimiento.id,
        )

    if consolidado is None:
        if movimiento.form_ids and movimiento.question_ids:
            result = _collect_movimiento_result(db, movimiento)
        else:
            result = []
        consolidado = _build_movimiento_consolidado(
            result, page=1, page_size=10**9,
            date_from=date_from, date_to=date_to, search=search,
            alias=alias, last_only=last_only, cap=10**9,
            column_filters=_parse_column_filters(column_filters),
            # Las columnas salen en el orden en que se eligieron los campos.
            orden_preguntas=movimiento.question_ids,
        )
    columns = consolidado["columns"]
    rows = consolidado["rows"]
    totals = consolidado["totals"]

    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    ws = wb.active
    ws.title = "Movimiento"

    # Columnas extra (semáforo / observaciones) según la configuración de la vista.
    row_cfg = _normalize_row_marks_config(movimiento.row_marks_config)
    marks = _row_marks_of(db, movimiento.id) if (row_cfg["color"]["enabled"] or row_cfg["obs"]["enabled"]) else {}
    extra_start, extra_end = [], []
    if row_cfg["color"]["enabled"]:
        (extra_start if row_cfg["color"]["position"] == "start" else extra_end).append("color")
    if row_cfg["obs"]["enabled"]:
        (extra_start if row_cfg["obs"]["position"] == "start" else extra_end).append("obs")
    extra_label = {"color": "Semáforo", "obs": "Observaciones"}
    color_fill = {
        "rojo": PatternFill("solid", fgColor="FCA5A5"),
        "amarillo": PatternFill("solid", fgColor="FDE68A"),
        "verde": PatternFill("solid", fgColor="86EFAC"),
    }

    def _extra_vals(keys, mark):
        out = []
        for k in keys:
            if k == "color":
                out.append(((mark or {}).get("color") or "").capitalize())
            else:
                out.append((mark or {}).get("observacion") or "")
        return out

    headers = (
        [extra_label[k] for k in extra_start]
        + ["Fecha y hora", "Formato origen"] + [c["label"] for c in columns]
        + [extra_label[k] for k in extra_end]
    )
    ws.append(headers)
    header_fill = PatternFill("solid", fgColor="0F8594")
    for cell in ws[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = header_fill
        cell.alignment = Alignment(vertical="center", horizontal="left")

    # Índice (1-based) de la celda del semáforo; no se busca por el texto del
    # encabezado porque un campo del formato podría llamarse igual.
    if "color" in extra_start:
        color_col_idx = extra_start.index("color") + 1
    elif "color" in extra_end:
        color_col_idx = len(extra_start) + 2 + len(columns) + extra_end.index("color") + 1
    else:
        color_col_idx = None

    for row in rows:
        sa = row.get("submitted_at")
        try:
            fecha = sa.strftime("%d/%m/%Y %H:%M") if sa else ""
        except AttributeError:
            fecha = str(sa) if sa else ""
        origen = row.get("form_alias") or row.get("form_title") or ""
        vals = []
        for c in columns:
            v = row["values"].get(c["key"])
            if c["totalize"]:
                num = _movimiento_to_number(v)
                vals.append(num if num is not None else ("" if v is None else str(v)))
            else:
                vals.append("" if v is None else str(v))
        mark = marks.get(row.get("response_id"))
        ws.append(_extra_vals(extra_start, mark) + [fecha, origen] + vals + _extra_vals(extra_end, mark))

        fill = color_fill.get((mark or {}).get("color") or "") if color_col_idx else None
        if fill is not None:
            if row_cfg["color"]["mode"] == "row":
                for cell in ws[ws.max_row]:
                    cell.fill = fill
            else:
                ws.cell(row=ws.max_row, column=color_col_idx).fill = fill

    # Fila de totales (solo columnas numéricas)
    if totals:
        total_row = [""] * len(extra_start) + ["", "TOTAL"]
        for c in columns:
            total_row.append(totals.get(c["key"], "") if c["totalize"] else "")
        total_row += [""] * len(extra_end)
        ws.append(total_row)
        for cell in ws[ws.max_row]:
            cell.font = Font(bold=True)

    # Anchos aproximados de columna
    _w_extra = {"color": 12, "obs": 40}
    widths = (
        [_w_extra[k] for k in extra_start]
        + [20, 20] + [22 for _ in columns]
        + [_w_extra[k] for k in extra_end]
    )
    for i, w in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(i)].width = w

    ws.freeze_panes = "A2"

    stream = BytesIO()
    wb.save(stream)
    stream.seek(0)

    safe_title = "".join(ch for ch in (movimiento.title or "movimiento") if ch.isalnum() or ch in (" ", "-", "_")).strip() or "movimiento"
    filename = f"{safe_title}.xlsx"
    return StreamingResponse(
        stream,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/movimientos/response/{response_id}/full", status_code=status.HTTP_200_OK)
def get_movement_response_full(
    response_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Registro original de una fila del movimiento.

    Devuelve el formato completo (form + form_design) y la respuesta con sus
    answers/approvals, con el MISMO shape que usa "Consultar mis respuestas"
    (`/consultants/me/responses/{id}/full`), para poder reutilizar el mismo
    componente de detalle. Acceso: admin, o cualquier usuario que pueda VER un
    movimiento que incluya el formato de esta respuesta (dueño/visor).
    """
    r = (
        db.query(Response)
        .options(
            joinedload(Response.form).joinedload(Form.category),
            joinedload(Response.user),
            joinedload(Response.answers).joinedload(Answer.question),
            joinedload(Response.approvals).joinedload(ResponseApproval.user),
        )
        .filter(Response.id == response_id)
        .first()
    )
    if not r:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Respuesta no encontrada")

    # 🔐 Acceso: admin, o el usuario puede ver un movimiento que incluya el
    # formato de esta respuesta (dueño o visor autorizado de ese movimiento).
    if current_user.user_type.name != UserType.admin.name:
        movs = db.query(FormMovimientos).filter(FormMovimientos.is_enabled == True).all()
        can = any(
            (r.form_id in (mv.form_ids or [])) and _user_can_view_movimiento(current_user, mv)
            for mv in movs
        )
        if not can:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="No tienes permiso para ver este registro"
            )

    # Mostrar solo las answers más recientes (descartar las versionadas)
    histories = db.query(AnswerHistory).filter(AnswerHistory.response_id == response_id).all()
    previous_answer_ids = {h.previous_answer_id for h in histories if h.previous_answer_id}

    def _qtype(q):
        return q.question_type.value if hasattr(q.question_type, "value") else q.question_type

    answers_payload = [
        {
            "id_answer": a.id,
            "response_id": r.id,
            "repeated_id": getattr(a, "repeated_id", None),
            "question_id": a.question.id,
            "question_text": a.question.question_text,
            "question_type": _qtype(a.question),
            "answer_text": process_regisfacial_answer(a.answer_text, _qtype(a.question)),
            "file_path": a.file_path,
            "form_design_element_id": a.form_design_element_id,
        }
        for a in r.answers
        if a.id not in previous_answer_ids
    ]

    approval_summary = get_response_approval_status(r.approvals)
    approvals_payload = [
        {
            "approval_id": ap.id,
            "sequence_number": ap.sequence_number,
            "is_mandatory": ap.is_mandatory,
            "reconsideration_requested": ap.reconsideration_requested,
            "status": ap.status.value if hasattr(ap.status, "value") else ap.status,
            "reviewed_at": ap.reviewed_at.isoformat() if ap.reviewed_at else None,
            "message": ap.message,
            "user": {
                "id": ap.user.id,
                "name": ap.user.name,
                "email": ap.user.email,
                "nickname": ap.user.nickname,
                "num_document": ap.user.num_document,
            } if ap.user else None,
        }
        for ap in r.approvals
    ]

    form = r.form
    form_payload = {
        "id": form.id,
        "title": form.title,
        "description": form.description,
        "format_type": form.format_type.value if form.format_type else None,
        "created_at": form.created_at.isoformat() if form.created_at else None,
        "category": (
            {"id": form.category.id, "name": form.category.name, "description": form.category.description}
            if form.category else None
        ),
    }

    return {
        "form": form_payload,
        "form_design": form.form_design,
        "response": {
            "response_id": r.id,
            "submitted_at": r.submitted_at.isoformat() if r.submitted_at else None,
            "status": r.status.value if r.status else None,
            "approval_status": approval_summary.get("status"),
            "message": approval_summary.get("message"),
            "submitted_by": {
                "id": r.user.id,
                "name": r.user.name,
                "email": r.user.email,
                "nickname": r.user.nickname,
                "num_document": r.user.num_document,
            } if r.user else None,
            "answers": answers_payload,
            "approvals": approvals_payload,
        },
    }


@router.get("/movimientos/{movement_id}", status_code=status.HTTP_200_OK)
def get_movimiento_detail(
    movement_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Configuración completa de un movimiento (para editarlo en el asistente)."""
    if current_user.user_type.name not in [UserType.creator.name, UserType.admin.name]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User does not have permission to view this movimiento"
        )

    mov = db.query(FormMovimientos).filter(
        FormMovimientos.id == movement_id,
        FormMovimientos.is_enabled == True
    ).first()

    if not mov:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Movimiento no encontrado")

    return {
        "id": mov.id,
        "user_id": mov.user_id,
        "title": mov.title,
        "description": mov.description,
        "id_category": mov.id_category,
        "form_ids": mov.form_ids or [],
        "question_ids": mov.question_ids or [],
        "alias_groups": mov.alias_groups or [],
        "form_aliases": mov.form_aliases or [],
        "allowed_user_ids": mov.allowed_user_ids or [],
        "is_enabled": mov.is_enabled,
        "created_at": mov.created_at,
    }


@router.put(
    "/movimientos/{movement_id}",
    response_model=FormMovimientoResponse,
    status_code=status.HTTP_200_OK
)
def update_form_movimiento_endpoint(
    movement_id: int,
    movimiento: FormMovimientoBase,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Editar un movimiento (nombre, descripción, categoría, formatos, campos y alias)."""
    if current_user.user_type.name not in [UserType.creator.name, UserType.admin.name]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User does not have permission to edit movimientos"
        )

    return update_form_movimiento(
        db=db,
        movement_id=movement_id,
        movimiento=movimiento,
        user_id=current_user.id,
        is_admin=(current_user.user_type.name == UserType.admin.name),
    )


@router.delete("/movimientos/{movement_id}", status_code=status.HTTP_200_OK)
def delete_movement(
    movement_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    movement = (
        db.query(FormMovimientos)
        .filter(
            FormMovimientos.id == movement_id,
            FormMovimientos.user_id == current_user.id
        )
        .first()
    )

    if not movement:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Movimiento no encontrado"
        )

    db.delete(movement)
    db.commit()

    return {
        "message": "Movimiento eliminado correctamente"
    }
    

@router.post("/responses/related-last-answer")
def get_related_last_answers(
    payload: RelatedAnswerRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    # 1️⃣ Obtener response_id donde la pregunta MATCH tenga el valor dado
    response_ids = (
        db.query(Answer.response_id)
        .join(Response, Response.id == Answer.response_id)
        .filter(
            Response.form_id == payload.form_id,
            Answer.question_id == payload.question_id_match,
            Answer.answer_text == payload.value_base,
            Response.is_private.is_(False),  # borrador privado: no sale en otros formatos
        )
        .distinct()
        .all()
    )

    response_ids = [r.response_id for r in response_ids]

    if not response_ids:
        return []

    # 2️⃣ Buscar relación de la pregunta lookup
    relation = (
        db.query(QuestionTableRelation)
        .filter(
            QuestionTableRelation.question_id == payload.question_id_lookup
        )
        .first()
    )

    if not relation:
        raise HTTPException(
            status_code=404,
            detail="La pregunta no tiene relación definida en QuestionTableRelation"
        )

    # 2️⃣.b Campo de SERIALES: no lista respuestas de otra pregunta sino los
    # ENVÍOS de un formato entero (`related_form_id`), etiquetados como en
    # GET /questions/question-table-relation/serials/{id}.
    #
    # Su relación no tiene `related_question_id`, así que caía en el 404 de
    # arriba y "Última respuesta" no se podía usar con un serial. Ahora se
    # devuelve el SERIAL del envío más reciente que coincide con el valor
    # elegido —p. ej. el último envío de esa cédula—, con la misma etiqueta que
    # el desplegable, para que el cliente pueda reconocerlo entre sus opciones y
    # disparar su autollenado de siempre.
    if not relation.related_question_id:
        if not relation.related_form_id:
            raise HTTPException(
                status_code=404,
                detail="La pregunta no tiene relación definida en QuestionTableRelation"
            )

        envios = (
            db.query(Response)
            .filter(
                Response.id.in_(response_ids),
                Response.form_id == relation.related_form_id,
                # Mismos estados que el desplegable de seriales: un borrador de
                # formato abierto ya tiene sus answers escritas.
                Response.status.in_([
                    ResponseStatus.draft,
                    ResponseStatus.submitted,
                ]),
            )
            .order_by(Response.submitted_at.asc(), Response.id.asc())
            .all()
        )

        etiqueta_qid = None
        if relation.field_name:
            try:
                etiqueta_qid = int(relation.field_name)
            except (ValueError, TypeError):
                etiqueta_qid = None

        salida = []
        for envio in envios:
            label = str(envio.id)
            if etiqueta_qid:
                texto = next(
                    (a.answer_text for a in envio.answers
                     if a.question_id == etiqueta_qid and a.answer_text),
                    None,
                )
                if texto:
                    label = f"#{envio.id} — {texto}"
            salida.append({
                "response_id": envio.id,
                "question_id": payload.question_id_lookup,
                "answer_id":   None,
                "answer_text": label,
                "file_path":   None,
                # Marca para el cliente: esto es un serial, no un valor suelto.
                "is_serial":   True,
            })
        return salida

    related_question_id = relation.related_question_id

    # 2️⃣.c SOLO EL ÚLTIMO REGISTRO DE CADA UNO
    #
    # Por defecto basta con que el valor elegido aparezca en CUALQUIER envío
    # para que su gente salga en la lista. Aquí se invierte el punto de vista:
    # de cada valor listado (cada empleado) se mira SOLO su envío más reciente,
    # y entra únicamente si ese envío contiene el valor elegido.
    #
    # El caso que lo motiva: Neider registró {sm, medellín} y después {sm}. Al
    # elegir "medellín" no debe salir, porque en su último registro ya no está;
    # al elegir "sm", sí. Ojo: el valor a emparejar puede estar dentro de un
    # repetidor, así que un envío tiene VARIAS respuestas para esa pregunta y
    # basta con que alguna coincida.
    if payload.only_latest_by_value:
        envios = (
            db.query(Response)
            .filter(Response.form_id == payload.form_id, Response.is_private.is_(False))
            .order_by(Response.submitted_at.desc(), Response.id.desc())
            .all()
        )
        if not envios:
            return []

        ids_envios = [e.id for e in envios]

        filas = (
            db.query(Answer)
            .filter(
                Answer.response_id.in_(ids_envios),
                Answer.question_id.in_([related_question_id, payload.question_id_match]),
            )
            .all()
        )

        listados_por_envio = defaultdict(list)   # envío → valores listados (empleados)
        emparejables_por_envio = defaultdict(set)  # envío → valores a emparejar (proyectos)
        for a in filas:
            if not a.answer_text:
                continue
            if a.question_id == related_question_id:
                listados_por_envio[a.response_id].append(a)
            if a.question_id == payload.question_id_match:
                emparejables_por_envio[a.response_id].add(a.answer_text)

        # De más nuevo a más viejo: la primera vez que aparece un valor es su
        # último registro, y es el único que cuenta.
        ya_visto = set()
        salida = []
        for envio in envios:
            for a in listados_por_envio.get(envio.id, []):
                if a.answer_text in ya_visto:
                    continue
                ya_visto.add(a.answer_text)
                if payload.value_base in emparejables_por_envio.get(envio.id, set()):
                    salida.append({
                        "response_id": envio.id,
                        "question_id": related_question_id,
                        "answer_id":   a.id,
                        "answer_text": a.answer_text,
                        "file_path":   a.file_path,
                    })

        # El cliente lee de viejo a nuevo (para `last` se queda con el último).
        salida.reverse()
        return salida

    # 3️⃣ TODAS las respuestas de esa pregunta en los envíos que coinciden.
    #
    # Antes esto se quedaba con `max(Answer.id)` por envío, o sea UNA respuesta
    # por envío. Eso está mal cuando la pregunta de origen vive dentro de un
    # REPETIDOR: si se registraron 5 filas, ese envío tiene 5 respuestas para
    # ella y las cinco valen; solo llegaba la última digitada. Medido en prod:
    # 109 campos con relación tienen el origen dentro de un repetidor, alguno
    # con 24 filas en el mismo envío.
    #
    # El orden importa y ahora tiene tres niveles: por fecha de envío (de más
    # viejo a más nuevo, que es como lo lee el cliente), y dentro de cada envío
    # por fila del repetidor y por id. Así las filas de un mismo envío llegan
    # juntas y en su orden.
    last_answers = (
        db.query(Answer)
        .join(Response, Response.id == Answer.response_id)
        .filter(
            Answer.response_id.in_(response_ids),
            Answer.question_id == related_question_id,
            Answer.answer_text.isnot(None),
            Answer.answer_text != '',
        )
        .order_by(
            Response.submitted_at.asc(),
            func.coalesce(Answer.repeater_row_index, 0).asc(),
            Answer.id.asc(),
        )
        .all()
    )

    # Construir resultados
    results = [
        {
            "response_id": answer.response_id,
            "question_id": related_question_id,
            "answer_id": answer.id,
            "answer_text": answer.answer_text,
            "file_path": answer.file_path
        }
        for answer in last_answers
    ]

    return results

@router.post("/send-answers-by-email")
def send_answers_by_email(
    payload: SendResponseEmailRequest,   
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    # ── Auditoría 18-nov A3: el correo queda atado al registro guardado ─────
    # Antes destino, título y contenido venían tal cual del cliente y entraban
    # al HTML sin escapar (phishing desde el SMTP de la empresa). Ahora:
    #   - el registro debe ser del usuario (o admin/creator);
    #   - cada destinatario tiene que estar en las respuestas guardadas;
    #   - el título sale de la BD y las respuestas se escapan;
    #   - solo se enlazan archivos que pertenecen a ese registro.
    from app.core.correos_seguros import (
        respuesta_del_usuario, datos_guardados, normalizar_correos,
        correos_fuera_del_registro, escapar,
    )
    from app.schemas import EmailAnswerItem
    registro = respuesta_del_usuario(db, payload.response_id, current_user)
    texto_guardado, archivos_guardados = datos_guardados(db, registro.id)
    destinatarios = normalizar_correos(payload.email_to, maximo=20)
    ajenos = correos_fuera_del_registro(destinatarios, texto_guardado)
    if ajenos:
        raise HTTPException(
            status_code=422,
            detail="Estos correos no están en las respuestas del registro: " + ", ".join(ajenos),
        )
    formato = db.query(Form.title).filter(Form.id == registro.form_id).first()
    titulo_formato = formato.title if formato else payload.form_title
    respuestas_limpias = [
        EmailAnswerItem(
            question_text=escapar(a.question_text),
            answer_text=escapar(a.answer_text) if a.answer_text else None,
            file_path=escapar(a.file_path) if a.file_path in archivos_guardados else None,
        )
        for a in payload.answers
    ]

    # ── Asunto y mensaje del correo de cierre ──────────────────────────────
    # Solo si el campo lo pidió Y el formato tiene esa configuración. Se lee de
    # la BD, no del cliente. Si no hay config, el correo sale como siempre.
    asunto_cierre = None
    mensaje_cierre = None
    codigo_cierre = None
    if payload.use_close_template:
        respuesta = db.query(Response).filter(Response.id == payload.response_id).first()
        if respuesta:
            config = (
                db.query(FormCloseConfig)
                .filter(FormCloseConfig.form_id == respuesta.form_id)
                .first()
            )
            if config:
                asunto_cierre = config.custom_email_subject
                mensaje_cierre = config.custom_email_body
                codigo_cierre = config.email_subject_code

    ok = send_response_answers_email(
        to_emails=destinatarios,
        form_title=titulo_formato,
        response_id=registro.id,
        answers=respuestas_limpias,
        custom_subject=asunto_cierre,
        custom_body=mensaje_cierre,
        subject_code=codigo_cierre,
    )

    if not ok:
        raise HTTPException(
            status_code=500,
            detail="No se pudo enviar el correo"
        )

    return {
        "status": "ok",
        "sent_to": destinatarios
    }


# ─────────────────────────────────────────────────────────────────────────────
# Diligenciar context — para la pantalla "Diligenciar formato" (mockup nuevo).
# Lectura pura sobre FormApproval/ResponseApproval/Response/Form. NO toca el
# motor de aprobaciones (intocable #1, crud.py:4138-4509).
# ─────────────────────────────────────────────────────────────────────────────

@router.get("/{form_id}/diligenciar-context")
def get_form_diligenciar_context(
    form_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Contexto del formato al diligenciarlo:
    - Aprobadores (orden, nombre, avg días histórico por persona, mandatorio).
    - Email recipients (FormApprovalNotification).
    - avg total días histórico de cierre del formato.
    - Respuestas previas del usuario + stats personales.
    """
    form = db.query(Form).filter(Form.id == form_id).first()
    if not form:
        raise HTTPException(status_code=404, detail="Formato no encontrado")

    # ── 1. Aprobadores activos ───────────────────────────────────────────────
    template = (
        db.query(FormApproval)
        .options(joinedload(FormApproval.user))
        .filter(
            FormApproval.form_id == form_id,
            FormApproval.is_active.is_(True),
        )
        .order_by(FormApproval.sequence_number)
        .all()
    )

    def avg_days_for_approver(user_id: int):
        rows = (
            db.query(ResponseApproval.reviewed_at, Response.submitted_at)
            .join(Response, Response.id == ResponseApproval.response_id)
            .filter(
                Response.form_id == form_id,
                ResponseApproval.user_id == user_id,
                ResponseApproval.reviewed_at.isnot(None),
                ResponseApproval.status.in_(
                    [ApprovalStatus.aprobado, ApprovalStatus.rechazado]
                ),
            )
            .all()
        )
        deltas = []
        for reviewed, submitted in rows:
            if reviewed and submitted:
                d = (reviewed - submitted).total_seconds() / 86400.0
                if d >= 0:
                    deltas.append(d)
        return round(sum(deltas) / len(deltas), 1) if deltas else None

    approvers = [
        {
            "sequence_number": t.sequence_number,
            "is_mandatory": t.is_mandatory,
            "user_id": t.user_id,
            "user_name": t.user.name if t.user else f"Usuario #{t.user_id}",
            "user_email": t.user.email if t.user else None,
            "deadline_days": t.deadline_days,
            "avg_days": avg_days_for_approver(t.user_id),
            # Aprobador o recibidor: en esta lista conviven los dos y quien
            # diligencia tiene que poder distinguirlos. El recibidor no revisa
            # nada, solo confirma que le llegó.
            "participant_role": getattr(t, "participant_role", None) or "approver",
            # Solo recibidores: de quién recibe. Vacío = del diligenciador.
            "receives_from_user_ids": getattr(t, "receives_from_user_ids", None) or [],
            # Solo recibidores sueltos: 'on_submit' | 'after_approvals'.
            "receive_timing": getattr(t, "receive_timing", None) or "after_approvals",
        }
        for t in template
    ]

    # ── 1-bis. Los que se eligen al diligenciar ──────────────────────────────
    # No están en `form_approvals`: quiénes son se sabrá cuando alguien llene el
    # campo que los elige. Pero van a estar en la cadena, así que tienen que
    # salir aquí; si no, este recuadro promete una cadena distinta a la real —y
    # un formato cuyo único aprobador es aleatorio se anunciaba como si no
    # tuviera aprobadores.
    dinamicos = []
    for sel in field_access.approver_selector_elements(form.form_design):
        pedida = sel.get("orden")
        dinamicos.append((
            # Mismo criterio que usa la cadena de verdad: el que pide el puesto
            # N entra justo antes del fijo que lo ocupa; sin puesto, al final.
            (pedida - 0.5) if pedida is not None else float("inf"),
            0,
            sel.get("orden_diseno", 0),
            "approver",
            sel,
        ))
    for i, sel in enumerate(field_access.receiver_selector_elements(form.form_design)):
        # El recibidor no hace fila: espera a SUS aprobadores o al cierre.
        dinamicos.append((float("inf"), 2, i, "receiver", sel))

    if dinamicos:
        combinados = [
            ((float(a["sequence_number"] or 0), 1, i), a)
            for i, a in enumerate(approvers)
        ]
        for peso, sub, desempate, papel, sel in dinamicos:
            combinados.append((
                (peso, sub, desempate),
                {
                    "sequence_number": 0,  # se numera abajo
                    "is_mandatory": True,
                    "user_id": None,
                    "user_name": "Se elige al enviar",
                    "user_email": None,
                    "deadline_days": None,
                    "avg_days": None,
                    "participant_role": papel,
                    "receives_from_user_ids": [],
                    "receive_timing": "after_approvals",
                    # Para que la interfaz lo pinte distinto y diga de dónde sale.
                    "is_dynamic": True,
                    "dynamic_element_id": sel["element_id"],
                    "source_label": sel.get("label") or "un campo del formato",
                },
            ))
        combinados.sort(key=lambda x: x[0])
        approvers = []
        for posicion, (_, participante) in enumerate(combinados, start=1):
            participante["sequence_number"] = posicion
            approvers.append(participante)

    # ── 2. Email recipients ──────────────────────────────────────────────────
    notifs = (
        db.query(FormApprovalNotification)
        .options(joinedload(FormApprovalNotification.user))
        .filter(FormApprovalNotification.form_id == form_id)
        .all()
    )
    email_recipients = [
        {
            "email": n.user.email if n.user else None,
            "name": n.user.name if n.user else f"Usuario #{n.user_id}",
            "notify_on": n.notify_on.value
            if hasattr(n.notify_on, "value")
            else str(n.notify_on),
        }
        for n in notifs
        if n.user
    ]

    # ── 3. avg total días histórico del formato (sobre cerradas) ────────────
    all_responses = (
        db.query(Response)
        .options(joinedload(Response.approvals))
        .filter(Response.form_id == form_id)
        .all()
    )
    total_deltas = []
    for r in all_responses:
        approvals = r.approvals or []
        mandatory = [a for a in approvals if a.is_mandatory]
        if not mandatory:
            continue
        if not all(a.status == ApprovalStatus.aprobado for a in mandatory):
            continue
        reviewed = [a.reviewed_at for a in mandatory if a.reviewed_at]
        if not reviewed:
            continue
        d = (max(reviewed) - r.submitted_at).total_seconds() / 86400.0
        if d >= 0:
            total_deltas.append(d)
    avg_total_days = (
        round(sum(total_deltas) / len(total_deltas), 1) if total_deltas else None
    )

    # ── 4. Mis respuestas previas del usuario ───────────────────────────────
    my_responses = (
        db.query(Response)
        .options(joinedload(Response.approvals))
        .filter(Response.form_id == form_id, Response.user_id == current_user.id)
        .order_by(Response.submitted_at.desc())
        .limit(10)
        .all()
    )

    my_previous = []
    my_days = []
    approved_count = 0
    for r in my_responses:
        approvals = r.approvals or []
        mandatory = [a for a in approvals if a.is_mandatory]
        approved = [a for a in mandatory if a.status == ApprovalStatus.aprobado]
        rejected_any = any(a.status == ApprovalStatus.rechazado for a in approvals)

        if rejected_any:
            status_str = "rechazado"
        elif mandatory and len(approved) == len(mandatory):
            status_str = "aprobado"
            approved_count += 1
            reviewed = [a.reviewed_at for a in mandatory if a.reviewed_at]
            if reviewed:
                d = (max(reviewed) - r.submitted_at).total_seconds() / 86400.0
                if d >= 0:
                    my_days.append(d)
        else:
            status_str = "pendiente"

        my_previous.append(
            {
                "response_id": r.id,
                "submitted_at": r.submitted_at,
                "status": status_str,
                "approvers_total": len(mandatory),
                "approvers_approved": len(approved),
            }
        )

    my_avg_days = round(sum(my_days) / len(my_days), 1) if my_days else None

    return {
        "form_id": form.id,
        "form_title": form.title,
        "approval_mode": form.approval_mode,
        "approvers": approvers,
        "email_recipients": email_recipients,
        "avg_total_days": avg_total_days,
        "my_previous_responses": my_previous,
        "my_stats": {
            "total": len(my_previous),
            "approved": approved_count,
            "avg_days": my_avg_days,
        },
    }


def _parse_column_filters(raw):
    """Parsea el parámetro column_filters (JSON string) a {str: [str,...]}.

    Tolerante: si viene None/vacío o malformado, devuelve {} (sin filtro).
    """
    if not raw:
        return {}
    import json as _json
    try:
        data = _json.loads(raw)
    except (ValueError, TypeError):
        return {}
    if not isinstance(data, dict):
        return {}
    out = {}
    for k, v in data.items():
        if isinstance(v, list) and v:
            out[str(k)] = [str(x) for x in v]
    return out


def _build_movimiento_consolidado(result, page, page_size, date_from, date_to,
                                   search, alias, last_only, cap=200,
                                   column_filters=None, orden_preguntas=None):
    """Aplana, filtra, totaliza y pagina el consolidado de un movimiento.

    `result` es la estructura anidada forms->responses->answers ya construida.
    Devuelve columns (con type/totalize), rows de la página, totals del conjunto
    filtrado completo, aliases disponibles y metadatos de paginación.

    `column_filters` (dict {col_key: [valores...]}) es el filtro estilo Excel por
    columna: una fila se conserva solo si, para cada columna filtrada, su valor
    está en la lista de valores seleccionados. Se aplica DESPUÉS de los filtros
    de fecha/búsqueda y ANTES de totalizar/paginar. Además se devuelve `distinct`:
    los valores únicos de cada columna (sobre el conjunto filtrado por
    fecha/búsqueda, sin aplicar column_filters) para poblar los desplegables.
    """
    from datetime import datetime

    # 1) Aplanar: una fila por respuesta
    flat_rows = []
    alias_names = set()
    for form in result:
        for resp in form["responses"]:
            flat_rows.append({
                "form_id": form["form_id"],
                "form_title": form["form_title"],
                "form_alias": form.get("form_alias"),
                "response_id": resp["response_id"],
                "submitted_at": resp["submitted_at"],
                "answers": resp["answers"],
            })
            for a in resp["answers"]:
                if a.get("alias") and a["alias"].get("name"):
                    alias_names.add(a["alias"]["name"])

    # 2) Construir columnas (los campos del mismo alias se fusionan en una sola).
    #    Si hay filtro de alias, solo se muestra esa columna (mismo criterio que
    #    usaba el cliente).
    columns = []
    alias_index = {}
    seen_question = set()
    col_types = {}  # key -> set de question_type
    for row in flat_rows:
        for a in row["answers"]:
            alias_name = a["alias"]["name"] if a.get("alias") else None
            if alias and alias_name != alias:
                continue
            qtype = (a.get("question_type") or "text")
            if alias_name:
                if alias_name in alias_index:
                    col = columns[alias_index[alias_name]]
                    if a["question_id"] not in col["question_ids"]:
                        col["question_ids"].append(a["question_id"])
                else:
                    alias_index[alias_name] = len(columns)
                    key = f"alias:{alias_name}"
                    columns.append({
                        "key": key,
                        "label": alias_name,
                        "is_alias": True,
                        "form_id": None,
                        "form_title": None,
                        "question_ids": [a["question_id"]],
                    })
                    col_types[key] = set()
                col_types[f"alias:{alias_name}"].add(qtype)
            else:
                if a["question_id"] in seen_question:
                    continue
                seen_question.add(a["question_id"])
                key = f"q:{a['question_id']}"
                columns.append({
                    "key": key,
                    "label": a["question_text"],
                    "is_alias": False,
                    "form_id": row["form_id"],
                    "form_title": row["form_title"],
                    "question_ids": [a["question_id"]],
                })
                col_types[key] = {qtype}


    # ── Orden de las columnas ──────────────────────────────────────────────
    # El de la vista conjunta: el orden en que se eligieron los campos al
    # crearla (`forms_movimientos.question_ids`). Antes las columnas salian en
    # el orden en que la base devolvia las answers —que no es ninguno en
    # particular—, asi que "nombre, apellido, celular" se veia revuelto.
    #
    # Una columna de alias fusiona varios campos: se ubica en la posicion del
    # primero de ellos. Lo que no este en la lista queda al final, y el sort es
    # estable, asi que entre iguales se conserva el orden de aparicion.
    if orden_preguntas:
        posiciones = {}
        for i, qid in enumerate(orden_preguntas):
            try:
                posiciones[int(qid)] = i
            except (TypeError, ValueError):
                continue

        def _posicion_de_columna(col):
            idxs = [posiciones[q] for q in col["question_ids"] if q in posiciones]
            return min(idxs) if idxs else len(posiciones)

        columns.sort(key=_posicion_de_columna)

    for col in columns:
        types = col_types.get(col["key"], set())
        if types == {"number"}:
            col["type"] = "number"
        elif len(types) > 1:
            col["type"] = "mixed"
        else:
            col["type"] = next(iter(types)) if types else "text"
        col["totalize"] = col["type"] == "number"

    # 3) Filtros sobre las filas
    def _parse_day(s, end_of_day=False):
        if not s:
            return None
        raw = str(s).strip()
        # Intentar formato datetime completo (YYYY-MM-DDTHH:MM:SS o YYYY-MM-DDTHH:MM)
        for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M"):
            try:
                return datetime.strptime(raw, fmt)
            except (TypeError, ValueError):
                continue
        # Fallback: solo fecha (YYYY-MM-DD)
        try:
            d = datetime.strptime(raw[:10], "%Y-%m-%d")
        except (TypeError, ValueError):
            return None
        if end_of_day:
            return d.replace(hour=23, minute=59, second=59, microsecond=999999)
        return d

    dt_from = _parse_day(date_from)
    dt_to = _parse_day(date_to, end_of_day=True)
    # Normalizar a naive para evitar "can't compare offset-naive and offset-aware"
    if dt_from and dt_from.tzinfo is not None:
        dt_from = dt_from.replace(tzinfo=None)
    if dt_to and dt_to.tzinfo is not None:
        dt_to = dt_to.replace(tzinfo=None)
    search_lower = search.lower() if search else None

    def _strip_tz(dt):
        return dt.replace(tzinfo=None) if dt and hasattr(dt, 'tzinfo') and dt.tzinfo is not None else dt

    # "Solo el más reciente" se evalúa sobre el conjunto completo, igual que antes.
    if last_only and flat_rows:
        flat_rows = [max(flat_rows, key=lambda r: _strip_tz(r["submitted_at"]) or datetime.min)]

    def _keep(row):
        sa = _strip_tz(row["submitted_at"])
        if dt_from and sa and sa < dt_from:
            return False
        if dt_to and sa and sa > dt_to:
            return False
        if search_lower:
            hit = any(
                search_lower in str(a.get("answer_text") or "").lower()
                for a in row["answers"]
            )
            if not hit:
                return False
        return True

    base_filtered = [r for r in flat_rows if _keep(r)]

    # Precalcula el mapa question_id -> answer una vez por fila (reutilizado por
    # distinct y por el filtro por columna).
    for row in base_filtered:
        row["_amap"] = {a["question_id"]: a for a in row["answers"]}

    col_by_key = {c["key"]: c for c in columns}

    def _row_col_value(row, col):
        """Valor (answer_text) de una fila para una columna; replica rows_out."""
        amap = row["_amap"]
        for qid in col["question_ids"]:
            if qid in amap:
                return amap[qid].get("answer_text")
        return None

    # Helpers de valor por columna (clave reservada __form/__fecha o columna real)
    def _row_day_iso(row):
        sa = row.get("submitted_at")
        if sa is None:
            return ""
        try:
            return sa.date().isoformat()
        except AttributeError:
            return str(sa)[:10]

    def _row_form_val(row):
        return str(row.get("form_alias") or row.get("form_title") or "")

    def _val_for_key(row, ckey):
        if ckey == "__form":
            return _row_form_val(row)
        if ckey == "__fecha":
            return _row_day_iso(row)
        col = col_by_key.get(ckey)
        if not col:
            return None
        v = _row_col_value(row, col)
        return "" if v is None else str(v).strip()

    # 3.1) Filtros de columna (estilo Excel) normalizados a conjuntos.
    cf = {}
    if column_filters:
        for k, vlist in column_filters.items():
            if isinstance(vlist, list) and vlist:
                cf[k] = {str(x) for x in vlist}

    def _row_passes(row, exclude_key=None):
        """¿La fila cumple TODOS los filtros de columna excepto `exclude_key`?"""
        for ckey, allowed in cf.items():
            if ckey == exclude_key:
                continue
            val = _val_for_key(row, ckey)
            if val is None:  # columna desconocida → no filtra
                continue
            if val not in allowed:
                return False
        return True

    # 3.2) Valores distintos EN CASCADA: el desplegable de cada columna muestra
    #      los valores disponibles según los OTROS filtros activos (se excluye el
    #      filtro de la propia columna para poder re-marcar valores). "" = vacías.
    def _ordered_distinct(values):
        ordered = sorted((x for x in values if x != ""), key=lambda x: x.lower())
        if "" in values:
            ordered.append("")
        return ordered[:1000]

    distinct = {}
    for col in columns:
        vals = set()
        for row in base_filtered:
            if not _row_passes(row, col["key"]):
                continue
            v = _row_col_value(row, col)
            vals.add("" if v is None else str(v).strip())
        distinct[col["key"]] = _ordered_distinct(vals)

    _form_vals, _day_vals = set(), set()
    for row in base_filtered:
        if _row_passes(row, "__form"):
            _form_vals.add(_row_form_val(row))
        if _row_passes(row, "__fecha"):
            _day_vals.add(_row_day_iso(row))
    distinct["__form"] = _ordered_distinct(_form_vals)
    distinct["__fecha"] = _ordered_distinct(_day_vals)

    # 3.3) Conjunto filtrado final (aplica TODOS los filtros de columna).
    filtered = [r for r in base_filtered if _row_passes(r, None)] if cf else base_filtered

    filtered.sort(key=lambda r: _strip_tz(r["submitted_at"]) or datetime.min)

    # 4) Totales sobre TODO el conjunto filtrado (no solo la página)
    totals = {}
    for col in columns:
        if not col["totalize"]:
            continue
        acc = 0.0
        any_num = False
        for row in filtered:
            amap = {a["question_id"]: a.get("answer_text") for a in row["answers"]}
            val = None
            for qid in col["question_ids"]:
                if qid in amap:
                    val = amap[qid]
                    break
            num = _movimiento_to_number(val)
            if num is not None:
                acc += num
                any_num = True
        if any_num:
            totals[col["key"]] = acc

    # 5) Paginación
    page = max(1, page or 1)
    page_size = min(cap, max(1, page_size or 50))
    total_rows = len(filtered)
    total_pages = (total_rows + page_size - 1) // page_size if total_rows else 1
    start = (page - 1) * page_size
    page_rows = filtered[start:start + page_size]

    rows_out = []
    for row in page_rows:
        amap = {a["question_id"]: a for a in row["answers"]}
        values = {}
        files = {}
        for col in columns:
            cell_val = None
            cell_file = None
            for qid in col["question_ids"]:
                if qid in amap:
                    cell_val = amap[qid].get("answer_text")
                    cell_file = amap[qid].get("file_path")
                    break
            values[col["key"]] = cell_val
            if cell_file:
                files[col["key"]] = cell_file
        rows_out.append({
            "form_id": row["form_id"],
            "form_title": row["form_title"],
            "form_alias": row.get("form_alias"),
            "response_id": row["response_id"],
            "submitted_at": row["submitted_at"],
            "values": values,
            "files": files,
        })

    return {
        "columns": columns,
        "rows": rows_out,
        "totals": totals,
        "distinct": distinct,
        "aliases": sorted(alias_names),
        "forms": [{"form_id": f["form_id"], "form_title": f["form_title"], "form_alias": f.get("form_alias")} for f in result],
        "pagination": {
            "page": page,
            "page_size": page_size,
            "total_rows": total_rows,
            "total_pages": total_pages,
        },
    }


def _etiquetas_y_titulos(db: Session, movimiento):
    """Etiquetas de pregunta (las del DISEÑO) y títulos de formato.

    Es lo único que el consolidado en SQL no puede sacar por su cuenta: la
    etiqueta que se ve en la tabla no es `questions.question_text` sino la que el
    diseñador le puso al campo, y esa vive dentro del JSON del diseño.

    Son unas pocas filas (un formato por cada uno de la vista), así que no pesa.
    """
    etiquetas, titulos = {}, {}
    formatos = db.query(Form).filter(Form.id.in_(movimiento.form_ids or [])).all()
    for form in formatos:
        titulos[form.id] = form.title
        for qid, label in get_question_labels_from_form_design(form.form_design or []).items():
            try:
                etiquetas[int(qid)] = label
            except (TypeError, ValueError):
                continue
    return etiquetas, titulos


def _collect_movimiento_result(db: Session, movimiento):
    """Arma la estructura anidada forms->responses->answers de un movimiento.

    Aplica el alias por pregunta (alias_groups) y por formato (form_aliases).
    Reutilizado por la consulta paginada y por la exportación a Excel.
    """
    forms = db.query(Form).filter(Form.id.in_(movimiento.form_ids)).all()

    alias_by_question = {}
    for grupo in (movimiento.alias_groups or []):
        alias_info = {
            "id": None,
            "name": grupo.get("name"),
            "description": grupo.get("description"),
        }
        for qid in (grupo.get("question_ids") or []):
            alias_by_question[qid] = alias_info

    alias_by_form = {}
    for fa in (movimiento.form_aliases or []):
        if fa.get("form_id") is not None and fa.get("alias"):
            alias_by_form[fa["form_id"]] = fa["alias"]

    result = []
    for form in forms:
        question_labels = get_question_labels_from_form_design(form.form_design or [])

        # UNA consulta por formato, no una por respuesta.
        #
        # Antes esto era un N+1 de libro: se traían todas las respuestas del
        # formato y, dentro del bucle, una consulta por cada una para sus
        # answers. Peor todavía, se pedían objetos ORM completos y luego se leía
        # `a.question`, que disparaba OTRA consulta por cada answer. Con un
        # formato de 10.000 envíos eran decenas de miles de consultas y todos
        # esos objetos vivos a la vez: es la vía rápida a quedarse sin RAM.
        #
        # Aquí se piden de una sola vez las columnas que se usan, con la
        # pregunta unida en la misma fila, y el agrupado se hace en Python.
        # El orden es explícito —del envío más viejo al más nuevo— porque antes
        # quedaba al criterio de la base.
        filas = (
            db.query(
                Answer.response_id,
                Answer.question_id,
                Answer.answer_text,
                Answer.file_path,
                Question.question_text,
                Question.question_type,
                Response.submitted_at,
            )
            .join(Question, Question.id == Answer.question_id)
            .join(Response, Response.id == Answer.response_id)
            .filter(
                Response.form_id == form.id,
                Response.status == ResponseStatus.submitted,
                Answer.question_id.in_(movimiento.question_ids),
            )
            .order_by(Response.submitted_at.asc(), Response.id.asc(), Answer.id.asc())
            .all()
        )

        # Una entrada por respuesta, en el orden en que llegaron las filas. Las
        # respuestas sin ninguna answer de las preguntas del movimiento no
        # aparecen, igual que antes (aquí simplemente no producen filas).
        por_respuesta = {}
        for fila in filas:
            entrada = por_respuesta.get(fila.response_id)
            if entrada is None:
                entrada = {
                    "response_id": fila.response_id,
                    "submitted_at": fila.submitted_at,
                    "answers": [],
                }
                por_respuesta[fila.response_id] = entrada
            etiqueta = question_labels.get(fila.question_id, fila.question_text)
            entrada["answers"].append({
                "question_id": fila.question_id,
                "question_text": etiqueta,
                "question_label": etiqueta,
                "question_type": getattr(fila.question_type, "value", fila.question_type),
                "alias": alias_by_question.get(fila.question_id),
                "answer_text": fila.answer_text,
                "file_path": fila.file_path,
            })

        form_responses = list(por_respuesta.values())

        if form_responses:
            result.append({
                "form_id": form.id,
                "form_title": form.title,
                "form_alias": alias_by_form.get(form.id),
                "responses": form_responses,
            })

    return result
