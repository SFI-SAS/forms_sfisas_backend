import asyncio
import base64
from collections import defaultdict
from io import BytesIO
import json
import re
import math
import os
import threading
import pytz
from sqlalchemy import and_, func, or_, select, text
from sqlalchemy.orm import Session, joinedload, defer, selectinload, load_only
from sqlalchemy.exc import IntegrityError
from app import models
from app.api.controllers.mail import send_action_notification_email, send_email_daily_forms, send_email_plain_approval_status, send_email_plain_approval_status_vencidos, send_email_with_attachment, send_rejection_email, send_welcome_email
from app.core.aviso_pendiente import avisar_pendiente
# from app.api.endpoints.pdf_router import generate_pdf_from_form_id
from app.core.security import hash_password
from app.core import field_access, response_scope
from app.models import  AnswerFileSerial, AnswerHistory, ApprovalRequirement, ApprovalStatus, BitacoraLogsSimple, CategoryApproval, EmailConfig, EstadoEvento, FormAnswer, FormApproval, FormApprovalNotification, FormCategory, FormCloseConfig, FormModerators, FormMovimientos, FormSchedule, FormTemplate, GenericActivity, GenericActivityForm, PalabrasClave, Profile, ProfileCategory, ProfileForm, ProfileUser, Project, QuestionAndAnswerBitacora, QuestionFilterCondition, QuestionLocationRelation, QuestionTableRelation, RelationBitacora, RelationOperationMath, RelationQuestionRule, ResponseApproval, ResponseApprovalRequirement, TemplateScope, User, UserType, Form, Question, Option, Response, Answer, FormQuestion, UserCategory
from app.schemas import BitacoraLogsSimpleCreate, EmailConfigCreate, FormApprovalCreateSchema, FormBaseUser, FormCategoryCreate, FormCategoryMove, FormCategoryResponse, FormCategoryTreeResponse, FormCategoryUpdate, FormMovimientoBase, NotificationResponse, PalabrasClaveCreate, ProjectCreate, UpdateResponseApprovalRequest, UserBase, UserBaseCreate, UserCategoryCreate, UserCreate, OptionCreate, ResponseCreate, AnswerCreate, UserUpdate, QuestionUpdate, UserUpdateInfo
from fastapi import HTTPException, UploadFile, status
from typing import Any, Dict, List, Optional
from datetime import datetime, timedelta
from app.models import ApprovalStatus, FormStatus, DraftClass
from cryptography.fernet import Fernet, InvalidToken
from app.redis_client import redis_client
import os
import secrets
import string
import copy
import random
from uuid import uuid4
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter

import logging
logger = logging.getLogger(__name__)

# SECURITY (ID-006): nunca permitir field_name apuntando a credenciales o
# datos biométricos en QuestionTableRelation, ni en creación ni en lectura.
_BLOCKED_RELATION_FIELDS = frozenset({"password", "hashed_password", "recognition_id"})

# SECURITY (ID-035): cota dura de profundidad para form_design / template_design.
# Evita DoS por JSON profundamente anidado (RecursionError → 500).
# Realista: una jerarquía sección → subsección → fila → columna → campo está en ≤8.
# 50 deja margen sin permitir abusos.
_MAX_DESIGN_DEPTH = 50


def _assert_design_depth(design, max_depth: int = _MAX_DESIGN_DEPTH) -> None:
    """Recorre `design` con DFS iterativo y lanza HTTPException(400)
    si algún `children` está anidado a más de `max_depth` niveles."""
    if not isinstance(design, list):
        return
    stack = [(item, 1) for item in design]
    while stack:
        item, depth = stack.pop()
        if depth > max_depth:
            raise HTTPException(
                status_code=400,
                detail=f"form_design excede profundidad máxima permitida ({max_depth})",
            )
        if isinstance(item, dict):
            children = item.get("children")
            if isinstance(children, list):
                for child in children:
                    stack.append((child, depth + 1))


# ═══════════════════════════════════════════════════════════════════════════════
# 🔒 CONFIGURACIÓN DE CIFRADO (Fernet + MultiFernet para rotación de claves)
# ───────────────────────────────────────────────────────────────────────────────
# - ENCRYPTION_KEY      → clave ACTIVA (se usa para cifrar nuevos datos)
# - ENCRYPTION_KEY_OLD  → claves VIEJAS separadas por coma, solo para descifrar
#                         datos que aún no se han re-cifrado (opcional).
#
# Para ROTAR la clave sin perder datos:
#   1. Generar una clave nueva:   python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
#   2. Mover la clave actual a ENCRYPTION_KEY_OLD
#   3. Poner la nueva en ENCRYPTION_KEY
#   4. Reiniciar el servicio.  Datos nuevos usan la nueva clave, datos viejos
#      se siguen descifrando con la antigua (MultiFernet.decrypt prueba todas).
#   5. Cuando todos los datos estén re-cifrados (o después de un tiempo
#      prudencial), retirar ENCRYPTION_KEY_OLD.
# ═══════════════════════════════════════════════════════════════════════════════

from cryptography.fernet import MultiFernet

_PRIMARY_KEY = os.getenv('ENCRYPTION_KEY')
if not _PRIMARY_KEY:
    raise RuntimeError(
        "ENCRYPTION_KEY no está configurada. Define la variable de entorno "
        "con una clave Fernet válida (44 chars, base64 urlsafe). "
        "Genera una con: python -c \"from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())\""
    )

# Claves viejas (opcional) — separadas por coma. Solo se usan para DESCIFRAR.
_OLD_KEYS_ENV = os.getenv('ENCRYPTION_KEY_OLD', '').strip()
_old_keys = [k.strip() for k in _OLD_KEYS_ENV.split(',') if k.strip()] if _OLD_KEYS_ENV else []

# MultiFernet: cifra con la primera clave, descifra con cualquiera.
_fernets = [Fernet(_PRIMARY_KEY)] + [Fernet(k) for k in _old_keys]
cipher_suite = MultiFernet(_fernets)

def encrypt_object(data: Any) -> str:
    """
    Encripta cualquier objeto serializable (dict, list, etc.) y retorna un string.
    """
    try:
        json_string = json.dumps(data, ensure_ascii=False)
        json_bytes = json_string.encode('utf-8')
        encrypted_data = cipher_suite.encrypt(json_bytes)
        encrypted_string = base64.b64encode(encrypted_data).decode('utf-8')
        return encrypted_string
        
    except json.JSONEncodeError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Error: Los datos no se pueden serializar a JSON - {str(e)}"
        )
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error encriptando datos: {str(e)}"
        )


        
def decrypt_object(encrypted_string: str) -> Any:
    """
    Desencripta un string y retorna el objeto original.
    
    Proceso paso a paso (inverso a la encriptación):
    1. Decodifica el string base64 a bytes
    2. Desencripta los bytes usando Fernet
    3. Convierte los bytes a string JSON
    4. Deserializa el JSON al objeto Python original
    
    Parámetros:
    -----------
    encrypted_string : str
        String encriptado en base64 (resultado de encrypt_object)
        
    Retorna:
    --------
    Any
        El objeto Python original exactamente como era antes de encriptar
        

    """
    try:
        # PASO 1: Decodificar base64 a bytes
        encrypted_data = base64.b64decode(encrypted_string.encode('utf-8'))
        
        # PASO 2: Desencriptar usando Fernet
        decrypted_bytes = cipher_suite.decrypt(encrypted_data)
        
        # PASO 3: Convertir bytes a string JSON
        json_string = decrypted_bytes.decode('utf-8')
        
        # PASO 4: Deserializar JSON al objeto Python original
        original_data = json.loads(json_string)
        
        return original_data

    except (InvalidToken, ValueError, base64.binascii.Error) as e:
        # SECURITY (ID-027): unificar errores de descifrado para mitigar
        # decryption-oracle attacks (timing / error-pattern analysis).
        # Retornar 400 con mensaje genérico, sin exponer str(e) al cliente.
        logger.warning("ID-027: decrypt_object falló (%s)", type(e).__name__)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Datos cifrados inválidos",
        )

def generate_nickname(name: str) -> str:
    parts = name.split()
    if len(parts) == 1:
        return (parts[0][0] + parts[0][-1]).upper()  # Primera y última letra del único nombre en mayúsculas
    elif len(parts) >= 2:
        return (parts[0][0] + parts[0][-1] + parts[1][0] + parts[1][-1]).upper()  # Primer y última letra de los dos primeros nombres o palabras en mayúsculas
    return ""  # En caso de un string vacío (no debería pasar)

# User CRUD Operations
def create_user(db: Session, user: UserCreate):
    """
    Crea un nuevo usuario en la base de datos.

    Esta función genera un nickname a partir del nombre, encripta la contraseña 
    (ya debe estar encriptada antes de llamar a esta función), y almacena el nuevo
    usuario en la base de datos.

    Parámetros:
    -----------
    db : Session
        Sesión activa de la base de datos.

    user : UserCreate
        Datos del usuario a registrar.

    Retorna:
    --------
    User
        Objeto del usuario recién creado.

    Lanza:
    ------
    HTTPException 400:
        Si el correo electrónico ya está registrado (conflicto de integridad).
    """
    nickname = generate_nickname(user.name)
    db_user = User(
        num_document=user.num_document,
        name=user.name,
        email=user.email,
        telephone=user.telephone,
        password=user.password,
        nickname=nickname,
        # Fix Fase 2.9.3: respetar user_type del payload (antes se ignoraba
        # silenciosamente y caía al default 'user' del modelo, haciendo
        # imposible crear admin/creator vía POST /users/).
        user_type=user.user_type,
    )
    try:
        db.add(db_user)
        db.commit()
        db.refresh(db_user)
        return db_user
    except IntegrityError:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Email already registered"
        )
    
def update_user(db: Session, user_id: int, user):
    """
    Actualiza un usuario aplicando solo los campos presentes en `user`.

    Acepta tanto un schema Pydantic (UserUpdate / UserAdminUpdate / UserSelfUpdate)
    como un dict ya validado y filtrado. Esta flexibilidad mantiene compatibilidad
    con cualquier llamador existente.

    SECURITY (ID-001): cuando el llamador es el endpoint update_user_endpoint,
    el dict ya viene filtrado según el rol (sin user_type si el caller es self).

    Si el payload incluye `password`, se hashea antes de guardar.
    """
    db_user = db.query(User).filter(User.id == user_id).first()
    try:
        if not db_user:
            return None

        # Aceptar tanto schema Pydantic como dict
        if isinstance(user, dict):
            update_data = user
        else:
            update_data = user.model_dump(exclude_unset=True)

        # Hashear password si viene en el payload
        if update_data.get("password"):
            update_data["password"] = hash_password(update_data["password"])

        for key, value in update_data.items():
            setattr(db_user, key, value)

        db.commit()
        db.refresh(db_user)
        return db_user
    except IntegrityError:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Error updating information"
        )
    
def get_user(db: Session, user_id: int):
    return db.query(User).filter(User.id == user_id).first()

def get_user_by_email(db: Session, email: str):
    return db.query(User).filter(User.email == email).first()

def get_users(db: Session, skip: int = 0, limit: int = 10):
    query = db.query(User)
    if _has_column(db, "users", "is_active"):
        query = query.filter(User.is_active.is_(True))
    return query.offset(skip).limit(limit).all()


def _integrity_detail(e, default="Datos inválidos: el registro viola una restricción de la base de datos.") -> str:
    """Traduce un IntegrityError de Postgres a un detalle ÚTIL y SEGURO para el cliente
    (QUÉ restricción falló) sin volcar SQL crudo. Antes se devolvía un 400 genérico
    ('Error al crear el formulario') que hacía imposible diagnosticar (2026-07-09)."""
    orig = getattr(e, "orig", None)
    diag = getattr(orig, "diag", None)
    code = getattr(orig, "pgcode", None)
    col = (getattr(diag, "column_name", None) or "")
    constraint = (getattr(diag, "constraint_name", None) or "").lower()
    txt = (str(orig) if orig is not None else str(e)).lower()
    if code == "23503" or "foreign key" in txt:            # FK violation
        if "id_category" in constraint or "categor" in (constraint + txt):
            return "La categoría indicada (id_category) no existe."
        if "project" in (constraint + txt):
            return "El proyecto indicado (project_id) no existe."
        return "Un ID referenciado no existe (violación de clave foránea)."
    if code == "23505" or "unique" in txt or "duplicate key" in txt:  # unique violation
        if "title" in (constraint + txt):
            return "Ya existe un formulario con ese título."
        return "Valor duplicado que viola una restricción de unicidad."
    if code == "23502" or "not-null" in txt or "null value" in txt:   # not null
        return f"Falta un campo obligatorio{(': ' + col) if col else ''}."
    if code == "22P02" or "invalid input syntax" in txt:             # bad type/format
        return f"Un valor tiene formato/tipo inválido{(' en ' + col) if col else ''}."
    return default


def create_form(db: Session, form: FormBaseUser, user_id: int):
    # Nombre único: no se permiten títulos de formato repetidos
    # (comparación sin distinguir mayúsculas ni espacios sobrantes).
    title_clean = (form.title or "").strip()
    if not title_clean:
        raise HTTPException(status_code=400, detail="El título del formato es obligatorio")
    name_taken = (
        db.query(Form.id)
        .filter(func.lower(func.trim(Form.title)) == title_clean.lower())
        .first()
    )
    if name_taken:
        raise HTTPException(status_code=400, detail="Ya existe un formato con ese nombre")

    try:
        existing_users = db.query(User.id).filter(User.id.in_(form.assign_user)).all()
        if len(existing_users) != len(form.assign_user):
            raise HTTPException(status_code=404, detail="Uno o más usuarios asignados no existen")

        db_form = Form(
            user_id=user_id,
            title=form.title.upper().strip() if form.title else form.title,
            description=form.description.upper().strip() if form.description else form.description,
            format_type=form.format_type,
            id_category=form.id_category,
            project_id=form.project_id,
            created_at=datetime.utcnow(),
            # Guía v3: formato nace como borrador
            form_status=FormStatus.borrador,
            draft_class=DraftClass.nuevo,
            version=1,
            responsible_id=user_id,
            is_enabled=False,  # No se puede diligenciar hasta publicar
        )

        for assigned_user_id in form.assign_user:
            db_form.form_moderators.append(FormModerators(user_id=assigned_user_id))

        db.add(db_form)
        db.commit()
        db.refresh(db_form)

        # Guía v3: lineage = su propio id
        db_form.lineage_id = db_form.id
        db.commit()

        # ✅ SOLO sincronizar si el usuario lo aceptó
        if db_form.id_category and getattr(form, 'sync_approvers', True):
            sync_form_approvals_from_category(
                db=db,
                form_id=db_form.id,
                category_id=db_form.id_category,
                replace=True
            )

        response = {
            "id": db_form.id,
            "user_id": db_form.user_id,
            "title": db_form.title,
            "description": db_form.description,
            "format_type": db_form.format_type.value,
            "created_at": db_form.created_at,
            "id_category": db_form.id_category,
            "form_status": db_form.form_status.value,
            "assign_user": [moderator.user_id for moderator in db_form.form_moderators]
        }
        return response

    except HTTPException:
        # Errores de validación deliberados (nombre duplicado, usuarios
        # inexistentes) deben propagarse con su status real, no como 500.
        db.rollback()
        raise
    except IntegrityError as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=_integrity_detail(e, "Error al crear el formulario"))
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Error interno: {str(e)}")

def get_form_id_users(db: Session, form_id: int):
    """
    Obtiene solo la información básica de un formulario.
    
    Retorna:
    - id
    - title
    - description
    - created_at
    - format_type
    
    Para obtener más información usa los endpoints especializados:
    - GET /{form_id}/design - para el diseño visual
    - GET /{form_id}/questions - para las preguntas
    - GET /{form_id}/responses/user - para las respuestas del usuario
    """
    # Consulta simple sin joinedload
    form = db.query(Form).filter(Form.id == form_id).first()

    if not form:
        return None

    # Retornar solo información básica
    return {
        "id": form.id,
        "title": form.title,
        "description": form.description,
        "created_at": form.created_at.isoformat() if hasattr(form, 'created_at') and form.created_at else None,
        "format_type": form.format_type.name if hasattr(form, 'format_type') else None,
        "user_id": form.user_id if hasattr(form, 'user_id') else None,
        # Sin esto, desde fuera no se sabía si el formato es un borrador sin
        # pedir la lista de borradores (informe 22-nov, 4.4).
        "form_status": form.form_status.value if form.form_status else None,
        "is_enabled": form.is_enabled,
    }

def get_form(db: Session, form_id: int, user_id: int):
    # Cargar el formulario con sus preguntas. Las respuestas NO van en el
    # joinedload: traía las de TODOS los usuarios con todas sus answers para
    # luego quedarse con las de uno en Python, y /forms/all lo repetía por cada
    # formato (picos de RAM que tumbaron el Vultr el 2026-09-25).
    form = db.query(Form).options(
        joinedload(Form.questions).joinedload(Question.options),
    ).filter(Form.id == form_id).first()

    if not form:
        return None

    # Solo las respuestas de este usuario, y solo en formatos abiertos. Van en
    # una variable local: reasignar `form.responses` en un objeto de la sesión
    # es arriesgado si algo hace commit después.
    if form.format_type.name in ['abierto', 'semi_abierto']:
        respuestas_usuario = db.query(Response).options(
            joinedload(Response.answers)
        ).filter(Response.form_id == form_id, Response.user_id == user_id).all()
    else:
        respuestas_usuario = []

    questions_data = []

    for question in form.questions:
        form_answer = db.query(FormAnswer).filter(
            FormAnswer.form_id == form_id,
            FormAnswer.question_id == question.id
        ).first()
        is_repeated = form_answer.is_repeated if form_answer else False

        question_dict = {
            "id": question.id,
            "required": question.required,
            "question_text": question.question_text,
            "question_type": question.question_type,
            "root": question.root,
            "options": [
                {"id": option.id, "option_text": option.option_text}
                for option in question.options
            ],
            "is_repeated": is_repeated
        }

        # Si es tipo location, aplicar lógica extendida
        if question.question_type == "location":
            relation = db.query(QuestionLocationRelation).filter_by(
                form_id=form_id,
                origin_question_id=question.id
            ).first()

            if relation:
                target_question_id = relation.target_question_id

                # Buscar todas las respuestas al target_question_id
                target_answers = db.query(Answer).filter(
                    Answer.question_id == target_question_id
                ).all()

                # Agrupar por response_id y buscar todas las respuestas asociadas a ese formulario
                related_data = []
                seen_response_ids = set()

                for ans in target_answers:
                    response = db.query(Response).filter(Response.id == ans.response_id).first()
                    if not response or response.id in seen_response_ids:
                        continue  # evitar duplicados
                    seen_response_ids.add(response.id)

                    # Buscar todas las preguntas de ese formulario
                    form_question_ids = db.query(FormQuestion.question_id).filter(
                        FormQuestion.form_id == response.form_id
                    ).all()
                    form_question_ids = [fq[0] for fq in form_question_ids]

                    # Obtener todas las respuestas del response actual
                    all_answers = db.query(Answer).filter(
                        Answer.response_id == response.id,
                        Answer.question_id.in_(form_question_ids)
                    ).all()

                    related_data.append({
                        "response_id": response.id,
                        "form_id": response.form_id,
                        "answers": [
                            {
                                "question_id": a.question_id,
                                "answer_text": a.answer_text
                            } for a in all_answers
                        ]
                    })

                question_dict["related_answers"] = related_data

        questions_data.append(question_dict)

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
                result = f"Datos biométricos de {person_name} registrados"
            else:
                result = f"Error en el registro de datos biométricos de {person_name}"
            
            return result
            
        except (json.JSONDecodeError, KeyError, TypeError) as e:
            # Si hay error al parsear JSON, devolver un mensaje genérico
            return "Datos biométricos procesados"

    # Crear un diccionario de tipos de pregunta por question_id para referencia rápida
    question_types_map = {q.id: q.question_type for q in form.questions}

    # Respuestas del usuario (si corresponde)
    responses_data = []
    for response in respuestas_usuario:
        response_dict = {
            "id": response.id,
            "user_id": response.user_id,
            "answers": []
        }
        
        for answer in response.answers:
            # Obtener el tipo de pregunta para esta respuesta
            question_type = question_types_map.get(answer.question_id, "text")
            
            # Procesar la respuesta según el tipo de pregunta
            processed_answer_text = process_regisfacial_answer(answer.answer_text, question_type)
            
            response_dict["answers"].append({
                "id": answer.id,
                "question_id": answer.question_id,
                "answer_text": processed_answer_text
            })
        
        responses_data.append(response_dict)

    return {
        "id": form.id,
        "description": form.description,
        "created_at": form.created_at.isoformat(),
        "user_id": form.user_id,
        "title": form.title,
        "format_type": form.format_type.name,
        "form_design": form.form_design,
        "questions": questions_data,
        "responses": responses_data
    }
    
    
def invalidate_form_cache(form_id: int):
    """
    Invalida todos los cachés relacionados con un formulario.
    """
    keys_to_delete = [
        f"form_design:{form_id}",
        f"form_questions:{form_id}",
        f"form_questions:v2:{form_id}",
    ]
    
    deleted = redis_client.delete(*keys_to_delete)
    
    return deleted

def process_regisfacial_answer(answer_text: str, question_type: str) -> str:
    """
    Procesa las respuestas de tipo regisfacial para mostrar texto descriptivo
    en lugar del JSON completo de faceData.
    """
    if question_type != "regisfacial" or not answer_text:
        return answer_text
    
    try:
        face_data = json.loads(answer_text)
        
        # Buscar personName en diferentes estructuras
        person_name = "Usuario"
        success = False
        
        if isinstance(face_data, dict) and "faceData" in face_data:
            face_info = face_data["faceData"]
            if isinstance(face_info, dict):
                success = face_info.get("success", False)
                person_name = face_info.get("personName", "Usuario")
        elif isinstance(face_data, dict):
            success = face_data.get("success", False)
            person_name = face_data.get("personName", face_data.get("person_name", "Usuario"))
        
        if success:
            return f"Datos biométricos de {person_name} registrados"
        else:
            return f"Error en el registro de datos biométricos de {person_name}"
            
    except (json.JSONDecodeError, KeyError, TypeError):
        return "Datos biométricos procesados"

    
def get_forms(db: Session, skip: int = 0, limit: int = 10):
    return db.query(Form).offset(skip).limit(limit).all()


def get_question_by_id(db: Session, question_id: int) -> Question:
    return db.query(Question).filter(Question.id == question_id).first()

def get_question_by_id_with_category(db: Session, question_id: int):
    """
    Obtiene una pregunta específica por su ID con su categoría relacionada.
    """
    return db.query(Question).options(joinedload(Question.category)).filter(Question.id == question_id).first()

# Formatos vinculados a cada pregunta: en consulta aparte y solo id + título
# (lo único que pide FormBasicInfo). Con joinedload viajaba la fila completa
# del formato —form_design incluido— repetida por cada pregunta suya
# (auditoría 20-nov #13).
_FORMS_LIVIANOS = selectinload(Question.forms).load_only(Form.id, Form.title)


def get_questions(db: Session):
    """Todas las preguntas del sistema, con su categoría, sus formatos y —si la
    tiene— la pregunta de la que traen datos.

    Esto era un N+1 brutal: por CADA pregunta se hacía una consulta a
    `question_table_relations` y, si tenía relación, OTRA a `questions` para leer
    el texto de la pregunta relacionada. Con unas pocas miles de preguntas son
    miles de viajes a la base en una sola petición, y es la pantalla de Campos
    (la de las carpetas con todas las preguntas) la que lo dispara: fue lo que
    tumbó el servidor.

    Ahora son tres consultas en total, sin importar cuántas preguntas haya.
    """
    questions = db.query(Question).options(
        joinedload(Question.category),
        _FORMS_LIVIANOS  # ← formatos vinculados: solo id y título
    ).all()

    return _con_pregunta_relacionada(db, questions)


def _con_pregunta_relacionada(db: Session, questions):
    """Le cuelga a cada pregunta de qué otra pregunta trae datos.

    En DOS consultas para todo el lote, pase lo que pase. Antes esto se hacía
    dentro de un bucle —una consulta por pregunta, y otra para leer el texto de
    la relacionada—, lo que con miles de preguntas eran miles de viajes a la base
    en una sola petición.
    """
    if not questions:
        return questions

    ids = [q.id for q in questions]

    relaciones = dict(
        db.query(
            QuestionTableRelation.question_id,
            QuestionTableRelation.related_question_id,
        )
        .filter(
            QuestionTableRelation.question_id.in_(ids),
            QuestionTableRelation.related_question_id.isnot(None),
        )
        .all()
    )

    ids_relacionadas = {qid for qid in relaciones.values() if qid}
    textos = {}
    if ids_relacionadas:
        textos = dict(
            db.query(Question.id, Question.question_text)
            .filter(Question.id.in_(ids_relacionadas))
            .all()
        )

    for question in questions:
        relacionada_id = relaciones.get(question.id)
        if not relacionada_id:
            continue
        texto = textos.get(relacionada_id)
        if texto is None:
            continue
        question.related_question_id = relacionada_id
        question.related_question = {
            "id": relacionada_id,
            "question_text": texto,
        }

    return questions

def get_questions_by_category_id(db: Session, category_id: Optional[int]):
    """
    Obtiene preguntas filtradas por categoría desde la base de datos.
    
    Parámetros:
    -----------
    db : Session
        Sesión de base de datos.
    category_id : Optional[int]
        ID de la categoría. Si es None, filtra por preguntas sin categoría.
    
    Retorna:
    --------
    List[Question]:
        Lista de preguntas filtradas.
    """
    # Mismos datos que el listado completo (categoría, formatos vinculados y la
    # pregunta de la que trae datos): así la pantalla de Campos puede cargar una
    # carpeta a la vez sin perder nada de lo que muestra.
    query = db.query(Question).options(
        joinedload(Question.category),
        _FORMS_LIVIANOS,
    )

    if category_id is None:
        # Traer preguntas sin categoría (id_category es null)
        questions = query.filter(Question.id_category == None).all()
    else:
        # Traer preguntas de la categoría específica
        questions = query.filter(Question.id_category == category_id).all()

    return _con_pregunta_relacionada(db, questions)

def update_question(db: Session, question_id: int, question: QuestionUpdate) -> Question:
    """
    Actualiza los campos de una pregunta en la base de datos.

    Solo se modifican los campos que están presentes en el objeto `question`.

    Parámetros:
    -----------
    db : Session
        Sesión de base de datos activa.

    question_id : int
        ID de la pregunta que se desea modificar.

    question : QuestionUpdate
        Datos nuevos para la pregunta (pueden ser parciales).

    Retorna:
    --------
    Question:
        Instancia actualizada de la pregunta.

    Lanza:
    ------
    HTTPException:
        - 400: Si ocurre un error de integridad al intentar actualizar.
    """
    try:
        db_question = db.query(Question).filter(Question.id == question_id).first()
        if not db_question:
            return None
        
        for key, value in question.model_dump(exclude_unset=True).items():
            if key in ("question_text", "description") and isinstance(value, str):
                value = value.strip().upper()
            setattr(db_question, key, value)
        
        db.commit()
        db.refresh(db_question)
        return db_question
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Error updating question with the provided information")

def add_questions_to_form(db: Session, form_id: int, question_ids: List[int]):
    try:

        db_form = db.query(Form).options(
            joinedload(Form.category),
            joinedload(Form.questions)
        ).filter(Form.id == form_id).first()
        if not db_form:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Form not found")

        current_question_ids = {fq.id for fq in db_form.questions}


        new_question_ids = set(question_ids) - current_question_ids

        if not new_question_ids:

            return db_form

        new_questions = db.query(Question).filter(Question.id.in_(new_question_ids)).all()

        if len(new_questions) != len(new_question_ids):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="One or more questions not found"
            )

        form_questions = []
        for question in new_questions:
            fq = FormQuestion(form_id=form_id, question_id=question.id)
            form_questions.append(fq)

        db.bulk_save_objects(form_questions)
        db.commit()

        db.refresh(db_form)
        return db_form

    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Error assigning questions to the form")

# Option CRUD Operations
def create_options(db: Session, options: List[OptionCreate]):
    """
    Crea varias opciones de respuesta en la base de datos.

    Parámetros:
    -----------
    db : Session
        Sesión activa de base de datos.

    options : List[OptionCreate]
        Lista de opciones con datos para ser insertadas en la tabla de opciones.

    Retorna:
    --------
    List[Option]:
        Lista de objetos `Option` creados en la base de datos.

    Lanza:
    ------
    HTTPException:
        - 400: Si ocurre un error al insertar las opciones.
    """
    try:
        db_options = []
        for option in options:
            db_option = Option(question_id=option.question_id, option_text=option.option_text.upper().strip() if option.option_text else option.option_text)
            db.add(db_option)
            db_options.append(db_option)
        db.commit()
        for db_option in db_options:
            db.refresh(db_option)
        return db_options
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Error creating the options for the question")

def get_options_by_question_id(db: Session, question_id: int):
    return db.query(Option).filter(Option.question_id == question_id).all()

# Response CRUD Operations
def create_response(db: Session, response: ResponseCreate, form_id: int, user_id: int):
    db_response = Response(form_id=form_id, user_id=user_id, submitted_at=response.submitted_at)
    db.add(db_response)
    db.commit()
    db.refresh(db_response)
    return db_response

def get_responses(db: Session, form_id: int):
    # Solo diligenciamientos: las respuestas de aprobador cuelgan de ellos.
    return response_scope.only_submissions(
        db.query(Response).filter(Response.form_id == form_id)
    ).all()

# Answer CRUD Operations
def create_answer(db: Session, answer: AnswerCreate, response_id: int, question_id: int):
    db_answer = Answer(response_id=response_id, question_id=question_id, answer_text=answer.answer_text, file_path=answer.file_path)
    db.add(db_answer)
    db.commit()
    db.refresh(db_answer)
    return db_answer

def get_answers(db: Session, response_id: int):
    return db.query(Answer).filter(Answer.response_id == response_id).all()

def create_project(db: Session, project_data: ProjectCreate):
    """
    Crea un nuevo proyecto en la base de datos.

    Parámetros:
    -----------
    db : Session
        Sesión activa de la base de datos.

    project_data : ProjectCreate
        Datos del proyecto que se desean crear.

    Retorna:
    --------
    Project:
        Objeto del proyecto recién creado.
    """
    data = project_data.dict()
    if data.get('name'):
        data['name'] = data['name'].upper().strip()
    if data.get('description'):
        data['description'] = data['description'].upper().strip()
    new_project = Project(**data)
    db.add(new_project)
    db.commit()
    db.refresh(new_project)
    return new_project

def get_all_projects(db: Session):
    """
    Consulta todos los proyectos registrados en la base de datos.

    Parámetros:
    -----------
    db : Session
        Sesión activa de la base de datos.

    Retorna:
    --------
    List[Project]:
        Lista de instancias del modelo `Project`.
    """
    return db.query(Project).all()

def delete_project_by_id(db: Session, project_id: int):
    project = db.query(Project).filter(Project.id == project_id).first()

    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    existing_forms = db.query(Form).filter(Form.project_id == project_id).first()
    if existing_forms:
        raise HTTPException(status_code=400, detail="No se puede eliminar el proyecto porque tiene formularios asociados.")

    db.delete(project)
    db.commit()

    return {"message": "Project deleted successfully"}


def get_forms_by_project(db: Session, project_id: int):
    """Consulta los formularios asociados a un proyecto específico"""
    forms = db.query(Form).filter(Form.project_id == project_id).all()

    if not forms:
        raise HTTPException(status_code=404, detail="No forms found for this project")

    return forms

def get_responses_by_project(db: Session, project_id: int):
    # Obtiene los formularios asociados al proyecto
    forms = db.query(Form).filter(Form.project_id == project_id).all()

    if not forms:
        raise HTTPException(status_code=404, detail="No forms found for this project")

    # Obtiene los IDs de los formularios
    form_ids = [form.id for form in forms]

    # Consulta las respuestas relacionadas con esos formularios
    responses = (
        db.query(Response)
        .filter(Response.form_id.in_(form_ids))
        .all()
    )

    # Combina los formularios y sus respuestas (solo si hay respuestas)
    result = []
    for form in forms:
        form_responses = []
        for response in responses:
            if response.form_id == form.id:
                # Obtiene las respuestas detalladas (answers) para cada response y su texto de pregunta
                answers = db.query(Answer).filter(Answer.response_id == response.id).all()
                detailed_answers = []
                for answer in answers:
                    question = db.query(Question).filter(Question.id == answer.question_id).first()
                    detailed_answers.append({
                        "id": answer.id,
                        "answer_text": answer.answer_text,
                        "response_id": answer.response_id,
                        "question_id": answer.question_id,
                        "file_path": answer.file_path,
                        "question_text": question.question_text if question else None
                    })
                form_responses.append({
                    "response": response,
                    "answers": detailed_answers
                })
        if form_responses:  # Solo añade formularios con respuestas
            result.append({"form": form, "responses": form_responses})

    if not result:
        raise HTTPException(status_code=404, detail="No responses found for this project's forms")

    return result

def delete_question_from_db(db: Session, question_id: int):
    # Verificar si la pregunta está vinculada a algún formulario
    form_links = db.query(FormQuestion).filter(FormQuestion.question_id == question_id).count()
    
    if form_links > 0:
        raise ValueError(
            f"No se puede eliminar la pregunta {question_id} porque está vinculada a {form_links} formulario(s). "
            "Primero desvincúlela de todos los formularios."
        )
    
    # 1. Eliminar respuestas (answers)
    db.query(Answer).filter(Answer.question_id == question_id).delete()

    # 2. Eliminar respuestas de formulario (form_answers)
    db.query(FormAnswer).filter(FormAnswer.question_id == question_id).delete()

    # 3. Eliminar opciones (options)
    db.query(Option).filter(Option.question_id == question_id).delete()

    # 4. Eliminar relaciones en question_table_relations
    db.query(QuestionTableRelation).filter(
        (QuestionTableRelation.question_id == question_id) |
        (QuestionTableRelation.related_question_id == question_id)
    ).delete()

    # 5. Eliminar filtros relacionados en question_filter_conditions
    db.query(QuestionFilterCondition).filter(
        (QuestionFilterCondition.filtered_question_id == question_id) |
        (QuestionFilterCondition.source_question_id == question_id) |
        (QuestionFilterCondition.condition_question_id == question_id)
    ).delete()

    # 6. Finalmente, eliminar la pregunta
    db.query(Question).filter(Question.id == question_id).delete()

    db.commit()


async def post_create_response(
    db,
    form_id: int,
    user_id: int,
    current_user,
    request,
    mode: str = "online",
    repeated_id: str = None,
    create_approvals: bool = True,
    status = None,  # ResponseStatus
    send_notifications: bool = True,
    reservas_consecutivo: Optional[dict] = None,
):
    """
    Función modificada para incluir el estado y el envío de correos EN BACKGROUND.

    `send_notifications`: por defecto True (diligenciamiento normal, sin cambios).
    La importación masiva por Excel lo pasa en False para NO enviar un correo de
    notificación por cada registro (eso satura el SMTP y dispara bloqueos por
    "actividad inusual"); en ese flujo el usuario recibe un único correo resumen
    al terminar el job. Las aprobaciones, bitácora y estado se crean igual.
    """
    from app.models import Form, User, Response, ResponseApproval, FormApproval, FormCloseConfig
    from app.models import ApprovalStatus, ResponseStatus
    from sqlalchemy import func
    from fastapi import HTTPException
    

    
    form = db.query(Form).filter(Form.id == form_id).first()
    user = db.query(User).filter(User.id == user_id).first()

    if not form:
        raise HTTPException(status_code=404, detail="Form not found")
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    last_mode_response = db.query(Response).filter(Response.mode == mode).order_by(Response.mode_sequence.desc()).first()
    new_mode_sequence = last_mode_response.mode_sequence + 1 if last_mode_response else 1

    # SECURITY (fix #5 auditoría 28-may-2026): antes había TRES `commit()`
    # separados (Response → RelationBitacora → ResponseApproval) sin rollback.
    # Si el segundo o tercero fallaba, la Response (y/o la relación bitácora)
    # quedaban huérfanas en BD. Ahora se hace en UNA SOLA transacción con
    # `db.flush()` para obtener IDs y un único `commit()` al final, con
    # rollback explícito en error.
    approvers_created = 0
    try:
        response = Response(
            form_id=form_id,
            user_id=user_id,
            mode=mode,
            mode_sequence=new_mode_sequence,
            submitted_at=func.now(),
            repeated_id=repeated_id,
            status=status
        )
        db.add(response)
        db.flush()  # obtiene response.id sin committear

        # ✅ Crear relación en bitácora
        relation_bitacora = RelationBitacora(
            id_response=response.id
        )
        db.add(relation_bitacora)
        db.flush()  # obtiene relation_bitacora.id sin committear

        if create_approvals:
            form_approvals = db.query(FormApproval).filter(
                FormApproval.form_id == form_id,
                FormApproval.is_active == True
            ).all()

            for approver in form_approvals:
                response_approval = ResponseApproval(
                    response_id=response.id,
                    user_id=approver.user_id,
                    sequence_number=approver.sequence_number,
                    is_mandatory=approver.is_mandatory,
                    status=ApprovalStatus.pendiente,
                    # Hereda firm_mode y la pregunta regisfacial fuente de la
                    # plantilla al momento de enviar. Fija las reglas para esta
                    # respuesta, aunque luego el admin cambie el template del formato.
                    firm_mode=getattr(approver, "firm_mode", "button") or "button",
                    firm_source_question_id=getattr(approver, "firm_source_question_id", None),
                    # Aprobador o recibidor: se congela al enviar.
                    participant_role=getattr(approver, "participant_role", "approver") or "approver",
                    receives_from_user_ids=getattr(approver, "receives_from_user_ids", None),
                    # Cuándo le toca al recibidor suelto: también se congela.
                    receive_timing=getattr(approver, "receive_timing", None) or "after_approvals",
                )
                db.add(response_approval)
                approvers_created += 1

        # Consecutivo automático: el número se pone al ENVIAR, en esta misma
        # transacción (informe 22-nov, 3.2). Un borrador no gasta número; lo
        # recibe en close-response.
        # Si el formato se abrió con números reservados (3-dic-2026), se usan
        # esos; en un borrador también se guardan, porque ya están gastados.
        consecutivos_asignados = {}
        from app.core import consecutivos
        if status == ResponseStatus.submitted:
            consecutivos_asignados = consecutivos.asignar(
                db, response.id, form_id,
                reservas=reservas_consecutivo, user_id=user_id,
            )
        elif reservas_consecutivo:
            consecutivos_asignados = consecutivos.asignar(
                db, response.id, form_id,
                reservas=reservas_consecutivo, user_id=user_id,
                solo_reservados=True,
            )

        db.commit()
        db.refresh(response)
        db.refresh(relation_bitacora)
    except HTTPException:
        db.rollback()
        raise
    except Exception as e:
        db.rollback()
        raise HTTPException(
            status_code=500,
            detail=f"Error al crear la respuesta. Cambios revertidos: {str(e)}"
        )

    if send_notifications and approvers_created > 0:
        send_mails_to_next_supporters(response.id, db)

    # Si no hay aprobadores, enviar correos EN UN THREAD SEPARADO (NO BLOQUEA)
    if send_notifications and (not create_approvals or approvers_created == 0):
        try:
            form_close_config = db.query(FormCloseConfig).filter(
                FormCloseConfig.form_id == form_id
            ).first()
            
            if form_close_config:
                # EJECUTAR EN THREAD SEPARADO - NO ESPERA
                from app.database import SessionLocal
                
                run_async_in_thread(
                    send_form_action_emails_background,
                    SessionLocal,
                    form_id=form.id,
                    current_user_id=current_user.id,
                    request=request
                )

        except Exception as e:
            logger.error(f"❌ Error al iniciar correos de cierre: {str(e)}")

    return {
        "message": "Response saved successfully",
        "response_id": response.id,
        "id_relation_bitacora": relation_bitacora.id, 
        "status": status.value if status else "draft",
        "mode": mode,
        "mode_sequence": new_mode_sequence,
        "approvers_created": approvers_created,
        "emails_status": "en_proceso",
        # {question_id: valor} de los consecutivos que se pusieron al enviar.
        "consecutivos": {str(k): v for k, v in consecutivos_asignados.items()},
    }


async def create_answer_in_db(answer, db: Session, current_user: User, request, send_emails: bool = True, id_relation_bitacora: int = None):
    """
    ✅ MODIFICADO: Ya NO envía correos aquí, eso se hace en post_create_response
    """
    
    created_answers = []

    # Caso 1: Múltiples respuestas (JSON dict)
    if isinstance(answer.question_id, str):
        try:
            parsed_answer = json.loads(answer.answer_text)
            if not isinstance(parsed_answer, dict):
                raise ValueError("answer_text must be JSON dict for multiple answers")

            for question_id_str, text in parsed_answer.items():
                question_id = int(question_id_str)
                new_answer = Answer(
                    response_id=answer.response_id,
                    question_id=question_id,
                    answer_text=text,
                    file_path=answer.file_path,
                    repeated_id=getattr(answer, "repeated_id", None),
                    repeater_row_index=getattr(answer, "repeater_row_index", None),
                    parent_repeated_id=getattr(answer, "parent_repeated_id", None),
                    form_design_element_id=answer.form_design_element_id
                )
                db.add(new_answer)
                db.flush()
                # 🆕 Crear bitácora pregunta-respuesta
                question = db.query(Question).filter(Question.id == question_id).first()
                response = db.query(Response).filter(Response.id == answer.response_id).first()
                form = db.query(Form).filter(Form.id == response.form_id).first()
                
                if question and question.question_type == "file":
                    bitacora_answer = answer.file_path
                else:
                    bitacora_answer = text
                qa_bitacora = QuestionAndAnswerBitacora(
                    id_relation_bitacora=id_relation_bitacora,
                    name_format=form.title,
                    name_user=f"{current_user.name}",
                    question=question.question_text if question else "",
                    answer=bitacora_answer
                )

                db.add(qa_bitacora)

                created_answers.append(new_answer)

            db.commit()
            for ans in created_answers:
                db.refresh(ans)

        except Exception as e:
            db.rollback()
            raise HTTPException(status_code=400, detail=f"Error: {str(e)}")

    # Caso 2: Respuesta simple
    elif isinstance(answer.question_id, int):
        single_answer_result = save_single_answer(
            answer,
            db,
            id_relation_bitacora,
            current_user
        )

        created_answers = [single_answer_result] if single_answer_result else []
    else:
        raise HTTPException(status_code=400, detail="Invalid question_id type")

    # 🆕 REMOVIDO: Ya no enviamos correos aquí
    # Los correos se envían en post_create_response cuando se completa el formulario

    # Retornar resultado
    if isinstance(answer.question_id, str):
        return {
            "message": "Multiple answers saved",
            "answers": [{"id": a.id, "question_id": a.question_id} for a in created_answers]
        }
    else:
        return created_answers[0] if created_answers else None

def save_single_answer(answer, db: Session, id_relation_bitacora: int, current_user: User):
    """
    ✅ MODIFICADO: Ahora guarda form_design_element_id
    """

    # Buscar respuesta existente (opcional, dependiendo de tu lógica)
    existing_answer = db.query(Answer).filter(
        Answer.response_id == answer.response_id,
        Answer.question_id == answer.question_id
    ).first()

    # Crear nueva respuesta
    new_answer = Answer(
        response_id=answer.response_id,
        question_id=answer.question_id,
        answer_text=answer.answer_text,
        file_path=answer.file_path,
        # ✅ NUEVO: Guardar el UUID
        form_design_element_id=answer.form_design_element_id,
        # Fila del repetidor. El frontend siempre los mandó, pero el schema no
        # los declaraba y se perdían: sin esto no se puede saber a qué fila
        # pertenece cada dato (rompía el filtro de filas por aprobador, que
        # tenía que reconstruirlas por posición).
        repeated_id=getattr(answer, "repeated_id", None),
        repeater_row_index=getattr(answer, "repeater_row_index", None),
        parent_repeated_id=getattr(answer, "parent_repeated_id", None),
    )

    db.add(new_answer)

    question = db.query(Question).filter(Question.id == answer.question_id).first()
    response = db.query(Response).filter(Response.id == answer.response_id).first()
    form = db.query(Form).filter(Form.id == response.form_id).first()
    if question and question.question_type == "file":
        bitacora_answer = answer.file_path
    else:
        bitacora_answer = answer.answer_text
    qa_bitacora = QuestionAndAnswerBitacora(
        id_relation_bitacora=id_relation_bitacora,
        name_format=form.title,
        name_user=f"{current_user.name}",
        question=question.question_text if question else "",
        answer=bitacora_answer
    )

    db.add(qa_bitacora)
    db.commit()
    db.refresh(new_answer)

    
    return {
        "message": "Respuesta guardada exitosamente", 
        "answer_id": new_answer.id
    }

def check_form_data(db: Session, form_id: int):
    """
    Obtiene los datos completos de un formulario y sus respuestas.

    Esta función busca un formulario por su ID y construye una estructura detallada
    que incluye los siguientes elementos:
    - Información básica del formulario.
    - Datos del creador del formulario.
    - Datos del proyecto asociado (si existe).
    - Lista de respuestas, cada una con su usuario y respuestas a preguntas.
    - Información de cada pregunta respondida.

    Args:
        db (Session): Sesión de base de datos SQLAlchemy.
        form_id (int): ID del formulario que se desea consultar.

    Returns:
        dict: Estructura con toda la información del formulario y sus respuestas.

    Raises:
        HTTPException: 
            - 404 si el formulario con el ID especificado no existe.
    """
    form = db.query(Form).filter(Form.id == form_id).first()
    if not form:
        raise HTTPException(status_code=404, detail="Form not found")
    
    responses = response_scope.only_submissions(
        db.query(Response).filter(Response.form_id == form_id)
    ).all()
    answers = db.query(Answer).join(Response, Answer.response_id == Response.id).filter(Response.form_id == form_id).all()
    questions = db.query(Question).all()
    
    form_data = {
        "form_id": form.id,
        "title": form.title,
        "description": form.description,
        "created_at": form.created_at,
        "user": {
            "id": form.user.id,
            "name": form.user.name,
            "nickname": form.user.nickname  # Nuevo campo agregado
        } if form.user else None,
        # Form no declara la relación `project` (solo project_id): leerlo por id.
        "project": (
            {"id": _proj.id, "name": _proj.name}
            if (_proj := (db.get(Project, form.project_id) if form.project_id else None))
            else None
        ),
        "has_responses": bool(responses),
        "responses": [
            {
                "response_id": response.id,
                "user": {
                    "id": response.user.id,
                    "name": response.user.name,
                    "nickname": response.user.nickname  # Nuevo campo agregado
                } if response.user else None,
                "submitted_at": response.submitted_at,
                "answers": [
                    {
                        "answer_id": answer.id,
                        "question_id": answer.question_id,
                        "answer_text": answer.answer_text,
                        "question": {
                            "id": question.id,
                            "question_text": question.question_text,
                            "question_type": question.question_type.name
                        } if (question := next((q for q in questions if q.id == answer.question_id), None)) else None
                    }
                    for answer in answers if answer.response_id == response.id
                ]
            } for response in responses
        ]
    }
    
    return form_data


import json

def create_form_schedule(
    db: Session, 
    form_id: int, 
    user_id: int, 
    frequency_type: str,
    repeat_days: list[str] | None, 
    interval_days: int | None, 
    specific_date: datetime | None,
    status: bool
):
    """
    Crea o actualiza un registro de programación de formulario en la base de datos.

    Si ya existe una programación con la combinación `form_id` y `user_id`, actualiza el registro. 
    En caso contrario, se crea uno nuevo. La programación permite establecer diferentes tipos 
    de frecuencia (diaria, semanal, específica, etc.).

    Args:
        db (Session): Sesión de la base de datos.
        form_id (int): ID del formulario a programar.
        user_id (int): ID del usuario al que está asignada la programación.
        frequency_type (str): Tipo de frecuencia ('daily', 'weekly', 'specific', etc.).
        repeat_days (list[str] | None): Días de la semana en los que se repite (si aplica).
        interval_days (int | None): Intervalo en días entre ejecuciones (si aplica).
        specific_date (datetime | None): Fecha específica para la programación (si aplica).
        status (bool): Estado de la programación (activa/inactiva).

    Returns:
        FormSchedule: Instancia del objeto programado.
    """
    # Verificar si ya existe un registro con esa combinación
    existing_schedule = db.query(FormSchedule).filter_by(form_id=form_id, user_id=user_id).first()

    if existing_schedule:
        # Si existe, actualiza el registro
        existing_schedule.frequency_type = frequency_type
        existing_schedule.repeat_days = json.dumps(repeat_days) if repeat_days else None
        existing_schedule.interval_days = interval_days
        existing_schedule.specific_date = specific_date
        existing_schedule.status = status
        db.commit()
        db.refresh(existing_schedule)
        return existing_schedule
    else:
        # Si no existe, crea uno nuevo
        new_schedule = FormSchedule(
            form_id=form_id,
            user_id=user_id,
            frequency_type=frequency_type,
            repeat_days=json.dumps(repeat_days) if repeat_days else None,
            interval_days=interval_days,
            specific_date=specific_date,
            status=status
        )
        db.add(new_schedule)
        db.commit()
        db.refresh(new_schedule)
        return new_schedule


def _has_column(db: Session, table: str, column: str) -> bool:
    """Verifica si una columna existe en la tabla (cache en memoria)."""
    cache_key = f"{table}.{column}"
    if not hasattr(_has_column, "_cache"):
        _has_column._cache = {}
    if cache_key not in _has_column._cache:
        try:
            result = db.execute(
                text("SELECT 1 FROM information_schema.columns WHERE table_name=:t AND column_name=:c"),
                {"t": table, "c": column}
            ).first()
            _has_column._cache[cache_key] = result is not None
        except Exception:
            _has_column._cache[cache_key] = False
    return _has_column._cache[cache_key]


def fetch_all_users(db: Session):
    """
    Función para obtener un resumen de todos los usuarios.
    Solo trae campos esenciales sin información sensible como contraseñas.
    Excluye usuarios desactivados (is_active=False).
    """
    query = db.query(
        User.id,
        User.num_document,
        User.name,
        User.email,
        User.telephone,
        User.user_type,
        User.nickname,
        User.recognition_id,
        User.asign_bitacora,
        User.id_category,
        User.created_at,
        UserCategory.id.label('category_id'),
        UserCategory.name.label('category_name')
    ).outerjoin(
        UserCategory, User.id_category == UserCategory.id
    )
    if _has_column(db, "users", "is_active"):
        query = query.filter(User.is_active.is_(True))
    results = query.all()

    if not results:
        raise HTTPException(status_code=404, detail="No se encontraron usuarios")

    # Convertir a diccionarios
    return [
        {
            "id": r.id,
            "num_document": r.num_document,
            "email": r.email,
            "user_type": r.user_type.value,
            "asign_bitacora": r.asign_bitacora,
            "name": r.name,
            "telephone": r.telephone,
            "created_at": r.created_at.isoformat() if r.created_at else None,
            "category": {
                "id": r.category_id,
                "name": r.category_name
            } if r.category_id else None
        }
        for r in results
    ]


def fetch_users_selectable(db: Session, include_pii: bool = False):
    """
    Proyección liviana de usuarios para selectores (M-2).
    Excluye usuarios desactivados (is_active=False).
    """
    query = db.query(
        User.id,
        User.name,
        User.nickname,
        User.user_type,
        User.asign_bitacora,
        User.num_document,
        User.email,
        User.telephone,
        User.id_category,
        UserCategory.id.label('category_id'),
        UserCategory.name.label('category_name')
    ).outerjoin(
        UserCategory, User.id_category == UserCategory.id
    )
    if _has_column(db, "users", "is_active"):
        query = query.filter(User.is_active.is_(True))
    results = query.all()

    if not results:
        raise HTTPException(status_code=404, detail="No se encontraron usuarios")

    def to_dict(r):
        data = {
            "id": r.id,
            "name": r.name,
            "nickname": r.nickname,
            "user_type": r.user_type.value,
            "asign_bitacora": r.asign_bitacora,
            "category": {
                "id": r.category_id,
                "name": r.category_name
            } if r.category_id else None,
        }
        if include_pii:
            data["num_document"] = r.num_document
            data["email"] = r.email
            data["telephone"] = r.telephone
        else:
            # Campos presentes pero vacíos para no romper componentes que los leen.
            data["num_document"] = None
            data["email"] = None
            data["telephone"] = None
        return data

    return [to_dict(r) for r in results]


def get_response_id(db: Session, form_id: int, user_id: int):
    """Obtiene el ID de Response basado en form_id y user_id."""
    stmt = select(Response.id).where(Response.form_id == form_id, Response.user_id == user_id)
    result = db.execute(stmt).scalar()  # `.scalar()` devuelve solo el ID si existe

    if result is None:
        raise HTTPException(status_code=404, detail="No se encontró la respuesta")

    return {"response_id": result}
def get_all_forms_paginated(
    db: Session,
    page: int = 1,
    page_size: int = 30,
    sort_by: str = "id",
    sort_dir: str = "desc",
    date_from: str = None,
    date_to: str = None,
    category_id: int = None,
    format_type: str = None,
    is_enabled: bool = None,
    search: str = None,
):
    """
    Consulta paginada de formularios con filtros avanzados y conteos.
    """
    from app.models import FormStatus, FormModerators, Response
    from sqlalchemy import func as sqlfunc, case
    from datetime import datetime

    offset = (page - 1) * page_size

    # Subqueries para conteos
    response_count_sq = (
        db.query(Response.form_id, sqlfunc.count(Response.id).label("cnt"))
        .filter(Response.parent_response_id.is_(None))
        .group_by(Response.form_id)
        .subquery()
    )
    assigned_count_sq = (
        db.query(FormModerators.form_id, sqlfunc.count(FormModerators.id).label("cnt"))
        .group_by(FormModerators.form_id)
        .subquery()
    )

    # Query base
    base_query = (
        db.query(
            Form,
            sqlfunc.coalesce(response_count_sq.c.cnt, 0).label("response_count"),
            sqlfunc.coalesce(assigned_count_sq.c.cnt, 0).label("assigned_count"),
        )
        .outerjoin(response_count_sq, Form.id == response_count_sq.c.form_id)
        .outerjoin(assigned_count_sq, Form.id == assigned_count_sq.c.form_id)
        .options(joinedload(Form.category))
        .filter(Form.form_status.notin_([FormStatus.borrador, FormStatus.enviado]))
    )

    # Filtros
    if search:
        base_query = base_query.filter(
            Form.title.ilike(f"%{search}%") | Form.description.ilike(f"%{search}%")
        )
    if date_from:
        try:
            dt = datetime.fromisoformat(date_from)
            base_query = base_query.filter(Form.created_at >= dt)
        except ValueError:
            pass
    if date_to:
        try:
            dt = datetime.fromisoformat(date_to)
            base_query = base_query.filter(Form.created_at <= dt)
        except ValueError:
            pass
    if category_id is not None:
        base_query = base_query.filter(Form.id_category == category_id)
    if format_type:
        base_query = base_query.filter(Form.format_type == format_type)
    if is_enabled is not None:
        base_query = base_query.filter(Form.is_enabled == is_enabled)

    # Ordenamiento
    sort_map = {
        "id": Form.id,
        "title": Form.title,
        "created_at": Form.created_at,
        "responses": sqlfunc.coalesce(response_count_sq.c.cnt, 0),
        "assigned": sqlfunc.coalesce(assigned_count_sq.c.cnt, 0),
        "version": Form.version,
    }
    order_col = sort_map.get(sort_by, Form.id)
    base_query = base_query.order_by(order_col.desc() if sort_dir == "desc" else order_col.asc())

    # Contar (sin joinedload para el count)
    count_query = (
        db.query(sqlfunc.count(Form.id))
        .outerjoin(response_count_sq, Form.id == response_count_sq.c.form_id)
        .outerjoin(assigned_count_sq, Form.id == assigned_count_sq.c.form_id)
        .filter(Form.form_status.notin_([FormStatus.borrador, FormStatus.enviado]))
    )
    if search:
        count_query = count_query.filter(Form.title.ilike(f"%{search}%") | Form.description.ilike(f"%{search}%"))
    if date_from:
        try:
            count_query = count_query.filter(Form.created_at >= datetime.fromisoformat(date_from))
        except ValueError:
            pass
    if date_to:
        try:
            count_query = count_query.filter(Form.created_at <= datetime.fromisoformat(date_to))
        except ValueError:
            pass
    if category_id is not None:
        count_query = count_query.filter(Form.id_category == category_id)
    if format_type:
        count_query = count_query.filter(Form.format_type == format_type)
    if is_enabled is not None:
        count_query = count_query.filter(Form.is_enabled == is_enabled)

    total_count = count_query.scalar()

    # Paginación
    rows = base_query.offset(offset).limit(page_size).all()

    items = []
    for form, resp_count, asgn_count in rows:
        items.append({
            "id": form.id,
            "user_id": form.user_id,
            "title": form.title,
            "description": form.description,
            "format_type": form.format_type.value,
            "is_enabled": form.is_enabled,
            "form_status": form.form_status.value if form.form_status else "publicado",
            "version": form.version or 1,
            "created_at": form.created_at.isoformat() if form.created_at else None,
            "response_count": resp_count,
            "assigned_count": asgn_count,
            "category": {
                "id": form.category.id,
                "name": form.category.name,
                "description": form.category.description,
            } if form.category else None,
        })

    total_pages = (total_count + page_size - 1) // page_size

    return {
        "items": items,
        "total": total_count,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages,
    }

def get_all_forms(db: Session):
    """
    Realiza una consulta para obtener todos los formularios incluyendo su categoría.

    :param db: Sesión activa de la base de datos
    :return: Lista de formularios como diccionarios
    """
    forms = db.query(Form).options(joinedload(Form.category)).all()
    return [
        {
            "id": form.id,
            "user_id": form.user_id,
            "title": form.title,
            "description": form.description,
            "format_type": form.format_type.value,
            "is_enabled": form.is_enabled,
            "created_at": form.created_at,
            "category": {
                "id": form.category.id,
                "name": form.category.name,
                "description": form.category.description,
            } if form.category else None
        }
        for form in forms
    ]
    
def get_forms_by_user(db: Session, user_id: int, page: int = 1, page_size: int = 30, profile_id: Optional[int] = None, activity_id: Optional[int] = None, sin_carpeta: bool = False):
    """
    Obtiene los formularios paginados sin form_design.

    Un usuario tiene acceso a un formato si:
      - Es moderador del formato (FormModerators), o
      - Es miembro de un Profile activo que tiene asignado ese formato.

    Si se pasa `profile_id`, la lista se restringe a los formatos de ese
    perfil (y solo si el usuario es miembro de el).

    Args:
        db: Sesion de base de datos
        user_id: ID del usuario
        page: Numero de pagina (empieza en 1)
        page_size: Cantidad de registros por pagina
        profile_id: opcional, filtra a un perfil especifico

    Returns:
        Dict con items, total, page, page_size, total_pages
    """
    # Calcular offset
    offset = (page - 1) * page_size

    # Admin ve TODOS los formatos habilitados
    user = db.get(User, user_id)
    if user and user.user_type == UserType.admin and profile_id is None and activity_id is None:
        base_query = (
            db.query(Form)
            .options(defer(Form.form_design), joinedload(Form.category))
            .filter(Form.is_enabled.is_(True))
            # Un borrador (o uno enviado a aprobación) no se diligencia aunque esté
            # habilitado: ArIA habilitaba sus borradores y salían aquí.
            .filter(Form.form_status.notin_([FormStatus.borrador, FormStatus.enviado]))
            .distinct()
        )
        if sin_carpeta:  # Inicio del explorador: solo formatos que no están en ninguna carpeta
            base_query = base_query.filter(Form.id_category.is_(None))
        total_count = base_query.count()
        forms = base_query.order_by(Form.id.asc()).offset(offset).limit(page_size).all()  # orden fijo: sin él, OFFSET/LIMIT repite o salta formatos entre páginas
        result = []
        for form in forms:
            try:
                result.append({
                    "id": form.id,
                    "title": form.title,
                    "description": form.description,
                    "format_type": form.format_type.value if hasattr(form.format_type, 'value') else str(form.format_type),
                    "is_enabled": form.is_enabled,
                    "user_id": form.user_id,
                    "created_at": form.created_at.isoformat() if form.created_at else None,
                    "id_category": form.id_category,
                    "category": {"id": form.category.id, "name": form.category.name} if form.category else None,
                })
            except Exception:
                continue
        return {
            "items": result,
            "total": total_count,
            "page": page,
            "page_size": page_size,
            "total_pages": (total_count + page_size - 1) // page_size,
        }

    if profile_id is not None:
        # Validar que el usuario es miembro de ese perfil activo
        is_member = (
            db.query(ProfileUser.id)
            .join(Profile, Profile.id == ProfileUser.profile_id)
            .filter(
                ProfileUser.profile_id == profile_id,
                ProfileUser.user_id == user_id,
                Profile.is_active.is_(True),
            )
            .first()
        )
        if not is_member:
            return {
                "items": [],
                "total": 0,
                "page": page,
                "page_size": page_size,
                "total_pages": 0,
            }

        # Formatos efectivos del perfil = directos UNION (formatos con categoria asignada al perfil)
        direct_form_ids = select(ProfileForm.form_id).where(
            ProfileForm.profile_id == profile_id
        )
        profile_category_ids = select(ProfileCategory.category_id).where(
            ProfileCategory.profile_id == profile_id
        )
        base_query = (
            db.query(Form)
            .options(defer(Form.form_design), joinedload(Form.category))
            .filter(
                or_(
                    Form.id.in_(direct_form_ids),
                    Form.id_category.in_(profile_category_ids),
                )
            )
            .distinct()
        )
    elif activity_id is not None:
        # Filtrado por actividad genérica: solo los formatos asignados a ESTE
        # usuario dentro de la actividad indicada (y solo si está activa).
        is_assigned = (
            db.query(GenericActivityForm.id)
            .join(GenericActivity, GenericActivity.id == GenericActivityForm.activity_id)
            .filter(
                GenericActivityForm.activity_id == activity_id,
                GenericActivityForm.user_id == user_id,
                GenericActivity.is_active.is_(True),
            )
            .first()
        )
        if not is_assigned:
            return {
                "items": [],
                "total": 0,
                "page": page,
                "page_size": page_size,
                "total_pages": 0,
            }
        activity_form_ids = select(GenericActivityForm.form_id).where(
            GenericActivityForm.activity_id == activity_id,
            GenericActivityForm.user_id == user_id,
        )
        base_query = (
            db.query(Form)
            .options(defer(Form.form_design), joinedload(Form.category))
            .filter(Form.id.in_(activity_form_ids))
            .distinct()
        )
    else:
        moderator_form_ids = select(FormModerators.form_id).where(
            FormModerators.user_id == user_id
        )
        profile_form_ids = (
            select(ProfileForm.form_id)
            .join(Profile, Profile.id == ProfileForm.profile_id)
            .join(ProfileUser, ProfileUser.profile_id == Profile.id)
            .where(ProfileUser.user_id == user_id, Profile.is_active.is_(True))
        )
        profile_category_ids = (
            select(ProfileCategory.category_id)
            .join(Profile, Profile.id == ProfileCategory.profile_id)
            .join(ProfileUser, ProfileUser.profile_id == Profile.id)
            .where(ProfileUser.user_id == user_id, Profile.is_active.is_(True))
        )

        # Actividades genéricas: formatos donde el usuario es diligenciador
        # asignado dentro de una actividad activa.
        activity_form_ids = (
            select(GenericActivityForm.form_id)
            .join(GenericActivity, GenericActivity.id == GenericActivityForm.activity_id)
            .where(
                GenericActivityForm.user_id == user_id,
                GenericActivity.is_active.is_(True),
            )
        )

        base_query = (
            db.query(Form)
            .options(
                defer(Form.form_design),
                joinedload(Form.category)
            )
            .filter(
                or_(
                    Form.id.in_(moderator_form_ids),
                    Form.id.in_(profile_form_ids),
                    Form.id_category.in_(profile_category_ids),
                    Form.id.in_(activity_form_ids),
                    # El dueño SIEMPRE ve los formatos que creó (consistente con
                    # user_has_access_to_form). Cubre el caso de un formato creado
                    # sin auto-asignarse como moderador, que antes quedaba invisible
                    # en su propio listado.
                    Form.user_id == user_id,
                )
            )
            .distinct()
        )
    
    # Borradores y enviados a aprobación no se diligencian: salen en Editar formato
    # → Borradores, no aquí (antes el dueño veía los suyos en Diligenciar).
    base_query = base_query.filter(Form.form_status.notin_([FormStatus.borrador, FormStatus.enviado]))

    # Contar total de registros
    if sin_carpeta:  # Inicio del explorador: solo formatos que no están en ninguna carpeta
        base_query = base_query.filter(Form.id_category.is_(None))
    total_count = base_query.count()
    
    # Obtener registros paginados
    forms = (
        base_query
        .order_by(Form.id.asc())  # orden fijo: sin él, OFFSET/LIMIT repite o salta formatos entre páginas
        .offset(offset)
        .limit(page_size)
        .all()
    )
    
    # Convertir a diccionarios
    result = []
    for form in forms:
        form_dict = {
            "id": form.id,
            "title": form.title,
            "format_type": form.format_type.value,
            "is_enabled": form.is_enabled,
            "user_id": form.user_id,
            "description": form.description,
            "created_at": form.created_at.isoformat(),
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
        result.append(form_dict)
    
    # Calcular total de páginas
    total_pages = (total_count + page_size - 1) // page_size
    
    return {
        "items": result,
        "total": total_count,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages
    }
    

def get_forms_by_user_summary(db: Session, user_id: int):
    """
    Obtiene un resumen de los formularios (solo campos básicos para listados).

    Un usuario tiene acceso a un formato si:
      - Es moderador del formato (FormModerators), o
      - Es miembro de un Profile activo que tiene asignado ese formato directamente, o
      - Es miembro de un Profile activo que tiene asignada la categoria del formato.
    """
    moderator_form_ids = select(FormModerators.form_id).where(
        FormModerators.user_id == user_id
    )
    profile_form_ids = (
        select(ProfileForm.form_id)
        .join(Profile, Profile.id == ProfileForm.profile_id)
        .join(ProfileUser, ProfileUser.profile_id == Profile.id)
        .where(ProfileUser.user_id == user_id, Profile.is_active.is_(True))
    )
    profile_category_ids = (
        select(ProfileCategory.category_id)
        .join(Profile, Profile.id == ProfileCategory.profile_id)
        .join(ProfileUser, ProfileUser.profile_id == Profile.id)
        .where(ProfileUser.user_id == user_id, Profile.is_active.is_(True))
    )

    # Actividades genéricas: formatos donde el usuario es diligenciador
    # asignado dentro de una actividad activa.
    activity_form_ids = (
        select(GenericActivityForm.form_id)
        .join(GenericActivity, GenericActivity.id == GenericActivityForm.activity_id)
        .where(
            GenericActivityForm.user_id == user_id,
            GenericActivity.is_active.is_(True),
        )
    )

    results = (
        db.query(
            Form.id,
            Form.title,
            Form.description,
            Form.created_at,
            Form.user_id
        )
        .filter(
            or_(
                Form.id.in_(moderator_form_ids),
                Form.id.in_(profile_form_ids),
                Form.id_category.in_(profile_category_ids),
                Form.id.in_(activity_form_ids),
            ),
            Form.form_status.notin_([FormStatus.borrador, FormStatus.enviado]),
        )
        .distinct()
        .all()
    )
    
    # Convertir tuplas a diccionarios
    return [
        {
            "id": r.id,
            "title": r.title,
            "description": r.description,
            "created_at": r.created_at.isoformat(),
            "user_id": r.user_id
        }
        for r in results
    ]


def get_forms_by_approver(db: Session, user_id: int, ver_todo: bool = True):
    """
    Obtiene TODOS los formularios, incluyendo TODOS los aprobadores activos de cada formulario
    e indicando si el usuario autenticado es uno de ellos.
    
    :param db: Sesión de base de datos activa.
    :param user_id: ID del usuario autenticado.
    :return: Lista de todos los formularios con lista completa de aprobadores.
    """
    
    # Admin/creator: todos los formatos (el diseñador los necesita para elegir
    # el formato requerido y sumar los días de su cadena). Usuario simple: solo
    # los formatos donde él es aprobador activo (auditoría 20-nov #10).
    forms_q = db.query(Form).options(joinedload(Form.category))
    if not ver_todo:
        forms_q = forms_q.filter(Form.id.in_(
            db.query(FormApproval.form_id).filter(
                FormApproval.user_id == user_id, FormApproval.is_active == True
            )
        ))
    forms = forms_q.order_by(Form.title).all()
    form_ids = [f.id for f in forms]
    
    # Luego obtenemos todos los aprobadores activos por formulario
    approvals_query = (
        db.query(
            FormApproval.form_id,
            FormApproval.sequence_number,
            FormApproval.is_mandatory,
            FormApproval.deadline_days,
            FormApproval.is_active,
            FormApproval.user_id,
            User.name.label('approver_name'),
            User.email.label('approver_email')
        )
        .join(User, FormApproval.user_id == User.id)
        .filter(FormApproval.is_active == True, FormApproval.form_id.in_(form_ids))
        .order_by(FormApproval.form_id, FormApproval.sequence_number)
        .all()
    )
    
    # Organizamos los aprobadores por form_id
    approvals_by_form = {}
    for approval in approvals_query:
        form_id = approval.form_id
        if form_id not in approvals_by_form:
            approvals_by_form[form_id] = []
        
        approvals_by_form[form_id].append({
            "sequence_number": approval.sequence_number,
            "is_mandatory": approval.is_mandatory,
            "deadline_days": approval.deadline_days,
            "is_active": approval.is_active,
            "user_id": approval.user_id,
            "approver_name": approval.approver_name,
            # El usuario simple ve con quién comparte la cadena, no sus correos.
            "approver_email": (
                approval.approver_email
                if ver_todo or approval.user_id == user_id else None
            ),
            "is_current_user": approval.user_id == user_id
        })
    
    # Construimos la respuesta final
    result = []
    for form in forms:
        # Verificamos si el usuario actual es aprobador de este formulario
        form_approvals = approvals_by_form.get(form.id, [])
        user_is_approver = any(approval["is_current_user"] for approval in form_approvals)
        
        form_dict = {
            "id": form.id,
            "user_id": form.user_id,
            "title": form.title,
            "description": form.description,
            "format_type": form.format_type,
            "created_at": form.created_at,
            "id_category": form.id_category,
            "is_enabled": form.is_enabled,
            "category": {
                "id": form.category.id,
                "name": form.category.name,
                "description": form.category.description
            } if form.category else None,
            "approval_info": {
                "has_approvers": len(form_approvals) > 0,
                "user_is_approver": user_is_approver,
                "approvers": form_approvals  # Lista completa de aprobadores
            }
        }
        result.append(form_dict)
    
    return result


def get_unrelated_questions(db: Session, form_id: int):
    # Subconsulta para obtener todos los IDs de preguntas relacionadas con el form_id dado
    """
    Consulta todas las preguntas que no están relacionadas con un formulario específico.

    Esta función realiza una subconsulta para obtener los `question_id` ya relacionados al formulario,  
    y luego retorna todas las preguntas que **no** se encuentran en esa lista.

    Parámetros:
    -----------
    db : Session
        Sesión activa de base de datos.

    form_id : int
        ID del formulario cuyas preguntas no relacionadas se desean obtener.

    Retorna:
    --------
    List[Question]:
        Lista de objetos `Question` no relacionados al formulario especificado.
    """
    subquery = (
        select(FormQuestion.question_id)
        .where(FormQuestion.form_id == form_id)
    )

    # Consulta principal para obtener preguntas que no estén relacionadas con el form_id
    unrelated_questions = (
        db.query(Question)
        .filter(Question.id.not_in(subquery))
        .all()
    )

    return unrelated_questions


def fetch_completed_forms_by_user(db: Session, user_id: int, page: int = 1, page_size: int = 30, activity_id: int = None, date_from: str = None, date_to: str = None, sin_carpeta: bool = False):
    """
    Recupera los formularios que el usuario ha completado con paginación.

    :param db: Sesión de la base de datos.
    :param user_id: ID del usuario.
    :param page: Número de página.
    :param page_size: Cantidad de registros por página.
    :param activity_id: Si se indica, limita a los formatos asignados al usuario
        en esa actividad genérica (mismo criterio que el filtro de diligenciar).
    :param date_from: Fecha/hora inicio para filtrar respuestas (ISO 8601).
    :param date_to: Fecha/hora fin para filtrar respuestas (ISO 8601).
    :return: Diccionario con items paginados y metadata.
    """
    from datetime import datetime

    # Calcular offset
    offset = (page - 1) * page_size

    # Query base
    base_query = (
        db.query(Form)
        .join(Response)  # Unión entre formularios y respuestas
        .filter(Response.user_id == user_id)  # Filtrar por el usuario
    )

    # Filtro por rango de fechas sobre Response.submitted_at
    if date_from:
        try:
            dt_from = datetime.fromisoformat(date_from)
            base_query = base_query.filter(Response.submitted_at >= dt_from)
        except ValueError:
            pass

    if date_to:
        try:
            dt_to = datetime.fromisoformat(date_to)
            if len(str(date_to).strip()) == 10:  # fecha sola = hasta el final de ese día
                dt_to = dt_to.replace(hour=23, minute=59, second=59, microsecond=999999)
            base_query = base_query.filter(Response.submitted_at <= dt_to)
        except ValueError:
            pass

    # Filtro opcional por actividad genérica: solo formatos asignados a ESTE
    # usuario dentro de la actividad.
    if activity_id is not None:
        base_query = base_query.join(
            GenericActivityForm, GenericActivityForm.form_id == Form.id
        ).filter(
            GenericActivityForm.activity_id == activity_id,
            GenericActivityForm.user_id == user_id,
        )

    base_query = base_query.distinct()  # Evitar duplicados si hay múltiples respuestas
    
    # Contar total de registros
    if sin_carpeta:  # Inicio del explorador: solo formatos que no están en ninguna carpeta
        base_query = base_query.filter(Form.id_category.is_(None))
    total_count = base_query.count()
    
    # Obtener registros paginados
    completed_forms = (
        base_query
        .order_by(Form.id.asc())  # orden fijo: sin él, OFFSET/LIMIT repite o salta formatos entre páginas
        .offset(offset)
        .limit(page_size)
        .all()
    )
    
    # Convertir a diccionarios
    items = []
    for form in completed_forms:
        try:
            form_dict = {
                "id": form.id,
                "title": form.title,
                "description": form.description,
                "format_type": form.format_type.value if hasattr(form.format_type, 'value') else str(form.format_type),
                "is_enabled": form.is_enabled,
                "user_id": form.user_id,
                "created_at": form.created_at.isoformat() if form.created_at else None,
                "id_category": form.id_category,
                # Agrega más campos según tu FormSchema
            }
            items.append(form_dict)
        except Exception as e:
            logger.error(f"Error procesando form {form.id}: {str(e)}")
            continue
    
    # Calcular total de páginas
    total_pages = (total_count + page_size - 1) // page_size
    
    return {
        "items": items,
        "total": total_count,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages
    }


def fetch_form_questions(form_id: int, db: Session):
    """
    Obtiene las preguntas asociadas y no asociadas a un formulario específico, 
    incluyendo información sobre si las preguntas asociadas son repetidas (`is_repeated`).

    Args:
        form_id (int): ID del formulario a consultar.
        db (Session): Sesión de base de datos.

    Returns:
        dict: Diccionario con:
            - 'associated_questions': Lista de preguntas asociadas con campo `is_repeated`.
            - 'unassociated_questions': Lista de preguntas no asociadas.

    Raises:
        HTTPException: Si no se encuentra el formulario.
    """
    all_questions = db.query(Question).all()

    # Obtener el formulario
    form = db.query(Form).filter(Form.id == form_id).first()
    if not form:
        raise HTTPException(status_code=404, detail="Formulario no encontrado")

    # Obtener IDs de las preguntas asociadas
    associated_questions_ids = {q.id for q in form.questions}

    # Obtener todos los form_answers relacionados a este form
    form_answers = db.query(FormAnswer).filter(FormAnswer.form_id == form_id).all()
    question_id_to_is_repeated = {
        fa.question_id: fa.is_repeated for fa in form_answers
    }

    # Separar preguntas asociadas y no asociadas
    associated_questions = [q for q in all_questions if q.id in associated_questions_ids]
    unassociated_questions = [q for q in all_questions if q.id not in associated_questions_ids]

    def serialize_question(q, is_associated=False):
        return {
            "id": q.id,
            "question_text": q.question_text,
            "question_type": q.question_type,
            "required": q.required,
            "root": q.root,
            "is_repeated": question_id_to_is_repeated.get(q.id) if is_associated else None
        }

    return {
        "associated_questions": [serialize_question(q, is_associated=True) for q in associated_questions],
        "unassociated_questions": [serialize_question(q) for q in unassociated_questions],
    }


def link_question_to_form(form_id: int, question_id: int, db: Session):
    """
    Crea una relación entre un formulario y una pregunta en la tabla FormQuestion.

    Args:
        form_id (int): ID del formulario.
        question_id (int): ID de la pregunta.
        db (Session): Sesión de base de datos.

    Returns:
        dict: Mensaje indicando éxito y el ID de la relación creada.

    Raises:
        HTTPException:
            - 404: Si el formulario o la pregunta no existen.
            - 400: Si ya existe la relación entre el formulario y la pregunta.
    """
    form = db.query(Form).filter(Form.id == form_id).first()
    if not form:
        raise HTTPException(status_code=404, detail="Formulario no encontrado")

    # Verificar si la pregunta existe
    question = db.query(Question).filter(Question.id == question_id).first()
    if not question:
        raise HTTPException(status_code=404, detail="Pregunta no encontrada")

    # Verificar si la relación ya existe
    existing_relation = db.query(FormQuestion).filter(
        FormQuestion.form_id == form_id,
        FormQuestion.question_id == question_id
    ).first()
    
    if existing_relation:
        raise HTTPException(status_code=400, detail="La pregunta ya está asociada a este formulario")

    # Crear la nueva relación
    new_relation = FormQuestion(form_id=form_id, question_id=question_id)
    db.add(new_relation)
    db.commit()
    db.refresh(new_relation)

    return {"message": "Pregunta agregada al formulario correctamente", "relation": new_relation.id}


def fetch_form_users(form_id: int, db: Session):
    """
    Recupera los usuarios asociados y no asociados a un formulario como moderadores.

    Args:
        form_id (int): ID del formulario.
        db (Session): Sesión de base de datos.

    Returns:
        dict: Diccionario con:
            - 'associated_users': Usuarios asociados (id, name, num_document).
            - 'unassociated_users': Resto de usuarios (id, name, num_document).

    Raises:
        HTTPException: Si el formulario no existe.
    """
    form = db.query(Form).filter(Form.id == form_id).first()
    if not form:
        raise HTTPException(status_code=404, detail="Formulario no encontrado")

    # Obtener todos los usuarios activos
    q = db.query(User)
    if _has_column(db, "users", "is_active"):
        q = q.filter(User.is_active.is_(True))
    all_users = q.all()

    # Obtener IDs de usuarios asociados como moderadores
    associated_users_ids = {moderator.user_id for moderator in form.form_moderators}

    # Separar usuarios y extraer solo los campos necesarios
    associated_users = [
        {"id": user.id, "name": user.name, "num_document": user.num_document}
        for user in all_users if user.id in associated_users_ids
    ]
    
    unassociated_users = [
        {"id": user.id, "name": user.name, "num_document": user.num_document}
        for user in all_users if user.id not in associated_users_ids
    ]

    return {
        "associated_users": associated_users,
        "unassociated_users": unassociated_users
    }
def link_moderator_to_form(form_id: int, user_id: int, db: Session):
    """
    Crea una relación entre un usuario y un formulario como moderador.

    Args:
        form_id (int): ID del formulario.
        user_id (int): ID del usuario.
        db (Session): Sesión activa de base de datos.

    Returns:
        dict: Mensaje de éxito y ID de la nueva relación.

    Raises:
        HTTPException:
            - 404: Si el formulario o usuario no existen.
            - 400: Si el usuario ya es moderador del formulario.
            
    """
    form = db.query(Form).filter(Form.id == form_id).first()
    if not form:
        raise HTTPException(status_code=404, detail="Formulario no encontrado")

    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="Usuario no encontrado")

    # Verificar si la relación ya existe
    existing_relation = db.query(FormModerators).filter(
        FormModerators.form_id == form_id,
        FormModerators.user_id == user_id
    ).first()
    
    if existing_relation:
        raise HTTPException(status_code=400, detail="El usuario ya está asignado como quien diligencia en este formulario")

    # Crear la nueva relación
    new_relation = FormModerators(form_id=form_id, user_id=user_id)
    db.add(new_relation)
    db.commit()
    db.refresh(new_relation)

    return {"message": "Quien diligencia agregado al formulario correctamente", "relation": new_relation.id}


def remove_question_from_form(form_id: int, question_id: int, db: Session):
    """
    Elimina la relación entre una pregunta y un formulario desde la tabla FormQuestion.

    Args:
        form_id (int): ID del formulario.
        question_id (int): ID de la pregunta.
        db (Session): Sesión activa de base de datos.

    Returns:
        dict: Mensaje de confirmación.

    Raises:
        HTTPException:
            - 404: Si la relación no existe.
    """
    form_question = db.query(FormQuestion).filter(
        FormQuestion.form_id == form_id,
        FormQuestion.question_id == question_id
    ).first()
    
    if not form_question:
        raise HTTPException(status_code=404, detail="La pregunta no está asociada a este formulario")

    # Eliminar la relación
    db.delete(form_question)
    db.commit()

    return {"message": "Pregunta eliminada del formulario correctamente"}


def remove_moderator_from_form(form_id: int, user_id: int, db: Session):
    """Elimina la relación de un moderador con un formulario en FormModerators."""
    
    # Buscar la relación en FormModerators
    form_moderator = db.query(FormModerators).filter(
        FormModerators.form_id == form_id,
        FormModerators.user_id == user_id
    ).first()
    
    if not form_moderator:
        raise HTTPException(status_code=404, detail="El usuario no está asignado como quien diligencia en este formulario")

    # Eliminar la relación
    db.delete(form_moderator)
    db.commit()

    return {"message": "Quien diligencia eliminado del formulario correctamente"}

def get_filtered_questions(db: Session, id_user: int):
    """Obtiene preguntas con root=True, sus respuestas únicas con sus IDs y formularios asignados al usuario con is_root=False"""

    # Obtener preguntas con root=True
    root_questions = db.query(Question).filter(Question.root == True).all()

    # Obtener respuestas únicas para esas preguntas
    question_ids = [q.id for q in root_questions]

    if not question_ids:
        return {"default_questions": [], "answers": [], "non_root_forms": []}

    unique_answers = (
        db.query(Answer.id, Answer.answer_text, Answer.question_id)
        .filter(Answer.question_id.in_(question_ids))
        .group_by(Answer.id, Answer.answer_text, Answer.question_id)
        .all()
    )

    # Formularios asignados al usuario. `Form.is_root` existió solo entre el
    # 2025-04-02 y el 04-06: se quitó del modelo (y no existe en la BD) pero el
    # filtro quedó aquí, así que este endpoint daba 500 apenas había preguntas
    # raíz. Sin esa columna, todos los formatos son "no raíz".
    non_root_forms = (
        db.query(Form)
        .join(FormModerators, Form.id == FormModerators.form_id)
        .filter(FormModerators.user_id == id_user)
        .all()
    )

    # Formatear la salida
    answers_dict = {}
    for answer_id, answer_text, question_id in unique_answers:
        if question_id not in answers_dict:
            answers_dict[question_id] = []
        answers_dict[question_id].append({"id": answer_id, "text": answer_text})

    return {
        "default_questions": [{"id": q.id, "text": q.question_text} for q in root_questions],
        "answers": answers_dict,
        "non_root_forms": [
            {"id": f.id, "title": f.title, "description": f.description} for f in non_root_forms
        ],
    }

def save_form_answers(db: Session, form_id: int, answer_ids: List[int]):
    saved = []
    for answer_id in answer_ids:
        form_answer = FormAnswer(
            form_id=form_id,
            answer_id=answer_id
        )
        db.add(form_answer)
        saved.append(form_answer)

    db.commit()
    for answer in saved:
        db.refresh(answer)

    return saved


DIAS_SEMANA = {
    "monday": "lunes",
    "tuesday": "martes",
    "wednesday": "miercoles",
    "thursday": "jueves",
    "friday": "viernes",
    "saturday": "sabado",
    "sunday": "domingo"
}


def get_schedules_by_frequency(db: Session) -> List[dict]:
    schedules = db.query(FormSchedule).filter(FormSchedule.status == True).all()
    users_forms = {}
    logs = []  # Lista para almacenar los registros de cumplimiento

    # Obtener la fecha actual
    today_english = datetime.today().strftime('%A').lower()
    today_spanish = DIAS_SEMANA.get(today_english, "lunes")  # Default a lunes si hay error
    today_date = datetime.today().date()

    for schedule in schedules:
        frequency_type = schedule.frequency_type
        repeat_days = json.loads(schedule.repeat_days) if schedule.repeat_days else []
        interval_days = schedule.interval_days
        specific_date = schedule.specific_date

        # Lógica según el tipo de frecuencia
        if frequency_type == "daily":
            # Enviar todos los días
            user = db.query(User).filter(User.id == schedule.user_id).first()
            form = db.query(Form).filter(Form.id == schedule.form_id).first()
            if user and form:
                if user.email not in users_forms:
                    users_forms[user.email] = {"user_name": user.name, "forms": []}
                users_forms[user.email]["forms"].append({
                    "title": form.title,
                    "description": form.description or "Sin descripción"
                })
                logs.append(f"Frecuencia diaria: Correo enviado a {user.email}.")
            else:
                logs.append(f"Frecuencia diaria: No se pudo encontrar el usuario o el formulario para el ID de programación {schedule.id}.")

        elif frequency_type == "weekly":
            if today_english in repeat_days:
                user = db.query(User).filter(User.id == schedule.user_id).first()
                form = db.query(Form).filter(Form.id == schedule.form_id).first()
                if user and form:
                    if user.email not in users_forms:
                        users_forms[user.email] = {"user_name": user.name, "forms": []}
                    users_forms[user.email]["forms"].append({
                        "title": form.title,
                        "description": form.description or "Sin descripción"
                    })
                    logs.append(f"Frecuencia semanal: Correo enviado a {user.email} el día {today_english}.")
                else:
                    logs.append(f"Frecuencia semanal: No se pudo encontrar el usuario o el formulario para el ID de programación {schedule.id}.")
            else:
                logger.error("❌ Hoy no está en repeat_days, no se enviará correo.")

        elif frequency_type == "monthly":
            if today_date.day == 1:
                user = db.query(User).filter(User.id == schedule.user_id).first()
                form = db.query(Form).filter(Form.id == schedule.form_id).first()
                if user and form:
                    if user.email not in users_forms:
                        users_forms[user.email] = {"user_name": user.name, "forms": []}
                    users_forms[user.email]["forms"].append({
                        "title": form.title,
                        "description": form.description or "Sin descripción"
                    })
                    logs.append(f"Frecuencia mensual: Correo enviado a {user.email}.")
                else:
                    logs.append(f"Frecuencia mensual: No se pudo encontrar el usuario o el formulario para el ID de programación {schedule.id}.")
            else:
                logger.info("🛑 No es el primer día del mes, no se enviará.")

        elif frequency_type == "periodic":
            if interval_days and today_date.day % interval_days == 0:
                
                user = db.query(User).filter(User.id == schedule.user_id).first()
                form = db.query(Form).filter(Form.id == schedule.form_id).first()
                if user and form:
                    if user.email not in users_forms:
                        users_forms[user.email] = {"user_name": user.name, "forms": []}
                    users_forms[user.email]["forms"].append({
                        "title": form.title,
                        "description": form.description or "Sin descripción"
                    })
                    logs.append(f"Frecuencia periódica: Correo enviado a {user.email} (intervalo {interval_days} días).")
                else:
                    logs.append(f"Frecuencia periódica: No se pudo encontrar el usuario o el formulario para el ID de programación {schedule.id}.")
            else:
                logger.info("🛑 No cumple el intervalo, no se enviará.")

        elif frequency_type == "specific_date" and specific_date.date() == today_date:
            
            user = db.query(User).filter(User.id == schedule.user_id).first()
            form = db.query(Form).filter(Form.id == schedule.form_id).first()
            if user and form:
                if user.email not in users_forms:
                    users_forms[user.email] = {"user_name": user.name, "forms": []}
                users_forms[user.email]["forms"].append({
                    "title": form.title,
                    "description": form.description or "Sin descripción"
                })
                logs.append(f"Frecuencia por fecha específica: Correo enviado a {user.email}.")
            else:
                logs.append(f"Frecuencia por fecha específica: No se pudo encontrar el usuario o el formulario para el ID de programación {schedule.id}.")
        else:
            logger.info("🛑 No cumple ninguna condición para enviar.")

    # Enviar correos a los usuarios
    for email, data in users_forms.items():
        send_email_daily_forms(
            user_email=email,
            user_name=data["user_name"],
            forms=data["forms"]
        )

    # Imprimir los logs para ver cuál frecuencia se cumplió
    for log in logs:
        logger.info(log)

    return schedules


def prepare_and_send_file_to_emails(
    file: UploadFile,
    emails: List[str],
    name_form: str,
    id_user: int,
    db: Session  # Asegúrate de pasar la sesión desde el endpoint
) -> dict:
    success_emails = []
    failed_emails = []
    
    user = db.query(User).filter(User.id == id_user).first()
    user_name = user.name if user else "Usuario"

    for email in emails:
        result = send_email_with_attachment(
            to_email=email,
            name_form=name_form,
            to_name=user_name,
            upload_file=file,
        )
        if result:
            success_emails.append(email)
        else:
            failed_emails.append(email)

        file.file.seek(0)

    return {
        "success": success_emails,
        "failed": failed_emails
    }


def update_user_info_in_db(db: Session, user: User, update_data: UserUpdateInfo):
    # Validar email duplicado (si cambió)
    if update_data.email != user.email:
        if db.query(User).filter(User.email == update_data.email, User.id != user.id).first():
            raise HTTPException(status_code=400, detail="Email ya está en uso por otro usuario")
        email_changed = True
    else:
        email_changed = False

    # Validar teléfono duplicado (si cambió)
    if update_data.telephone != user.telephone:
        if db.query(User).filter(User.telephone == update_data.telephone, User.id != user.id).first():
            raise HTTPException(status_code=400, detail="Teléfono ya está en uso por otro usuario")

    # Documento (auditoría 3-dic, W-A5): la bitácora identifica a cada quien
    # por su documento, así que cambiárselo al de otro daba acceso a sus
    # eventos y conversaciones. Solo el admin cambia el suyo, y validado.
    nuevo_doc = str(update_data.num_document or "").strip()
    if nuevo_doc != str(user.num_document or "").strip():
        if getattr(user.user_type, "value", user.user_type) != "admin":
            raise HTTPException(
                status_code=403,
                detail="El documento de identidad no se puede cambiar desde el perfil. Pídeselo a un administrador.",
            )
        if not re.fullmatch(r"[A-Za-z0-9.\-]{3,30}", nuevo_doc):
            raise HTTPException(
                status_code=400,
                detail="El documento solo puede tener letras, números, puntos o guiones (3 a 30 caracteres).",
            )
        if db.query(User).filter(User.num_document == nuevo_doc, User.id != user.id).first():
            raise HTTPException(status_code=400, detail="Ese documento ya lo tiene otro usuario")
        user.num_document = nuevo_doc

    # Actualizar campos
    user.email = update_data.email
    user.name = update_data.name
    user.telephone = update_data.telephone

    db.commit()
    db.refresh(user)

    return {
        "message": "Información actualizada exitosamente",
        "email_changed": email_changed,
        "user": {
            "id": user.id,
            "email": user.email,
            "name": user.name,
            "num_document": user.num_document,
            "telephone": user.telephone,
            "nickname": user.nickname,
            "user_type": user.user_type
        }
    }


def create_question_table_relation_logic(
    db: Session,
    question_id: int,
    name_table: str,
    related_question_id: Optional[int] = None,
    related_form_id: Optional[int] = None,
    field_name: Optional[str] = None,  # <-- NUEVO
    logged_user_part: Optional[str] = None
) -> QuestionTableRelation:
    """
    Lógica para crear una relación entre una pregunta y una tabla externa.

    Esta función verifica que la pregunta (y la relacionada si aplica) existan y que no
    exista una relación previa. Luego crea la relación usando la tabla y el campo proporcionados.

    Parámetros:
    -----------
    db : Session
        Sesión activa de base de datos.

    question_id : int
        ID de la pregunta origen.

    name_table : str
        Nombre de la tabla externa relacionada.

    related_question_id : Optional[int]
        ID de la pregunta relacionada (opcional).

    field_name : Optional[str]
        Nombre del campo de la tabla que se usará en la relación (opcional).

    Retorna:
    --------
    QuestionTableRelation:
        Objeto de relación recién creado.

    Lanza:
    ------
    HTTPException:
        - 404: Si no se encuentra la pregunta o la relacionada.
        - 400: Si ya existe una relación para esta pregunta.
    """
    if related_form_id:
        related_form = db.query(Form).filter(Form.id == related_form_id).first()
        if not related_form:
            raise HTTPException(status_code=404, detail="Related form not found")

    question = db.query(Question).filter(Question.id == question_id).first()
    if not question:
        raise HTTPException(status_code=404, detail="Question not found")

    if related_question_id:
        related_question = db.query(Question).filter(Question.id == related_question_id).first()
        if not related_question:
            raise HTTPException(status_code=404, detail="Related question not found")

    existing_relation = db.query(QuestionTableRelation).filter(
        QuestionTableRelation.question_id == question_id
    ).first()

    if existing_relation:
        raise HTTPException(status_code=400, detail="Relation already exists for this question")

    # SECURITY (ID-006): bloquear creación de relaciones que apunten a credenciales
    # o datos biométricos (capa 1).
    if field_name and field_name.lower() in _BLOCKED_RELATION_FIELDS:
        raise HTTPException(
            status_code=400,
            detail=f"Campo '{field_name}' no se puede usar en QuestionTableRelation por motivos de seguridad",
        )

    # Solo tiene sentido rellenar con el usuario logueado si la tabla es `users`.
    # Se valida contra una lista cerrada para que no entre cualquier cosa.
    _PARTES_USUARIO_LOGUEADO = {
        "full_name", "first_names", "first_name", "second_name",
        "first_surname", "second_surname",
        "num_document", "email",
    }
    if logged_user_part:
        if name_table != "users":
            raise HTTPException(
                status_code=400,
                detail="logged_user_part solo aplica cuando name_table es 'users'",
            )
        if logged_user_part not in _PARTES_USUARIO_LOGUEADO:
            raise HTTPException(
                status_code=400,
                detail=f"logged_user_part '{logged_user_part}' no es válido",
            )

    # Crear relación con field_name incluido
    new_relation = QuestionTableRelation(
        question_id=question_id,
        name_table=name_table,
        related_question_id=related_question_id,
        related_form_id=related_form_id,
        field_name=field_name,  # <-- INCLUIDO
        logged_user_part=logged_user_part
    )

    db.add(new_relation)
    db.commit()
    db.refresh(new_relation)

    return new_relation


def update_question_table_relation_logic(
    db: Session,
    question_id: int,
    name_table: str,
    related_question_id: Optional[int] = None,
    related_form_id: Optional[int] = None,
    field_name: Optional[str] = None,
    logged_user_part: Optional[str] = None,
) -> QuestionTableRelation:
    """RE-APUNTA la relación de una pregunta (o la crea si no tenía).

    Hasta ahora una relación se creaba UNA vez y quedaba congelada: el POST responde
    400 si ya existe y no había PUT ni DELETE. Consecuencias reales:

    - "el precio ahora sale de F3 y no de F7" obligaba a borrar el campo y rehacerlo,
      perdiendo su posición en el diseño y sus respuestas;
    - un formato reconstruido reusa las preguntas del anterior (el texto de pregunta es
      único global) y se traía la relación vieja apuntando a un formato ya borrado: el
      campo quedaba MUDO, sin error visible, y el grupo de autocompletado no se armaba.

    Mismas validaciones que el create (existencia, campos bloqueados, logged_user_part)
    y las mismas reglas de permiso en el endpoint.
    """
    question = db.query(Question).filter(Question.id == question_id).first()
    if not question:
        raise HTTPException(status_code=404, detail="Question not found")

    if related_form_id:
        related_form = db.query(Form).filter(Form.id == related_form_id).first()
        if not related_form:
            raise HTTPException(status_code=404, detail="Related form not found")

    if related_question_id:
        related_question = db.query(Question).filter(Question.id == related_question_id).first()
        if not related_question:
            raise HTTPException(status_code=404, detail="Related question not found")

    if field_name and field_name.lower() in _BLOCKED_RELATION_FIELDS:
        raise HTTPException(
            status_code=400,
            detail=f"Campo '{field_name}' no se puede usar en QuestionTableRelation por motivos de seguridad",
        )

    if logged_user_part:
        if name_table != "users":
            raise HTTPException(
                status_code=400,
                detail="logged_user_part solo aplica cuando name_table es 'users'",
            )
        _PARTES_USUARIO_LOGUEADO = {
            "full_name", "first_names", "first_name", "second_name",
            "first_surname", "second_surname",
            "num_document", "email",
        }
        if logged_user_part not in _PARTES_USUARIO_LOGUEADO:
            raise HTTPException(
                status_code=400,
                detail=f"logged_user_part '{logged_user_part}' no es válido",
            )

    relation = db.query(QuestionTableRelation).filter(
        QuestionTableRelation.question_id == question_id
    ).first()

    if relation is None:
        return create_question_table_relation_logic(
            db=db, question_id=question_id, name_table=name_table,
            related_question_id=related_question_id, related_form_id=related_form_id,
            field_name=field_name, logged_user_part=logged_user_part,
        )

    relation.name_table = name_table
    relation.related_question_id = related_question_id
    relation.related_form_id = related_form_id
    relation.field_name = field_name
    relation.logged_user_part = logged_user_part
    db.commit()
    db.refresh(relation)
    return relation


def delete_question_table_relation_logic(db: Session, question_id: int) -> bool:
    """Quita la relación de una pregunta: el campo vuelve a ser uno normal.

    Devuelve True si había algo que borrar, False si no tenía relación (así el caller
    puede responder 200 idempotente en vez de 404: el estado deseado ya está)."""
    relation = db.query(QuestionTableRelation).filter(
        QuestionTableRelation.question_id == question_id
    ).first()
    if relation is None:
        return False
    db.delete(relation)
    db.commit()
    return True


def _reconstruct_answer_rows(answers):
    """
    Reconstruye las FILAS de una respuesta a partir de sus answers, para que el
    autocompletado empareje los campos de UNA MISMA fila de repetidor
    (ej. cédula ↔ nombre ↔ apellido de la fila i) y no mezcle filas.

    - Si los answers traen `repeater_row_index`, ordena/empareja por él.
    - Si no, reconstruye por POSICIÓN dentro de cada columna (mismo criterio que
      los exportadores PDF/Excel).
    - Un campo con un solo valor (top-level, fuera del repetidor) se comparte en
      todas las filas.
    - Un ARCHIVO sin descripción cuenta como respuesta y se identifica por el
      nombre del archivo (ver nota abajo).

    Devuelve una lista de dicts { question_id: answer_text }, una por fila.
    """
    from collections import defaultdict
    cols = defaultdict(list)
    for a in answers:
        texto = a.answer_text
        # Un adjunto es una respuesta válida aunque no traiga descripción: el
        # archivo se guarda con `answer_text` = descripción y `file_path` aparte,
        # y la descripción casi nunca se llena. Descartarlo aquí lo dejaba fuera
        # de la fila, así que no llegaba a las correlaciones y el autocompletado
        # dejaba el campo vacío — y sin valor tampoco aparece el enlace de
        # descarga, que se activa cuando el valor coincide con el nombre listado.
        #
        # Se usa el MISMO criterio que la lista de opciones (get_file_answers,
        # `display_name = answer_text or file_name`) para que ambos lados hablen
        # de la misma etiqueta.
        if (texto is None or texto == '') and a.file_path:
            texto = a.file_path.split("/")[-1].split("\\")[-1]
        if texto is None or texto == '':
            continue
        order = a.repeater_row_index if a.repeater_row_index is not None else (a.id or 0)
        cols[a.question_id].append((order, texto))
    for qid in cols:
        cols[qid].sort(key=lambda t: t[0])
        cols[qid] = [t[1] for t in cols[qid]]

    n_rows = max((len(v) for v in cols.values()), default=0)
    rows = []
    for i in range(n_rows):
        row = {}
        for qid, vals in cols.items():
            if i < len(vals):
                row[qid] = vals[i]
            elif len(vals) == 1:
                row[qid] = vals[0]  # campo compartido por todas las filas
        rows.append(row)
    return rows


def get_related_or_filtered_answers_optimized(
    db: Session,
    question_id: int,
    include_forms: bool = False,
    page: int = 1,
    page_size: int = 50,
    only_unique_answers: bool = False,  # ✅ Cambiado a False por defecto para traer TODO
    # El diseño del campo pidió SOLO la última respuesta (props.onlyLatestAnswer).
    # Es una decisión por campo, no por pregunta, así que viaja como parámetro y
    # no se guarda en question_table_relations.
    only_latest: bool = False,
    # `data` sin repetidos. Quien solo necesita las CORRELACIONES (el
    # autocompletado por grupo) no usa ese listado para nada, y quien lo usa para
    # las opciones descarta los duplicados al recibirlo. Mandar 6.000 items para
    # que el navegador se quede con 20 era gasto puro: medido, 457 KB por campo.
    unique_data: bool = False,
    # Preguntas que el grupo de autocompletado va a llenar. Cuando llegan, solo
    # se cargan esas (más la pregunta llave) en vez de TODAS las del formato de
    # origen: el trabajo baja en proporción directa.
    necesarias: list | None = None,
    # Armar el mapa `valor -> fila` en la BASE en vez de en Python. Lo usa el
    # autocompletado por grupo, que de esta respuesta solo lee `correlations`.
    solo_mapa: bool = False,
):
    """
    Versión optimizada que trae TODOS los datos incluyendo duplicados.
    ✅ AHORA: Muestra todas las respuestas sin eliminar duplicados
    """
    # Verificar condición de filtro
    condition = db.query(QuestionFilterCondition).filter_by(filtered_question_id=question_id).first()

    if condition:
        # Ordenar por fecha: más recientes primero (para use_latest_only)
        responses = (
            db.query(Response)
            .filter_by(form_id=condition.form_id)
            .filter(Response.is_private.is_(False))  # borrador privado: no sale en otros formatos
            .order_by(Response.submitted_at.desc())
            .all()
        )
        use_latest = getattr(condition, 'use_latest_only', False)

        # Si use_latest_only: para cada source_val, solo considerar la respuesta
        # más reciente. "más reciente" = la response con submitted_at más alto
        # donde aparece ese source_val.
        # Estructura: { source_val: { condition_val, row, response_id } }
        latest_by_source = {}

        # 'no_citado' (informe 22-nov, 3.4): los valores que ya aparecen en el
        # campo que cita, en registros ENVIADOS del otro formato. Un borrador
        # no cuenta: la entrega no se ha hecho hasta que se envía.
        no_citado = condition.operator == 'no_citado'
        ya_citados = set()
        if no_citado:
            from app.models import ResponseStatus
            q_citados = (
                db.query(Answer.answer_text)
                .join(Response, Response.id == Answer.response_id)
                .filter(
                    Answer.question_id == condition.condition_question_id,
                    Answer.answer_text.isnot(None),
                    Response.status != ResponseStatus.draft,
                )
            )
            if getattr(condition, 'ref_form_id', None):
                q_citados = q_citados.filter(Response.form_id == condition.ref_form_id)
            ya_citados = {
                " ".join(str(t).strip().lower().split())
                for (t,) in q_citados.distinct().all() if t
            }

        valid_answers = []
        correlations_map = {}
        response_ids_matched = set()

        for response in responses:
            answers = db.query(Answer).filter_by(response_id=response.id).all()

            response_matched = False
            for row in _reconstruct_answer_rows(answers):
                source_val = row.get(condition.source_question_id)
                if no_citado:
                    if not source_val:
                        continue
                    if " ".join(str(source_val).strip().lower().split()) in ya_citados:
                        continue
                    if use_latest:
                        source_key = str(source_val).strip().lower()
                        if source_key in latest_by_source:
                            continue
                        latest_by_source[source_key] = True
                    response_matched = True
                    valid_answers.append(source_val)
                    correlations_map.setdefault(source_val, {})
                    for q_id, answer_text in row.items():
                        if q_id != condition.source_question_id:
                            correlations_map[source_val].setdefault(q_id, answer_text)
                    continue

                condition_val = row.get(condition.condition_question_id)
                if not condition_val or not source_val:
                    continue

                # use_latest_only: si ya vimos este source_val en una respuesta
                # más reciente, ignorar (las responses vienen ordenadas desc).
                if use_latest:
                    source_key = str(source_val).strip().lower()
                    if source_key in latest_by_source:
                        continue
                    latest_by_source[source_key] = True

                try:
                    condition_val_converted = float(condition_val)
                    expected_val = float(condition.expected_value)
                except (ValueError, TypeError):
                    condition_val_converted = str(condition_val).strip().lower()
                    expected_val = str(condition.expected_value).strip().lower()

                condition_met = False
                if condition.operator == '==':
                    condition_met = condition_val_converted == expected_val
                elif condition.operator == '!=':
                    condition_met = condition_val_converted != expected_val
                elif condition.operator == '>':
                    condition_met = condition_val_converted > expected_val
                elif condition.operator == '<':
                    condition_met = condition_val_converted < expected_val
                elif condition.operator == '>=':
                    condition_met = condition_val_converted >= expected_val
                elif condition.operator == '<=':
                    condition_met = condition_val_converted <= expected_val

                if not condition_met:
                    continue

                response_matched = True
                valid_answers.append(source_val)

                if source_val not in correlations_map:
                    correlations_map[source_val] = {}

                for q_id, answer_text in row.items():
                    if q_id != condition.source_question_id:
                        if q_id not in correlations_map[source_val]:
                            correlations_map[source_val][q_id] = answer_text

            if response_matched:
                response_ids_matched.add(response.id)

        filtered = list(filter(None, valid_answers))

        return {
            "source": "condicion_filtrada",
            "data": [{"name": val} for val in filtered],
            "correlations": correlations_map,
            "matched_response_count": len(response_ids_matched)
        }

    # Si no hay condición, usar relación de tabla
    relation = db.query(QuestionTableRelation).filter_by(question_id=question_id).first()
    if not relation:
        raise HTTPException(status_code=404, detail="No se encontró relación para esta pregunta")

    # Campo alimentado por el USUARIO LOGUEADO: no se devuelve ninguna opción.
    # No hay nada que elegir —el valor lo pone el frontend con los datos de quien
    # está diligenciando— y listar a todos los usuarios sería exponer datos de
    # terceros sin necesidad. El frontend se entera por `logged_user_part`.
    if relation.logged_user_part:
        return {
            "source": "usuario_logueado",
            "logged_user_part": relation.logged_user_part,
            "data": [],
            "forms": [],
            "correlations": {},
        }

    # Campo que trae SOLO LA ÚLTIMA RESPUESTA de la pregunta relacionada.
    #
    # Lo pide el diseño del campo (`props.onlyLatestAnswer` → `?only_latest=true`),
    # no la relación: la misma pregunta del banco puede salir como listado
    # completo en un formato y como valor único en otro.
    #
    # No es un listado con un único elemento: es un valor que el frontend pone
    # en el campo y bloquea, igual que ya hace con `logged_user_part`. Se corta
    # aquí, antes del recorrido completo de formatos y respuestas, que cuesta
    # una consulta por cada respuesta del formato origen.
    #
    # Pero SÍ van las correlaciones de ESE valor: si el campo pertenece a un
    # grupo de autocompletado, son las que llenan a sus compañeros. Devolverlas
    # vacías —como se hacía— dejaba el grupo mudo: el valor llegaba solo y los
    # demás campos del grupo se quedaban en blanco, sin error ni aviso. Solo se
    # arma la fila de la que salió el valor, no el mapa completo.
    #
    # "La última" = la de la respuesta con `submitted_at` más alto, sin importar
    # quién la envió ni en qué formato esté la pregunta. Con empate de fecha
    # gana el id de answer más alto.
    if relation.related_question_id and only_latest:
        # Cuál es el ÚLTIMO envío que contestó esa pregunta.
        ultima = (
            db.query(Answer.response_id)
            .join(Response, Response.id == Answer.response_id)
            .filter(
                Answer.question_id == relation.related_question_id,
                Answer.answer_text.isnot(None),
                Answer.answer_text != '',
                Response.is_private.is_(False),  # borrador privado: no cuenta
            )
            .order_by(Response.submitted_at.desc(), Answer.id.desc())
            .first()
        )
        response_id_origen = ultima[0] if ultima else None

        # TODAS las respuestas de esa pregunta en ese envío.
        #
        # La pregunta de origen pudo estar dentro de un REPETIDOR: si se
        # registraron 5 filas, el último envío tiene 5 respuestas para ella y
        # las cinco valen. Antes se tomaba una sola (`.first()` sobre las
        # answers) y llegaba únicamente la última fila digitada. Medido en prod:
        # 109 campos con relación tienen su origen dentro de un repetidor, y
        # alguno llega a 24 filas en un mismo envío.
        #
        # El orden es el de la fila del repetidor; lo suelto (sin índice) va
        # primero, y el id desempata.
        valores = []
        if response_id_origen:
            filas_origen = (
                db.query(Answer.answer_text)
                .filter(
                    Answer.response_id == response_id_origen,
                    Answer.question_id == relation.related_question_id,
                    Answer.answer_text.isnot(None),
                    Answer.answer_text != '',
                )
                .order_by(
                    func.coalesce(Answer.repeater_row_index, 0).asc(),
                    Answer.id.asc(),
                )
                .all()
            )
            vistos = set()
            for (texto,) in filas_origen:
                if texto in vistos:
                    continue
                vistos.add(texto)
                valores.append(texto)

        correlaciones_ultima = {}
        if valores and response_id_origen:
            answers_origen = (
                db.query(Answer)
                .filter(Answer.response_id == response_id_origen)
                .all()
            )
            # Por fila, igual que el camino largo: dentro de un repetidor cada
            # fila es un juego de respuestas distinto y hay que emparejar las de
            # la MISMA fila, no las del último renglón. Se arma la correlación
            # de CADA valor, para que el grupo de autocompletado funcione con el
            # que se escoja.
            for fila in _reconstruct_answer_rows(answers_origen):
                valor_fila = fila.get(relation.related_question_id)
                if valor_fila not in valores or valor_fila in correlaciones_ultima:
                    continue
                correlacion = {"__response_id__": response_id_origen}
                for q_id, texto in fila.items():
                    if q_id != relation.related_question_id:
                        correlacion.setdefault(q_id, texto)
                correlaciones_ultima[valor_fila] = correlacion

        return {
            "source": "ultima_respuesta",
            "only_latest_answer": True,
            # Se conserva tal cual para quien ya lo leía (pantallas de consulta
            # y aprobación): el ÚLTIMO valor, como antes.
            "latest_answer": valores[-1] if valores else None,
            # Lo nuevo: todas las filas de ese envío. Con una sola, el campo se
            # sigue comportando como un valor fijo; con varias, el formato las
            # ofrece para elegir.
            "latest_answers": valores,
            "data": [{"name": v} for v in valores],
            "forms": [],
            "correlations": correlaciones_ultima,
        }

    if relation.related_question_id:
        # Obtener la pregunta relacionada
        related_question = db.query(Question).filter_by(id=relation.related_question_id).first()
        if not related_question:
            raise HTTPException(status_code=404, detail="Pregunta relacionada no encontrada")

        form_questions = db.query(FormQuestion).filter_by(question_id=relation.related_question_id).all()
        
        if not form_questions:
            return {
                "source": "pregunta_relacionada",
                "data": [],
                "forms": [],
                "correlations": {}
            }

        all_unique_answers = []  # ✅ Lista para mantener TODO incluyendo duplicados
        correlations_map = {}
        form_ids_to_search = [fq.form_id for fq in form_questions]

        # ── Camino corto: el mapa lo arma la BASE ──────────────────────────
        #
        # Para el autocompletado por grupo, de toda esta respuesta solo se usa
        # `correlations`: un diccionario valor -> {pregunta: respuesta}. Armarlo
        # en Python obliga a traer TODAS las answers del formato de origen
        # (medido: 1.971 ms y 21,5 MB para devolver 5 KB). La base lo resuelve
        # con dos consultas y trae solo lo que se va a devolver.
        #
        # Se replica la misma semántica:
        #   · de cada valor gana la PRIMERA fila donde aparece (el `DISTINCT ON`
        #     ordenado por id, igual que el recorrido de Python);
        #   · las respuestas se emparejan por FILA de repetidor
        #     (`repeater_row_index`), que es lo que hace `_reconstruct_answer_rows`;
        #     lo suelto (sin índice de fila) queda en la fila 0 y se comparte.
        if solo_mapa:
            # Sin `necesarias` se traen TODAS las preguntas de la fila (el mapa
            # completo, como el camino de Python). Con ellas, solo la llave y
            # las que el grupo va a llenar.
            llave_id = int(relation.related_question_id)
            preguntas = None
            if necesarias:
                preguntas = [llave_id] + [
                    int(q) for q in necesarias if int(q) != llave_id
                ]

            sql_mapa = text("""
                WITH pares AS (
                    SELECT a.id,
                           a.response_id,
                           coalesce(a.repeater_row_index, 0) AS fila,
                           a.question_id,
                           a.answer_text
                    FROM answers a
                    JOIN responses r ON r.id = a.response_id
                    WHERE r.form_id = ANY(:formatos)
                      AND NOT r.is_private
                      AND (:preguntas IS NULL OR a.question_id = ANY(:preguntas))
                ),
                llaves AS (
                    SELECT DISTINCT ON (p.answer_text)
                           p.answer_text AS valor,
                           p.response_id,
                           p.fila
                    FROM pares p
                    WHERE p.question_id = :llave
                      AND coalesce(p.answer_text, '') <> ''
                    ORDER BY p.answer_text, p.id
                )
                SELECT l.valor, l.response_id, p.question_id, p.answer_text
                FROM llaves l
                JOIN pares p
                  ON p.response_id = l.response_id
                 AND p.fila = l.fila
                 AND p.question_id <> :llave
                ORDER BY l.valor, p.id
            """)

            filas_mapa = db.execute(sql_mapa, {
                "formatos": form_ids_to_search,
                "preguntas": preguntas,
                "llave": int(relation.related_question_id),
            }).all()

            for fila in filas_mapa:
                entrada = correlations_map.setdefault(fila.valor, {})
                if "__response_id__" not in entrada:
                    entrada["__response_id__"] = fila.response_id
                # La primera respuesta de esa pregunta en la fila es la que vale,
                # igual que en el camino de Python.
                entrada.setdefault(fila.question_id, fila.answer_text)

            # Un valor que no comparte fila con ninguna otra pregunta igual tiene
            # que estar en el mapa: el cliente lo consulta por llave.
            for fila in db.execute(text("""
                SELECT DISTINCT ON (a.answer_text) a.answer_text AS valor, a.response_id
                FROM answers a
                JOIN responses r ON r.id = a.response_id
                WHERE r.form_id = ANY(:formatos)
                  AND NOT r.is_private
                  AND a.question_id = :llave
                  AND coalesce(a.answer_text, '') <> ''
                ORDER BY a.answer_text, a.id
            """), {"formatos": form_ids_to_search, "llave": int(relation.related_question_id)}).all():
                correlations_map.setdefault(fila.valor, {"__response_id__": fila.response_id})

            return {
                "source": "pregunta_relacionada",
                "related_question": {
                    "id": related_question.id,
                    "text": related_question.question_text,
                    "type": related_question.question_type.value,
                },
                # `data` no se arma: quien pide el mapa no lo usa, y es lo que
                # costaba cientos de KB.
                "data": [],
                "correlations": correlations_map,
            }

        # Antes esto hacía dos cosas caras:
        #   · traía los objetos ORM COMPLETOS de todas las answers del formato de
        #     origen —medido en local, 12.000 answers = 58,7 ms solo en construir
        #     los objetos, contra 19,1 ms pidiendo las 6 columnas que se usan—;
        #   · y traía primero todas las Response para pasar sus ids como un `IN`
        #     gigante, cuando la base puede resolverlo con una subconsulta.
        # `_reconstruct_answer_rows` lee estos campos por nombre, así que las
        # filas de SQLAlchemy le sirven igual que los objetos.
        ids_de_respuestas = select(Response.id).where(
            Response.form_id.in_(form_ids_to_search),
            Response.is_private.is_(False),  # borrador privado: no sale en otros formatos
        )

        all_answers = (
            db.query(
                Answer.id,
                Answer.response_id,
                Answer.question_id,
                Answer.answer_text,
                Answer.file_path,
                Answer.repeater_row_index,
            )
            .filter(Answer.response_id.in_(ids_de_respuestas))
            .all()
        )

        answers_by_response = {}
        for answer in all_answers:
            if answer.response_id not in answers_by_response:
                answers_by_response[answer.response_id] = []
            answers_by_response[answer.response_id].append(answer)

        for response_id, answers in answers_by_response.items():
            # Reconstruir por fila para emparejar los campos de la misma fila del
            # repetidor (evita que todas las opciones traigan el valor de la última fila).
            for row in _reconstruct_answer_rows(answers):
                related_answer_text = row.get(relation.related_question_id)
                if not related_answer_text:
                    continue

                all_unique_answers.append(related_answer_text)  # ✅ Agrega TODO

                if related_answer_text not in correlations_map:
                    correlations_map[related_answer_text] = {}
                    # De qué ENVÍO salió esta fila. Las demás claves son
                    # question_id → respuesta; esta va aparte, con nombre
                    # reservado, y la usan los campos de SERIALES: su valor no
                    # es la respuesta de ninguna pregunta sino el envío entero,
                    # que el cliente resuelve a etiqueta con su `_serialMap`.
                    correlations_map[related_answer_text]["__response_id__"] = response_id

                for q_id, answer_text in row.items():
                    if q_id != relation.related_question_id:
                        if q_id not in correlations_map[related_answer_text]:
                            correlations_map[related_answer_text][q_id] = answer_text

        # ✅ Devuelve TODO sin eliminar duplicados
        result = {
            "source": "pregunta_relacionada",
            "related_question": {
                "id": related_question.id,
                "text": related_question.question_text,
                "type": related_question.question_type.value,
            },
            
            # Con `unique_data` se mandan una sola vez, conservando el orden de
            # aparición (lo mismo que hacía el cliente al recibirlos).
            "data": [
                {"name": answer}
                for answer in (
                    list(dict.fromkeys(a for a in all_unique_answers if a))
                    if unique_data
                    else [a for a in all_unique_answers if a]
                )
            ],
            "correlations": correlations_map
        }

        # 📦 SOLO SI SE SOLICITA: Agregar formularios completos con paginación
        if include_forms:
            total_forms = len(form_questions)
            start_idx = (page - 1) * page_size
            end_idx = start_idx + page_size
            paginated_form_questions = form_questions[start_idx:end_idx]

            forms_data = []
            for fq in paginated_form_questions:
                form = db.query(Form).filter_by(id=fq.form_id).first()
                if not form:
                    continue

                form_question_relations = db.query(FormQuestion).filter_by(form_id=form.id).all()
                form_questions_data = []
                
                for fqr in form_question_relations:
                    question = db.query(Question).filter_by(id=fqr.question_id).first()
                    if question:
                        form_questions_data.append({
                            "id": question.id,
                            "text": question.question_text,
                            "type": question.question_type.value
                        })

                responses = db.query(Response).filter_by(form_id=form.id).filter(
                    Response.is_private.is_(False)).all()
                responses_data = []

                for response in responses:
                    user = db.query(User).filter_by(id=response.user_id).first()
                    
                    answers = db.query(Answer).filter_by(response_id=response.id).all()
                    answers_data = []
                    
                    for answer in answers:
                        question = db.query(Question).filter_by(id=answer.question_id).first()
                        answer_data = {
                            "question_id": answer.question_id,
                            "question_text": question.question_text if question else "",
                            "answer_text": answer.answer_text or "",
                            "file_path": answer.file_path or ""
                        }
                        answers_data.append(answer_data)

                    latest_approval = db.query(ResponseApproval)\
                        .filter_by(response_id=response.id)\
                        .order_by(ResponseApproval.sequence_number.desc())\
                        .first()
                    
                    approval_status = {
                        "status": latest_approval.status.value if latest_approval else "pendiente",
                        "message": latest_approval.message or "" if latest_approval else ""
                    }

                    response_data = {
                        "response_id": response.id,
                        "status": response.status.value,
                        "user": {
                            "id": user.id,
                            "name": user.name,
                            "email": user.email,
                            "num_document": user.num_document
                        } if user else None,
                        "submitted_at": response.submitted_at.isoformat(),
                        "answers": answers_data,
                        "approval_status": approval_status
                    }
                    responses_data.append(response_data)

                form_data = {
                    "form_id": form.id,
                    "title": form.title,
                    "description": form.description,
                    "questions": form_questions_data,
                    "responses": responses_data
                }
                forms_data.append(form_data)

            result["forms"] = forms_data
            result["pagination"] = {
                "page": page,
                "page_size": page_size,
                "total_items": total_forms,
                "total_pages": (total_forms + page_size - 1) // page_size
            }

        return result

    # 🔥 SERIALS = RESPONSES.ID (MISMA LÓGICA QUE ANSWERS)
    if relation.related_form_id:
        form = db.query(Form).filter_by(id=relation.related_form_id).first()
        if not form:
            raise HTTPException(
                status_code=404,
                detail="Formulario relacionado no encontrado"
            )

        responses = db.query(Response).filter_by(
            form_id=relation.related_form_id
        ).filter(Response.is_private.is_(False)).all()

        serials = []               # ← puede tener duplicados
        correlations_map = {}      # ← igual que answers

        # Las answers de TODAS las respuestas en UNA sola consulta.
        #
        # Antes esto era un `db.query(Answer).filter_by(response_id=...)` DENTRO
        # del bucle: una consulta por respuesta. En un formato con muchos envíos
        # el endpoint tardaba tanto que el editor se quedaba "cargando" al
        # vincular un campo de seriales, y si el usuario guardaba el formato en
        # ese momento el campo quedaba sin `dataSource: 'serials'` y ya no
        # autocompletaba. Mismo resultado, una consulta.
        response_ids = [r.id for r in responses]
        answers_por_response: dict = defaultdict(dict)
        if response_ids:
            for answer in db.query(Answer).filter(Answer.response_id.in_(response_ids)).all():
                if answer.answer_text:
                    answers_por_response[answer.response_id][answer.question_id] = answer.answer_text

        for response in responses:
            serial_value = str(response.id)  # 🔑 EL SERIAL
            serials.append(serial_value)
            correlations_map[serial_value] = dict(answers_por_response.get(response.id, {}))

        return {
            "source": "serials",
            "related_form": {
                "id": form.id,
                "title": form.title
            },
            "data": [{"name": s} for s in serials],  # 👈 IGUAL QUE ANSWERS
            "correlations": correlations_map
        }

    # Si no hay pregunta relacionada, usar tabla externa
    name_table = relation.name_table
    field_name = relation.field_name

    valid_tables = {
        "answers": Answer,
        "users": User,
        "forms": Form,
        "options": Option,
    }

    table_translations = {
        "users": "usuarios",
        "forms": "formularios",
        "answers": "respuestas",
        "options": "opciones"
    }

    Model = valid_tables.get(name_table)
    if not Model:
        raise HTTPException(status_code=400, detail=f"Tabla '{name_table}' no soportada")

    if not hasattr(Model, field_name):
        raise HTTPException(status_code=400, detail=f"Campo '{field_name}' no existe en el modelo '{name_table}'")

    # SECURITY (ID-006): bloquear lectura de campos sensibles aunque la
    # QuestionTableRelation ya exista en BD apuntando a ellos (capa 2).
    if field_name and field_name.lower() in _BLOCKED_RELATION_FIELDS:
        logger.warning(
            "ID-006 blocklist hit: question_id=%s name_table=%s field_name=%s relation_id=%s",
            question_id, name_table, field_name, getattr(relation, "id", None),
        )
        return {
            "source": table_translations.get(name_table, name_table),
            "data": [],
            "forms": [],
            "correlations": {},
        }

    results = db.query(Model).all()

    def serialize(instance):
        return {"name": getattr(instance, field_name, None)}

    return {
        "source": table_translations.get(name_table, name_table),
        "data": [serialize(r) for r in results if getattr(r, field_name, None)],
        "forms": [],
        "correlations": {}
    }

def get_related_or_filtered_answers(db: Session, question_id: int):
    """
    Obtiene respuestas dinámicas relacionadas o filtradas para una pregunta.

    Lógica:
    -------
    1. Si existe una condición en `QuestionFilterCondition`, evalúa cada respuesta del formulario
       relacionado y filtra según el operador y valor esperado.
    2. Si no hay condición, revisa si hay una relación con otra pregunta (`related_question_id`).
    3. Si no hay `related_question_id`, obtiene los datos de una tabla externa (`name_table`)
       usando un campo específico (`field_name`).

    Parámetros:
    -----------
    db : Session
        Sesión activa de base de datos.

    question_id : int
        ID de la pregunta para la que se buscan respuestas relacionadas.

    Retorna:
    --------
    dict:
        Diccionario con el origen (`source`) y una lista de valores (`data`) en formato:
        - {"name": <valor>}

    Lanza:
    ------
    HTTPException:
        - 404: Si no se encuentra relación para la pregunta.
        - 400: Si la tabla o campo especificado no es válido.
    """
    # Verificar si existe una condición de filtro
    condition = db.query(QuestionFilterCondition).filter_by(filtered_question_id=question_id).first()

    if condition:
        # Obtener todas las respuestas del formulario relacionado
        responses = db.query(Response).filter_by(form_id=condition.form_id).all()
        valid_answers = []

        for response in responses:
            answers_dict = {a.question_id: a.answer_text for a in response.answers}
            source_val = answers_dict.get(condition.source_question_id)
            condition_val = answers_dict.get(condition.condition_question_id)

            if source_val is None or condition_val is None:
                continue

            # Intentar convertir valores a número si es posible
            try:
                condition_val = float(condition_val)
                expected_val = float(condition.expected_value)
            except ValueError:
                condition_val = str(condition_val)
                expected_val = str(condition.expected_value)

            if condition.operator == '==':
                if condition_val == expected_val:
                    valid_answers.append(source_val)
            elif condition.operator == '!=':
                if condition_val != expected_val:
                    valid_answers.append(source_val)
            elif condition.operator == '>':
                if condition_val > expected_val:
                    valid_answers.append(source_val)
            elif condition.operator == '<':
                if condition_val < expected_val:
                    valid_answers.append(source_val)
            elif condition.operator == '>=':
                if condition_val >= expected_val:
                    valid_answers.append(source_val)
            elif condition.operator == '<=':
                if condition_val <= expected_val:
                    valid_answers.append(source_val)

        filtered = list(filter(None, set(valid_answers)))
        return {
            "source": "condicion_filtrada",
            "data": [{"name": val} for val in filtered]
        }

    # Si no hay condición, usar relación de tabla
    relation = db.query(QuestionTableRelation).filter_by(question_id=question_id).first()
    if not relation:
        raise HTTPException(status_code=404, detail="No se encontró relación para esta pregunta")

    if relation.related_question_id:
        answers = db.query(Answer).filter_by(question_id=relation.related_question_id).all()
        return {
            "source": "pregunta_relacionada",
            "data": [{"name": ans.answer_text} for ans in answers]
        }

    name_table = relation.name_table
    field_name = relation.field_name

    valid_tables = {
        "answers": Answer,
        "users": User,
        "forms": Form,
        "options": Option,
    }

    table_translations = {
        "users": "usuarios",
        "forms": "formularios",
        "answers": "respuestas",
        "options": "opciones"
    }

    Model = valid_tables.get(name_table)
    if not Model:
        raise HTTPException(status_code=400, detail=f"Tabla '{name_table}' no soportada")

    if not hasattr(Model, field_name):
        raise HTTPException(status_code=400, detail=f"Campo '{field_name}' no existe en el modelo '{name_table}'")

    # SECURITY (ID-006): bloquear lectura de campos sensibles aunque la
    # QuestionTableRelation ya exista en BD apuntando a ellos (capa 2).
    if field_name and field_name.lower() in _BLOCKED_RELATION_FIELDS:
        logger.warning(
            "ID-006 blocklist hit: question_id=%s name_table=%s field_name=%s relation_id=%s",
            question_id, name_table, field_name, getattr(relation, "id", None),
        )
        return {
            "source": table_translations.get(name_table, name_table),
            "data": [],
        }

    results = db.query(Model).all()

    def serialize(instance):
        return {"name": getattr(instance, field_name, None)}

    return {
        "source": table_translations.get(name_table, name_table),
        "data": [serialize(r) for r in results if getattr(r, field_name, None)]
    }


def get_questions_and_answers_by_form_id(db: Session, form_id: int):
    form = db.query(Form).filter(Form.id == form_id).first()
    if not form:
        return None

    # Traer preguntas relacionadas al formulario
    questions = db.query(Question).join(Form.questions).filter(Form.id == form_id).all()

    # Traer respuestas, con usuario y respuestas anidadas.
    # Solo diligenciamientos: las de aprobador cuelgan de ellos.
    responses = response_scope.only_submissions(db.query(Response).filter(Response.form_id == form_id))\
        .options(
            joinedload(Response.answers).joinedload(Answer.question),
            joinedload(Response.user)
        ).all()

    # Preparar data para el Excel
    data = []
    for response in responses:
        row = {
            "Nombre": response.user.name,
            "Documento": response.user.num_document,
        }
        for question in questions:
            # Buscar respuesta de esta pregunta
            answer_text = ""
            for answer in response.answers:
                if answer.question_id == question.id:
                    answer_text = answer.answer_text or answer.file_path or ""
                    break
            row[question.question_text] = answer_text
        data.append(row)

    return {
        "form_id": form.id,
        "form_title": form.title,
        "questions": [q.question_text for q in questions],
        "data": data
    }


def get_questions_and_answers_by_form_id_and_user(db: Session, form_id: int, user_id: int):
    """
    Obtiene todas las respuestas de un usuario para un formulario específico y las organiza en formato tabular.

    - **form_id**: ID del formulario.
    - **user_id**: ID del usuario.
    - **db**: Sesión de la base de datos.

    Retorna un diccionario con:
    - `total_responses`: Número total de registros generados.
    - `form_id`: ID del formulario.
    - `form_title`: Título del formulario.
    - `questions`: Lista de columnas ordenadas (preguntas más campos fijos).
    - `data`: Lista de filas con información del usuario y sus respuestas.

    Si el formulario no existe, retorna `None`.
    """
    form = db.query(Form).filter(Form.id == form_id).first()
    if not form:
        return None

    questions = db.query(Question).join(Form.questions).filter(Form.id == form_id).all()

    # Solo diligenciamientos: las de aprobador cuelgan de ellos.
    responses = response_scope.only_submissions(db.query(Response).filter(Response.form_id == form_id, Response.user_id == user_id))\
        .options(
            joinedload(Response.answers).joinedload(Answer.question),
            joinedload(Response.user)
        ).all()

    data = []
    counter = 1

    for response in responses:
        # Agrupar respuestas por pregunta
        grouped_answers = {}
        for answer in response.answers:
            q_text = answer.question.question_text
            grouped_answers.setdefault(q_text, []).append(answer.answer_text or answer.file_path or "")

        # Determinar máximo número de repeticiones para esa respuesta
        max_len = max(len(vals) for vals in grouped_answers.values()) if grouped_answers else 1

        # Por cada repetición, crear fila
        for i in range(max_len):
            row = {
                "Registro #": counter,
                "Nombre": response.user.name,
                "Documento": response.user.num_document,
                "ID Respuesta": response.id,
            }
            counter += 1

            # Rellenar respuestas para cada pregunta
            for q_text in [q.question_text for q in questions]:
                answers_list = grouped_answers.get(q_text, [])
                row[q_text] = answers_list[i] if i < len(answers_list) else ""

            # Fecha de envío como último campo
            row["Fecha de Envío"] = response.submitted_at.strftime("%Y-%m-%d %H:%M:%S") if response.submitted_at else ""

            data.append(row)

    # Preparar columnas con orden fijo
    fixed_keys = ["Registro #", "Nombre", "Documento", "ID Respuesta"]
    question_keys = [q.question_text for q in questions]
    all_keys = fixed_keys + question_keys + ["Fecha de Envío"]

    # Asegurar que todas las filas tengan todas las columnas (vacías si no hay dato)
    for row in data:
        for key in all_keys:
            row.setdefault(key, "")

    return {
        "total_responses": len(data),
        "form_id": form.id,
        "form_title": form.title,
        "questions": all_keys,
        "data": data
    }

def generate_random_password(length=10):
    chars = string.ascii_letters + string.digits + "!@#$%^&*"
    return ''.join(secrets.choice(chars) for _ in range(length))

def create_user_with_random_password(db: Session, user: UserBaseCreate) -> User:
    password = generate_random_password()
    hashed = hash_password(password)
    
    user_data = UserCreate(
        num_document=user.num_document,
        name=user.name,
        email=user.email,
        telephone=user.telephone,
        password=hashed,
        id_category=user.id_category  # Incluir categoría
    )
    
    nickname = generate_nickname(user.name)
    
    db_user = User(
        num_document=user_data.num_document,
        name=user_data.name,
        email=user_data.email,
        telephone=user_data.telephone,
        password=user_data.password,
        nickname=nickname,
        id_category=user_data.id_category  # Asignar categoría
    )
    
    try:
        db.add(db_user)
        db.commit()
        db.refresh(db_user)
        
        # Enviar correo con contraseña generada
        send_welcome_email(db_user.email, db_user.name, password)
        
        return db_user
        
    except IntegrityError:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Email already registered"
        )

def get_user_by_document(db: Session, num_document: str):
    return db.query(models.User).filter(models.User.num_document == num_document).first()


def generate_unique_serial(db: Session, length: int = 5) -> str:
    while True:
        # Bandit B311 (auditoría 16-dic): `secrets` en vez de `random`, que se puede adivinar.
        # Mismo formato: letras mayúsculas y dígitos.
        serial = ''.join(secrets.choice(string.ascii_uppercase + string.digits) for _ in range(length))
        exists = db.query(AnswerFileSerial).filter(AnswerFileSerial.serial == serial).first()
        if not exists:
            return serial
        
def get_form_responses_data(form_id: int, db: Session):
    """
    Consulta y estructura las respuestas de un formulario específico.

    - **form_id**: ID del formulario.
    - **db**: Sesión de la base de datos.

    Retorna un diccionario con:
    - `form_id`: ID del formulario.
    - `form_title`: Título del formulario.
    - `responses`: Lista de respuestas, cada una con:
        - `response_id`
        - `mode` y `mode_sequence`
        - `user`: Datos del usuario que respondió.
        - `answers`: Lista de respuestas por pregunta, incluyendo texto y archivos.

    Devuelve `None` si el formulario no existe.
    """
    form = db.query(Form).options(
        joinedload(Form.responses)
        .joinedload(Response.user),  # ← Atributo de clase, no string
        joinedload(Form.responses)
        .joinedload(Response.answers)
        .joinedload(Answer.question),  # ← Encadenamiento correcto
    ).filter(Form.id == form_id).first()

    if not form:
        return None

    results = []
    for response in form.responses:
        user_info = {
            "user_id": response.user.id,
            "name": response.user.name,
            "email": response.user.email,
            "num_document": response.user.num_document,
            "submitted_at": response.submitted_at
        }

        answers_info = []
        for answer in response.answers:
            answers_info.append({
                "question_id": answer.question.id,
                "question_text": answer.question.question_text,
                "question_type": answer.question.question_type,
                "answer_text": answer.answer_text,
                "file_path": answer.file_path
            })

        results.append({
            "response_id": response.id,
            "mode": response.mode,
            "mode_sequence": response.mode_sequence,
            "user": user_info,
            "answers": answers_info
        })

    return {
        "form_id": form.id,
        "form_title": form.title,
        "responses": results
    }
    
def get_user_responses_data(user_id: int, db: Session):
    """
    Consulta y estructura las respuestas asociadas a un usuario específico.

    - **user_id**: ID del usuario.
    - **db**: Sesión de la base de datos.

    Retorna un diccionario con:
    - `user_id`: ID del usuario.
    - `user_name`: Nombre del usuario.
    - `email`: Correo del usuario.
    - `responses`: Lista de respuestas con:
        - `response_id`, `mode`, `mode_sequence`, `submitted_at`
        - `form`: Información del formulario.
        - `answers`: Lista de respuestas por pregunta (texto y archivo si aplica).

    Devuelve `None` si el usuario no existe.
    """
    user = db.query(User).options(
        joinedload(User.responses)
        .joinedload(Response.form),
        joinedload(User.responses)
        .joinedload(Response.answers)
        .joinedload(Answer.question)
    ).filter(User.id == user_id).first()

    if not user:
        return None

    results = []
    for response in user.responses:
        form_info = {
            "form_id": response.form.id,
            "form_title": response.form.title,
            "form_description": response.form.description
        }

        answers_info = []
        for answer in response.answers:
            answers_info.append({
                "question_id": answer.question.id,
                "question_text": answer.question.question_text,
                "question_type": answer.question.question_type,
                "answer_text": answer.answer_text,
                "file_path": answer.file_path
            })

        results.append({
            "response_id": response.id,
            "mode": response.mode,
            "mode_sequence": response.mode_sequence,
            "submitted_at": response.submitted_at,
            "form": form_info,
            "answers": answers_info
        })

    return {
        "user_id": user.id,
        "user_name": user.name,
        "email": user.email,
        "responses": results
    }

def parse_location_answer(answer_text: str) -> str:
    """
    Parsea el JSON de respuestas de tipo location y extrae solo el valor de selection.
    
    Args:
        answer_text (str): El texto de respuesta en formato JSON
        
    Returns:
        str: El valor del campo selection o el texto original si no se puede parsear
    """
    try:
        # Intentar parsear el JSON
        data = json.loads(answer_text)
        
        if isinstance(data, list):
            # Buscar el elemento con type "selection"
            for item in data:
                if isinstance(item, dict) and item.get("type") == "selection":
                    return item.get("value", "")
            
            # Si no se encuentra selection, devolver vacío
            return ""
        else:
            # Si no es una lista, devolver tal como está
            return str(data)
            
    except (json.JSONDecodeError, Exception):
        # Si no es JSON válido, devolver el valor original
        return answer_text

def parse_location_answer(answer_text: str) -> Dict[str, str]:
    """
    Parsea el JSON de respuestas de tipo location y extrae los datos relevantes.
    
    Args:
        answer_text (str): El texto de respuesta en formato JSON
        
    Returns:
        Dict[str, str]: Diccionario con los datos extraídos
    """
    try:
        # Intentar parsear el JSON
        data = json.loads(answer_text)
        
        if isinstance(data, list):
            # Extraer información de cada elemento
            coordinates = ""
            selection = ""
            
            for item in data:
                if isinstance(item, dict):
                    if item.get("type") == "coordinates":
                        coordinates = item.get("value", "")
                    elif item.get("type") == "selection":
                        selection = item.get("value", "")
                    
                    # Si hay información adicional en all_answers
                    if "all_answers" in item:
                        for answer in item["all_answers"]:
                            question_id = answer.get("question_id")
                            answer_text = answer.get("answer_text", "")
                            
            
            return {
                "coordinates": coordinates,
                "selection": selection,
               
            }
        else:
            # Si no es una lista, devolver tal como está
            return {"raw_value": str(data)}
            
    except (json.JSONDecodeError, Exception):
        # Si no es JSON válido, devolver el valor original
        return {"raw_value": answer_text}

def get_all_user_responses_by_form_id(db: Session, form_id: int):
    """
    Recupera y estructura las respuestas de todos los usuarios para un formulario específico.

    - Agrupa respuestas por pregunta.
    - Soporta preguntas con múltiples respuestas (como repeticiones).
    - Devuelve filas planas donde cada fila representa una instancia única de respuestas de un usuario.
    - Solo incluye las respuestas más recientes del historial.
    - Maneja preguntas tipo location parseando el JSON y separando los datos.

    Args:
        db (Session): Sesión activa de la base de datos.
        form_id (int): ID del formulario del que se quiere obtener la información.

    Returns:
        dict: Estructura con claves:
            - total_responses: número total de registros generados.
            - form_id: ID del formulario.
            - form_title: título del formulario.
            - questions: lista ordenada de columnas (preguntas).
            - data: lista de filas con respuestas por usuario.
    """
    form = db.query(Form).filter(Form.id == form_id).first()
    if not form:
        return None

    questions = db.query(Question).join(Form.questions).filter(Form.id == form_id).all()
    
    # Crear mapeo de question_id -> question para acceso rápido
    question_map = {q.id: q for q in questions}

    # Solo diligenciamientos: las de aprobador cuelgan de ellos.
    responses = response_scope.only_submissions(db.query(Response).filter(Response.form_id == form_id))\
        .options(
            joinedload(Response.answers).joinedload(Answer.question),
            joinedload(Response.user)
        ).all()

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

    data = []
    counter = 1  # Contador para el consecutivo

    for response in responses:
        # Filtrar solo las respuestas más recientes (excluyendo previous_answer_ids)
        current_answers = [
            answer for answer in response.answers 
            if answer.id not in previous_answer_ids
        ]
        
        # Agrupar respuestas por orden de aparición de repetidas
        grouped_answers = {}
        for answer in current_answers:
            q_text = answer.question.question_text
            question_type = answer.question.question_type
            
            # Procesar respuesta según el tipo de pregunta
            if question_type == "location" and answer.answer_text:
                # Parsear JSON de location
                location_data = parse_location_answer(answer.answer_text)
                
                # Agregar cada campo del location como columna separada
                for key, value in location_data.items():
                    column_name = f"{q_text} - {key.replace('_', ' ').title()}"
                    grouped_answers.setdefault(column_name, []).append(str(value))
            else:
                # Procesamiento normal para otros tipos de preguntas
                answer_value = answer.answer_text or answer.file_path or ""
                grouped_answers.setdefault(q_text, []).append(answer_value)

        # Determinar el número máximo de repeticiones
        max_len = max(len(vals) for vals in grouped_answers.values()) if grouped_answers else 1

        # Crear una fila por cada repetición (registro)
        for i in range(max_len):
            row = {
                "Registro #": counter,
                "Nombre": response.user.name,
                "Documento": response.user.num_document,
            }
            counter += 1

            for q_text, answers_list in grouped_answers.items():
                row[q_text] = answers_list[i] if i < len(answers_list) else ""

            # Agregar la fecha como último campo
            row["Fecha de Envío"] = response.submitted_at.strftime("%Y-%m-%d %H:%M:%S") if response.submitted_at else ""
            data.append(row)

    # Obtener todas las claves únicas para las columnas, con control del orden
    fixed_keys = ["Registro #", "Nombre", "Documento"]
    question_keys = sorted({key for row in data for key in row if key not in fixed_keys + ["Fecha de Envío"]})
    all_keys = fixed_keys + question_keys + ["Fecha de Envío"]

    # Asegurar que todas las filas tengan las mismas columnas y en el orden deseado
    for row in data:
        for key in all_keys:
            row.setdefault(key, "")
        # Reordenar explícitamente las claves
        row = {key: row[key] for key in all_keys}

    # Retornar el diccionario con total_responses como primer campo
    return {
        "total_responses": len(data),  # Primero
        "form_id": form.id,
        "form_title": form.title,
        "questions": all_keys,
        "data": data
    }
def get_unanswered_forms_by_user(db: Session, user_id: int):
    """
    Retorna los formularios asignados a un usuario que aún no ha respondido.

    Args:
        db (Session): Sesión activa de la base de datos.
        user_id (int): ID del usuario autenticado.

    Returns:
        List[Form]: Lista de formularios no respondidos por el usuario.
    """
    # Subconsulta: formularios que ya respondió el usuario
    subquery = db.query(Response.form_id).filter(Response.user_id == user_id)
    
    # Formularios asignados al usuario pero no respondidos
    forms = db.query(Form).join(FormModerators).filter(
        FormModerators.user_id == user_id,
        ~Form.id.in_(subquery)
    ).all()
    
    return forms

def save_form_approvals(data: FormApprovalCreateSchema, db: Session):
    """
    Guarda las aprobaciones asociadas a un formulario.
 
    - Verifica si el formulario existe.
    - ✅ NUEVO: Actualiza el form.approval_mode si vino en el payload ('sequential' o 'parallel').
    - Revisa si ya existen aprobaciones activas para los usuarios.
    - Crea nuevas aprobaciones si no hay duplicados o si el `sequence_number` es diferente.
    - Retorna una lista de IDs de usuarios cuyas aprobaciones fueron creadas.
    """
    # Verifica si el formulario existe
    form = db.query(Form).filter(Form.id == data.form_id).first()
    if not form:
        raise HTTPException(status_code=404, detail="Formulario no encontrado.")
 
    # ═══════════════════════════════════════════════════════════════════════
    # ✅ NUEVO: Si el frontend envió approval_mode, actualizar el formato
    # ═══════════════════════════════════════════════════════════════════════
    incoming_mode = getattr(data, "approval_mode", None)
    if incoming_mode in ("sequential", "parallel"):
        form.approval_mode = incoming_mode

    # ¿Quien diligenció ve lo que respondieron aprobadores y recibidores?
    ver_de_aprobadores = getattr(data, "show_approver_answers_to_filler", None)
    if ver_de_aprobadores is not None:
        form.show_approver_answers_to_filler = ver_de_aprobadores
 
    # Obtiene las aprobaciones existentes para este formulario
    existing_approvals = db.query(FormApproval).filter(FormApproval.form_id == data.form_id).all()
 
    # Lista para guardar los nuevos IDs insertados
    newly_created_user_ids = []
 
    # Solo agrega nuevos aprobadores (no duplicados) o crea un nuevo registro si el sequence_number es diferente
    for approver in data.approvers:
        # Filtra aprobaciones activas con el mismo user_id y form_id
        existing_active_approval = next(
            (fa for fa in existing_approvals if fa.user_id == approver.user_id and fa.is_active), None
        )
 
        if existing_active_approval:
            # Si ya existe un aprobador activo con el mismo user_id y form_id y el sequence_number es diferente
            if existing_active_approval.sequence_number != approver.sequence_number:
                # Crea una nueva entrada
                new_approval = FormApproval(
                    form_id=data.form_id,
                    user_id=approver.user_id,
                    sequence_number=approver.sequence_number,
                    is_mandatory=approver.is_mandatory,
                    deadline_days=approver.deadline_days,
                    is_active=approver.is_active if approver.is_active is not None else True,
                    # firm_mode: 'button' | 'button_or_facial' | 'facial'.
                    # Default 'button' = flujo clásico (botón + comentario opcional).
                    firm_mode=getattr(approver, "firm_mode", "button") or "button",
                    firm_source_question_id=getattr(approver, "firm_source_question_id", None),
                    # Aprobador o recibidor.
                    participant_role=getattr(approver, "participant_role", "approver") or "approver",
                    receives_from_user_ids=getattr(approver, "receives_from_user_ids", None),
                    receive_timing=getattr(approver, "receive_timing", None) or "after_approvals",
                )
                db.add(new_approval)
                newly_created_user_ids.append(approver.user_id)
        else:
            # Si no existe un aprobador activo con el mismo user_id y form_id, se puede agregar el nuevo aprobador
            new_approval = FormApproval(
                form_id=data.form_id,
                user_id=approver.user_id,
                sequence_number=approver.sequence_number,
                is_mandatory=approver.is_mandatory,
                deadline_days=approver.deadline_days,
                is_active=approver.is_active if approver.is_active is not None else True,
                firm_mode=getattr(approver, "firm_mode", "button") or "button",
                firm_source_question_id=getattr(approver, "firm_source_question_id", None),
                # Aprobador o recibidor.
                participant_role=getattr(approver, "participant_role", "approver") or "approver",
                receives_from_user_ids=getattr(approver, "receives_from_user_ids", None),
                receive_timing=getattr(approver, "receive_timing", None) or "after_approvals",
            )
            db.add(new_approval)
            newly_created_user_ids.append(approver.user_id)
 
    db.commit()
    return newly_created_user_ids

def participantes_que_espera(response_approval, all_ra_sorted, approval_mode):
    """Filas que tienen que estar APROBADAS antes de que le toque a esta.

    Una sola regla para el listado de pendientes (qué ve cada quien) y para el
    servidor al firmar (auditoría 20-nov #3): antes el orden solo lo imponía la
    pantalla y una llamada directa al API se lo saltaba.

    RECIBIDOR: cuelga de uno o varios aprobadores concretos
    (`receives_from_user_ids`). Espera a ESOS y a nadie más —da igual el modo
    del formato y da igual quién más haya en la cadena: dos recibidores del
    mismo aprobador reciben a la vez, no en fila—. Si alguno de sus aprobadores
    rechaza, no hay nada que recibir.

    RECIBIDOR SUELTO (sin `receives_from_user_ids`): no cuelga de un aprobador
    sino del DILIGENCIADOR, así que no hace fila con nadie. Su `receive_timing`
    decide a qué espera:
      'on_submit'       → a nada: le llega al enviarse la respuesta.
      'after_approvals' → a todos los APROBADORES obligatorios (no a los otros
                          recibidores; si el formato no tiene aprobadores le
                          llega al enviarse igual que con 'on_submit').

    APROBADOR: en modo SECUENCIAL espera a todos los obligatorios que van
    antes. En modo PARALELO no hay turno.
    """
    recibe_de = getattr(response_approval, "receives_from_user_ids", None) or []
    soy_recibidor = (
        getattr(response_approval, "participant_role", None) or "approver"
    ) == "receiver"

    if recibe_de:
        return [ra for ra in all_ra_sorted if ra.user_id in recibe_de]
    if soy_recibidor:
        espera = getattr(response_approval, "receive_timing", None) or "after_approvals"
        if espera == "on_submit":
            return []
        return [
            ra for ra in all_ra_sorted
            if ra.is_mandatory
            and (getattr(ra, "participant_role", None) or "approver") == "approver"
        ]
    if (approval_mode or "sequential") != "parallel":
        sequence = response_approval.sequence_number
        return [
            ra for ra in all_ra_sorted
            if ra.sequence_number < sequence and ra.is_mandatory
        ]
    return []


def requisitos_sin_cumplir(db: Session, form_id: int, response_id: int, approver_user_id: int):
    """Títulos de los formatos requeridos que este aprobador no ha enviado.

    Mismo criterio que la pantalla (ApprovalDetail bloquea aprobar y rechazar):
    cada ApprovalRequirement del formato para ese aprobador cuenta como cumplido
    solo si su ResponseApprovalRequirement de esta respuesta tiene
    is_fulfilled; sin fila, no está cumplido (auditoría 20-nov #4).
    """
    requisitos = (
        db.query(ApprovalRequirement)
        .options(joinedload(ApprovalRequirement.required_form))
        .filter(
            ApprovalRequirement.form_id == form_id,
            ApprovalRequirement.approver_id == approver_user_id,
        )
        .all()
    )
    if not requisitos:
        return []
    cumplidos = {
        rid for (rid,) in db.query(ResponseApprovalRequirement.approval_requirement_id)
        .filter(
            ResponseApprovalRequirement.response_id == response_id,
            ResponseApprovalRequirement.is_fulfilled.is_(True),
        )
        .all()
    }
    return [
        (req.required_form.title if req.required_form else f"formato {req.required_form_id}")
        for req in requisitos if req.id not in cumplidos
    ]


def get_forms_pending_approval_for_user(user_id: int, db: Session):
    """
    Recupera los formularios y respuestas que requieren aprobación por parte de un usuario específico.
    INCLUYE VALIDACIÓN de requisitos de aprobadores anteriores con línea de aprobación.

    Esta función consulta las aprobaciones asignadas al usuario, valida que sea su turno 
    (es decir, que los aprobadores anteriores obligatorios ya hayan aprobado) 
    y ADEMÁS valida que todos los aprobadores anteriores hayan cumplido sus requisitos
    de formularios requeridos con línea de aprobación completada.
    """
    results = []

    form_approvals = (
        db.query(FormApproval)
        .options(joinedload(FormApproval.form))
        .filter(FormApproval.user_id == user_id, FormApproval.is_active == True)
        .all()
    )

    # ── Participaciones que NO están en la plantilla del formato ─────────────
    # El "recibidor aleatorio" entra a la cadena en marcha: alguien lo elige en
    # un campo mientras se diligencia o se aprueba, así que nunca tuvo fila en
    # `form_approvals`. Mirando solo la plantilla, su pendiente no existía para
    # él y el formato no le llegaba nunca.
    dinamicas = (
        db.query(ResponseApproval)
        .filter(
            ResponseApproval.user_id == user_id,
            ResponseApproval.dynamic_source_element_id.isnot(None),
        )
        .all()
    )
    if dinamicas:
        from types import SimpleNamespace

        ya_cubiertos = {fa.form.id for fa in form_approvals if fa.form}
        formatos_de_respuesta = {
            r.id: r.form_id
            for r in db.query(Response)
            .filter(Response.id.in_([ra.response_id for ra in dinamicas]))
            .all()
        }
        for ra in dinamicas:
            form_id_dinamico = formatos_de_respuesta.get(ra.response_id)
            if not form_id_dinamico or form_id_dinamico in ya_cubiertos:
                continue
            form_obj = db.query(Form).filter(Form.id == form_id_dinamico).first()
            if not form_obj:
                continue
            ya_cubiertos.add(form_id_dinamico)
            # El plazo sale del campo que lo eligió, si ahí se configuró uno.
            # Si no, se hereda de la plantilla del formato, que es de donde sale
            # para todos los demás participantes.
            plazo = field_access.plazo_de_selector(
                form_obj.form_design, getattr(ra, "dynamic_source_element_id", None)
            )
            if plazo is None:
                plantilla = (
                    db.query(FormApproval)
                    .filter(FormApproval.form_id == form_id_dinamico, FormApproval.is_active == True)
                    .first()
                )
                plazo = plantilla.deadline_days if plantilla else None
            form_approvals.append(SimpleNamespace(
                form=form_obj,
                deadline_days=plazo,
            ))

    for form_approval in form_approvals:
        form = form_approval.form

        # Config de campos/filas de ESTE aprobador en ESTE formato. Decide qué
        # answers se le envían y qué filas del repetidor le llegan.
        # Sin config → ve todo en solo lectura (comportamiento de siempre).
        #
        # Se resuelve por FORMATO; más abajo, ya dentro de cada respuesta, se
        # sustituye por la del participante dinámico cuando toca (ese no tiene
        # config propia: la suya va contra el campo que lo eligió).
        fa_config_formato = field_access.load_field_access(db, form.id).get(user_id)
        fa_design_formato = field_access.collect_design(form.form_design)
        fa_config = fa_config_formato
        fa_design = fa_design_formato if fa_config else None

        # Obtener requisitos de aprobación para este formulario y usuario
        approval_requirements = (
            db.query(ApprovalRequirement)
            .options(
                joinedload(ApprovalRequirement.required_form),
                joinedload(ApprovalRequirement.approver)
            )
            .filter(
                ApprovalRequirement.form_id == form.id,
                ApprovalRequirement.approver_id == user_id
            )
            .all()
        )

        # Respuestas del formulario con su autor y todas sus aprobaciones (con
        # el usuario de cada aprobación) cargados de forma anticipada. Esto evita
        # varias consultas por respuesta más abajo (patrón N+1).
        responses = (
            db.query(Response)
            .options(
                joinedload(Response.user),
                joinedload(Response.approvals).joinedload(ResponseApproval.user),
            )
            # Solo diligenciamientos: las respuestas de los aprobadores cuelgan
            # de estas y se leen junto con ellas, no como respuestas aparte.
            .filter(Response.form_id == form.id, Response.parent_response_id.is_(None))
            .all()
        )

        for response in responses:
            # Todas las aprobaciones de esta respuesta, ordenadas por secuencia
            # (ya vienen cargadas vía joinedload; sin consultas adicionales).
            all_ra_sorted = sorted(response.approvals, key=lambda a: a.sequence_number)

            # Filtramos todas las aprobaciones del usuario para esta respuesta
            response_approvals = [ra for ra in all_ra_sorted if ra.user_id == user_id]

            # Identificamos cuál está pendiente o cuál está en el turno actual
            response_approval = next(
                (ra for ra in response_approvals if ra.status != ApprovalStatus.aprobado),
                response_approvals[-1] if response_approvals else None
            )

            if not response_approval:
                continue  # Este usuario no debe aprobar esta respuesta

            sequence = response_approval.sequence_number

            # ¿Ya es su turno? La regla vive en participantes_que_espera(),
            # la misma que aplica el servidor al firmar.
            previos = participantes_que_espera(
                response_approval, all_ra_sorted,
                getattr(form, "approval_mode", "sequential"),
            )

            if not all(pa.status == ApprovalStatus.aprobado for pa in previos):
                continue  # Todavía no le toca

            # 🔥 NUEVA VALIDACIÓN: Verificar requisitos de aprobadores anteriores
            validation_result = validate_approver_requirements_with_approval_line(
                response.id, user_id, db
            )
            
            # Si no puede aprobar por requisitos bloqueantes, continuar con la siguiente respuesta
            # O incluir la respuesta pero marcada como bloqueada (según prefieras)
            if not validation_result["can_approve"]:
                # OPCIÓN 1: Saltar esta respuesta completamente
                continue
                
                # OPCIÓN 2: Incluir pero marcada como bloqueada (descomenta lo siguiente)
                # response_blocked = True
                # blocking_reasons = validation_result["blocking_requirements"]

            # Obtener el estado de requisitos específicos para esta respuesta
            response_requirements_status = (
                db.query(ResponseApprovalRequirement)
                .options(
                    joinedload(ResponseApprovalRequirement.approval_requirement)
                    .joinedload(ApprovalRequirement.required_form),
                    joinedload(ResponseApprovalRequirement.fulfilling_response)
                )
                .filter(ResponseApprovalRequirement.response_id == response.id)
                .all()
            )

            # Obtener historial de respuestas para esta response
            histories = db.query(AnswerHistory).filter(AnswerHistory.response_id == response.id).all()
            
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

            # Mostrar estado de cada aprobador de esta respuesta
            # (reutilizamos la lista ya ordenada y precargada).
            response_approvals_all = all_ra_sorted

            # Obtener respuestas actuales (excluyendo las que son previous_answer_ids).
            # Se lee la respuesta COMPLETA: la del diligenciador más las de sus
            # aprobadores, que son responses propias colgadas de esta. Cada dato
            # llega con su autor (answered_by_user_id).
            answers = db.query(Answer, Question).join(Question, Answer.question_id == Question.id).filter(
                Answer.response_id.in_(response_scope.response_tree_ids(db, response.id)),
                ~Answer.id.in_(previous_answer_ids) if previous_answer_ids else True
            ).all()

            # Nombre de los posibles autores distintos al diligenciador: solo
            # los aprobadores escriben answers con answered_by_user_id.
            approver_names = {ra.user_id: ra.user.name for ra in all_ra_sorted if ra.user}

            answers_data = []
            for a, q in answers:
                answer_data = {
                    "question_id": q.id,
                    "question_text": q.question_text,
                    "question_type": q.question_type,
                    "answer_text": a.answer_text,
                    "file_path": a.file_path,
                    "answer_id": a.id,
                    "has_history": a.id in history_map,
                    # Ubicación en el diseño y en el repetidor. El renderer ya
                    # sabía leerlos; antes no se enviaban y caía al fallback
                    # posicional. Son necesarios para filtrar filas por aprobador.
                    "form_design_element_id": a.form_design_element_id,
                    "repeated_id": a.repeated_id,
                    "repeater_row_index": a.repeater_row_index,
                    "parent_repeated_id": a.parent_repeated_id,
                    # Autoría: NULL = lo escribió quien diligenció el formato.
                    "answered_by_user_id": a.answered_by_user_id,
                    "answered_by_name": approver_names.get(a.answered_by_user_id),
                    # Cuándo lo escribió el aprobador (NULL en lo del diligenciador,
                    # que se fecha por Response.submitted_at).
                    "answered_at": a.answered_at.isoformat() if a.answered_at else None,
                }

                # Agregar información del historial si existe
                if a.id in history_map:
                    history = history_map[a.id]
                    previous_answer = historical_answers.get(history.previous_answer_id) if history.previous_answer_id else None
                    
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

            # Si a este usuario lo eligieron en un campo, su configuración no es
            # la del formato —no tiene una— sino la del participante dinámico,
            # la que se ve en "Editar formato" como "Recibidor aleatorio".
            if getattr(response_approval, "dynamic_source_element_id", None):
                fa_config = field_access.load_dynamic_field_access(db, form.id).get(
                    response_approval.dynamic_source_element_id
                )
                fa_design = fa_design_formato if fa_config else None
            else:
                fa_config = fa_config_formato
                fa_design = fa_design_formato if fa_config else None

            # Recorte por aprobador: fuera los campos que no debe ver y fuera
            # las filas del repetidor que no pasan su filtro. Se hace aquí, en
            # el servidor, no en el cliente.
            condition_visibility = {}
            if fa_config and fa_design is not None:
                visible_answers = field_access.filter_answers_for_approver(
                    answers_data, fa_config, fa_design
                )
                # Los campos condicionales se evalúan contra la pregunta que los
                # condiciona; si a este aprobador se le ocultó ESA pregunta, el
                # cliente ya no puede resolverlo y los borraría de la vista. El
                # veredicto se calcula aquí, con las respuestas completas, y se
                # manda resuelto (el valor oculto no sale del servidor).
                condition_visibility = field_access.condition_visibility_for_approver(
                    form.form_design, fa_design, answers_data, visible_answers, fa_config
                )
                answers_data = visible_answers

            all_approvals = [{
                "user_id": ra.user_id,
                "sequence_number": ra.sequence_number,
                "is_mandatory": ra.is_mandatory,
                "status": ra.status.value,
                "reconsideration_requested": ra.reconsideration_requested,
                "reviewed_at": ra.reviewed_at.isoformat() if ra.reviewed_at else None,
                "message": ra.message,
                # Método de firma heredado al enviar la respuesta.
                # Default 'button' para retrocompat con ResponseApproval antiguas.
                "firm_mode": getattr(ra, "firm_mode", "button") or "button",
                # Aprobador o recibidor, para poder etiquetar a cada quien.
                "participant_role": getattr(ra, "participant_role", None) or "approver",
                # Evidencia: id de la Answer regisfacial usada al firmar
                # (NULL si aún no firmó o si firmó solo con botón).
                "firm_answer_id": getattr(ra, "firm_answer_id", None),
                # Pregunta regisfacial fuente configurada por el admin.
                "firm_source_question_id": getattr(ra, "firm_source_question_id", None),
                "user": {
                    "name": ra.user.name,
                    "email": ra.user.email,
                    "num_document": ra.user.num_document
                }
            } for ra in response_approvals_all]

            user_response = response.user

            # Construir información de requisitos de aprobación con estado de diligenciamiento
            requirements_data = []
            
            # Crear un mapeo de approval_requirement_id -> ResponseApprovalRequirement para búsqueda rápida
            requirement_status_map = {
                req_status.approval_requirement_id: req_status 
                for req_status in response_requirements_status
            }
            
            for req in approval_requirements:
                # Obtener el estado específico de este requisito para esta respuesta
                req_status = requirement_status_map.get(req.id)
                
                requirement_info = {
                    "requirement_id": req.id,
                    "required_form": {
                        "form_id": req.required_form_id,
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
                    # Estado de diligenciamiento del requisito
                    "fulfillment_status": {
                        "is_fulfilled": req_status.is_fulfilled if req_status else False,
                        "fulfilling_response_id": req_status.fulfilling_response_id if req_status else None,
                        "fulfilling_response_submitted_at": req_status.fulfilling_response.submitted_at.isoformat() if req_status and req_status.fulfilling_response else None,
                        "updated_at": req_status.updated_at.isoformat() if req_status else None,
                        "needs_completion": not (req_status and req_status.is_fulfilled),
                        "completion_status": "completed" if req_status and req_status.is_fulfilled else "pending"
                    }
                }
                requirements_data.append(requirement_info)

            # Calcular estadísticas de requisitos
            total_requirements = len(requirements_data)
            fulfilled_requirements = sum(1 for req in requirements_data if req["fulfillment_status"]["is_fulfilled"])
            pending_requirements = total_requirements - fulfilled_requirements
            all_requirements_fulfilled = fulfilled_requirements == total_requirements if total_requirements > 0 else True

            # Construir la respuesta final con información de validación
            response_data = {
                "deadline_days": form_approval.deadline_days,
                "form_id": form.id,
                "form_title": form.title,
                "form_description": form.description,
                "submitted_by": {
                    "user_id": user_response.id,
                    "name": user_response.name,
                    "email": user_response.email,
                    "num_document": user_response.num_document
                },
                "response_id": response.id,
                "submitted_at": response.submitted_at.isoformat(),
                "answers": answers_data,
                # Condiciones ya resueltas por el servidor (solo las que este
                # aprobador no puede evaluar con lo que se le envía). Vacío =
                # las evalúa el cliente como siempre.
                "condition_visibility": condition_visibility,
                "your_approval_status": {
                    "status": response_approval.status.value,
                    "reviewed_at": response_approval.reviewed_at.isoformat() if response_approval.reviewed_at else None,
                    "message": response_approval.message,
                    "sequence_number": response_approval.sequence_number
                },
                # Qué papel cumplo YO en esta respuesta: 'approver' (aprobar o
                # rechazar) o 'receiver' (recibir lo que otro aprobó). El cliente
                # usa esto para mandar cada pendiente a su sección.
                "my_participant_role": (
                    getattr(response_approval, "participant_role", None) or "approver"
                ),
                "all_approvers": all_approvals,
                "response_history": {
                    "has_modifications": len(histories) > 0,
                    "total_changes": len(histories),
                    "modified_answers_count": len([a for a in answers_data if a["has_history"]])
                },
                "approval_requirements": {
                    "has_requirements": len(requirements_data) > 0,
                    "total_requirements": total_requirements,
                    "fulfilled_requirements": fulfilled_requirements,
                    "pending_requirements": pending_requirements,
                    "all_requirements_fulfilled": all_requirements_fulfilled,
                    "completion_percentage": round((fulfilled_requirements / total_requirements) * 100, 2) if total_requirements > 0 else 100,
                    "requirements": requirements_data
                },
                # 🔥 NUEVA SECCIÓN: Información de validación de requisitos anteriores
                "previous_approvers_validation": {
                    "can_approve": validation_result["can_approve"],
                    "has_blocking_requirements": len(validation_result["blocking_requirements"]) > 0,
                    "blocking_requirements": validation_result["blocking_requirements"],
                    "validation_details": validation_result["validation_details"]
                }
            }

            # Si quisieras incluir respuestas bloqueadas (OPCIÓN 2), descomenta:
            # if 'response_blocked' in locals() and response_blocked:
            #     response_data["approval_blocked"] = True
            #     response_data["blocking_reasons"] = blocking_reasons

            results.append(response_data)

    return results


# También necesitarás incluir las funciones de validación en el mismo archivo:

def validate_approver_requirements_with_approval_line(response_id: int, approver_user_id: int, db: Session):
    """
    Valida si un aprobador puede aprobar una respuesta verificando que TODOS los aprobadores
    anteriores en la secuencia hayan cumplido sus requisitos de aprobación.
 
    ✅ NUEVO: Si el formato está configurado en modo 'parallel', se omite la validación
    de secuencia — cualquier aprobador puede aprobar en cualquier momento.
    """
    # ═══════════════════════════════════════════════════════════════════════
    # ✅ NUEVO: Modo paralelo — bypass de la validación de secuencia
    # ───────────────────────────────────────────────────────────────────────
    # En modo 'parallel' todos los aprobadores trabajan en paralelo, así que
    # no se requiere verificar que los anteriores hayan aprobado primero.
    # ═══════════════════════════════════════════════════════════════════════
    response = db.query(Response).filter(Response.id == response_id).first()
    if response and response.form and getattr(response.form, "approval_mode", "sequential") == "parallel":
        # Igual validamos que el usuario SÍ sea aprobador de esta respuesta
        is_approver = db.query(ResponseApproval).filter(
            ResponseApproval.response_id == response_id,
            ResponseApproval.user_id == approver_user_id
        ).first()
        if not is_approver:
            return {
                "can_approve": False,
                "blocking_requirements": [{"reason": "Usuario no es aprobador de esta respuesta"}],
                "validation_details": []
            }
        return {
            "can_approve": True,
            "blocking_requirements": [],
            "validation_details": [],
            "approval_mode": "parallel"
        }
    # ═══════════════════════════════════════════════════════════════════════
    # FIN del nuevo bloque — debajo sigue la lógica original SIN cambios
    # ═══════════════════════════════════════════════════════════════════════
 
    # Obtener la secuencia del aprobador actual
    current_approver = (
        db.query(ResponseApproval)
        .filter(
            ResponseApproval.response_id == response_id,
            ResponseApproval.user_id == approver_user_id
        )
        .first()
    )
 
    if not current_approver:
        return {
            "can_approve": False,
            "blocking_requirements": [{"reason": "Usuario no es aprobador de esta respuesta"}],
            "validation_details": []
        }
 
    current_sequence = current_approver.sequence_number
 
    # Obtener todos los aprobadores anteriores (secuencia menor)
    previous_approvers = (
        db.query(ResponseApproval)
        .options(joinedload(ResponseApproval.user))
        .filter(
            ResponseApproval.response_id == response_id,
            ResponseApproval.sequence_number < current_sequence
        )
        .all()
    )
 
    if not previous_approvers:
        return {
            "can_approve": True,
            "blocking_requirements": [],
            "validation_details": []
        }
 
    blocking_requirements = []
    validation_details = []
    
    # Verificar requisitos de cada aprobador anterior
    for prev_approver in previous_approvers:
        prev_approver_requirements = (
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
                ApprovalRequirement.approver_id == prev_approver.user_id
            )
            .all()
        )
        
        approver_detail = {
            "approver_user_id": prev_approver.user_id,
            "approver_name": prev_approver.user.name,
            "sequence_number": prev_approver.sequence_number,
            "has_requirements": len(prev_approver_requirements) > 0,
            "requirements_status": []
        }
        
        if not prev_approver_requirements:
            approver_detail["overall_status"] = "no_requirements_ok"
            validation_details.append(approver_detail)
            continue
        
        approver_has_blocking_requirements = False
        
        for req_status in prev_approver_requirements:
            requirement = req_status.approval_requirement
            required_form = requirement.required_form
            
            req_detail = {
                "requirement_id": requirement.id,
                "required_form_id": required_form.id,
                "required_form_title": required_form.title,
                "is_fulfilled": req_status.is_fulfilled,
                "linea_aprobacion": requirement.linea_aprobacion,
                "fulfilling_response_id": req_status.fulfilling_response_id,
                "status": None,
                "approval_line_validation": None
            }
            
            if not req_status.is_fulfilled:
                blocking_requirements.append({
                    "type": "unfulfilled_requirement",
                    "blocking_approver": {
                        "user_id": prev_approver.user_id,
                        "name": prev_approver.user.name,
                        "sequence": prev_approver.sequence_number
                    },
                    "requirement_id": requirement.id,
                    "required_form_title": required_form.title,
                    "reason": f"El aprobador {prev_approver.user.name} no ha diligenciado el formulario requerido '{required_form.title}'"
                })
                req_detail["status"] = "not_fulfilled"
                approver_has_blocking_requirements = True
            
            elif requirement.linea_aprobacion and req_status.fulfilling_response_id:
                approval_line_result = validate_approval_line_completion(req_status.fulfilling_response_id, db)
                req_detail["approval_line_validation"] = approval_line_result
                
                if not approval_line_result["all_approved"]:
                    blocking_requirements.append({
                        "type": "pending_approval_line",
                        "blocking_approver": {
                            "user_id": prev_approver.user_id,
                            "name": prev_approver.user.name,
                            "sequence": prev_approver.sequence_number
                        },
                        "requirement_id": requirement.id,
                        "required_form_title": required_form.title,
                        "fulfilling_response_id": req_status.fulfilling_response_id,
                        "reason": f"El formulario requerido '{required_form.title}' del aprobador {prev_approver.user.name} no ha completado su línea de aprobación",
                        "pending_approvers": approval_line_result["pending_approvers"]
                    })
                    req_detail["status"] = "approval_line_pending"
                    approver_has_blocking_requirements = True
                else:
                    req_detail["status"] = "fully_approved"
            else:
                req_detail["status"] = "fulfilled_no_approval_line"
            
            approver_detail["requirements_status"].append(req_detail)
        
        approver_detail["overall_status"] = "has_blocking_requirements" if approver_has_blocking_requirements else "all_requirements_fulfilled"
        validation_details.append(approver_detail)
    
    return {
        "can_approve": len(blocking_requirements) == 0,
        "blocking_requirements": blocking_requirements,
        "validation_details": validation_details
    }


def validate_approval_line_completion(response_id: int, db: Session):
    """Verifica si todos los aprobadores obligatorios de una respuesta ya aprobaron."""
    response_approvals = (
        db.query(ResponseApproval)
        .options(joinedload(ResponseApproval.user))
        .filter(ResponseApproval.response_id == response_id)
        .order_by(ResponseApproval.sequence_number)
        .all()
    )
    
    if not response_approvals:
        return {
            "all_approved": True,
            "total_approvers": 0,
            "approved_count": 0,
            "pending_approvers": [],
            "approval_status": []
        }
    
    approved_count = 0
    pending_approvers = []
    approval_status = []
    
    for approval in response_approvals:
        status_info = {
            "user_id": approval.user_id,
            "user_name": approval.user.name,
            "sequence_number": approval.sequence_number,
            "status": approval.status.value,
            "is_mandatory": approval.is_mandatory,
            "reviewed_at": approval.reviewed_at.isoformat() if approval.reviewed_at else None
        }
        
        if approval.status == ApprovalStatus.aprobado:
            approved_count += 1
        elif approval.is_mandatory:
            pending_approvers.append(status_info)
        
        approval_status.append(status_info)
    
    return {
        "all_approved": len(pending_approvers) == 0,
        "total_approvers": len(response_approvals),
        "approved_count": approved_count,
        "pending_approvers": pending_approvers,
        "approval_status": approval_status
    }

def get_bogota_time() -> datetime:
    """Retorna la hora actual con la zona horaria de Bogotá."""
    return datetime.now(pytz.timezone("America/Bogota"))

def localize_to_bogota(dt: datetime) -> datetime:
    """
    Asegura que el datetime proporcionado tenga la zona horaria de Bogotá.
    Si 'dt' es naive (sin tzinfo), se asume que está en UTC y se convierte.
    Si ya tiene tzinfo, se convierte a Bogotá.
    """
    bogota_tz = pytz.timezone("America/Bogota")
    if dt is None:
        dt = datetime.utcnow()
    if dt.tzinfo is None:
        # Asumir que el datetime naive está en UTC
        dt = dt.replace(tzinfo=pytz.utc)
    return dt.astimezone(bogota_tz)

def get_next_mandatory_approver(response_id: int, db: Session):
    # Obtener la respuesta
    response = db.query(Response).filter(Response.id == response_id).first()
    if not response:
        raise HTTPException(status_code=404, detail="Respuesta no encontrada")
 
    # Obtener el formulario y el usuario que respondió
    form = response.form
    usuario_respondio = response.user
 
    # ✅ NUEVO: detectar modo de aprobación
    approval_mode = getattr(form, "approval_mode", "sequential")
 
    # Obtener la plantilla de aprobadores activa.
    #
    # Solo APROBADORES: a los recibidores se les avisa en el bloque de más abajo,
    # que sabe a qué espera cada uno y les pone su propio asunto. Colados aquí,
    # un recibidor recibía el correo de "Pendiente aprobación" y, en el modo
    # secuencial, el `break` del primer obligatorio se comía a los que venían
    # detrás.
    form_approval_template = [
        fa for fa in (
            db.query(FormApproval)
            .filter(FormApproval.form_id == form.id, FormApproval.is_active == True)
            .order_by(FormApproval.sequence_number)
            .all()
        )
        if (getattr(fa, "participant_role", None) or "approver") == "approver"
    ]

    # Obtener aprobaciones realizadas
    response_approvals = (
        db.query(ResponseApproval)
        .filter(ResponseApproval.response_id == response_id)
        .order_by(ResponseApproval.sequence_number)
        .all()
    )
 
    # ═══════════════════════════════════════════════════════════════════════
    # ✅ Inicializar variables usadas por el return final
    # Así ambos branches (sequential/parallel) las tienen definidas.
    # ═══════════════════════════════════════════════════════════════════════
    ultima_aprobacion = next(
        (ra for ra in reversed(response_approvals) if ra.status == ApprovalStatus.aprobado),
        None
    )
    siguientes_aprobadores = []
    encontrado_obligatorio = False
 
    if approval_mode == "parallel":
        # ═══════════════════════════════════════════════════════════════════
        # ✅ MODO PARALELO
        # Todos los aprobadores que aún no aprobaron son "siguientes",
        # sin importar el sequence_number. El orden de notificación no
        # bloquea a nadie — cualquiera puede aprobar.
        # ═══════════════════════════════════════════════════════════════════
        aprobadores_que_ya_aprobaron = {
            ra.user_id for ra in response_approvals
            if ra.status == ApprovalStatus.aprobado
        }
        for fa in form_approval_template:
            if fa.user_id not in aprobadores_que_ya_aprobaron:
                siguientes_aprobadores.append({
                    "nombre": fa.user.name,
                    "email": fa.user.email,
                    "telefono": fa.user.telephone,
                    "secuencia": fa.sequence_number,
                    "es_obligatorio": fa.is_mandatory
                })
                # En paralelo, si hay al menos uno obligatorio en la lista,
                # marcamos la flag (no hacemos break — notificamos a todos).
                if fa.is_mandatory:
                    encontrado_obligatorio = True
    else:
        # ═══════════════════════════════════════════════════════════════════
        # MODO SECUENCIAL (original) — sin cambios
        # ═══════════════════════════════════════════════════════════════════
        for fa in form_approval_template:
            if not ultima_aprobacion or fa.sequence_number > ultima_aprobacion.sequence_number:
                siguientes_aprobadores.append({
                    "nombre": fa.user.name,
                    "email": fa.user.email,
                    "telefono": fa.user.telephone,
                    "secuencia": fa.sequence_number,
                    "es_obligatorio": fa.is_mandatory
                })
                if not encontrado_obligatorio and fa.is_mandatory:
                    encontrado_obligatorio = True
                    break
 
    # ═══════════════════════════════════════════════════════════════════════
    # Recibidores a los que ya les toca.
    #
    # Van aparte del recorrido de arriba: un recibidor no hace fila con los
    # demás, espera solo a SUS aprobadores (`receives_from_user_ids`). Dos
    # recibidores del mismo aprobador se enteran a la vez —el `break` del modo
    # secuencial se comía al segundo—. Se avisa una sola vez por persona.
    # ═══════════════════════════════════════════════════════════════════════
    ya_aprobaron = {
        ra.user_id for ra in response_approvals if ra.status == ApprovalStatus.aprobado
    }
    ya_en_lista = {s["email"] for s in siguientes_aprobadores}

    # Los aprobadores obligatorios de la cadena: a ellos espera el recibidor
    # suelto que no recibe al enviarse.
    obligatorios_pendientes = [
        ra for ra in response_approvals
        if (getattr(ra, "participant_role", None) or "approver") == "approver"
        and ra.is_mandatory
        and ra.status != ApprovalStatus.aprobado
    ]

    # ═══════════════════════════════════════════════════════════════════════
    # Aprobadores DINÁMICOS: los que alguien eligió en un campo selector.
    #
    # También van aparte, y por la misma razón que los recibidores: el recorrido
    # de arriba va sobre la PLANTILLA del formato (FormApproval), y estos no
    # están ahí —nacen como ResponseApproval al diligenciar—. Sin este bloque se
    # crean bien y se les ve en su bandeja, pero no les llega el correo.
    # ═══════════════════════════════════════════════════════════════════════
    for ra in response_approvals:
        if (getattr(ra, "participant_role", None) or "approver") != "approver":
            continue
        if not getattr(ra, "dynamic_source_element_id", None):
            continue  # fijo: ya lo cubre el recorrido de la plantilla
        if ra.status != ApprovalStatus.pendiente or not ra.user:
            continue
        if approval_mode != "parallel":
            # En secuencial le toca cuando ya no queda ningún obligatorio
            # pendiente por delante suyo.
            anteriores_pendientes = [
                x for x in response_approvals
                if (getattr(x, "participant_role", None) or "approver") == "approver"
                and x.is_mandatory
                and x.sequence_number < ra.sequence_number
                and x.status != ApprovalStatus.aprobado
            ]
            if anteriores_pendientes:
                continue
        if ra.user.email in ya_en_lista:
            continue
        siguientes_aprobadores.append({
            "nombre": ra.user.name,
            "email": ra.user.email,
            "telefono": ra.user.telephone,
            "secuencia": ra.sequence_number,
            "es_obligatorio": ra.is_mandatory,
            "es_recibidor": False,
        })
        ya_en_lista.add(ra.user.email)

    for ra in response_approvals:
        if (getattr(ra, "participant_role", None) or "approver") != "receiver":
            continue
        if ra.status != ApprovalStatus.pendiente or not ra.user:
            continue
        recibe_de = getattr(ra, "receives_from_user_ids", None) or []
        if recibe_de:
            if not all(uid in ya_aprobaron for uid in recibe_de):
                continue  # todavía falta que alguno de sus aprobadores apruebe
        else:
            # Recibidor SUELTO: cuelga del diligenciador. Le toca al enviarse la
            # respuesta, o cuando ya no quede ningún aprobador obligatorio
            # pendiente —que en un formato sin aprobadores es lo mismo—.
            espera = getattr(ra, "receive_timing", None) or "after_approvals"
            if espera != "on_submit" and obligatorios_pendientes:
                continue
        if ra.user.email in ya_en_lista:
            continue
        siguientes_aprobadores.append({
            "nombre": ra.user.name,
            "email": ra.user.email,
            "telefono": ra.user.telephone,
            "secuencia": ra.sequence_number,
            "es_obligatorio": ra.is_mandatory,
            "es_recibidor": True,
        })
        ya_en_lista.add(ra.user.email)

    # ═══════════════════════════════════════════════════════════════════════
    # Parte final ORIGINAL — sin cambios. Ahora funciona en ambos modos
    # porque ultima_aprobacion / encontrado_obligatorio ya están definidas.
    # ═══════════════════════════════════════════════════════════════════════

    # Agregar todos los aprobadores del formato
    todos_los_aprobadores = []
 
    for fa in response_approvals:
        todos_los_aprobadores.append({
            "nombre": fa.user.name,
            "email": fa.user.email,
            "telefono": fa.user.telephone,
            "secuencia": fa.sequence_number,
            "es_obligatorio": fa.is_mandatory,
            "status": fa.status,
            "mensaje": fa.message,
            "reviewed_at": fa.reviewed_at,
            # Aprobador o recibidor. Sin esto los correos pintaban la cadena
            # entera bajo el rotulo de "aprobadores" y no habia forma de saber
            # quien solo recibia.
            "papel": (getattr(fa, "participant_role", None) or "approver"),
            "papel_texto": (
                "Recibidor"
                if (getattr(fa, "participant_role", None) or "approver") == "receiver"
                else "Aprobador"
            ),
        })
 
    return {
        "formato": {
            "id": form.id,
            "titulo": form.title,
            "descripcion": form.description,
            "tipo_formato": form.format_type.name if form.format_type else None,
            "creado_por": {
                "id": form.user.id,
                "nombre": form.user.name,
                "email": form.user.email
            },
 
        },
        "usuario_respondio": {
            "id": usuario_respondio.id,
            "nombre": usuario_respondio.name,
            "email": usuario_respondio.email,
            "telefono": usuario_respondio.telephone,
            "num_documento": usuario_respondio.num_document
        },
        "ultima_aprobacion": {
            "nombre": ultima_aprobacion.user.name,
            "email": ultima_aprobacion.user.email,
            "secuencia": ultima_aprobacion.sequence_number,
            "fecha_revision": ultima_aprobacion.reviewed_at,
            "mensaje": ultima_aprobacion.message
        } if ultima_aprobacion else None,
        "siguientes_aprobadores": siguientes_aprobadores,
        "obligatorio_encontrado": encontrado_obligatorio,
        "todos_los_aprobadores": todos_los_aprobadores,
        # ✅ NUEVO: informar el modo de aprobación en la respuesta
        "approval_mode": approval_mode,
    }
 
def build_email_html_approvers(aprobacion_info: dict, es_recibidor: bool = False) -> str:
    """Cuerpo del correo del pendiente.

    `es_recibidor`: al que solo RECIBE no se le habla de aprobar. Se le dice que
    le entregaron el formato y que confirme la recepción. El resto del correo
    (quién lo diligenció, la tabla de la cadena) es igual para los dos.
    """
    nombre_formato = aprobacion_info["formato"]["titulo"]
    usuario_respondio = aprobacion_info["usuario_respondio"]
    ultima_aprobacion = aprobacion_info.get("ultima_aprobacion")
    todos_aprobadores = aprobacion_info.get("todos_los_aprobadores", [])

    ult_aprobador_html = ""
    if ultima_aprobacion:
        ult_aprobador_html = f"""
        <tr>
            <td colspan="2" style="padding: 15px; background-color: #f0f4f8; border-top: 1px solid #dce3ea;">
                <p style="margin: 0 0 5px;"><strong>Último aprobador:</strong> {ultima_aprobacion['nombre']} ({ultima_aprobacion['email']})</p>
                <p style="margin: 0 0 5px;"><strong>Fecha de revisión:</strong> {ultima_aprobacion['fecha_revision'].strftime('%Y-%m-%d %H:%M') if ultima_aprobacion['fecha_revision'] else 'No disponible'}</p>
                <p style="margin: 0;"><strong>Mensaje:</strong> {ultima_aprobacion['mensaje'] or 'Sin comentarios'}</p>
            </td>
        </tr>
        """

    # Tabla original
    aprobadores_html = ""
    for aprobador in sorted(todos_aprobadores, key=lambda x: x["secuencia"]):
        aprobadores_html += f"""
        <tr>
            <td style="padding: 10px; border: 1px solid #dce3ea;">{aprobador['secuencia']}</td>
            <td style="padding: 10px; border: 1px solid #dce3ea;">{aprobador['nombre']}</td>
            <td style="padding: 10px; border: 1px solid #dce3ea;">{aprobador['email']}</td>
            <td style="padding: 10px; border: 1px solid #dce3ea;">{"Obligatorio" if aprobador['es_obligatorio'] else "Opcional"}</td>
        </tr>
        """

    # Nueva tabla más detallada
    tabla_detallada_html = ""
    for aprobador in sorted(todos_aprobadores, key=lambda x: x["secuencia"]):
        aprobado = "Sí" if aprobador["es_obligatorio"] else "No"
        status = aprobador.get("status", "pendiente")
        estado = status.value.capitalize() if hasattr(status, "value") else str(status).capitalize()
        fecha_revision = aprobador["reviewed_at"]


        papel_texto = aprobador.get("papel_texto") or (
            "Recibidor" if aprobador.get("papel") == "receiver" else "Aprobador"
        )
        tabla_detallada_html += f"""
        <tr>
            <td style="padding: 8px; border: 1px solid #dce3ea; text-align: center;">{aprobador['secuencia']}</td>
            <td style="padding: 8px; border: 1px solid #dce3ea;">{aprobador['nombre']}</td>
            <td style="padding: 8px; border: 1px solid #dce3ea;">{aprobador['email']}</td>
            <td style="padding: 8px; border: 1px solid #dce3ea;">{aprobador.get('telefono', 'No disponible')}</td>
            <td style="padding: 8px; border: 1px solid #dce3ea; text-align: center;">{papel_texto}</td>
            <td style="padding: 8px; border: 1px solid #dce3ea; text-align: center;">{aprobado}</td>
            <td style="padding: 8px; border: 1px solid #dce3ea; text-align: center;">{estado}</td>

        </tr>
        """

    # Con las dos clases en la cadena no se puede titular "aprobadores": se
    # dice "participantes", igual que en la interfaz.
    papeles = {a.get("papel") or "approver" for a in todos_aprobadores}
    cadena_mixta = "receiver" in papeles and "approver" in papeles

    # A cada quien lo suyo: el recibidor no aprueba, confirma que le llegó.
    if es_recibidor:
        titulo_correo = "Formato recibido - Notificación"
        intro_correo = (
            "Le han entregado el siguiente formato para que confirme su "
            "<strong>recepción</strong>:"
        )
        titulo_tabla = "Participantes del formato:"
        texto_boton = "Ingresar a Formatos por recibir"
    else:
        titulo_correo = "Proceso de Aprobación - Notificación"
        intro_correo = (
            "Usted ha sido designado como el próximo <strong>aprobador</strong> "
            "en el proceso de revisión del siguiente formato:"
        )
        titulo_tabla = (
            "Participantes del formato:"
            if cadena_mixta
            else "Detalles del proceso de aprobación:"
        )
        texto_boton = "Ingresar al Portal de Aprobaciones"

    html = f"""
    <html>
    <body style="font-family: 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif; background-color: #f7f9fc; padding: 30px; color: #2c3e50;">
        <table width="100%" style="max-width: 800px; margin: auto; background-color: #ffffff; border: 1px solid #dce3ea; border-radius: 8px; box-shadow: 0 2px 8px rgba(0,0,0,0.05);">
            <tr>
                <td style="background-color: #002f6c; color: #ffffff; padding: 25px; text-align: center; border-radius: 8px 8px 0 0;">
                    <h2 style="margin: 0;">{titulo_correo}</h2>
                </td>
            </tr>
            <tr>
                <td style="padding: 25px;">
                    <p style="font-size: 16px; line-height: 1.6;">Estimado/a,</p>

                    <p style="font-size: 16px; line-height: 1.6;">
                        {intro_correo}
                    </p>

                    <p style="font-size: 18px; font-weight: bold; color: #002f6c; margin-top: 10px;">{nombre_formato}</p>

                    <p style="font-size: 15px; margin-top: 20px;"><strong>Formulario completado por:</strong> {usuario_respondio['nombre']} ({usuario_respondio['email']})</p>
                </td>
            </tr>

            {ult_aprobador_html}

            <tr>
                <td style="padding: 25px;">

                    <p style="font-size: 16px;"><strong>{titulo_tabla}</strong></p>
                    <table width="100%" style="border-collapse: collapse; font-size: 14px; margin-top: 10px;">
                        <thead>
                            <tr style="background-color: #eef2f7;">
                                <th style="padding: 10px; border: 1px solid #dce3ea;">Secuencia</th>
                                <th style="padding: 10px; border: 1px solid #dce3ea;">Nombre</th>
                                <th style="padding: 10px; border: 1px solid #dce3ea;">Correo</th>
                                <th style="padding: 10px; border: 1px solid #dce3ea;">Teléfono</th>
                                <th style="padding: 10px; border: 1px solid #dce3ea;">Papel</th>
                                <th style="padding: 10px; border: 1px solid #dce3ea;">¿Obligatorio?</th>
                                <th style="padding: 10px; border: 1px solid #dce3ea;">Estado</th>
                                
                            </tr>
                        </thead>
                        <tbody>
                            {tabla_detallada_html}
                        </tbody>
                    </table>

                    <div style="text-align: center; margin: 30px 0;">
                        <a href="https://safemetrics-sfi-dev.service.saferut.com/" style="display: inline-block; padding: 14px 28px; background-color: #002f6c; color: white; text-decoration: none; border-radius: 5px; font-size: 15px;">
                            {texto_boton}
                        </a>
                    </div>
                </td>
            </tr>
        </table>
    </body>
    </html>
    """
    return html


def send_mails_to_next_supporters(response_id: int, db: Session):
    aprobacion_info = get_next_mandatory_approver(response_id=response_id, db=db)
    siguientes = aprobacion_info.get("siguientes_aprobadores", [])

    if not siguientes:
 
        return False

    titulo = aprobacion_info['formato']['titulo']
    asunto = f"Pendiente aprobación - {titulo}"

    # El cuerpo cambia según a quién se le manda: al recibidor no se le dice que
    # es el próximo aprobador. Se arma uno por clase y se reutiliza, que en una
    # cadena típica son dos como mucho.
    cuerpos = {}

    enviado_todos = True

    for aprobador in siguientes:
        nombre = aprobador["nombre"]
        email = aprobador["email"]
        obligatorio = "Obligatorio" if aprobador["es_obligatorio"] else "Opcional"
        es_recibidor = bool(aprobador.get("es_recibidor"))

        if es_recibidor not in cuerpos:
            cuerpos[es_recibidor] = build_email_html_approvers(
                aprobacion_info, es_recibidor=es_recibidor
            )

        # Antes esto salía por `send_email_plain_approval_status_vencidos`, que es
        # la función de aprobaciones VENCIDAS y abre siempre con "Se han
        # detectado aprobaciones vencidas...". Nada que ver con un pendiente
        # recién llegado, y menos para un recibidor.
        exito = avisar_pendiente(
            correo=email,
            nombre=nombre,
            titulo_formato=titulo,
            cuerpo_html=cuerpos[es_recibidor],
            # El recibidor no aprueba nada: se le avisa que tiene algo por recibir.
            asunto=(
                f"Pendiente por recibir - {titulo}"
                if es_recibidor
                else asunto
            ),
            es_recibidor=es_recibidor,
        )

        if not exito:
            enviado_todos = False
            logger.error(f"❌ Falló el envío a {email}")

    return enviado_todos

def send_rejection_email_to_all(response_id: int, db: Session):
    aprobacion_info = get_next_mandatory_approver(response_id=response_id, db=db)
    formato = aprobacion_info["formato"]
    usuario = aprobacion_info["usuario_respondio"]
    aprobadores = aprobacion_info["todos_los_aprobadores"]

    # Encuentra quién lo rechazó
    aprobador_rechazo = next((a for a in aprobadores if a["status"] == ApprovalStatus.rechazado), None)

    if not aprobador_rechazo:
        logger.error("❌ No se encontró aprobador que haya rechazado.")
        return False

    # Lista de correos destino
    correos_destino = []

    # Agregar usuario que respondió
    correos_destino.append({
        "nombre": usuario["nombre"],
        "email": usuario["email"]
    })

    # Agregar aprobadores que no son el que rechazó
    for aprobador in aprobadores:
        if aprobador["email"] != aprobador_rechazo["email"]:
            correos_destino.append({
                "nombre": aprobador["nombre"],
                "email": aprobador["email"]
            })

    # Enviar correo a cada uno
    response = db.query(Response).filter(Response.id == response_id).first()
    _form_id = response.form_id if response else None

    for destinatario in correos_destino:
        _sent = send_rejection_email(
            to_email=destinatario["email"],
            to_name=destinatario["nombre"],
            formato=formato,
            usuario_respondio=usuario,
            aprobador_rechazo=aprobador_rechazo,
            todos_los_aprobadores=aprobadores
        )
        # --- Log de auditoría ---
        try:
            from app.models_audit import NotificationSendLog
            db.add(NotificationSendLog(
                form_id=_form_id,
                response_id=response_id,
                event_type="rejection_notice",
                recipient_email=destinatario["email"],
                status="sent" if _sent else "failed",
            ))
            db.commit()
        except Exception:
            db.rollback()

    return True
def get_active_form_actions(form_id: int, db):
    try:
        config = db.query(FormCloseConfig).filter(
            FormCloseConfig.form_id == form_id
        ).first()
        
        if not config:
            return []
        
        custom_subject = getattr(config, 'custom_email_subject', None)
        custom_body    = getattr(config, 'custom_email_body', None)
        subject_code   = getattr(config, 'email_subject_code', None)
        base_meta      = {'custom_email_subject': custom_subject, 'custom_email_body': custom_body, 'email_subject_code': subject_code}
        
        active_actions = []
        
        if config.send_download_link and config.download_link_recipients:
            try:
                recipients = json.loads(config.download_link_recipients) if isinstance(config.download_link_recipients, str) else config.download_link_recipients
                if recipients:
                    active_actions.append(('send_download_link', recipients, dict(base_meta)))
            except Exception as e:
                logger.error(f"Error al parsear download_link_recipients: {str(e)}")
        
        if config.send_pdf_attachment and config.email_recipients:
            try:
                recipients = json.loads(config.email_recipients) if isinstance(config.email_recipients, str) else config.email_recipients
                if recipients:
                    active_actions.append(('send_pdf_attachment', recipients, dict(base_meta)))
            except Exception as e:
                logger.error(f"Error al parsear email_recipients: {str(e)}")
        
        if config.generate_report and config.report_recipients:
            try:
                recipients = json.loads(config.report_recipients) if isinstance(config.report_recipients, str) else config.report_recipients
                if recipients:
                    active_actions.append(('generate_report', recipients, dict(base_meta)))
            except Exception as e:
                logger.error(f"Error al parsear report_recipients: {str(e)}")
        
        if config.send_custom_template and config.custom_template_recipients:
            try:
                recipients = json.loads(config.custom_template_recipients) if isinstance(config.custom_template_recipients, str) else config.custom_template_recipients
                if recipients:
                    active_actions.append((
                        'send_custom_template',
                        recipients,
                        {
                            'custom_template_id': config.custom_template_id,
                            'include_pdf': config.custom_template_include_pdf or False,
                            'custom_email_subject': custom_subject,
                            'custom_email_body': custom_body,
                            'email_subject_code': subject_code,
                        }
                    ))
            except Exception as e:
                logger.error(f"Error al parsear custom_template_recipients: {str(e)}")

        if config.do_nothing:
            active_actions.append(('do_nothing', []))
            
        return active_actions
        
    except Exception as e:
        logger.error(f"Error al obtener acciones activas: {str(e)}")
        return []  
def run_async_in_thread(async_func, db_session_factory, form_id, current_user_id, request):
    """
    Ejecuta una función async en un thread separado con nueva sesión.
    Totalmente independiente, no bloquea nada.
    """
    def wrapper():
        # CREAR NUEVA SESIÓN PARA EL THREAD
        new_db = db_session_factory()
        
        # Crear un nuevo event loop para este thread
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(
                async_func(
                    form_id=form_id,
                    current_user_id=current_user_id,
                    db=new_db,
                    request=request
                )
            )
        except Exception as e:
            logger.error(f"❌ Error en thread: {str(e)}")
        finally:
            new_db.close()
            loop.close()
    
    # Crear thread en background (daemon=True para que no bloquee)
    thread = threading.Thread(target=wrapper, daemon=True)
    thread.start()


async def send_form_action_emails(form_id: int, db, current_user, request):
    """
    Envía correos según las acciones activas configuradas para un formulario.
    Soporta múltiples destinatarios por acción.
    
    ★ FIX v3.1: Busca la respuesta más reciente y la pasa para
      que send_action_notification_email genere adjuntos internamente.
    """
    try:
        form = db.query(Form).filter(Form.id == form_id).first()
        if not form:
            return {"success": False, "error": f"Formulario con ID {form_id} no encontrado", "emails_sent": 0}
        
        active_actions = get_active_form_actions(form_id, db)
        if not active_actions:
            return {"success": True, "message": "No hay acciones configuradas", "emails_sent": 0}
        
        # ══════════════════════════════════════════════════════
        # ★ FIX: Buscar la respuesta más reciente del formulario
        # ══════════════════════════════════════════════════════
        latest_response = (
            db.query(Response)
            .filter(Response.form_id == form_id)
            .order_by(Response.id.desc())
            .first()
        )
        response_id = latest_response.id if latest_response else None
        if response_id:
            logger.info(f"📋 Form {form_id} — Respuesta más reciente: #{response_id}")
        else:
            logger.warning(f"⚠️ Form {form_id} — No se encontraron respuestas")
        
        results = {
            "success": True,
            "emails_sent": 0,
            "failed_emails": 0,
            "actions_processed": []
        }
        
        current_date = datetime.now().strftime("%d/%m/%Y")
        # Procesar cada acción activa con múltiples destinatarios
        for action_tuple in active_actions:
            action      = action_tuple[0]
            recipients  = action_tuple[1]
            action_meta = action_tuple[2] if len(action_tuple) > 2 else {}

            if action == 'do_nothing':
                logger.info(f"Acción 'do_nothing' detectada - no se envía correo")
                results["actions_processed"].append({
                    "action": action,
                    "status": "skipped",
                    "message": "Acción configurada para no hacer nada"
                })
                continue

            for recipient in recipients:
                try:
                    email_sent = await send_action_notification_email(
                        action=action,
                        recipient=recipient,
                        form=form,
                        current_date=current_date,
                        db=db,
                        current_user=current_user,
                        response_id=response_id,
                        action_meta=action_meta,
                        custom_email_subject=action_meta.get('custom_email_subject'),
                        custom_email_body=action_meta.get('custom_email_body'),
                    )

                    if email_sent:
                        results["emails_sent"] += 1
                        results["actions_processed"].append({
                            "action": action,
                            "recipient": recipient,
                            "status": "success"
                        })
                        logger.info(f"✅ Correo enviado a {recipient} — acción '{action}' — response #{response_id}")
                    else:
                        results["failed_emails"] += 1
                        results["actions_processed"].append({
                            "action": action,
                            "recipient": recipient,
                            "status": "failed",
                            "error": "send_action_notification_email retornó False"
                        })
                        logger.error(f"❌ Fallo al enviar correo a {recipient} para acción '{action}'")

                except Exception as e:
                    results["failed_emails"] += 1
                    results["actions_processed"].append({
                        "action": action,
                        "recipient": recipient,
                        "status": "failed",
                        "error": str(e)
                    })
                    logger.error(f"❌ Error al enviar correo a {recipient}: {str(e)}")
        
        return results
        
    except Exception as e:
        logger.error(f"❌ Error al procesar acciones del formulario {form_id}: {str(e)}")
        return {"success": False, "error": str(e), "emails_sent": 0}


async def send_form_action_emails_background(form_id: int, current_user_id: int, db, request):
    """
    Envía correos según las acciones activas configuradas para un formulario.
    Se ejecuta EN BACKGROUND sin bloquear.
    
    ★ FIX v3.1: Busca la respuesta más reciente y la pasa para
      que send_action_notification_email genere adjuntos internamente.
    """
    try:
        from app.models import User, Form, FormCloseConfig
        
        current_user = db.query(User).filter(User.id == current_user_id).first()
        if not current_user:
            logger.error(f"❌ Usuario con ID {current_user_id} no encontrado")
            return
        
        form = db.query(Form).filter(Form.id == form_id).first()
        if not form:
            logger.error(f"❌ Formulario con ID {form_id} no encontrado")
            return
        
        active_actions = get_active_form_actions(form_id, db)
        if not active_actions:
            logger.info(f"No hay acciones activas configuradas para el formulario {form_id}")
            return
        
        # ══════════════════════════════════════════════════════
        # ★ FIX: Buscar la respuesta más reciente del formulario
        # ══════════════════════════════════════════════════════
        latest_response = (
            db.query(Response)
            .filter(Response.form_id == form_id)
            .order_by(Response.id.desc())
            .first()
        )
        response_id = latest_response.id if latest_response else None
        if response_id:
            logger.info(f"📋 Form {form_id} — Respuesta más reciente: #{response_id}")
        else:
            logger.warning(f"⚠️ Form {form_id} — No se encontraron respuestas")
        
        results = {
            "success": True,
            "emails_sent": 0,
            "failed_emails": 0,
            "actions_processed": []
        }
        
        current_date = datetime.now().strftime("%d/%m/%Y")
        
        for action_tuple in active_actions:
            action      = action_tuple[0]
            recipients  = action_tuple[1]
            action_meta = action_tuple[2] if len(action_tuple) > 2 else {}

            if action == 'do_nothing':
                logger.info(f"Acción 'do_nothing' detectada - no se envía correo")
                results["actions_processed"].append({
                    "action": action,
                    "status": "skipped",
                    "message": "Acción configurada para no hacer nada"
                })
                continue

            for recipient in recipients:
                try:
                    email_sent = await send_action_notification_email(
                        action=action,
                        recipient=recipient,
                        form=form,
                        current_date=current_date,
                        db=db,
                        current_user=current_user,
                        response_id=response_id,
                        action_meta=action_meta,
                        custom_email_subject=action_meta.get('custom_email_subject'),
                        custom_email_body=action_meta.get('custom_email_body'),
                    )

                    # --- Log de auditoría (no afecta el envío si falla) ---
                    try:
                        from app.models_audit import NotificationSendLog
                        _evt = {
                            "send_download_link": "close_download_link",
                            "send_pdf_attachment": "close_pdf",
                            "generate_report": "close_report",
                            "send_custom_template": "close_custom_template",
                        }
                        db.add(NotificationSendLog(
                            form_id=form_id,
                            response_id=response_id,
                            event_type=_evt.get(action, action),
                            recipient_email=recipient,
                            status="sent" if email_sent else "failed",
                        ))
                        db.commit()
                    except Exception:
                        db.rollback()
                        logger.debug("No se pudo insertar log de auditoría para close action")

                    if email_sent:
                        results["emails_sent"] += 1
                        results["actions_processed"].append({
                            "action": action,
                            "recipient": recipient,
                            "status": "success"
                        })
                        logger.info(f"✅ Correo enviado a {recipient} — acción '{action}' — response #{response_id}")
                    else:
                        results["failed_emails"] += 1
                        results["actions_processed"].append({
                            "action": action,
                            "recipient": recipient,
                            "status": "failed",
                            "error": "send_action_notification_email retornó False"
                        })
                        logger.error(f"❌ Fallo al enviar correo a {recipient} para acción '{action}'")

                except Exception as e:
                    results["failed_emails"] += 1
                    results["actions_processed"].append({
                        "action": action,
                        "recipient": recipient,
                        "status": "failed",
                        "error": str(e)
                    })
                    logger.error(f"❌ Error al enviar correo a {recipient}: {str(e)}")


        logger.info(f"✅ Proceso completado para formulario {form_id}. Resultado: {results}")
        
    except Exception as e:
        logger.error(f"❌ Error al procesar acciones del formulario {form_id}: {str(e)}")

async def update_response_approval_status(
    response_id: int,
    update_data: UpdateResponseApprovalRequest,
    user_id: int,
    db: Session,
    current_user,
    request
):
    """
    Lógica principal para actualizar el estado de una aprobación de respuesta y realizar
    acciones relacionadas como notificaciones, verificación de flujos y envío de correos.

    Flujo general:
    --------------
    1. Busca el registro de `ResponseApproval` correspondiente.
    2. Actualiza su estado (aprobado o rechazado).
    3. Si es una aprobación, verifica si deben activarse las siguientes aprobaciones.
    4. Si todos los aprobadores (obligatorios y opcionales) han aprobado, finaliza el proceso.
    5. Envía correos a usuarios interesados según su configuración de notificación.
    6. NUEVO: Envía correos de cierre en BACKGROUND si todos aprobaron.

    Parámetros:
    ----------
    response_id : int
        ID de la respuesta a la cual está asociada la aprobación.

    update_data : UpdateResponseApprovalRequest
        Objeto con los nuevos valores para la aprobación.

    user_id : int
        ID del usuario que realiza la aprobación.

    db : Session
        Sesión activa de base de datos.

    current_user : User
        Usuario autenticado que realiza la solicitud.

    request : Request
        Objeto de solicitud, útil para URLs completas o cabeceras.

    Retorna:
    -------
    ResponseApproval
        Objeto actualizado de aprobación de respuesta.

    Lanza:
    ------
    HTTPException 404:
        Si no se encuentra el `ResponseApproval` correspondiente.

    Efectos adicionales:
    --------------------
    - Envía correo al siguiente aprobador (si aplica).
    - Envía correo al creador del formulario si se finaliza el proceso.
    - Envía notificaciones a usuarios registrados según el evento configurado.
    - NUEVO: Inicia envío de correos de cierre en thread separado (background).
    """
    from app.models import ResponseApproval, Response, Form, FormApproval, FormApprovalNotification, ApprovalStatus
    from app.database import SessionLocal
    from fastapi import HTTPException
    from datetime import datetime

    # 0. Resolver primero a los aprobadores que quedaron sin filas que revisar.
    # Se hace también aquí (no solo al enviar) porque hay formatos que crean sus
    # aprobaciones por otras rutas —los cerrados, por ejemplo— y si no, la
    # cadena se quedaría esperando a alguien que no tiene nada que hacer.
    # Es idempotente y no-op si el formato no usa filtros por aprobador.
    field_access.auto_resolve_empty_approvals(db, response_id)

    # 0.b Crear los recibidores que alguien haya elegido en un campo selector.
    # Va ANTES de tocar el estado: el que acaba de llenar el campo es justo el
    # que está cerrando su paso ahora, así que su elección ya está guardada y el
    # nuevo participante tiene que existir antes de decidir a quién le toca.
    # Es idempotente y no-op si el formato no usa recibidores dinámicos.
    field_access.resolve_dynamic_receivers(db, response_id)

    # 0.c Igual para los aprobadores elegidos en un campo selector: quien acaba
    # de cerrar su paso pudo escoger a quien aprueba despues, y ese participante
    # tiene que existir antes de decidir a quien le toca.
    field_access.resolve_dynamic_approvers(db, response_id)

    # 1. Buscar el ResponseApproval correspondiente
    # Filtrar por el usuario que está aprobando: en modo PARALELO todos los
    # aprobadores comparten sequence_number, así que sin este filtro `.first()`
    # devolvía una fila cualquiera (la de menor id) y la aprobación quedaba
    # firmada a nombre de otra persona.
    base_q = db.query(ResponseApproval).filter(
        ResponseApproval.response_id == response_id,
        ResponseApproval.sequence_number == update_data.selectedSequence
    )
    response_approval = base_q.filter(ResponseApproval.user_id == user_id).first()
    if not response_approval:
        # El que actúa no tiene fila propia en este paso. Antes cualquiera
        # tomaba la fila de otro y la firmaba a su nombre (auditoría 20-nov #1).
        # Ahora solo admin/creator pueden actuar por otro, y queda registrado
        # quién lo hizo en acted_by_user_id.
        if getattr(current_user, "user_type", None) not in (UserType.admin, UserType.creator):
            existe_paso = base_q.first() is not None
            raise HTTPException(
                status_code=403 if existe_paso else 404,
                detail=(
                    "No eres aprobador de este paso. Solo la persona asignada puede firmarlo."
                    if existe_paso else "ResponseApproval not found"
                ),
            )
        response_approval = base_q.first()

    if not response_approval:
        raise HTTPException(status_code=404, detail="ResponseApproval not found")

    # ── Turno y formatos requeridos (auditoría 20-nov #3 y #4) ─────────────
    # Antes solo la pantalla escondía el botón; una llamada directa al API
    # aprobaba fuera de orden o sin el formato requerido. Se aplica a aprobar y
    # a rechazar (la pantalla bloquea los dos), con las mismas reglas que el
    # listado de pendientes. Si un admin/creator actúa por otro, se mira el
    # turno y los requisitos de la fila que firma, no los suyos.
    if update_data.status in ("aprobado", "rechazado"):
        _resp = response_approval.response or db.get(Response, response_id)
        _form = _resp.form if _resp else None
        _todas = sorted(
            db.query(ResponseApproval)
            .filter(ResponseApproval.response_id == response_id)
            .all(),
            key=lambda a: a.sequence_number,
        )
        _faltan = [
            ra for ra in participantes_que_espera(
                response_approval, _todas,
                getattr(_form, "approval_mode", "sequential") if _form else "sequential",
            )
            if ra.status != ApprovalStatus.aprobado
        ]
        if _faltan:
            if any(ra.status == ApprovalStatus.rechazado for ra in _faltan):
                detalle = "Un paso anterior fue rechazado; esta respuesta ya no sigue en la cadena."
            else:
                _nombres = ", ".join(
                    dict.fromkeys((ra.user.name if ra.user else f"usuario {ra.user_id}") for ra in _faltan)
                )
                detalle = f"Todavía no es tu turno: falta la firma de {_nombres}."
            raise HTTPException(status_code=409, detail=detalle)

        if _form is not None:
            _pendientes = requisitos_sin_cumplir(db, _form.id, response_id, response_approval.user_id)
            if _pendientes:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        "Antes de aprobar o rechazar hay que enviar el formato requerido: "
                        + ", ".join(_pendientes) + "."
                    ),
                )

    # ── Validación de coherencia firm_mode + firm_answer_id ────────────────
    # Reglas:
    #   - 'button'           + firm_answer_id presente → 400 (no aplica facial)
    #   - 'facial'           + status='aprobado' sin firm_answer_id → 400 (obligatorio)
    #   - 'button_or_facial' → ambos válidos
    # El rechazo NUNCA requiere firma facial (solo mensaje obligatorio).
    firm_mode = getattr(response_approval, "firm_mode", "button") or "button"
    firm_answer_id = getattr(update_data, "firm_answer_id", None)

    # El RECIBIDOR no firma: solo deja constancia de que recibió. La pantalla
    # nunca le abre la cámara, así que exigirle firma facial aquí sería un 400
    # que no puede resolver desde ningún lado.
    if (getattr(response_approval, "participant_role", None) or "approver") == "receiver":
        firm_mode = "button"

    if firm_mode == "button" and firm_answer_id is not None:
        raise HTTPException(
            status_code=400,
            detail=(
                "Este aprobador fue configurado para firmar solo con el botón. "
                "No se acepta firma facial en este caso."
            ),
        )

    if firm_mode == "facial" and update_data.status == "aprobado" and firm_answer_id is None:
        raise HTTPException(
            status_code=400,
            detail=(
                "Este aprobador debe firmar facialmente para aprobar. "
                "Falta firm_answer_id en el payload."
            ),
        )

    if firm_answer_id is not None and update_data.status == "aprobado":
        # Verifica que el Answer existe, es regisfacial, pertenece al usuario
        # que aprueba (no a otra persona) y proviene de la pregunta fuente
        # configurada por el admin (firm_source_question_id) — análogo a cómo
        # un campo `firm` solo acepta firmas registradas en su sourceQuestionId.
        from app.models import Question as _Q, Response as _R, Answer as _A, QuestionType as _QT
        firm_source_qid = getattr(response_approval, "firm_source_question_id", None)
        if firm_source_qid is None:
            # Estado inconsistente: firm_mode != 'button' debería implicar
            # fuente configurada. Bloqueamos para no aceptar evidencia inválida.
            raise HTTPException(
                status_code=409,
                detail=(
                    "Esta aprobación no tiene configurada la pregunta de registro "
                    "facial fuente. Pide al administrador que reconfigure el aprobador."
                ),
            )

        answer_check = (
            db.query(_A.id)
            .join(_Q, _A.question_id == _Q.id)
            .join(_R, _A.response_id == _R.id)
            .filter(_A.id == firm_answer_id)
            .filter(_Q.id == firm_source_qid)
            .filter(_Q.question_type == _QT.regisfacial)
            .filter(_R.user_id == user_id)
            .first()
        )
        if not answer_check:
            raise HTTPException(
                status_code=403,
                detail=(
                    "El registro facial no corresponde al aprobador o no proviene "
                    "de la pregunta de registro configurada para este aprobador."
                ),
            )

        # Persistir como evidencia de no-repudio
        response_approval.firm_answer_id = firm_answer_id
    # ───────────────────────────────────────────────────────────────────────

    response_approval.status = update_data.status
    response_approval.reviewed_at = localize_to_bogota(update_data.reviewed_at or datetime.utcnow())
    response_approval.message = update_data.message
    # Quién firmó de verdad (igual a user_id salvo que un admin/creator actúe por otro).
    response_approval.acted_by_user_id = user_id

    db.commit()
    db.refresh(response_approval)

    # 2. Acciones según el estado
    if update_data.status == "aprobado":
        send_mails_to_next_supporters(response_id, db)
    elif update_data.status == "rechazado":
        send_rejection_email_to_all(response_id, db)
        
    # 3. Obtener información relacionada
    response = db.query(Response).filter(Response.id == response_id).first()
    form = db.query(Form).filter(Form.id == response.form_id).first()

    form_approval_template = (
        db.query(FormApproval)
        .filter(
            FormApproval.form_id == form.id,
            FormApproval.is_active == True
        )
        .order_by(FormApproval.sequence_number)
        .all()
    )

    response_approvals = db.query(ResponseApproval).filter(
        ResponseApproval.response_id == response_id
    ).all()

    detener_proceso = False

    for fa in form_approval_template:
        ra = next((r for r in response_approvals if r.user_id == fa.user_id), None)
        status = ra.status.value if ra else "pendiente"
        logger.info(f"  [{fa.sequence_number}] {fa.user.name} - {status}")

        if ra and ra.status == ApprovalStatus.rechazado and fa.is_mandatory:
            logger.info(f"\n⛔ El aprobador '{fa.user.name}' rechazó y su aprobación es obligatoria. El proceso se detiene.")
            detener_proceso = True
            break

    # 4. Verificar si todos los aprobadores han aprobado
    if not detener_proceso and update_data.status == "aprobado":
        # Verificar si todos los aprobadores obligatorios han aprobado
        todos_aprobadores_completados = all(
            any(ra.user_id == fa.user_id and ra.status == ApprovalStatus.aprobado 
                for ra in response_approvals)
            for fa in form_approval_template if fa.is_mandatory
        )
        
        # Verificar si todos los aprobadores (obligatorios y opcionales) han dado respuesta
        todos_han_respondido = all(
            any(ra.user_id == fa.user_id for ra in response_approvals)
            for fa in form_approval_template
        )
        
        if todos_aprobadores_completados and todos_han_respondido:
            # El proceso está completamente finalizado
            send_final_approval_email_to_original_user(response_id, db)
            
            # 🔥 EJECUTAR EN THREAD SEPARADO - NO ESPERA
            run_async_in_thread(
                send_form_action_emails_background,
                SessionLocal,
                form_id=form.id,
                current_user_id=current_user.id,
                request=request
            )
            logger.info("✅ Correos de cierre iniciados en background (en thread separado)")

    if not detener_proceso:
        faltantes = [fa.user.name for fa in form_approval_template 
                     if not any(ra.user_id == fa.user_id for ra in response_approvals)]
        if faltantes:
            logger.info(f"\n🕓 Aún deben aprobar: {', '.join(faltantes)}")
        else:
            logger.info("\n✅ Todos los aprobadores han completado su revisión.")

    # 5. Notificaciones por correo
    notifications = db.query(FormApprovalNotification).filter(
        FormApprovalNotification.form_id == form.id
    ).all()

    for notification in notifications:
        should_notify = False

        if notification.notify_on == "cada_aprobacion":
            should_notify = True
        elif notification.notify_on == "aprobacion_final":
            todos_aprobaron = all(
                ra.status == ApprovalStatus.aprobado
                for ra in response_approvals
                if any(fa.user_id == ra.user_id for fa in form_approval_template)
            )
            should_notify = todos_aprobaron

        if should_notify:
            user_notify = notification.user
            to_email = user_notify.email
            to_name = user_notify.name

            # ✉️ Cuerpo del correo
            contenido = f"""📄 --- Proceso de Aprobación ---
Formulario: {form.title} (Formato: {form.format_type.value})
Respondido por: {response.user.name} (ID: {response.user.id})
Aprobación por: {response_approval.user.name}
Secuencia: {response_approval.sequence_number}
Estado: {response_approval.status.value}
Fecha de revisión: {response_approval.reviewed_at.isoformat()}
Mensaje: {response_approval.message or '-'}

🧾 Estado de aprobadores:
"""

            for fa in form_approval_template:
                ra = next((r for r in response_approvals if r.user_id == fa.user_id), None)
                status = ra.status.value if ra else "pendiente"
                contenido += f"[{fa.sequence_number}] {fa.user.name} - {status}\n"

            _sent = send_email_plain_approval_status(
                to_email=to_email,
                name_form=form.title,
                to_name=user_notify.name,
                body_text=contenido,
                subject=f"Proceso de aprobación - {form.title}"
            )
            # --- Log de auditoría ---
            try:
                from app.models_audit import NotificationSendLog
                db.add(NotificationSendLog(
                    form_id=form.id,
                    response_id=response_id,
                    event_type="approval_notification",
                    recipient_email=to_email,
                    recipient_user_id=user_notify.id,
                    status="sent" if _sent else "failed",
                ))
                db.commit()
            except Exception:
                db.rollback()

    return response_approval

def send_final_approval_email_to_original_user(response_id: int, db: Session):
    """
    Envía un correo al usuario original notificándole que su respuesta fue completamente aprobada
    """
    try:
        # Obtener información de la respuesta y usuario original
        response = db.query(Response).filter(Response.id == response_id).first()
        if not response:
            logger.error(f"❌ No se encontró la respuesta {response_id}")
            return False
            
        form = db.query(Form).filter(Form.id == response.form_id).first()
        usuario_original = response.user  # Este es quien envió originalmente el formulario
        
        # Obtener todos los aprobadores y su estado
        form_approval_template = (
            db.query(FormApproval)
            .filter(
                FormApproval.form_id == form.id,
                FormApproval.is_active == True
            )
            .order_by(FormApproval.sequence_number)
            .all()
        )
        
        response_approvals = db.query(ResponseApproval).filter(
            ResponseApproval.response_id == response_id
        ).all()
        
        # Construir el contenido del correo
        contenido = f"""🎉 ¡Excelentes noticias!

Tu respuesta al formulario "{form.title}" ha sido COMPLETAMENTE APROBADA por todos los aprobadores requeridos.

📋 Detalles de tu envío:
• Formulario: {form.title}
• Formato: {form.format_type.value}

✅ Aprobadores que revisaron tu respuesta:
"""
        
        for fa in form_approval_template:
            ra = next((r for r in response_approvals if r.user_id == fa.user_id), None)
            if ra and ra.status == ApprovalStatus.aprobado:
                fecha_aprobacion = ra.reviewed_at.strftime('%d/%m/%Y %H:%M')
                obligatorio = "Obligatorio" if fa.is_mandatory else "Opcional"
                contenido += f"• [{fa.sequence_number}] {fa.user.name} ({obligatorio}) - Aprobado el {fecha_aprobacion}\n"
                if ra.message:
                    contenido += f"  💬 Comentario: {ra.message}\n"
        
        contenido += f"\n🎯 Tu respuesta ha sido procesada exitosamente y está lista para su implementación."
        
        # Enviar el correo usando la función existente
        _sent = send_email_plain_approval_status(
            to_email=usuario_original.email,
            name_form=form.title,
            to_name=usuario_original.name,
            body_text=contenido,
            subject=f"✅ Tu formulario '{form.title}' ha sido APROBADO completamente"
        )
        # --- Log de auditoría ---
        try:
            from app.models_audit import NotificationSendLog
            db.add(NotificationSendLog(
                form_id=form.id,
                response_id=response_id,
                event_type="final_approval_notice",
                recipient_email=usuario_original.email,
                recipient_user_id=usuario_original.id,
                status="sent" if _sent else "failed",
            ))
            db.commit()
        except Exception:
            db.rollback()
        return _sent

    except Exception as e:
        logger.error(f"❌ Error enviando correo final al usuario original: {str(e)}")
        return False

def fetch_completed_forms_with_all_responses(db: Session, user_id: int):
    """
    Recupera los formularios completados por el usuario junto con todas 
    sus respuestas y aprobaciones.

    :param db: Sesión de la base de datos.
    :param user_id: ID del usuario.
    :return: Lista de formularios con todas sus respuestas y aprobaciones.
    """
    # Una sola consulta: todas las respuestas del usuario con su formulario y
    # aprobaciones cargadas de forma anticipada (evita el patrón N+1 anterior,
    # que hacía 1 query por cada formulario completado).
    stmt = (
        select(Response)
        .where(Response.user_id == user_id)
        .options(
            joinedload(Response.form).load_only(
                Form.id,
                Form.user_id,
                Form.title,
                Form.description,
                Form.created_at,
                Form.approval_mode,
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

    # Agrupamos las respuestas por formulario manteniendo el mismo formato de salida.
    forms_map = {}
    for r in responses:
        form = r.form
        if form is None:
            continue

        form_entry = forms_map.get(form.id)
        if form_entry is None:
            form_entry = {
                # Datos del formulario (del endpoint /users/completed_forms)
                "form": {
                    "id": form.id,
                    "user_id": form.user_id,
                    "title": form.title,
                    "description": form.description,
                    "created_at": form.created_at,
                    "approval_mode": form.approval_mode,
                },
                # Resumen de respuestas (del endpoint /responses/summary)
                "responses": []
            }
            forms_map[form.id] = form_entry

        form_entry["responses"].append({
            "response_id": r.id,
            "submitted_at": r.submitted_at,
            "approvals": [
                {
                    "approval_id": ap.id,
                    "sequence_number": ap.sequence_number,
                    "is_mandatory": ap.is_mandatory,
                    "status": ap.status.value if ap.status else None,
                    "reviewed_at": ap.reviewed_at,
                    "user": {
                        "id": ap.user.id,
                        "name": ap.user.name
                    }
                }
                for ap in sorted(r.approvals, key=lambda a: a.sequence_number)
            ]
        })

    return list(forms_map.values())

def get_response_approval_status(response_approvals: list) -> dict:
    """
    Determina el estado de aprobación de una respuesta de formulario basada en la lista de aprobaciones.

    Args:
        response_approvals (list): Lista de objetos de tipo `ResponseApproval`.

    Returns:
        dict: Diccionario con el estado (`status`) y mensaje (`message`) correspondiente.

    Lógica de evaluación:
    - Si hay alguna aprobación con estado `rechazado`, se devuelve ese estado y mensaje.
    - Si alguna aprobación obligatoria está pendiente, el estado será `pendiente`.
    - Si todas las aprobaciones necesarias están completadas, el estado será `aprobado`.
    """
    has_rejected = None
    pending_mandatory = False
    messages = []
    pending_users = []

    for approval in response_approvals:
        if approval.message:
            messages.append(approval.message)

        if approval.status == ApprovalStatus.rechazado:
            has_rejected = approval
            break

        if approval.is_mandatory and approval.status != ApprovalStatus.aprobado:
            pending_mandatory = True
            pending_users.append({
                "user_id": approval.user_id,
                "sequence_number": approval.sequence_number,
                "status": approval.status
            })

    if has_rejected:
        return {
            "status": "rechazado",
            "message": has_rejected.message or "Formulario rechazado"
        }

    

    return {
        "status": "aprobado",
        "message": " | ".join(filter(None, messages))
    }


def get_form_with_full_responses(form_id: int, db: Session):
    """
    Recupera todos los detalles de un formulario con sus preguntas, respuestas, historial de respuestas
    y estado de aprobación para cada una.
    """
    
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
    
    form = db.query(Form).options(
        joinedload(Form.questions),
        joinedload(Form.responses).joinedload(Response.user),
    ).filter(Form.id == form_id).first()

    if not form:
        return None

    # Obtener todos los response_ids para buscar el historial
    response_ids = [response.id for response in form.responses]
    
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

    # ==========================================
    # AQUÍ ESTÁ EL CAMBIO IMPORTANTE
    # ==========================================
    # En lugar de obtener las preguntas de form.questions,
    # las extraemos de las respuestas REALES
    all_questions_map = {}  # question_id -> question_data
    
    for response in form.responses:
        # Obtener respuestas actuales (excluyendo las que son previous_answer_ids)
        answers = (
            db.query(Answer)
            .options(joinedload(Answer.question))
            .filter(
                Answer.response_id == response.id,
                ~Answer.id.in_(previous_answer_ids) if previous_answer_ids else True
            )
            .all()
        )
        
        # Agregar cada pregunta al mapa si no existe
        for ans in answers:
            if ans.question.id not in all_questions_map:
                all_questions_map[ans.question.id] = {
                    "id": ans.question.id,
                    "text": ans.question.question_text,
                    "type": ans.question.question_type.name if hasattr(ans.question.question_type, 'name') else str(ans.question.question_type),
                }
    
    # Convertir el mapa a lista y ordenar por ID
    questions_list = list(all_questions_map.values())
    
    results = {
        "form_id": form.id,
        "title": form.title,
        "description": form.description,
        # Sin esto no había forma de confirmar por API que un formato quedó apagado.
        "is_enabled": getattr(form, "is_enabled", None),
        "format_type": getattr(form, "format_type", None),
        "id_category": getattr(form, "id_category", None),
        "form_design": form.form_design,
        "questions": questions_list,  # ← Ahora tiene TODAS las preguntas reales
        "responses": [],
    }

    # Procesar las respuestas
    for response in form.responses:
        response_data = {
            "response_id": response.id,

            "status": response.status,
            "user": {
                "id": response.user.id,
                "name": response.user.name,
                "email": response.user.email,
                "num_document": response.user.num_document,
            },
            "submitted_at": response.submitted_at,
            "answers": [],
            "approval_status": None,
        }

        # Obtener respuestas actuales (excluyendo las que son previous_answer_ids)
        answers = (
            db.query(Answer)
            .options(joinedload(Answer.question))
            .filter(
                Answer.response_id == response.id,
                ~Answer.id.in_(previous_answer_ids) if previous_answer_ids else True
            )
            .all()
        )

        for ans in answers:
            # Procesar la respuesta según el tipo de pregunta
            processed_answer_text = process_regisfacial_answer(ans.answer_text, ans.question.question_type)
            
            response_data["answers"].append({
                "question_id": ans.question.id,
                "form_design_element_id": ans.form_design_element_id,
                "question_text": ans.question.question_text,
                "answer_text": processed_answer_text,
                "file_path": ans.file_path,
                # A qué fila del repetidor pertenece cada dato. Sin esto el
                # cliente solo podía reconstruir las filas por el orden en que
                # llegan las answers —que NO es el orden de las filas— y la
                # tabla salía barajada.
                "repeated_id": ans.repeated_id,
                "repeater_row_index": ans.repeater_row_index,
                "parent_repeated_id": ans.parent_repeated_id,
            })

        # Obtener aprobaciones y calcular estado
        approvals = db.query(ResponseApproval).filter_by(response_id=response.id).all()
        approval_info = get_response_approval_status(approvals)
        response_data["approval_status"] = approval_info

        results["responses"].append(response_data)

    return results


def update_form_design_service(db: Session, form_id: int, design_data: List[Dict[str, Any]]):
    """
    Lógica de base de datos para actualizar el diseño de un formulario.

    Esta función reemplaza por completo el campo `form_design` del formulario con el nuevo
    diseño recibido, que debe ser una lista de objetos JSON.

    Parámetros:
    -----------
    db : Session
        Sesión activa de base de datos.

    form_id : int
        ID del formulario que se desea actualizar.

    design_data : List[Dict[str, Any]]
        Nueva estructura de diseño a guardar. Puede incluir posiciones, tipos de campos,
        estilos u orden personalizado.

    Retorna:
    --------
    Form
        Objeto del formulario actualizado.

    Lanza:
    ------
    HTTPException 404:
        Si el formulario no existe.
    HTTPException 400:
        Si el form_design excede _MAX_DESIGN_DEPTH niveles de anidamiento.
    """
    # SECURITY (ID-035): rechazar JSON profundamente anidado antes de guardarlo.
    _assert_design_depth(design_data)

    form = db.query(Form).filter(Form.id == form_id).first()
    if not form:
        raise HTTPException(status_code=404, detail="Form not found")

    form.form_design = design_data  # guarda la lista completa
    db.commit()
    db.refresh(form)

    return form


def get_notifications_for_form(form_id: int, db: Session):
    # Verifica si el formulario existe
    """
    Recupera las notificaciones configuradas para un formulario específico.

    Esta función consulta en la base de datos todas las notificaciones asociadas 
    a un formulario a través del modelo `FormApprovalNotification`. Además, incluye 
    la información del usuario asignado a cada notificación.

    Parámetros:
    -----------
    form_id : int
        ID del formulario para el cual se desean obtener las notificaciones.

    db : Session
        Objeto de sesión SQLAlchemy utilizado para interactuar con la base de datos.

    Retorna:
    --------
    List[NotificationResponse]
        Lista de notificaciones configuradas, cada una con su usuario relacionado.

    Lanza:
    ------
    HTTPException 404:
        Si el formulario con el `form_id` especificado no existe en la base de datos.
    """
    form = db.query(Form).filter(Form.id == form_id).first()
    if not form:
        raise HTTPException(status_code=404, detail="Formulario no encontrado.")

    # Obtiene las notificaciones asociadas a este formulario
    notifications = (
        db.query(FormApprovalNotification)
        .filter(FormApprovalNotification.form_id == form_id)
        .options(joinedload(FormApprovalNotification.user))  # Cargar los usuarios relacionados
        .all()
    )

    # Prepara las notificaciones y usuarios para la respuesta
    return [
    NotificationResponse(
        id=notification.id,  # ← Aquí ahora incluimos el ID
        notify_on=notification.notify_on,
        user=UserBase(
            id=notification.user.id,
            name=notification.user.name,
            email=notification.user.email,
            num_document=notification.user.num_document,
            telephone=notification.user.telephone
        )
    )
    for notification in notifications
]


def update_notification_status(notification_id: int, notify_on: str, db: Session):
    """
    Actualiza el valor de 'notify_on' de una notificación específica.

    Args:
        notification_id (int): ID de la notificación.
        notify_on (str): Nuevo valor para el campo 'notify_on'.
        db (Session): Sesión de la base de datos.

    Returns:
        FormApprovalNotification: La notificación actualizada.
    """
    valid_options = ["cada_aprobacion", "aprobacion_final"]
    if notify_on not in valid_options:
        raise HTTPException(status_code=400, detail=f"Opción no válida. Las opciones válidas son: {valid_options}")

    notification = db.query(FormApprovalNotification).filter(FormApprovalNotification.id == notification_id).first()

    if not notification:
        raise HTTPException(status_code=404, detail="Notificación no encontrada.")

    notification.notify_on = notify_on
    db.commit()
    db.refresh(notification)

    return notification


def create_form_atomic(db: Session, payload: dict, user_id: int) -> dict:
    """F2 (SM-F2-02): crea un formato COMPLETO en UNA transacción —
    form (deshabilitado) -> questions -> options -> form_questions ->
    form_design -> habilitar AL FINAL. Cualquier fallo => ROLLBACK total.
    Mata el 'formato fantasma' (questions:[] / is_enabled sin preguntas).
    Conteos calculados DENTRO de la tx (P1/§6 del plan de remediación).

    payload: {title, description?, format_type, id_category?, assign_user:[ids],
              fields:[{label, question_type, required?, options?, description?}]}
    Return: {status:'ok'|'error', form_id, title, questions_persisted,
             elements_linked, is_enabled, error}. Errores estructurados (SM-F2-04).
    """
    import uuid as _uuid
    from app.models import QuestionType as _QT, FormatType as _FT

    def _err(code, message, offending_param=None, suggested_fix=""):
        return {"status": "error", "form_id": None, "questions_persisted": 0,
                "elements_linked": 0, "is_enabled": False,
                "error": {"code": code, "message": message,
                          "offending_param": offending_param, "suggested_fix": suggested_fix}}

    title = (payload.get("title") or "").strip()
    if not title:
        return _err("SCHEMA_MISMATCH", "Falta el título del formato.", "title", "Definí title.")
    fields = payload.get("fields") or []
    if not fields and not (payload.get("elements") or []):
        return _err("EMPTY_SECTIONS", "No hay campos para crear el formato.",
                    "fields", "Agregá al menos 1 campo (o un 'elements' con campos).")

    CHOICE = {"one_choice", "multiple_choice"}
    QTYPE_TO_ITEM = {
        # number/time/location con su componente: como "input" el front los pintaba como caja de texto
        # y un precio aceptaba "$110000" (las fórmulas no multiplicaban).
        "text": "input", "number": "number", "date": "date", "time": "time",
        "file": "file", "one_choice": "select", "multiple_choice": "select",
        "location": "location", "firm": "firm", "regisfacial": "regisfacial", "table": "select",
    }

    def _normf(f, path):
        """Valida y normaliza un campo. Devuelve (normfield, None) o (None, error)."""
        label = (f.get("label") or f.get("question_text") or "").strip()
        if not label:
            return None, _err("SCHEMA_MISMATCH", f"{path} sin label.", f"{path}.label",
                              "Cada campo necesita label.")
        qtype = (f.get("question_type") or f.get("type") or "text").strip().lower()
        try:
            _QT(qtype)
        except Exception:
            return None, _err("SCHEMA_MISMATCH", f"Tipo inválido '{qtype}' en '{label}'.",
                              f"{path}.question_type", f"Tipos válidos: {[e.value for e in _QT]}")
        opts = [str(o).strip() for o in (f.get("options") or []) if str(o).strip()]
        if qtype in CHOICE and len(opts) < 2:
            return None, _err("INSUFFICIENT_FIELDS", f"'{label}' es {qtype} pero tiene <2 opciones.",
                              f"{path}.options", "Un campo de lista necesita >=2 opciones.")
        return {"label": label, "qtype": qtype, "required": bool(f.get("required", True)),
                "description": f.get("description"), "options": opts}, None

    # Normalizar a GRUPOS. Si viene 'elements' (estructura con filas/repetidores),
    # se respeta; si no, cada field de 'fields' es su propio grupo "field" (un
    # campo por línea = comportamiento simple anterior).
    groups = []
    _elements = payload.get("elements")
    if _elements:
        for gi, el in enumerate(_elements):
            kind = (el.get("kind") or "field").strip().lower()
            if kind in ("horizontallayout", "horizontal", "fila", "row"):
                kind = "row"
            elif kind in ("repeater", "repetidor"):
                kind = "repeater"
            elif kind in ("conditional", "condicional", "condition"):
                kind = "conditional"
            else:
                kind = "field"
            gfields = []
            for fi, f in enumerate(el.get("fields") or []):
                nf, err = _normf(f, f"elements[{gi}].fields[{fi}]")
                if err:
                    return err
                gfields.append(nf)
            if gfields:
                groups.append({"kind": kind, "title": (el.get("title") or el.get("label") or "").strip(),
                               "min_items": el.get("min_items"), "max_items": el.get("max_items"),
                               "source_label": (el.get("source_label") or "").strip(),
                               "expected_value": str(el.get("expected_value") or "").strip(),
                               "operator": (el.get("operator") or "==").strip(),
                               "fields": gfields})
    else:
        for fi, f in enumerate(fields):
            nf, err = _normf(f, f"fields[{fi}]")
            if err:
                return err
            groups.append({"kind": "field", "title": "", "fields": [nf]})

    all_fields = [nf for g in groups for nf in g["fields"]]
    if not all_fields:
        return _err("EMPTY_SECTIONS", "No hay campos para crear el formato.",
                    "fields", "Agregá al menos 1 campo.")

    # Título único (mismo criterio que create_form).
    if db.query(Form.id).filter(func.lower(func.trim(Form.title)) == title.lower()).first():
        return _err("SLUG_COLLISION", f"Ya existe un formato con el título '{title}'.",
                    "title", "Usá otro título o reutilizá el existente.")

    fmt = payload.get("format_type") or "abierto"
    assign_user = list(payload.get("assign_user") or ([user_id] if user_id else []))

    def _count_links(items):
        n = 0
        for it in items:
            if isinstance(it, dict):
                if it.get("linkExternalId"):
                    n += 1
                n += _count_links(it.get("children") or [])
        return n

    try:
        db_form = Form(
            user_id=user_id, title=title, description=payload.get("description"),
            format_type=(fmt if isinstance(fmt, _FT) else _FT(fmt)),
            id_category=payload.get("id_category"), is_enabled=False,
            created_at=datetime.utcnow(),
        )
        for uid in assign_user:
            db_form.form_moderators.append(FormModerators(user_id=uid))
        db.add(db_form)
        db.flush()  # asigna db_form.id SIN commit
        form_id = db_form.id

        # REUSO de preguntas (#4, 2026-07-01): si reuse_existing=True, indexar el pool
        # UNA vez y reutilizar preguntas por TEXTO NORMALIZADO (sin tildes/mayúsculas) +
        # TIPO compatible, prefiriendo GENERALES (id_form NULL). Evita duplicar campos
        # comunes cada vez que se crea un formato. Gated por flag → el frontend (que no
        # lo manda) NO cambia de comportamiento.
        import re as _re_reuse, unicodedata as _ud_reuse
        _reuse = bool(payload.get("reuse_existing", False))
        _reuse_idx = {}

        def _reuse_key(txt, qt):
            s = "".join(c for c in _ud_reuse.normalize("NFD", (txt or "").strip().lower())
                        if _ud_reuse.category(c) != "Mn")
            s = _re_reuse.sub(r"[^a-z0-9]+", " ", s).strip()
            _q = getattr(qt, "value", qt)
            return (s, str(_q).lower())

        if _reuse:
            # PERF: NO traer todo el pool (inviable con miles de preguntas → timeouts).
            # Query TARGETED: solo las preguntas cuyo texto (case-insensitive) coincide
            # con algún label a crear. _reuse_key hace el match final (accent-normalizado).
            _wanted_upper = list({(nf["label"] or "").strip().upper()
                                  for nf in all_fields if nf.get("label")})
            if _wanted_upper:
                for _row in (db.query(Question.id, Question.question_text,
                                      Question.question_type, Question.id_form)
                             .filter(func.upper(func.trim(Question.question_text)).in_(_wanted_upper))
                             .all()):
                    _k = _reuse_key(_row.question_text, _row.question_type)
                    # preferir general (id_form NULL): no pisar un general ya indexado
                    if _k not in _reuse_idx or (_reuse_idx[_k][1] is not None and _row.id_form is None):
                        _reuse_idx[_k] = (_row.id, _row.id_form)

        def _mk_item(nf, qid, space=12):
            props = {"label": nf["label"], "required": nf["required"], "space": int(space)}
            if nf["qtype"] in CHOICE:
                props["options"] = nf["options"]
            return {"id": str(_uuid.uuid4()),
                    "type": QTYPE_TO_ITEM.get(nf["qtype"], "input"),
                    "linkExternalId": int(qid), "props": props}

        label_to_qid = {}
        pending_conditions = []  # [{source_label, expected_value, operator, filtered_qids}]

        def _persist(nf):
            # REUSO: si hay una pregunta del pool que coincide (texto normalizado +
            # tipo), reutilizarla (solo vincular) en vez de crear duplicado.
            if _reuse:
                _hit = _reuse_idx.get(_reuse_key(nf["label"], nf["qtype"]))
                if _hit:
                    qid = _hit[0]
                    if not db.query(FormQuestion.form_id).filter_by(
                            form_id=form_id, question_id=qid).first():
                        db.add(FormQuestion(form_id=form_id, question_id=qid))
                    label_to_qid.setdefault((nf["label"] or "").strip().lower(), qid)
                    return qid
            q = Question(question_text=nf["label"], question_type=_QT(nf["qtype"]),
                         required=nf["required"], description=nf.get("description"))
            db.add(q)
            db.flush()  # asigna q.id
            if nf["qtype"] in CHOICE:
                for ot in nf["options"]:
                    db.add(Option(question_id=q.id, option_text=ot))
            db.add(FormQuestion(form_id=form_id, question_id=q.id))
            label_to_qid.setdefault((nf["label"] or "").strip().lower(), q.id)
            # indexar la nueva para que campos repetidos en el MISMO form la reutilicen
            if _reuse:
                _reuse_idx[_reuse_key(nf["label"], nf["qtype"])] = (q.id, None)
            return q.id

        design = []
        for g in groups:
            n = len(g["fields"])
            if g["kind"] == "row" and n > 1:
                row_id = str(_uuid.uuid4())
                sp = max(1, 12 // n)
                children = []
                for nf in g["fields"]:
                    it = _mk_item(nf, _persist(nf), space=sp)
                    it["parentId"] = row_id
                    children.append(it)
                design.append({"id": row_id, "type": "horizontalLayout",
                               "props": {"spacing": 2}, "children": children})
            elif g["kind"] == "repeater":
                rep_id = str(_uuid.uuid4())
                children = [_mk_item(nf, _persist(nf), space=12) for nf in g["fields"]]
                _max = int(g.get("max_items") or 0)
                design.append({"id": rep_id, "type": "repeater",
                               "props": {"label": g["title"] or "Repetidor",
                                         "minItems": int(g.get("min_items") or 1),
                                         "maxItems": _max if _max > 0 else 99,
                                         "addButtonText": "Agregar", "space": 12},
                               "children": children})
            elif g["kind"] == "conditional":
                # Campos condicionales: van en el diseño como items normales; su
                # visibilidad la controla question_filter_conditions (mostrar si la
                # respuesta del campo fuente cumple la condición). El campo fuente
                # se resuelve por label DESPUÉS (puede haberse creado en otro grupo).
                _fqids = []
                for nf in g["fields"]:
                    qid = _persist(nf)
                    design.append(_mk_item(nf, qid, space=12))
                    _fqids.append(qid)
                pending_conditions.append({
                    "source_label": (g.get("source_label") or "").strip().lower(),
                    "expected_value": g.get("expected_value") or "",
                    "operator": g.get("operator") or "==",
                    "filtered_qids": _fqids,
                })
            else:  # 'field' (o 'row' de 1) → items sueltos a ancho completo
                for nf in g["fields"]:
                    design.append(_mk_item(nf, _persist(nf), space=12))
        db.flush()

        # Crear condiciones (question_filter_conditions) DENTRO de la tx: cada
        # campo condicional se muestra cuando la respuesta del campo fuente cumple
        # operator/expected_value. El fuente se resuelve por label en el form.
        for pc in pending_conditions:
            if not pc["source_label"] or not pc["expected_value"]:
                db.rollback()
                return _err("SCHEMA_MISMATCH",
                            "Un layout condicional requiere 'source_label' (campo fuente) "
                            "y 'expected_value' (valor que lo activa).",
                            "elements[conditional]",
                            "Definí source_label y expected_value en el elemento conditional.")
            src_qid = label_to_qid.get(pc["source_label"])
            if not src_qid:
                db.rollback()
                return _err("SCHEMA_MISMATCH",
                            f"El layout condicional referencia el campo fuente "
                            f"'{pc['source_label']}' que no existe en el formato.",
                            "source_label",
                            "El campo fuente debe ser un campo del mismo formato.")
            for fq in pc["filtered_qids"]:
                db.add(QuestionFilterCondition(
                    form_id=form_id, filtered_question_id=fq,
                    source_question_id=src_qid, condition_question_id=src_qid,
                    expected_value=str(pc["expected_value"])[:255],
                    operator=pc["operator"] or "=="))
        if pending_conditions:
            db.flush()

        db_form.form_design = design
        # habilitar AL FINAL, con preguntas ya vinculadas. activate=False => queda
        # BORRADOR (deshabilitado PERO con preguntas vinculadas = válido, no
        # fantasma) para el flujo wizard preview->publicar.
        _activate = bool(payload.get("activate", True))
        db_form.is_enabled = _activate

        # Conteos DENTRO de la tx (no segunda lectura). elements_linked cuenta
        # RECURSIVO (incluye los items dentro de filas/repetidores).
        questions_persisted = db.query(FormQuestion).filter(FormQuestion.form_id == form_id).count()
        elements_linked = _count_links(design)
        _expected = len(all_fields)
        if questions_persisted != _expected or elements_linked != _expected:
            db.rollback()
            return _err("LINK_FAILED",
                        f"Vinculación inconsistente: persisted={questions_persisted}, "
                        f"linked={elements_linked}, esperado={_expected}.",
                        "fields", "Reintentar la creación.")

        db.commit()
        return {"status": "ok", "form_id": form_id, "title": title,
                "questions_persisted": questions_persisted,
                "elements_linked": elements_linked, "is_enabled": _activate, "error": None}
    except Exception as e:
        db.rollback()
        logger.exception("create_form_atomic falló")
        return _err("TX_ROLLED_BACK", f"{type(e).__name__}: {str(e)[:200]}",
                    None, "Revisar los datos y reintentar.")


def add_field_conditions(db: Session, form_id: int, source_label: str,
                         expected_value: str, conditional_labels: list,
                         operator: str = "==") -> dict:
    """F2: agrega condiciones de visibilidad a un form EXISTENTE por LABEL de
    campo (resuelve labels -> question_ids dentro del form). Cada campo de
    conditional_labels se MUESTRA solo si la respuesta del campo source_label
    cumple operator/expected_value. Crea filas en question_filter_conditions en
    UNA transacción. Idempotente (no duplica). Devuelve {status, created,
    unresolved, source_resolved}.
    """
    form = db.query(Form).filter(Form.id == form_id).first()
    if not form:
        return {"status": "error", "error": {"code": "SCHEMA_MISMATCH",
                "message": f"Form {form_id} no existe.", "offending_param": "form_id"}}

    # Mapa label-normalizado -> question_id (insensible a acentos/espacios/case:
    # el LLM o el usuario pueden escribir 'Razon social' vs 'Razón social').
    import unicodedata as _ud

    def _norm_lbl(s):
        s = (s or "").strip().lower()
        s = _ud.normalize("NFD", s)
        s = "".join(c for c in s if _ud.category(c) != "Mn")  # quita tildes
        return " ".join(s.split())  # colapsa espacios

    rows = (db.query(Question.id, Question.question_text)
            .join(FormQuestion, FormQuestion.question_id == Question.id)
            .filter(FormQuestion.form_id == form_id).all())
    by_label = {}
    for qid, qtext in rows:
        by_label.setdefault(_norm_lbl(qtext), qid)

    src = by_label.get(_norm_lbl(source_label))
    if not src:
        return {"status": "error", "error": {"code": "SCHEMA_MISMATCH",
                "message": f"El campo fuente '{source_label}' no existe en el form {form_id}.",
                "offending_param": "source_label",
                "suggested_fix": f"Campos disponibles: {sorted(by_label.keys())[:20]}"}}

    op = (operator or "==").strip() or "=="
    expv = str(expected_value or "").strip()[:255]
    created, unresolved = 0, []
    try:
        for lbl in (conditional_labels or []):
            fq = by_label.get(_norm_lbl(lbl))
            if not fq:
                unresolved.append(lbl)
                continue
            exists = db.query(QuestionFilterCondition).filter_by(
                form_id=form_id, filtered_question_id=fq, source_question_id=src,
                condition_question_id=src, expected_value=expv, operator=op).first()
            if exists:
                continue
            db.add(QuestionFilterCondition(
                form_id=form_id, filtered_question_id=fq, source_question_id=src,
                condition_question_id=src, expected_value=expv, operator=op))
            created += 1
        db.commit()
        return {"status": "ok", "created": created, "unresolved": unresolved,
                "source_resolved": True, "form_id": form_id}
    except Exception as e:
        db.rollback()
        logger.exception("add_field_conditions falló")
        return {"status": "error", "error": {"code": "TX_ROLLED_BACK",
                "message": f"{type(e).__name__}: {str(e)[:200]}"}}


def delete_form(db: Session, form_id: int):
    form = db.query(Form).filter(Form.id == form_id).first()

    if not form:
        raise HTTPException(status_code=404, detail="No encontrado")

    try:
        # 1. Respuestas y sus datos.
        # Se piden TODAS, incluidas las de los aprobadores y recibidores: aquí
        # se está limpiando, no listando. Sin ellas, el filtro global las dejaba
        # fuera, sus answers seguían apuntándolas y el borrado del formato
        # reventaba por la FK (`answers_response_id_fkey`).
        response_ids = [
            r.id for r in response_scope.include_approver_responses(
                db.query(Response.id).filter(Response.form_id == form_id)
            ).all()
        ]

        if response_ids:
            answer_ids = [a.id for a in db.query(Answer.id).filter(Answer.response_id.in_(response_ids)).all()]

            if answer_ids:
                db.query(AnswerFileSerial).filter(AnswerFileSerial.answer_id.in_(answer_ids)).delete(synchronize_session=False)
                db.query(AnswerHistory).filter(AnswerHistory.previous_answer_id.in_(answer_ids)).delete(synchronize_session=False)
                db.query(AnswerHistory).filter(AnswerHistory.current_answer_id.in_(answer_ids)).delete(synchronize_session=False)

            db.query(ResponseApproval).filter(ResponseApproval.response_id.in_(response_ids)).delete(synchronize_session=False)
            db.query(ResponseApprovalRequirement).filter(ResponseApprovalRequirement.response_id.in_(response_ids)).delete(synchronize_session=False)
            db.query(Answer).filter(Answer.response_id.in_(response_ids)).delete(synchronize_session=False)
            db.query(Response).filter(Response.id.in_(response_ids)).delete(synchronize_session=False)

        # 2. ⚠️ CRÍTICO: Eliminar relation_operation_math ANTES de otras cosas
        db.query(RelationOperationMath).filter(
            RelationOperationMath.id_form == form_id
        ).delete(synchronize_session=False)

        # 3. Luego el resto de dependencias con FK a forms.id
        db.query(ApprovalRequirement).filter(ApprovalRequirement.form_id == form_id).delete(synchronize_session=False)
        db.query(ApprovalRequirement).filter(ApprovalRequirement.required_form_id == form_id).delete(synchronize_session=False)

        db.query(QuestionFilterCondition).filter(QuestionFilterCondition.form_id == form_id).delete(synchronize_session=False)
        db.query(FormAnswer).filter(FormAnswer.form_id == form_id).delete(synchronize_session=False)
        db.query(FormApproval).filter(FormApproval.form_id == form_id).delete(synchronize_session=False)
        db.query(FormApprovalNotification).filter(FormApprovalNotification.form_id == form_id).delete(synchronize_session=False)
        db.query(FormSchedule).filter(FormSchedule.form_id == form_id).delete(synchronize_session=False)
        db.query(FormModerators).filter(FormModerators.form_id == form_id).delete(synchronize_session=False)
        db.query(FormQuestion).filter(FormQuestion.form_id == form_id).delete(synchronize_session=False)
        db.query(FormCloseConfig).filter(FormCloseConfig.form_id == form_id).delete(synchronize_session=False)

        # ✅ FIX: estas dos tablas también tienen FK a forms.id pero estaban
        # ausentes del cleanup. Cuando el formato tenía relaciones tipo
        # "select de seriales" (QuestionTableRelation.related_form_id) o
        # reglas de email programadas (RelationQuestionRule.id_form), el
        # `db.delete(form)` reventaba con FK violation y el except hacía
        # rollback silencioso → el form quedaba en BD aunque el endpoint
        # devolvía 500. La app móvil seguía mostrándolo.
        db.query(QuestionTableRelation).filter(
            QuestionTableRelation.related_form_id == form_id
        ).delete(synchronize_session=False)
        db.query(RelationQuestionRule).filter(
            RelationQuestionRule.id_form == form_id
        ).delete(synchronize_session=False)

        # ✅ form_alerts y sus confirmaciones (FK NOT NULL a forms.id).
        from app.models import FormAlert, FormAlertConfirmation
        alert_ids = [a.id for a in db.query(FormAlert.id).filter(FormAlert.form_id == form_id).all()]
        if alert_ids:
            db.query(FormAlertConfirmation).filter(FormAlertConfirmation.alert_id.in_(alert_ids)).delete(synchronize_session=False)
            db.query(FormAlert).filter(FormAlert.form_id == form_id).delete(synchronize_session=False)

        # ✅ Tablas con form_id pero SIN FK (huérfanos lógicos). No bloquean
        # el delete pero dejan basura referenciando a un form inexistente.
        db.query(PalabrasClave).filter(PalabrasClave.form_id == form_id).delete(synchronize_session=False)

        # 4. Limpiar FKs auto-referenciales para evitar CircularDependencyError
        #    lineage_id y replaced_by_id apuntan a forms.id → SQLAlchemy no puede
        #    resolver el orden de eliminación si están puestas.
        if form.lineage_id == form.id:
            form.lineage_id = None
        if form.replaced_by_id is not None:
            form.replaced_by_id = None
        # Otros formatos que apunten a este vía replaced_by_id o lineage_id
        db.query(Form).filter(Form.replaced_by_id == form_id).update(
            {Form.replaced_by_id: None}, synchronize_session=False
        )
        db.query(Form).filter(Form.lineage_id == form_id, Form.id != form_id).update(
            {Form.lineage_id: None}, synchronize_session=False
        )

        # Limpiar form_approval_notes (FK a forms.id)
        from app.models import FormApprovalNote
        db.query(FormApprovalNote).filter(FormApprovalNote.form_id == form_id).delete(synchronize_session=False)

        # FormAnswerEditor (FK a forms.id)
        from app.models import FormAnswerEditor
        db.query(FormAnswerEditor).filter(FormAnswerEditor.form_id == form_id).delete(synchronize_session=False)

        # FormApprovalFieldAccess (FK a forms.id)
        from app.models import FormApprovalFieldAccess
        db.query(FormApprovalFieldAccess).filter(FormApprovalFieldAccess.form_id == form_id).delete(synchronize_session=False)

        db.flush()

        # 5. Finalmente: el formulario
        db.delete(form)
        db.commit()

        return {"message": "Eliminado correctamente"}

    except HTTPException:
        # No tragar HTTPExceptions levantadas adrede arriba (404 etc).
        raise
    except Exception as e:
        db.rollback()
        # ✅ FIX: loguear stack completo. El mensaje genérico que devolvíamos
        # al cliente ocultaba qué FK reventó y dejaba al frontend pensando
        # que era un error transitorio.
        logger.exception("delete_form falló para form_id=%s", form_id)
        raise HTTPException(
            status_code=500,
            detail=f"Error eliminando formulario: {type(e).__name__}: {str(e)[:200]}",
        )

def analyze_form_relations(db: Session, form_id: int):
    """
    Analiza todas las relaciones de un formulario antes de eliminarlo.
    """
    relations = {}
    
    # Obtener información básica del formulario
    form = db.query(Form).filter(Form.id == form_id).first()
    if form:
        relations["form_info"] = {
            "id": form.id,
            "title": form.title,
            "description": form.description
        }
    
    # Respuestas del formulario (solo diligenciamientos)
    responses = response_scope.only_submissions(
        db.query(Response).filter(Response.form_id == form_id)
    ).all()
    if responses:
        relations["responses"] = {
            "count": len(responses),
            "name": "Respuestas de usuarios",
            "description": "Respuestas enviadas por los usuarios que llenaron el formulario",
            "icon": "📝",
            "category": "user_data"
        }
        
        # Respuestas con detalles
        response_ids = [r.id for r in responses]
        
        # Answers relacionadas
        answers = db.query(Answer).filter(Answer.response_id.in_(response_ids)).all()
        if answers:
            relations["answers"] = {
                "count": len(answers),
                "name": "Respuestas específicas",
                "description": "Respuestas individuales a cada pregunta del formulario",
                "icon": "✍️",
                "category": "user_data"
            }
            
            answer_ids = [a.id for a in answers]
            
            # AnswerFileSerial
            file_serials = db.query(AnswerFileSerial).filter(AnswerFileSerial.answer_id.in_(answer_ids)).all()
            if file_serials:
                relations["answer_file_serials"] = {
                    "count": len(file_serials),
                    "name": "Archivos adjuntos",
                    "description": "Documentos, imágenes y otros archivos subidos por los usuarios",
                    "icon": "📎",
                    "category": "files"
                }
            
            # AnswerHistory
            answer_history = db.query(AnswerHistory).filter(AnswerHistory.previous_answer_id.in_(answer_ids)).all()
            if answer_history:
                relations["answer_history"] = {
                    "count": len(answer_history),
                    "name": "Historial de cambios",
                    "description": "Registro de modificaciones realizadas a las respuestas",
                    "icon": "📋",
                    "category": "audit"
                }
        
        # ResponseApproval
        response_approvals = db.query(ResponseApproval).filter(ResponseApproval.response_id.in_(response_ids)).all()
        if response_approvals:
            relations["response_approvals"] = {
                "count": len(response_approvals),
                "name": "Aprobaciones de respuestas",
                "description": "Estados de aprobación o rechazo de las respuestas enviadas",
                "icon": "✅",
                "category": "approval"
            }
    
    # Relaciones directas con el formulario
    relations_to_check = [
        {
            "query": db.query(QuestionFilterCondition).filter(QuestionFilterCondition.form_id == form_id),
            "key": "question_filter_conditions",
            "name": "Condiciones de filtro",
            "description": "Reglas de lógica condicional para mostrar u ocultar preguntas",
            "icon": "🔍",
            "category": "logic"
        },
        {
            "query": db.query(FormAnswer).filter(FormAnswer.form_id == form_id),
            "key": "form_answers",
            "name": "Respuestas del formulario",
            "description": "Respuestas almacenadas en el formulario",
            "icon": "💬",
            "category": "user_data"
        },
        {
            "query": db.query(FormApproval).filter(FormApproval.form_id == form_id),
            "key": "form_approvals",
            "name": "Configuración de aprobaciones",
            "description": "Configuración del flujo de aprobación del formulario",
            "icon": "⚙️",
            "category": "config"
        },
        {
            "query": db.query(FormApprovalNotification).filter(FormApprovalNotification.form_id == form_id),
            "key": "form_approval_notifications",
            "name": "Notificaciones de aprobación",
            "description": "Configuración de notificaciones para el proceso de aprobación",
            "icon": "🔔",
            "category": "notifications"
        },
        {
            "query": db.query(FormSchedule).filter(FormSchedule.form_id == form_id),
            "key": "form_schedules",
            "name": "Programación del formulario",
            "description": "Configuración de fechas de apertura y cierre del formulario",
            "icon": "📅",
            "category": "schedule"
        },
        {
            "query": db.query(FormModerators).filter(FormModerators.form_id == form_id),
            "key": "form_moderators",
            "name": "Quien diligencia (asignados)",
            "description": "Usuarios asignados para diligenciar este formulario",
            "icon": "👥",
            "category": "permissions"
        },
        {
            "query": db.query(FormQuestion).filter(FormQuestion.form_id == form_id),
            "key": "form_questions",
            "name": "Preguntas del formulario",
            "description": "Todas las preguntas y campos configurados en el formulario",
            "icon": "❓",
            "category": "structure"
        },
        {
            "query": db.query(FormCloseConfig).filter(FormCloseConfig.form_id == form_id),
            "key": "form_close_configs",
            "name": "Configuración de cierre",
            "description": "Configuración del comportamiento cuando el formulario se cierra",
            "icon": "🔒",
            "category": "config"
        }
    ]
    
    for relation in relations_to_check:
        records = relation["query"].all()
        if records:
            relations[relation["key"]] = {
                "count": len(records),
                "name": relation["name"],
                "description": relation["description"],
                "icon": relation["icon"],
                "category": relation["category"]
            }
    
    return relations


def get_response_details_logic(db: Session):
    # Auditoría 18-nov A11. Antes:
    #  - restaba datetime.now() (sin zona) menos submitted_at (con zona): TypeError
    #    en la primera respuesta, el job lo tragaba y el correo de vencidas
    #    nunca salía;
    #  - cargaba la tabla responses completa, aunque solo cuentan las que tienen
    #    algún paso pendiente;
    #  - sin respuestas lanzaba un 404 dentro de un job programado.
    responses = (
        db.query(Response)
        .filter(Response.id.in_(
            db.query(ResponseApproval.response_id)
            .filter(ResponseApproval.status == ApprovalStatus.pendiente)
        ))
        .all()
    )

    if not responses:
        return []

    fecha_actual = get_bogota_time()
    resultados = []

    # Diccionario para acumular aprobaciones vencidas por formulario
    aprobaciones_globales = defaultdict(list)

    for response in responses:
        dias_transcurridos = (fecha_actual - response.submitted_at).days

        response_approvals = (
            db.query(ResponseApproval)
            .filter(ResponseApproval.response_id == response.id)
            .order_by(ResponseApproval.sequence_number)
            .all()
        )

        result = {
            "response_id": response.id,
            "dias_transcurridos": dias_transcurridos,
            "formato": {
                "nombre": response.form.title if response.form else None,
                "descripcion": response.form.description if response.form else None
            },
            "aprobaciones": []
        }

        acumulado_deadline = 0
        rechazo_encontrado = False

        # Obtener info del usuario creador
        user_creator_info = db.query(User).filter(User.id == response.user_id).first()

        for approval in response_approvals:
            if approval.status == ApprovalStatus.rechazado:
                rechazo_encontrado = True

            form_approval = (
                db.query(FormApproval)
                .filter(
                    FormApproval.form_id == response.form_id,
                    FormApproval.user_id == approval.user_id,
                    FormApproval.sequence_number == approval.sequence_number,
                    FormApproval.is_active == True
                )
                .first()
            )

            if form_approval:
                acumulado_deadline += form_approval.deadline_days or 0
            else:
                # Participante elegido al diligenciar: no tiene fila en la
                # plantilla, su plazo está en el diseño. Sin esto, su paso
                # sumaba 0 días y la respuesta se daba por vencida antes de
                # tiempo —o nunca, según el caso—.
                plazo_dinamico = field_access.plazo_de_selector(
                    response.form.form_design if response.form else None,
                    getattr(approval, "dynamic_source_element_id", None),
                )
                acumulado_deadline += plazo_dinamico or 0

            if rechazo_encontrado or approval.status != ApprovalStatus.pendiente:
                continue

            # Info del aprobador
            user_approver_info = db.query(User).filter(User.id == approval.user_id).first()

            plazo_vencido = dias_transcurridos > acumulado_deadline
            
            # Solo añadir si venció ayer (exactamente un día)
            if plazo_vencido and (dias_transcurridos - acumulado_deadline) == 1:
                data = {
                    "id": approval.id,
                    "sequence_number": approval.sequence_number,
                    "status": approval.status,
                    "reviewed_at": approval.reviewed_at,
                    "is_mandatory": approval.is_mandatory,
                    "message": approval.message,
                    "deadline_days": (
                        form_approval.deadline_days if form_approval
                        else field_access.plazo_de_selector(
                            response.form.form_design if response.form else None,
                            getattr(approval, "dynamic_source_element_id", None),
                        )
                    ),
                    "deadline_acumulado": acumulado_deadline,
                    "plazo_vencido": plazo_vencido,
                    "creador": {
                        "id": user_creator_info.id,
                        "num_document": user_creator_info.num_document,
                        "name": user_creator_info.name,
                        "email": user_creator_info.email,
                        "telephone": user_creator_info.telephone,
                        "nickname": user_creator_info.nickname
                    } if user_creator_info else None,
                    "aprobador": {
                        "id": user_approver_info.id,
                        "num_document": user_approver_info.num_document,
                        "name": user_approver_info.name,
                        "email": user_approver_info.email,
                        "telephone": user_approver_info.telephone,
                        "nickname": user_approver_info.nickname
                    } if user_approver_info else None
                }
                result["aprobaciones"].append(data)
                aprobaciones_globales[response.form.title].append(data)

        resultados.append(result)

    if aprobaciones_globales:
        enviar_correo_aprobaciones_vencidas_consolidado(aprobaciones_globales, db)

    return resultados


def enviar_correo_aprobaciones_vencidas_consolidado(aprobaciones_globales: dict, db: Session):
    """
    Envía un único correo con todas las aprobaciones vencidas del día, agrupadas por formulario.
    """
    # Consultar correos activos de la base de datos
    correos_activos = db.query(EmailConfig.email_address).filter(EmailConfig.is_active == True).all()
    lista_correos = [correo[0] for correo in correos_activos]

    # Contenido del HTML
    html_content = """
    <html>
    <body style="font-family: 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif; background-color: #f4f4f4; margin: 0; padding: 30px;">
        <div style="background-color: #ffffff; border-radius: 6px; padding: 25px; max-width: 850px; margin: auto; 
                    box-shadow: 0 3px 15px rgba(0, 0, 0, 0.1);">
            <h2 style="color: #2c3e50; margin-bottom: 25px; text-align: center; font-weight: 700;">Alerta de Aprobaciones Vencidas</h2>
            <p style="font-size: 16px; color: #34495e; text-align: center; margin-bottom: 35px;">
                Las siguientes aprobaciones han vencido.
            </p>
    """

    for form_name, aprobaciones in aprobaciones_globales.items():
        html_content += f"""
        <h3 style="color: #2c3e50; margin-top: 40px; border-bottom: 2px solid #00498C; padding-bottom: 8px;">Formulario: {form_name}</h3>
        <table style="width: 100%; border-collapse: collapse; margin-top: 15px; font-size: 14px;">
            <thead>
                <tr style="background-color: #00498C; color: white; text-align: left;">
                    <th style="padding: 12px; border: 1px solid #ddd;">Persona que llenó el formulario</th>
                    <th style="padding: 12px; border: 1px solid #ddd;">Persona que aprueba</th>
                    <th style="padding: 12px; border: 1px solid #ddd;">Correo del aprobador</th>
                    <th style="padding: 12px; border: 1px solid #ddd;">Días de plazo</th>
                    <th style="padding: 12px; border: 1px solid #ddd;">Fecha límite</th>
                </tr>
            </thead>
            <tbody>
        """

        for index, approval in enumerate(aprobaciones):
            creador = approval.get("creador") or {}
            aprobador = approval.get("aprobador") or {}
            fecha_limite = (datetime.now() - timedelta(days=1)).strftime("%d/%m/%Y")
            background = "#ecf0f1" if index % 2 == 0 else "#ffffff"

            html_content += f"""
            <tr style="background-color: {background};">
                <td style="padding: 12px; border: 1px solid #ddd;">{creador.get('name', 'N/A')}</td>
                <td style="padding: 12px; border: 1px solid #ddd;">{aprobador.get('name', 'N/A')}</td>
                <td style="padding: 12px; border: 1px solid #ddd;"><a href="mailto:{aprobador.get('email', '')}" style="color: #00498C; text-decoration: none;">{aprobador.get('email', 'N/A')}</a></td>
                <td style="padding: 12px; border: 1px solid #ddd; text-align: center;">{approval['deadline_days']}</td>
                <td style="padding: 12px; border: 1px solid #ddd; text-align: center;">{fecha_limite}</td>
            </tr>
            """

        html_content += """
            </tbody>
        </table>
        """

    html_content += """

        </div>
    </body>
    </html>
    """

    # Asunto del correo
    asunto = "Alerta de Aprobaciones Vencidas"

    # Enviar el correo a cada uno de los correos activos
    for email in lista_correos:
        send_email_plain_approval_status_vencidos(email, "Consolidado", "Admin", html_content, asunto)
        
def create_email_config(db: Session, email_config: EmailConfigCreate):
    db_email = EmailConfig(
        email_address=email_config.email_address,
        is_active=email_config.is_active
    )
    db.add(db_email)
    db.commit()
    db.refresh(db_email)
    return db_email

def get_all_email_configs(db: Session):
    return db.query(EmailConfig).all()


def create_user_category(db: Session, category: UserCategoryCreate):
    try:
        new_category = UserCategory(name=category.name)
        db.add(new_category)
        db.commit()
        db.refresh(new_category)
        return new_category
    except IntegrityError:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="La categoría ya existe."
        )

def get_all_user_categories(db: Session):
    return db.query(UserCategory).order_by(UserCategory.name).all()


def delete_user_category_by_id(db: Session, category_id: int):
    category = db.query(UserCategory).filter(UserCategory.id == category_id).first()
    if not category:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Categoría no encontrada"
        )
    db.delete(category)
    db.commit()
    return {"message": "Categoría eliminada correctamente"}


# Servicios para categorías de formularios

from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError
from fastapi import HTTPException, status

# # Crear una nueva categoría de formulario
# def create_form_category(db: Session, category: FormCategoryCreate):
#     try:
#         db_category = FormCategory(
#             name=category.name,
#             description=category.description
#         )
#         db.add(db_category)
#         db.commit()
#         db.refresh(db_category)
#         return db_category
#     except IntegrityError:
#         db.rollback()
#         raise HTTPException(
#             status_code=status.HTTP_400_BAD_REQUEST,
#             detail="Ya existe una categoría con ese nombre"
#         )

# # Obtener todas las categorías de formularios
# def get_all_form_categories(db: Session):
#     return db.query(FormCategory).all()

# # Obtener categoría por ID
# def get_form_category_by_id(db: Session, category_id: int):
#     return db.query(FormCategory).filter(FormCategory.id == category_id).first()

# # Eliminar categoría por ID
# def delete_form_category_by_id(db: Session, category_id: int):
#     category = db.query(FormCategory).filter(FormCategory.id == category_id).first()
    
#     if not category:
#         raise HTTPException(
#             status_code=status.HTTP_404_NOT_FOUND,
#             detail="Categoría no encontrada"
#         )
    
#     # Establecer en NULL la categoría de los formularios que la usan
#     forms_with_category = db.query(Form).filter(Form.id_category == category_id).all()
#     for form in forms_with_category:
#         form.id_category = None

#     # Eliminar la categoría
#     db.delete(category)
#     db.commit()
    
#     return {"message": "Categoría eliminada correctamente y formularios actualizados"}

# # Actualizar categoría de formulario
# def update_form_category_assignment(db: Session, form_id: int, category_id: Optional[int]):
#     form = db.query(Form).filter(Form.id == form_id).first()
#     if not form:
#         raise HTTPException(
#             status_code=status.HTTP_404_NOT_FOUND,
#             detail="Formulario no encontrado"
#         )
    
#     if category_id is not None:
#         category = db.query(FormCategory).filter(FormCategory.id == category_id).first()
#         if not category:
#             raise HTTPException(
#                 status_code=status.HTTP_404_NOT_FOUND,
#                 detail="Categoría no encontrada"
#             )
    
#     form.id_category = category_id
#     db.commit()
#     db.refresh(form)
#     return form

# # Obtener formularios por categoría
# def get_forms_by_category(db: Session, category_id: int):
#     category = db.query(FormCategory).filter(FormCategory.id == category_id).first()
#     if not category:
#         raise HTTPException(
#             status_code=status.HTTP_404_NOT_FOUND,
#             detail="Categoría no encontrada"
#         )
    
#     return db.query(Form).filter(Form.id_category == category_id).all()

# # Obtener formularios sin categoría
# def get_forms_without_category(db: Session):
#     return db.query(Form).filter(Form.id_category.is_(None)).all()


def create_form_category(db: Session, category: FormCategoryCreate):
    # Validar que el padre existe si se especifica
    if category.parent_id is not None:
        parent = db.query(FormCategory).filter(FormCategory.id == category.parent_id).first()
        if not parent:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="La categoría padre no existe"
            )
    
    # Verificar nombre único dentro del mismo nivel
    existing = db.query(FormCategory).filter(
        and_(
            FormCategory.name == category.name,
            FormCategory.parent_id == category.parent_id
        )
    ).first()
    
    if existing:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Ya existe una categoría con ese nombre en este nivel"
        )
    
    try:
        cat_data = category.dict()
        if cat_data.get('name'):
            cat_data['name'] = cat_data['name'].upper().strip()
        if cat_data.get('description'):
            cat_data['description'] = cat_data['description'].upper().strip()
        db_category = FormCategory(**cat_data)
        db.add(db_category)
        db.commit()
        db.refresh(db_category)
        return db_category
    except Exception as e:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error al crear la categoría: {str(e)}"
        )

# Obtener árbol completo de categorías
def get_category_tree(db: Session) -> List[FormCategoryTreeResponse]:
    # Obtener solo las categorías raíz (sin padre)
    root_categories = db.query(FormCategory)\
        .filter(FormCategory.parent_id.is_(None))\
        .order_by(FormCategory.order, FormCategory.name)\
        .all()
    
    # Servicios activos que viven en alguna categoría, para pintarlos dentro de
    # ella en los selectores (crear formato / mover a categoría).
    from app.models import GenericActivityFormLink
    from app.schemas import CategoryServiceOut
    conteo = dict(
        db.query(GenericActivityFormLink.activity_id, func.count(GenericActivityFormLink.form_id))
        .group_by(GenericActivityFormLink.activity_id)
        .all()
    )
    servicios_por_categoria: dict = {}
    for servicio in (
        db.query(GenericActivity)
        .filter(GenericActivity.category_id.isnot(None), GenericActivity.is_active.is_(True))
        .order_by(GenericActivity.name)
        .all()
    ):
        servicios_por_categoria.setdefault(servicio.category_id, []).append(
            CategoryServiceOut(
                id=servicio.id,
                name=servicio.name,
                description=servicio.description,
                form_count=conteo.get(servicio.id, 0),
            )
        )

    def build_tree(category: FormCategory) -> FormCategoryTreeResponse:
        # Contar formularios
        forms_count = db.query(func.count(Form.id))\
            .filter(Form.id_category == category.id)\
            .scalar()
        
        # Construir respuesta
        response = FormCategoryTreeResponse(
            id=category.id,
            name=category.name,
            description=category.description,
            parent_id=category.parent_id,
            icon=category.icon,
            color=category.color,
            order=category.order,
            created_at=category.created_at,
            updated_at=category.updated_at,
            forms_count=forms_count,
            children_count=len(category.children),
            children=[],
            services=servicios_por_categoria.get(category.id, []),
        )
        
        # Recursivamente construir hijos
        for child in sorted(category.children, key=lambda x: (x.order or 0, x.name)):
            response.children.append(build_tree(child))
        
        return response
    
    return [build_tree(cat) for cat in root_categories]

# Obtener categorías de un nivel específico
def get_categories_by_parent(db: Session, parent_id: Optional[int] = None):
    query = db.query(FormCategory).filter(FormCategory.parent_id == parent_id)
    return query.order_by(FormCategory.order, FormCategory.name).all()

# Actualizar categoría
def update_form_category_1(db: Session, category_id: int, category_update: FormCategoryUpdate):
    category = db.query(FormCategory).filter(FormCategory.id == category_id).first()
    
    if not category:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Categoría no encontrada"
        )
    
    # Validar nuevo padre si se especifica
    if category_update.parent_id is not None:
        # Evitar ciclos: no puede ser su propio padre ni descendiente
        if category_update.parent_id == category_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Una categoría no puede ser su propio padre"
            )
        
        # Verificar que no se crea un ciclo
        if is_descendant(db, category_id, category_update.parent_id):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="No se puede mover a una subcategoría de sí misma"
            )
        
        parent = db.query(FormCategory).filter(FormCategory.id == category_update.parent_id).first()
        if not parent:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="La categoría padre no existe"
            )
    
    # Actualizar campos
    for field, value in category_update.dict(exclude_unset=True).items():
        setattr(category, field, value)
    
    try:
        db.commit()
        db.refresh(category)
        return category
    except Exception as e:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error al actualizar la categoría: {str(e)}"
        )

# Función auxiliar para detectar ciclos
def is_descendant(db: Session, category_id: int, potential_parent_id: int) -> bool:
    """Verifica si potential_parent_id es descendiente de category_id"""
    current = db.query(FormCategory).filter(FormCategory.id == potential_parent_id).first()
    
    while current:
        if current.parent_id == category_id:
            return True
        if current.parent_id is None:
            return False
        current = db.query(FormCategory).filter(FormCategory.id == current.parent_id).first()
    
    return False

# Mover categoría
def move_category(db: Session, category_id: int, move_data: FormCategoryMove):
    return update_form_category_1(
        db, 
        category_id, 
        FormCategoryUpdate(
            parent_id=move_data.new_parent_id,
            order=move_data.new_order
        )
    )

# Eliminar categoría
def delete_form_category(db: Session, category_id: int, force: bool = False):
    category = db.query(FormCategory).filter(FormCategory.id == category_id).first()
    
    if not category:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Categoría no encontrada"
        )
    
    # Verificar si tiene hijos
    if category.children and not force:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No se puede eliminar una categoría con subcategorías. Use force=true para eliminar todo el árbol."
        )
    
    # Mover formularios a la categoría padre o a null
    forms = db.query(Form).filter(Form.id_category == category_id).all()
    for form in forms:
        form.id_category = category.parent_id

    # Plantillas de diseño de la carpeta (y de sus subcarpetas si es force): borrar una plantilla
    # solo la DESACTIVA y conserva id_category, así que la carpeta quedaba imposible de borrar
    # (ForeignKeyViolation form_templates_id_category_fkey → 500). Van al padre o sin carpeta.
    _rama, _pend = [], [category]
    while _pend:
        _c = _pend.pop()
        _rama.append(_c.id)
        _pend.extend((_c.children or []) if force else [])
    for _t in db.query(FormTemplate).filter(FormTemplate.id_category.in_(_rama)).all():
        _t.id_category = category.parent_id

    try:
        # Si force=True, las subcategorías se eliminan en cascada
        db.delete(category)
        db.commit()
        return {"message": "Categoría eliminada exitosamente", "forms_moved": len(forms)}
    except Exception as e:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error al eliminar la categoría: {str(e)}"
        )

# Obtener ruta completa (breadcrumb)

def toggle_form_status(db: Session, form_id: int, is_enabled: bool):
    """
    Habilita o deshabilita un formulario.
    Solo administradores pueden usar esta función.
    """

        # Buscar el formulario
    form = db.query(Form).filter(Form.id == form_id).first()
        
    if not form:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Form with id {form_id} not found"
            )
        
        # Actualizar el estado
    form.is_enabled = is_enabled
    db.commit()
    db.refresh(form)

    resultado = {
            "message": f"Form {'enabled' if is_enabled else 'disabled'} successfully",
            "form_id": form.id,
            "title": form.title,
            "is_enabled": form.is_enabled,
            "form_status": form.form_status.value if form.form_status else None,
        }
    # Habilitar no publica: un borrador habilitado sigue sin salir en
    # Diligenciar, porque las listas excluyen los borradores. Se dice aquí
    # para que quien lo habilita no crea que ya se puede usar (informe
    # 22-nov, 4.4). No se publica solo, porque publicar tiene su propio paso.
    if is_enabled and form.form_status in (FormStatus.borrador, FormStatus.enviado):
        resultado["aviso"] = (
            "El formato quedó habilitado, pero sigue en "
            + ("borrador" if form.form_status == FormStatus.borrador else "revisión")
            + ": publícalo para que se pueda diligenciar."
        )
    return resultado
        

def crear_palabras_clave_service(data: PalabrasClaveCreate, db: Session):
    """
    Crea un nuevo registro en la tabla form_palabras_clave.
    """
    keywords_str = ",".join([k.strip() for k in data.keywords if k.strip()])

    nueva_palabra = PalabrasClave(
        form_id=data.form_id,
        keywords=keywords_str
    )

    db.add(nueva_palabra)
    db.commit()
    db.refresh(nueva_palabra)

    return nueva_palabra

def create_bitacora_log_simple(db: Session, data: BitacoraLogsSimpleCreate, current_user: User):
    """
    Crea un registro en la tabla bitacora_logs_simple.
    """
    registrado_por = f"{current_user.name} - {current_user.num_document}"

    new_log = BitacoraLogsSimple(
        clasificacion=data.clasificacion,
        titulo=data.titulo,
        fecha=data.fecha,
        hora=data.hora,
        ubicacion=data.ubicacion,
        participantes=data.participantes,
        descripcion=data.descripcion,
        archivos=json.dumps(data.archivos) if data.archivos else None,
        registrado_por=registrado_por
    )

    try:
        db.add(new_log)
        db.commit()
        db.refresh(new_log)
        return new_log
    except IntegrityError as e:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Error de integridad en base de datos: {str(e.orig)}"
        )
    except Exception as e:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error creando registro: {str(e)}"
        )
    
def get_all_bitacora_eventos(db: Session):
    """
    Obtiene todos los registros de la tabla bitacora_eventos.
    """
    try:
        logs = db.query(BitacoraLogsSimple).order_by(BitacoraLogsSimple.created_at.desc()).all()
        return logs
    except Exception as e:
        logger.error(f"⚠️ Error al obtener bitácora: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Error al obtener los registros de bitácora."
        )
    
def get_bitacora_eventos_by_user(db: Session, current_user: User):
    """
    Obtiene los eventos donde el usuario autenticado:
    - Es el creador (registrado_por)
    - O aparece como participante (campo participantes, CSV de identificadores)

    Formato real en BD (ver crud.create_bitacora_log_simple:6842 y
    ButtonEventModal.tsx:432):
      - registrado_por: "Nombre Apellido - {num_document}"
      - participantes:  CSV con ', ' separator de "Nombre Apellido - {num_document}"

    SECURITY (fix #2 auditoría 28-may-2026 + fix de matching 29-may-2026):
      - registrado_por se compara contra el label exacto y como fallback contra
        sufijo "- {num_document}" (por si cambió el nombre).
      - participantes: se agrega ', ' al final del campo y se busca
        "%- {num_document}, %" para garantizar token completo y evitar leak
        entre num_document que son substring uno del otro.
    """
    me_doc = str(current_user.num_document or "").strip()
    if not me_doc:
        return []
    me_label = f"{current_user.name} - {me_doc}"
    # Auditoría 3-dic, W-A5: el documento va escapado. Sin esto, un
    # num_document "%" volvía el patrón "%- %" y traía TODOS los eventos.
    doc_like = me_doc.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    suffix_pattern = f"%- {doc_like}"

    participants_with_trailing = func.concat(
        func.coalesce(BitacoraLogsSimple.participantes, ''),
        ', '
    )

    # Prueba de usuario novato 16-dic (B1): la pantalla guarda a los
    # participantes SOLO con el nombre ("Recibidor Prueba"), sin "- cédula", y
    # con el patrón de arriba nunca les salía el evento. Se reconoce también el
    # nombre exacto como token completo de la lista (", " a ambos lados).
    # Límite conocido: dos personas con el mismo nombre exacto se ven los
    # eventos donde las nombraron.
    from sqlalchemy import false as sa_false
    me_name = str(current_user.name or "").strip()
    name_like = me_name.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    participants_wrapped = func.concat(', ', func.coalesce(BitacoraLogsSimple.participantes, ''), ', ')
    por_nombre = (participants_wrapped.like(f"%, {name_like}, %", escape="\\")
                  if me_name else sa_false())

    try:
        logs = (
            db.query(BitacoraLogsSimple)
            .filter(
                or_(
                    BitacoraLogsSimple.registrado_por == me_label,
                    BitacoraLogsSimple.registrado_por.like(suffix_pattern, escape="\\"),
                    participants_with_trailing.like(f"%- {doc_like}, %", escape="\\"),
                    por_nombre,
                )
            )
            .order_by(BitacoraLogsSimple.created_at.desc())
            .all()
        )

        # 🔹 Eliminar duplicados por si un usuario aparece en ambos roles
        unique_logs = {log.id: log for log in logs}.values()

        return list(unique_logs)

    except Exception as e:
        logger.error(f"⚠️ Error al obtener bitácora del usuario: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Error al obtener los registros de bitácora del usuario."
        )
    
def get_all_bitacora_formatos(db: Session):
    """
    Obtiene todos los registros de la bitácora con:
    - Formato (título)
    - Categoría del formato
    - Usuario que respondió
    - Preguntas y respuestas asociadas

    Auditoría 20-nov #8: antes hacía 6 consultas por registro y, dentro del
    ciclo, `logger.info(data)` escribía la lista acumulada completa en cada
    vuelta (cuadrático); con la base de SFI pasaba de 90 s. Ahora son 4
    consultas en total y la salida es la misma.
    """
    filas = (
        db.query(
            RelationBitacora.id,
            RelationBitacora.created_at,
            Response.form_id,
            User.id.label("uid"),
            User.name.label("usuario"),
            Form.id.label("fid"),
            Form.title.label("formato"),
            Form.id_category,
            FormCategory.name.label("categoria"),
        )
        .join(Response, Response.id == RelationBitacora.id_response)
        .outerjoin(User, User.id == Response.user_id)
        .outerjoin(Form, Form.id == Response.form_id)
        .outerjoin(FormCategory, FormCategory.id == Form.id_category)
        .order_by(RelationBitacora.id)
        .all()
    )
    if not filas:
        return []

    # Preguntas y respuestas de todos los registros, en una sola consulta.
    qa_por_rel = {}
    for qa in (
        db.query(
            QuestionAndAnswerBitacora.id_relation_bitacora,
            QuestionAndAnswerBitacora.question,
            QuestionAndAnswerBitacora.answer,
        )
        .filter(QuestionAndAnswerBitacora.id_relation_bitacora.in_([f.id for f in filas]))
        .order_by(QuestionAndAnswerBitacora.id)
    ):
        qa_por_rel.setdefault(qa.id_relation_bitacora, []).append(
            {"pregunta": qa.question, "respuesta": qa.answer}
        )

    # Palabras clave por formato (la primera fila de cada uno, como antes).
    palabras_por_form = {}
    form_ids = {f.fid for f in filas if f.fid is not None}
    if form_ids:
        for pc in (
            db.query(PalabrasClave.form_id, PalabrasClave.keywords)
            .filter(PalabrasClave.form_id.in_(form_ids))
            .order_by(PalabrasClave.id)
        ):
            if pc.form_id not in palabras_por_form:
                palabras_por_form[pc.form_id] = pc.keywords.split(",") if pc.keywords else []

    return [
        {
            "id": f.id,
            "formato": f.formato if f.fid is not None else "Desconocido",
            "categoria_form": f.categoria or "Sin categoría",
            "usuario": f.usuario if f.uid is not None else "Anónimo",
            "respuestas": qa_por_rel.get(f.id, []),
            "palabras_clave": palabras_por_form.get(f.fid, []) if f.fid is not None else [],
            "created_at": f.created_at,
        }
        for f in filas
    ]

# def atender_y_finalizar_service(evento_id: int, usuario: str, num_document: str, db: Session):
#     """Marca un evento como atendido y finalizado por un usuario."""
#     evento = db.query(BitacoraLogsSimple).filter(BitacoraLogsSimple.id == evento_id).first()

#     if not evento:
#         raise ValueError("Evento no encontrado")

#     if not usuario or not num_document:
#         raise ValueError("Datos del usuario incompletos")

#     try:
#         evento.estado = EstadoEvento.finalizado
#         evento.atendido_por = f"{usuario} - {num_document}"
#         evento.updated_at = datetime.utcnow()

#         db.commit()
#         db.refresh(evento)
#         return evento
#     except Exception as e:
#         db.rollback()
#         raise RuntimeError(f"Error al actualizar el evento: {e}")
    
def reabrir_evento_service(evento_id: int, usuario: str, num_document: str, db: Session):
    """Cambia el estado del evento a 'pendiente' y registra quién lo reabrió."""
    evento = db.query(BitacoraLogsSimple).filter(BitacoraLogsSimple.id == evento_id).first()

    if not evento:
        raise ValueError("Evento no encontrado")

    if evento.estado == EstadoEvento.pendiente:
        raise ValueError("El evento ya está en estado pendiente")

    try:
        evento.estado = EstadoEvento.pendiente
        evento.atendido_por = f"{usuario} - {num_document}"
        evento.updated_at = datetime.utcnow()

        db.commit()
        db.refresh(evento)
        return evento
    except Exception as e:
        db.rollback()
        raise RuntimeError(f"Error al reabrir el evento: {e}")


def response_bitacora_log_simple(db: Session, log_data, current_user, evento_id: int):
    """
    Marca un evento como atendido y crea una respuesta asociada.
    """

    # 1️⃣ Buscar el evento original
    evento = db.query(BitacoraLogsSimple).filter(BitacoraLogsSimple.id == evento_id).first()
    if not evento:
        raise HTTPException(status_code=404, detail="Evento original no encontrado")

    # 2️⃣ Marcar el evento original como respondido
    evento.estado = EstadoEvento.respondido
    evento.atendido_por = f"{current_user.name} - {current_user.num_document}"
    evento.updated_at = datetime.utcnow()

    # 3️⃣ Determinar los participantes del nuevo evento
    # Autor original del evento
    participante_original = evento.registrado_por

    # Participantes enviados desde el front (puede venir en string, lista, o None)
    participantes_nuevos = []

    if log_data.participantes:
        # Si viene como string, convertir en lista
        if isinstance(log_data.participantes, str):
            # Si es un string separado por comas, lo convertimos
            participantes_nuevos = [p.strip() for p in log_data.participantes.split(",") if p.strip()]
        elif isinstance(log_data.participantes, list):
            participantes_nuevos = log_data.participantes

    # Agregar el autor original si no está ya incluido
    if participante_original not in participantes_nuevos:
        participantes_nuevos.append(participante_original)

    # Convertir a string final (unificado por comas)
    participantes_final = ", ".join(participantes_nuevos)

    # 4️⃣ Crear el nuevo evento como respuesta
    nueva_respuesta = BitacoraLogsSimple(
        clasificacion=evento.clasificacion,
        titulo=log_data.titulo,
        fecha=log_data.fecha,
        hora=log_data.hora,
        ubicacion=log_data.ubicacion,
        participantes=participantes_final,  # ✅ aquí va la lista actualizada
        descripcion=log_data.descripcion,
        archivos=json.dumps(log_data.archivos) if log_data.archivos else None,
        registrado_por=f"{current_user.name} - {current_user.num_document}",
        estado=EstadoEvento.pendiente,
        evento_responde_id=evento.id
    )

    db.add(nueva_respuesta)
    db.commit()
    db.refresh(nueva_respuesta)

    return {
        "evento_atendido": {
            "id": evento.id,
            "titulo": evento.titulo,
            "estado": evento.estado.value,
            "atendido_por": evento.atendido_por,
            "updated_at": evento.updated_at,
        },
        "respuesta_creada": {
            "id": nueva_respuesta.id,
            "clasificacion": nueva_respuesta.clasificacion,
            "titulo": nueva_respuesta.titulo,
            "estado": nueva_respuesta.estado.value,
            "registrado_por": nueva_respuesta.registrado_por,
            "participantes": nueva_respuesta.participantes,  # ✅ mostramos resultado final
            "evento_responde_id": nueva_respuesta.evento_responde_id,
            "created_at": nueva_respuesta.created_at,
        },
    }

def finalizar_conversacion_completa(db: Session, evento_id: int, usuario: str):
    """
    Finaliza toda una conversación (evento raíz y todas sus respuestas).
    """
    # Buscar el evento base
    evento = db.query(BitacoraLogsSimple).filter(BitacoraLogsSimple.id == evento_id).first()
    if not evento:
        raise HTTPException(status_code=404, detail="Evento no encontrado")

    # Buscar el evento raíz (el primero de la conversación)
    evento_raiz = evento
    while evento_raiz.evento_responde_id:
        evento_raiz = (
            db.query(BitacoraLogsSimple)
            .filter(BitacoraLogsSimple.id == evento_raiz.evento_responde_id)
            .first()
        )
        if not evento_raiz:
            raise HTTPException(status_code=404, detail="Evento raíz no encontrado")

    # Buscar todos los eventos que pertenecen a esa conversación
    ids_conversacion = [evento_raiz.id]
    pendientes = [evento_raiz.id]
    while pendientes:
        actual_id = pendientes.pop(0)
        hijos = (
            db.query(BitacoraLogsSimple)
            .filter(BitacoraLogsSimple.evento_responde_id == actual_id)
            .all()
        )
        for hijo in hijos:
            ids_conversacion.append(hijo.id)
            pendientes.append(hijo.id)

    # Actualizar el estado de todos los eventos
    db.query(BitacoraLogsSimple).filter(BitacoraLogsSimple.id.in_(ids_conversacion)).update(
        {
            BitacoraLogsSimple.estado: EstadoEvento.finalizado,
            BitacoraLogsSimple.atendido_por: usuario,
            BitacoraLogsSimple.updated_at: datetime.utcnow(),
        },
        synchronize_session=False
    )
    db.commit()

    return {
        "message": f"Conversación finalizada correctamente. {len(ids_conversacion)} eventos actualizados.",
        "eventos_finalizados": ids_conversacion,
    }

def obtener_conversacion_completa(db: Session, evento_id: int):
    """
    Devuelve el evento raíz y todas sus respuestas (en orden de creación),
    incluyendo todos los campos relevantes y archivos adjuntos.
    """

    evento = db.query(BitacoraLogsSimple).filter(BitacoraLogsSimple.id == evento_id).first()
    if not evento:
        return None

    # 🔁 Si este evento es una respuesta, buscamos la raíz
    while evento.evento_responde_id:
        evento = db.query(BitacoraLogsSimple).filter(BitacoraLogsSimple.id == evento.evento_responde_id).first()

    # 🧩 Función recursiva para construir el árbol de respuestas
    def build_tree(ev: BitacoraLogsSimple):
        respuestas = (
            db.query(BitacoraLogsSimple)
            .filter(BitacoraLogsSimple.evento_responde_id == ev.id)
            .order_by(BitacoraLogsSimple.created_at.asc())
            .all()
        )

        # ✅ Normalizar archivos. La columna usa AutoJSON, así que normalmente
        #    ev.archivos ya viene como list. Para filas legacy puede venir como
        #    string JSON o como texto suelto. json.loads() sobre una list lanzaba
        #    TypeError (no JSONDecodeError) → 500 al ver la conversación.
        raw_archivos = ev.archivos
        if not raw_archivos:
            archivos = []
        elif isinstance(raw_archivos, list):
            archivos = raw_archivos
        elif isinstance(raw_archivos, str):
            try:
                parsed = json.loads(raw_archivos)
                archivos = parsed if isinstance(parsed, list) else [raw_archivos]
            except (json.JSONDecodeError, ValueError):
                archivos = [raw_archivos]
        else:
            archivos = []

        return {
            "id": ev.id,
            "clasificacion": ev.clasificacion,
            "titulo": ev.titulo,
            "descripcion": ev.descripcion,
            "fecha": ev.fecha,
            "hora": ev.hora,
            "ubicacion": ev.ubicacion,
            "participantes": ev.participantes,
            "registrado_por": ev.registrado_por,
            "atendido_por": ev.atendido_por,
            "estado": ev.estado.value if hasattr(ev.estado, "value") else ev.estado,
            "archivos": archivos,
            "created_at": ev.created_at,
            "updated_at": ev.updated_at,
            "respuestas": [build_tree(r) for r in respuestas],
        }

    return build_tree(evento)


def eliminar_evento_completo(db: Session, evento_id: int) -> int:
    """Elimina un evento de bitácora y TODAS sus respuestas (el árbol de la
    conversación que cuelga de ese evento). Borra de las hojas hacia la raíz
    para no violar la FK self-referencial. Devuelve cuántos eventos se borraron."""
    evento = db.query(BitacoraLogsSimple).filter(BitacoraLogsSimple.id == evento_id).first()
    if not evento:
        raise ValueError("Evento no encontrado")

    borrados = 0

    def _borrar_subarbol(eid: int):
        nonlocal borrados
        hijos = (
            db.query(BitacoraLogsSimple.id)
            .filter(BitacoraLogsSimple.evento_responde_id == eid)
            .all()
        )
        for (hid,) in hijos:
            _borrar_subarbol(hid)
        db.query(BitacoraLogsSimple).filter(BitacoraLogsSimple.id == eid).delete()
        borrados += 1

    _borrar_subarbol(evento_id)
    db.commit()
    return borrados


def get_palabras_clave_by_form(db: Session, form_id: int):
    return db.query(PalabrasClave).filter(PalabrasClave.form_id == form_id).first()


def get_all_user_responses_by_form_id_improved(db: Session, form_id: int):
    """
    Recupera respuestas estructuradas para Excel, manejando repetidores correctamente.
    Devuelve dos estructuras:
    - flat_data: Datos planos para tabla principal
    - repeater_data: Datos agrupados para repetidores
    """
    form = db.query(Form).filter(Form.id == form_id).first()
    if not form:
        return None

    questions = db.query(Question).join(Form.questions).filter(Form.id == form_id).all()
    question_map = {q.id: q for q in questions}

    # Solo diligenciamientos: las de aprobador cuelgan de ellos.
    responses = response_scope.only_submissions(db.query(Response).filter(Response.form_id == form_id))\
        .options(
            joinedload(Response.answers).joinedload(Answer.question),
            joinedload(Response.user)
        ).all()

    response_ids = [response.id for response in responses]
    histories = db.query(AnswerHistory).filter(AnswerHistory.response_id.in_(response_ids)).all()
    
    all_answer_ids = set()
    for history in histories:
        if history.previous_answer_id:
            all_answer_ids.add(history.previous_answer_id)
        all_answer_ids.add(history.current_answer_id)
    
    historical_answers = {}
    if all_answer_ids:
        historical_answer_list = (
            db.query(Answer)
            .options(joinedload(Answer.question))
            .filter(Answer.id.in_(all_answer_ids))
            .all()
        )
        for answer in historical_answer_list:
            historical_answers[answer.id] = answer
    
    history_map = {}
    previous_answer_ids = set()
    
    for history in histories:
        history_map[history.current_answer_id] = history
        if history.previous_answer_id:
            previous_answer_ids.add(history.previous_answer_id)

    # ✅ MEJORADO: Separar preguntas normales de preguntas repetidoras
    flat_data = []
    repeater_data = {}
    counter = 1

    for response in responses:
        current_answers = [
            answer for answer in response.answers 
            if answer.id not in previous_answer_ids
        ]
        
        # Separar respuestas normales y de repetidores
        normal_answers = {}
        repeater_answers_grouped = {}
        
        for answer in current_answers:
            q_text = answer.question.question_text
            question_type = answer.question.question_type
            
            # Verificar si es respuesta de un repetidor
            # (Un repetidor tiene múltiples respuestas para la misma question_id en una response)
            answer_count = sum(
                1 for a in current_answers 
                if a.question_id == answer.question_id
            )
            
            is_repeater = answer_count > 1
            
            if is_repeater:
                # Agrupar respuestas de repetidor
                if q_text not in repeater_answers_grouped:
                    repeater_answers_grouped[q_text] = []
                repeater_answers_grouped[q_text].append({
                    'text': answer.answer_text or answer.file_path or '',
                    'type': question_type,
                    'form_design_id': answer.form_design_element_id
                })
            else:
                # Respuesta normal
                answer_value = answer.answer_text or answer.file_path or ""
                
                if question_type == "location" and answer.answer_text:
                    location_data = parse_location_answer(answer.answer_text)
                    for key, value in location_data.items():
                        column_name = f"{q_text} - {key.replace('_', ' ').title()}"
                        normal_answers[column_name] = str(value)
                else:
                    normal_answers[q_text] = answer_value
        
        # Crear fila principal
        row = {
            "Registro #": counter,
            "Nombre": response.user.name,
            "Documento": response.user.num_document,
        }
        counter += 1
        
        # Agregar respuestas normales
        row.update(normal_answers)
        
        # Agregar información de repetidores
        repeater_summary = {}
        for repeater_name, answers_list in repeater_answers_grouped.items():
            repeater_summary[f"{repeater_name} (# registros)"] = len(answers_list)
            repeater_data.setdefault(f"DETALLES: {repeater_name}", []).append({
                'user_name': response.user.name,
                'documento': response.user.num_document,
                'registro_principal': row["Registro #"],
                'datos': answers_list
            })
        
        row.update(repeater_summary)
        row["Fecha de Envío"] = response.submitted_at.strftime("%Y-%m-%d %H:%M:%S") if response.submitted_at else ""
        
        flat_data.append(row)

    # Obtener todas las claves
    fixed_keys = ["Registro #", "Nombre", "Documento"]
    question_keys = sorted({key for row in flat_data for key in row if key not in fixed_keys + ["Fecha de Envío"]})
    all_keys = fixed_keys + question_keys + ["Fecha de Envío"]

    for row in flat_data:
        for key in all_keys:
            row.setdefault(key, "")

    return {
        "total_responses": len(flat_data),
        "form_id": form.id,
        "form_title": form.title,
        "questions": all_keys,
        "data": flat_data,
        "repeater_data": repeater_data  # ✅ NUEVO
    }


def generate_excel_with_repeaters(data: dict) -> BytesIO:
    """
    Genera un Excel mejorado con:
    - Hoja principal con respuestas normales
    - Hojas adicionales para cada repetidor
    
    ✅ MANTIENE EL MISMO NOMBRE DE ENDPOINT
    """
    
    # ===== FUNCIÓN HELPER PARA LIMPIAR NOMBRES DE HOJAS =====
    def clean_sheet_name(name: str) -> str:
        """
        Limpia el nombre de la hoja removiendo caracteres inválidos de Excel
        y limitando la longitud a 31 caracteres.
        
        Caracteres no permitidos: : \\ / ? * [ ]
        """
        # Caracteres no permitidos en nombres de hojas de Excel
        invalid_chars = [':', '\\', '/', '?', '*', '[', ']']
        
        # Reemplazar caracteres inválidos con guión bajo
        cleaned_name = name
        for char in invalid_chars:
            cleaned_name = cleaned_name.replace(char, '_')
        
        # Remover espacios extras y limitar a 31 caracteres
        cleaned_name = cleaned_name.strip()
        
        # Si el nombre queda vacío, usar un nombre por defecto
        if not cleaned_name:
            cleaned_name = "Hoja"
        
        # Limitar a 31 caracteres (límite de Excel)
        return cleaned_name[:31]
    
    wb = Workbook()
    wb.remove(wb.active)  # Eliminar hoja por defecto
    
    # ===== ESTILOS =====
    header_fill = PatternFill(start_color="12A0AF", end_color="12A0AF", fill_type="solid")
    header_font = Font(bold=True, color="FFFFFF", size=11)
    repeater_fill = PatternFill(start_color="E8F4F8", end_color="E8F4F8", fill_type="solid")
    repeater_font = Font(bold=True, color="00498C", size=10)
    border = Border(
        left=Side(style='thin'),
        right=Side(style='thin'),
        top=Side(style='thin'),
        bottom=Side(style='thin')
    )
    
    # ===== HOJA PRINCIPAL =====
    # CAMBIO: Usar clean_sheet_name para la hoja principal también
    ws_main = wb.create_sheet(clean_sheet_name("Respuestas de Usuarios"), 0)
    
    # Escribir encabezados
    for col_idx, header in enumerate(data["questions"], 1):
        cell = ws_main.cell(row=1, column=col_idx, value=header)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = border
    
    # Escribir datos
    for row_idx, row_data in enumerate(data["data"], 2):
        for col_idx, header in enumerate(data["questions"], 1):
            value = row_data.get(header, "")
            cell = ws_main.cell(row=row_idx, column=col_idx, value=value)
            cell.border = border
            cell.alignment = Alignment(horizontal="left", vertical="top", wrap_text=True)
    
    # Ajustar ancho de columnas
    for col_idx in range(1, len(data["questions"]) + 1):
        ws_main.column_dimensions[get_column_letter(col_idx)].width = 20
    
    # Ajustar altura de encabezado
    ws_main.row_dimensions[1].height = 40
    
    # ===== HOJAS PARA REPETIDORES =====
    for repeater_name, repeater_list in data.get("repeater_data", {}).items():
        if not repeater_list:
            continue
        
        # CAMBIO CRÍTICO: Usar clean_sheet_name en lugar de solo [:31]
        safe_sheet_name = clean_sheet_name(repeater_name)
        ws_repeater = wb.create_sheet(safe_sheet_name)
        
        # Encabezado de la hoja de repetidor
        ws_repeater.merge_cells('A1:E1')
        title_cell = ws_repeater['A1']
        title_cell.value = repeater_name  # Mantener el nombre completo en el título
        title_cell.font = repeater_font
        title_cell.fill = repeater_fill
        title_cell.alignment = Alignment(horizontal="left", vertical="center")
        
        # Encabezados de tabla
        headers = ["Usuario", "Documento", "Reg. Principal", "Campo", "Valor"]
        for col_idx, header in enumerate(headers, 1):
            cell = ws_repeater.cell(row=2, column=col_idx, value=header)
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(horizontal="center", vertical="center")
            cell.border = border
        
        # Datos del repetidor
        row_idx = 3
        for repeater_entry in repeater_list:
            user_name = repeater_entry['user_name']
            documento = repeater_entry['documento']
            registro_principal = repeater_entry['registro_principal']
            datos = repeater_entry['datos']
            
            # Una fila por cada dato en el repetidor
            for idx, dato in enumerate(datos):
                col_idx = 1
                # Usuario
                cell = ws_repeater.cell(row=row_idx, column=col_idx, value=user_name if idx == 0 else "")
                cell.border = border
                col_idx += 1
                
                # Documento
                cell = ws_repeater.cell(row=row_idx, column=col_idx, value=documento if idx == 0 else "")
                cell.border = border
                col_idx += 1
                
                # Registro Principal
                cell = ws_repeater.cell(row=row_idx, column=col_idx, value=registro_principal if idx == 0 else "")
                cell.border = border
                col_idx += 1
                
                # Campo (nombre del field)
                cell = ws_repeater.cell(row=row_idx, column=col_idx, value=f"Campo {idx + 1}")
                cell.border = border
                col_idx += 1
                
                # Valor
                cell = ws_repeater.cell(row=row_idx, column=col_idx, value=dato['text'])
                cell.border = border
                
                row_idx += 1
        
        # Ajustar ancho de columnas
        for col_idx in range(1, 6):
            ws_repeater.column_dimensions[get_column_letter(col_idx)].width = 25
    
    # Guardar en BytesIO
    output = BytesIO()
    wb.save(output)
    output.seek(0)
    
    return output

def get_answers_by_question_id(
    db: Session,
    question_id: int
):
    return (
        db.query(
            Answer.id.label("answer_id"),
            Answer.question_id,
            Answer.response_id,
            Response.form_id,
            Response.user_id,
            Answer.answer_text,
            Answer.file_path,
            Response.submitted_at
        )
        .join(Response, Response.id == Answer.response_id)
        .filter(Answer.question_id == question_id)
        .order_by(Response.submitted_at.desc())
        .all()
    )

def _build_movimiento_alias_groups(raw_groups, question_ids):
    """
    Valida y normaliza los alias de un movimiento (alias por movimiento, aislado).

    Reglas:
    - Cada question_id de un grupo debe pertenecer a los question_ids del movimiento.
    - Un mismo campo no puede estar en más de un alias.
    - El nombre del alias es obligatorio y único dentro del movimiento (case-insensitive).
    - Se ignoran los grupos sin campos asignados.

    Devuelve una lista de dicts lista para persistir en AutoJSON.
    """
    allowed = set(question_ids or [])
    seen_questions = set()
    seen_names = set()
    result = []

    for group in raw_groups or []:
        # Soporta pydantic model o dict
        if hasattr(group, "model_dump"):
            group = group.model_dump()
        elif hasattr(group, "dict"):
            group = group.dict()

        name = (group.get("name") or "").strip().upper()
        if not name:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Cada alias debe tener un nombre"
            )

        qids = []
        for qid in group.get("question_ids") or []:
            if qid not in allowed:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"El alias '{name}' incluye un campo que no pertenece al movimiento"
                )
            if qid in seen_questions:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Un campo no puede pertenecer a más de un alias"
                )
            seen_questions.add(qid)
            qids.append(qid)

        # Grupos vacíos se descartan silenciosamente
        if not qids:
            continue

        if name in seen_names:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"El nombre de alias '{name}' está repetido en el movimiento"
            )
        seen_names.add(name)

        description = group.get("description")
        if description is not None:
            description = description.strip().upper() or None

        result.append({
            "name": name,
            "description": description,
            "question_ids": qids
        })

    return result


def _build_movimiento_form_aliases(raw_aliases, form_ids):
    """
    Valida y normaliza los alias por FORMATO de un movimiento (aislado).

    Reglas:
    - Cada form_id del alias debe pertenecer a los form_ids del movimiento.
    - Un formato solo puede tener un alias (el último gana si se repite).
    - El alias es obligatorio (no vacío). Se ignoran los que queden vacíos.

    Devuelve una lista de dicts lista para persistir en AutoJSON.
    """
    allowed = set(form_ids or [])
    by_form = {}

    for item in raw_aliases or []:
        if hasattr(item, "model_dump"):
            item = item.model_dump()
        elif hasattr(item, "dict"):
            item = item.dict()

        form_id = item.get("form_id")
        alias = (item.get("alias") or "").strip()
        if not alias:
            continue
        if form_id not in allowed:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Un alias de formato apunta a un formato que no pertenece al movimiento"
            )
        by_form[form_id] = {"form_id": form_id, "alias": alias}

    return list(by_form.values())


def _build_movimiento_allowed_users(raw_ids, db: Session):
    """Normaliza y valida la lista de visores (user_ids) de un movimiento.

    Quita duplicados, ignora valores no enteros y verifica que cada usuario
    exista. Devuelve una lista de ints lista para persistir en AutoJSON.
    """
    ids = []
    seen = set()
    for uid in raw_ids or []:
        try:
            uid = int(uid)
        except (TypeError, ValueError):
            continue
        if uid in seen:
            continue
        seen.add(uid)
        ids.append(uid)

    if ids:
        existing = {u.id for u in db.query(User.id).filter(User.id.in_(ids)).all()}
        missing = [u for u in ids if u not in existing]
        if missing:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Uno o más usuarios autorizados no existen"
            )
    return ids


def create_form_movimiento(
    db: Session,
    movimiento: FormMovimientoBase,
    user_id: int
):
    try:
        # ✅ Validar formularios SOLO si vienen
        if movimiento.form_ids:
            existing_forms = db.query(Form.id).filter(
                Form.id.in_(movimiento.form_ids)
            ).all()

            if len(existing_forms) != len(movimiento.form_ids):
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Uno o más formularios no existen"
                )

        # ✅ Validar preguntas SOLO si vienen
        if movimiento.question_ids:
            existing_questions = db.query(Question.id).filter(
                Question.id.in_(movimiento.question_ids)
            ).all()

            if len(existing_questions) != len(movimiento.question_ids):
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Una o más preguntas no existen"
                )

        # ✅ Validar y normalizar alias_groups (alias por movimiento, aislado)
        alias_groups = _build_movimiento_alias_groups(
            getattr(movimiento, "alias_groups", None) or [],
            movimiento.question_ids or []
        )

        # ✅ Validar y normalizar alias por formato (aislado al movimiento)
        form_aliases = _build_movimiento_form_aliases(
            getattr(movimiento, "form_aliases", None) or [],
            movimiento.form_ids or []
        )

        # ✅ Visores autorizados (cualquier usuario existente)
        allowed_user_ids = _build_movimiento_allowed_users(
            getattr(movimiento, "allowed_user_ids", None) or [],
            db
        )

        db_movimiento = FormMovimientos(
            user_id=user_id,
            form_ids=movimiento.form_ids or [],        # ✅ nunca NULL
            question_ids=movimiento.question_ids or [],# ✅ nunca NULL
            alias_groups=alias_groups,                 # ✅ nunca NULL
            form_aliases=form_aliases,                 # ✅ nunca NULL
            allowed_user_ids=allowed_user_ids,         # ✅ nunca NULL
            title=movimiento.title,
            description=movimiento.description,
            id_category=movimiento.id_category,
            is_enabled=True
        )

        db.add(db_movimiento)
        db.commit()
        db.refresh(db_movimiento)

        return {
            "id": db_movimiento.id,
            "user_id": db_movimiento.user_id,
            "form_ids": db_movimiento.form_ids,
            "question_ids": db_movimiento.question_ids,
            "title": db_movimiento.title,
            "description": db_movimiento.description,
            "id_category": db_movimiento.id_category,
            "is_enabled": db_movimiento.is_enabled,
            "created_at": db_movimiento.created_at,
            "alias_groups": db_movimiento.alias_groups or [],
            "form_aliases": db_movimiento.form_aliases or [],
            "allowed_user_ids": db_movimiento.allowed_user_ids or []
        }

    except IntegrityError:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Error al crear el movimiento"
        )
    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error interno del servidor: {str(e)}"
        )

def update_form_movimiento(
    db: Session,
    movement_id: int,
    movimiento: FormMovimientoBase,
    user_id: int,
    is_admin: bool = False
):
    """
    Edita un movimiento existente: nombre, descripción, categoría, formatos,
    campos, alias por campo (alias_groups) y alias por formato (form_aliases).

    Permisos: solo el dueño del movimiento o un admin pueden editarlo.
    """
    try:
        db_movimiento = db.query(FormMovimientos).filter(
            FormMovimientos.id == movement_id
        ).first()

        if not db_movimiento:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Movimiento no encontrado"
            )

        if db_movimiento.user_id != user_id and not is_admin:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="No tienes permiso para editar este movimiento"
            )

        # ✅ Validar formularios SOLO si vienen
        if movimiento.form_ids:
            existing_forms = db.query(Form.id).filter(
                Form.id.in_(movimiento.form_ids)
            ).all()
            if len(existing_forms) != len(set(movimiento.form_ids)):
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Uno o más formularios no existen"
                )

        # ✅ Validar preguntas SOLO si vienen
        if movimiento.question_ids:
            existing_questions = db.query(Question.id).filter(
                Question.id.in_(movimiento.question_ids)
            ).all()
            if len(existing_questions) != len(set(movimiento.question_ids)):
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Una o más preguntas no existen"
                )

        # ✅ Validar y normalizar alias (por campo y por formato)
        alias_groups = _build_movimiento_alias_groups(
            getattr(movimiento, "alias_groups", None) or [],
            movimiento.question_ids or []
        )
        form_aliases = _build_movimiento_form_aliases(
            getattr(movimiento, "form_aliases", None) or [],
            movimiento.form_ids or []
        )
        allowed_user_ids = _build_movimiento_allowed_users(
            getattr(movimiento, "allowed_user_ids", None) or [],
            db
        )

        db_movimiento.form_ids = movimiento.form_ids or []
        db_movimiento.question_ids = movimiento.question_ids or []
        db_movimiento.alias_groups = alias_groups
        db_movimiento.form_aliases = form_aliases
        db_movimiento.allowed_user_ids = allowed_user_ids
        db_movimiento.title = movimiento.title
        db_movimiento.description = movimiento.description
        db_movimiento.id_category = movimiento.id_category

        db.commit()
        db.refresh(db_movimiento)

        return {
            "id": db_movimiento.id,
            "user_id": db_movimiento.user_id,
            "form_ids": db_movimiento.form_ids,
            "question_ids": db_movimiento.question_ids,
            "title": db_movimiento.title,
            "description": db_movimiento.description,
            "id_category": db_movimiento.id_category,
            "is_enabled": db_movimiento.is_enabled,
            "created_at": db_movimiento.created_at,
            "alias_groups": db_movimiento.alias_groups or [],
            "form_aliases": db_movimiento.form_aliases or [],
            "allowed_user_ids": db_movimiento.allowed_user_ids or []
        }

    except HTTPException:
        raise
    except IntegrityError:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Error al actualizar el movimiento"
        )
    except Exception as e:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error interno del servidor: {str(e)}"
        )


def get_all_form_movimientos_basic(db: Session):
    movimientos = (
        db.query(
            FormMovimientos.id,
            FormMovimientos.title,
            FormMovimientos.description
        )
        .order_by(FormMovimientos.created_at.desc())
        .all()
    )

    return [
        {
            "id": m.id,
            "title": m.title,
            "description": m.description
        }
        for m in movimientos
    ]

def get_pending_notification_rules(db: Session) -> List[Dict]:
    """
    Obtiene las reglas de notificación que deben enviarse hoy.

    Lógica:
    1. Busca reglas habilitadas (enabled = True)
    2. Calcula: fecha_notificacion = date_notification - time_alert (días)
    3. Si fecha_notificacion == HOY, debe enviarse
    4. ✅ NUEVO: Si la regla tiene `notification_email` (campos email_notification),
       el destinatario del correo es ese email. Si no, se usa `user.email`
       del response, como siempre.

    Returns:
        List[Dict]: Lista de diccionarios con la información para enviar emails
    """
    today = datetime.now().date()
    notifications_to_send = []

    # Obtener todas las reglas habilitadas con sus relaciones
    rules = db.query(RelationQuestionRule).filter(
        RelationQuestionRule.enabled == True,
        RelationQuestionRule.date_notification.isnot(None),
        RelationQuestionRule.time_alert.isnot(None),
        RelationQuestionRule.id_response.isnot(None)
    ).options(
        joinedload(RelationQuestionRule.related_response).joinedload(Response.user),
        joinedload(RelationQuestionRule.related_response).joinedload(Response.form),
        joinedload(RelationQuestionRule.question)
    ).all()

    logger.info(f"📊 Total de reglas habilitadas encontradas: {len(rules)}")

    for rule in rules:
        try:
            # Convertir time_alert a entero (días antes de notificar)
            days_before = int(rule.time_alert)

            # Calcular la fecha en que debe enviarse la notificación
            notification_date = rule.date_notification.date() - timedelta(days=days_before)

            logger.info(f"  🔍 Regla ID {rule.id}:")
            logger.info(f"      - Fecha límite: {rule.date_notification.date()}")
            logger.info(f"      - Días antes: {days_before}")
            logger.info(f"      - Fecha notificación: {notification_date}")
            logger.info(f"      - Hoy: {today}")

            # Verificar si hoy es el día de enviar la notificación
            if notification_date == today:
                response = rule.related_response

                if not response:
                    logger.warning(f"      ⚠️ No se encontró la respuesta asociada")
                    continue

                user = response.user
                form = response.form

                if not user or not form:
                    logger.warning(f"      ⚠️ No se encontró el usuario o formulario asociado")
                    continue

                # ═══════════════════════════════════════════════════════════════
                # ✅ NUEVO: Decidir el destinatario del correo
                # ───────────────────────────────────────────────────────────────
                # - Si la regla tiene `notification_email` → usarlo como destino
                #   (campo email_notification del formato)
                # - Si no → usar el `user.email` del response (comportamiento viejo)
                # ═══════════════════════════════════════════════════════════════
                custom_email = getattr(rule, "notification_email", None)
                if custom_email and str(custom_email).strip():
                    recipient_email = str(custom_email).strip()
                    is_custom_recipient = True
                    logger.info(f"      📮 Destinatario CUSTOM (email_notification): {recipient_email}")
                else:
                    recipient_email = user.email
                    is_custom_recipient = False
                    # Compromiso asignado a otra persona (informe 22-nov, 3.1):
                    # el aviso le llega a ella, no a quien diligenció.
                    asignado_id = getattr(rule, "assigned_to", None)
                    if asignado_id:
                        asignado = db.query(User).filter(User.id == asignado_id).first()
                        if asignado and asignado.email:
                            recipient_email = asignado.email
                    logger.info(f"      📮 Destinatario por defecto (user del response o asignado): {recipient_email}")

                # Calcular días restantes hasta la fecha límite
                days_remaining = (rule.date_notification.date() - today).days

                notification_data = {
                    'rule_id': rule.id,
                    'response_id': response.id,
                    'form_id': form.id,
                    'form_title': form.title,
                    'form_description': form.description or 'Sin descripción',
                    'user_id': user.id,
                    'user_name': user.name,

                    # ✅ Destinatario resuelto (custom o fallback al user del response)
                    'user_email': recipient_email,
                    'is_custom_recipient': is_custom_recipient,

                    # Datos de contacto del user que diligenció (siguen disponibles
                    # para el template del correo — nombre de quien debe responder)
                    'user_telephone': user.telephone,
                    'user_document': user.num_document,

                    'date_limit': rule.date_notification.date(),
                    'days_remaining': days_remaining,
                    'days_before_alert': days_before,
                    'question_text': (
                        rule.question.question_text
                        if rule.question else 'Pregunta no disponible'
                    ),

                    # ✅ Mensaje personalizado opcional que viene del frontend
                    'notification_message': getattr(rule, "notification_message", None),

                    'created_at': response.submitted_at
                }

                notifications_to_send.append(notification_data)
                logger.info(f"      ✅ Notificación agregada para {recipient_email}")
            else:
                logger.info(f"      ⏭️ No es el día de notificar (será: {notification_date})")

        except ValueError as e:
            logger.error(f"      ❌ Error al convertir time_alert '{rule.time_alert}' a entero: {e}")
            continue
        except Exception as e:
            logger.error(f"      ❌ Error procesando regla {rule.id}: {str(e)}")
            continue

    logger.info(f"\n📧 Total de notificaciones a enviar: {len(notifications_to_send)}")
    return notifications_to_send

def disable_notification_rule(db: Session, rule_id: int) -> bool:
    """
    Deshabilita una regla de notificación después de ser enviada.
    
    Args:
        db: Sesión de base de datos
        rule_id: ID de la regla a deshabilitar
    
    Returns:
        bool: True si se deshabilitó correctamente
    """
    try:
        rule = db.query(RelationQuestionRule).filter(
            RelationQuestionRule.id == rule_id
        ).first()
        
        if rule:
            rule.enabled = False
            db.commit()
            logger.info(f"✅ Regla ID {rule_id} deshabilitada correctamente")
            return True
        else:
            logger.warning(f"⚠️ No se encontró la regla ID {rule_id}")
            return False
            
    except Exception as e:
        db.rollback()
        logger.error(f"❌ Error al deshabilitar regla ID {rule_id}: {str(e)}")
        return False
    
def _reconstruct_repeated_ids(form_design: list, answers_list: list, repeated_question_ids: set):
    """
    Reconstruye el campo repeated_id en cada answer dict,
    SIN necesitar la columna en el modelo Answer.

    Usa 3 fuentes de información:
    1. form_design → hijos directos de cada repeater (element_id)
    2. form_design → linkExternalId de hijos (question_id)
    3. FormAnswer.is_repeated → questions marcadas como parte de repeater

    Args:
        form_design: Lista de elementos del diseño del formulario
        answers_list: Lista de dicts de answers (se modifica in-place)
        repeated_question_ids: Set de question_ids marcados como is_repeated en FormAnswer
    """
    # Paso 1: Encontrar todos los repeaters recursivamente
    repeaters = []

    def find_repeaters(items):
        for item in items:
            if item.get("type") == "repeater":
                repeaters.append(item)
            for child in (item.get("children") or []):
                find_repeaters([child])

    find_repeaters(form_design)

    if not repeaters:
        return  # No hay repeaters, nada que reconstruir

    # Paso 2: Construir mapas de pertenencia
    # element_id (UUID) → repeater_id
    element_to_repeater = {}
    # question_id (linkExternalId) → repeater_id
    question_to_repeater = {}

    for rep in repeaters:
        rep_id = rep.get("id")
        if not rep_id:
            continue
        for child in (rep.get("children") or []):
            child_id = child.get("id")
            if child_id:
                element_to_repeater[child_id] = rep_id
            link_id = child.get("linkExternalId")
            if link_id is not None:
                question_to_repeater[int(link_id)] = rep_id
            sqid = (child.get("props") or {}).get("sourceQuestionId")
            if sqid is not None:
                question_to_repeater[int(sqid)] = rep_id

    # Paso 3: Asignar repeated_id a cada answer
    for ans in answers_list:
        # Si ya tiene repeated_id (por si acaso), no sobreescribir
        if ans.get("repeated_id"):
            continue

        elem_id = ans.get("form_design_element_id")
        q_id = ans.get("question_id")

        # Prioridad 1: element_id es hijo directo del repeater
        if elem_id and elem_id in element_to_repeater:
            ans["repeated_id"] = element_to_repeater[elem_id]
            continue

        # Prioridad 2: question_id matchea linkExternalId de un hijo
        if q_id is not None and q_id in question_to_repeater:
            ans["repeated_id"] = question_to_repeater[q_id]
            continue

        # Prioridad 3: question está marcada como is_repeated en FormAnswer
        if q_id is not None and q_id in repeated_question_ids:
            if len(repeaters) == 1:
                # Solo hay un repeater → asignar directamente
                ans["repeated_id"] = repeaters[0].get("id")
            else:
                # Múltiples repeaters → asignar al primero (heurística)
                # TODO: mejorar con proximidad en form_design si es necesario
                ans["repeated_id"] = repeaters[0].get("id")


# ═══════════════════════════════════════════════════════════════
# FUNCIÓN AUXILIAR: Obtener question_ids repetidos desde FormAnswer
# ═══════════════════════════════════════════════════════════════

def _get_repeated_question_ids(db, form_id: int) -> set:
    """
    Consulta FormAnswer para obtener los question_id marcados como is_repeated.
    """
    from app.models import FormAnswer

    form_answers = (
        db.query(FormAnswer.question_id)
        .filter(
            FormAnswer.form_id == form_id,
            FormAnswer.is_repeated == True
        )
        .all()
    )
    return {fa.question_id for fa in form_answers}


# ═══════════════════════════════════════════════════════════════
# FUNCIÓN AUXILIAR: Serializar answers del ORM al formato del exportador
# ═══════════════════════════════════════════════════════════════

def _serial_de_archivo(ans) -> str:
    """Serial que se le generó al archivo de una answer, o "" si no tiene.

    Va con `try` porque `_serialize_answers` lo llaman varios exportadores y no
    todos cargan la relación por adelantado; si la sesión ya se cerró, el PDF no
    se puede caer por un dato decorativo."""
    try:
        serial = getattr(ans, "file_serial", None)
        return getattr(serial, "serial", "") or ""
    except Exception:
        return ""


def _serialize_answers(answers_orm, db, form_id: int, form_design: list) -> list:
    """
    Convierte answers ORM a dicts y reconstruye repeated_id.
    """
    answers = []
    for ans in answers_orm:
        answers.append({
            "id_answer":              ans.id,
            "question_id":            ans.question_id,
            "question_text":          ans.question.question_text if ans.question else "",
            "question_type":          (
                ans.question.question_type.value
                if ans.question and ans.question.question_type
                else "text"
            ),
            "answer_text":            ans.answer_text,
            "file_path":              ans.file_path or "",
            # Serial del archivo (tabla `answer_file_serials`). Va vacío cuando
            # la answer no tiene archivo o nadie le generó serial.
            "file_serial":            _serial_de_archivo(ans),
            "repeated_id":            None,  # Se reconstruye abajo
            "form_design_element_id": getattr(ans, "form_design_element_id", None),
            # Estas dos columnas existen en la tabla y los exportadores YA las
            # saben usar, pero nadie se las pasaba:
            #   - repeater_row_index dice a que fila pertenece cada dato. Sin
            #     ella las filas se arman contando entradas por columna, asi
            #     que una columna con una entrada de mas inventa filas y corre
            #     los datos.
            #   - parent_repeated_id marca lo que pertenece a un sub-repetidor.
            #     Sin ella esas respuestas se colaban como filas del padre.
            "repeater_row_index":     getattr(ans, "repeater_row_index", None),
            "parent_repeated_id":     getattr(ans, "parent_repeated_id", None),
        })

    # Reconstruir repeated_id
    repeated_qids = _get_repeated_question_ids(db, form_id)
    _reconstruct_repeated_ids(form_design, answers, repeated_qids)

    return answers


# ═══════════════════════════════════════════════════════════════
# FUNCIÓN AUXILIAR: Extraer style_config del form_design
# ═══════════════════════════════════════════════════════════════

def _extract_style_config(form_design: list):
    """Extrae el style_config del form_design."""
    for item in form_design:
        props = item.get("props") or {}
        if props.get("styleConfig"):
            return props["styleConfig"]
        if item.get("headerTable") and not item.get("type"):
            return item
    return None

    
def sanitize_template_design(design: list) -> list:
    """
    Limpia el diseño para uso como plantilla:
    - Regenera todos los UUIDs (id)
    - Elimina linkExternalId e id_question (vínculos al formulario original)
    - Preserva estructura, props, estilos y relaciones parent-child
    - Procesa recursivamente layouts y sus hijos
    """
    id_mapping = {}

    def process_item(item: dict) -> dict:
        if not isinstance(item, dict):
            return item

        new_item = copy.deepcopy(item)

        # Solo procesar items con 'type' (no el styleConfig global)
        if 'type' not in new_item:
            return new_item

        # Regenerar UUID
        old_id = new_item.get('id')
        new_id = str(uuid4())
        if old_id:
            id_mapping[old_id] = new_id
        new_item['id'] = new_id

        # Actualizar parentId si existe
        if new_item.get('parentId') and new_item['parentId'] in id_mapping:
            new_item['parentId'] = id_mapping[new_item['parentId']]

        # Eliminar vínculos a preguntas del formulario original
        new_item.pop('linkExternalId', None)
        new_item.pop('id_question', None)

        # Procesar hijos recursivamente
        if 'children' in new_item and isinstance(new_item['children'], list):
            new_item['children'] = [process_item(child) for child in new_item['children']]

        # Layouts dentro de un repetidor (props.grupos, 23-dic): nombran a sus
        # campos por id, así que se pasan a los ids nuevos. Sin esto, la copia
        # quedaba con los campos sueltos.
        grupos = (new_item.get('props') or {}).get('grupos')
        if new_item.get('type') == 'repeater' and isinstance(grupos, list):
            new_item['props']['grupos'] = [
                {**g, 'id': str(uuid4()),
                 'campos': [id_mapping.get(c, c) for c in (g.get('campos') or [])]}
                if isinstance(g, dict) else g
                for g in grupos
            ]

        return new_item

    return [process_item(item) for item in design]


def create_template_service(db: Session, user_id: int, data) -> FormTemplate:
    """Crea una nueva plantilla desde un formulario existente o diseño directo."""
    design = []

    if data.source_form_id:
        form = db.query(Form).filter(Form.id == data.source_form_id).first()
        if not form:
            raise HTTPException(status_code=404, detail="Source form not found")
        if form.form_design:
            design = copy.deepcopy(form.form_design)
    elif data.template_design:
        design = copy.deepcopy(data.template_design)
    else:
        raise HTTPException(
            status_code=400,
            detail="Must provide either source_form_id or template_design"
        )

    # SECURITY (ID-035): rechazar JSON profundamente anidado antes de procesar.
    _assert_design_depth(design)

    design = sanitize_template_design(design)

    template = FormTemplate(
        user_id=user_id,
        name=data.name,
        description=data.description,
        id_category=data.id_category,
        tags=data.tags or [],
        scope=TemplateScope(data.scope) if data.scope else TemplateScope.private,
        template_design=design,
    )

    db.add(template)
    db.commit()
    db.refresh(template)

    # Cargar relación category para la respuesta
    if template.id_category:
        db.refresh(template, ['category'])

    return template


def list_templates_service(
    db: Session,
    user_id: int,
    id_category: int = None,
    search: str = None,
    scope_filter: str = None,
    skip: int = 0,
    limit: int = 50
) -> list:
    """Lista plantillas accesibles para el usuario actual."""
    query = db.query(FormTemplate).options(
        joinedload(FormTemplate.category)
    ).filter(
        FormTemplate.is_enabled == True,
        or_(
            FormTemplate.user_id == user_id,
            FormTemplate.scope == TemplateScope.company,
            FormTemplate.scope == TemplateScope.public,
        )
    )

    if id_category:
        query = query.filter(FormTemplate.id_category == id_category)

    if search:
        search_term = f"%{search}%"
        query = query.filter(
            or_(
                FormTemplate.name.ilike(search_term),
                FormTemplate.description.ilike(search_term),
            )
        )

    if scope_filter:
        query = query.filter(FormTemplate.scope == scope_filter)

    return query.order_by(FormTemplate.updated_at.desc()).offset(skip).limit(limit).all()


def get_template_detail_service(db: Session, template_id: int, user_id: int) -> FormTemplate:
    """Obtiene el detalle completo de una plantilla incluyendo su diseño."""
    template = db.query(FormTemplate).options(
        joinedload(FormTemplate.category)
    ).filter(
        FormTemplate.id == template_id,
        FormTemplate.is_enabled == True
    ).first()

    if not template:
        raise HTTPException(status_code=404, detail="Template not found")

    if template.user_id != user_id and template.scope == TemplateScope.private:
        raise HTTPException(status_code=403, detail="Access denied")

    return template


def apply_template_service(db: Session, template_id: int, user_id: int) -> list:
    """Aplica una plantilla: devuelve diseño con UUIDs frescos e incrementa usage_count."""
    template = get_template_detail_service(db, template_id, user_id)

    template.usage_count = (template.usage_count or 0) + 1
    db.commit()

    return sanitize_template_design(copy.deepcopy(template.template_design))


def update_template_service(db: Session, template_id: int, user_id: int, data) -> FormTemplate:
    """Actualiza metadatos o diseño de una plantilla propia."""
    template = db.query(FormTemplate).filter(
        FormTemplate.id == template_id,
        FormTemplate.user_id == user_id,
        FormTemplate.is_enabled == True
    ).first()

    if not template:
        raise HTTPException(status_code=404, detail="Template not found or access denied")

    if data.name is not None:
        template.name = data.name
    if data.description is not None:
        template.description = data.description
    if data.id_category is not None:
        template.id_category = data.id_category
    if data.tags is not None:
        template.tags = data.tags
    if data.scope is not None:
        template.scope = TemplateScope(data.scope)
    if data.template_design is not None:
        template.template_design = sanitize_template_design(data.template_design)

    db.commit()
    db.refresh(template)
    return template


def delete_template_service(db: Session, template_id: int, user_id: int) -> bool:
    """Elimina (soft-delete) una plantilla propia."""
    template = db.query(FormTemplate).filter(
        FormTemplate.id == template_id,
        FormTemplate.user_id == user_id
    ).first()

    if not template:
        raise HTTPException(status_code=404, detail="Template not found or access denied")

    template.is_enabled = False
    db.commit()
    return True

    
def get_category_approvals(
    db: Session,
    category_id: int,
    only_active: bool = True
) -> List[CategoryApproval]:
    """Obtiene los aprobadores de una categoría."""
    query = db.query(CategoryApproval).options(
        joinedload(CategoryApproval.user)
    ).filter(
        CategoryApproval.category_id == category_id
    )

    if only_active:
        query = query.filter(CategoryApproval.is_active == True)

    return query.order_by(CategoryApproval.sequence_number).all()


# ─── Herencia de la cadena de carpeta (informe 22-nov, 4.3) ──────
# El manual dice que los formatos de una carpeta heredan su cadena, pero la
# copia solo pasaba al mover un formato de carpeta: si después se agregaba,
# quitaba o reordenaba un aprobador de la carpeta, los formatos que ya
# estaban dentro no se enteraban.
#
# Ahora, cada cambio en los aprobadores de la carpeta se aplica a los formatos
# que la HEREDAN: los que no tienen aprobadores, o los que tienen exactamente
# la cadena que tenía la carpeta antes del cambio (mismos aprobadores, orden,
# obligatoriedad, plazo, firma y modo). Un formato con cadena propia no se
# toca. Solo se reemplazan las filas de aprobador: los recibidores del formato
# se quedan. Si un recibidor cuelga de un aprobador que la carpeta quitó, el
# formato tampoco se toca, para no dejar a ese recibidor colgando de nadie.
# Las respuestas ya enviadas no cambian: su cadena se copió al enviarlas.

def _cadena_de_carpeta(db: Session, category_id: int) -> tuple:
    filas = db.query(CategoryApproval).filter(
        CategoryApproval.category_id == category_id,
        CategoryApproval.is_active == True,
    ).order_by(CategoryApproval.sequence_number, CategoryApproval.user_id).all()
    return tuple(
        (a.user_id, a.sequence_number, bool(a.is_mandatory), a.deadline_days,
         a.firm_mode or "button", a.firm_source_question_id)
        for a in filas
    )


def _cadena_de_formato(db: Session, form_id: int) -> tuple:
    filas = db.query(FormApproval).filter(
        FormApproval.form_id == form_id,
        FormApproval.is_active == True,
        FormApproval.participant_role == "approver",
    ).order_by(FormApproval.sequence_number, FormApproval.user_id).all()
    return tuple(
        (a.user_id, a.sequence_number, bool(a.is_mandatory), a.deadline_days,
         a.firm_mode or "button", a.firm_source_question_id)
        for a in filas
    )


def formatos_que_heredan_carpeta(db: Session, category_id: int) -> dict:
    """Foto ANTES de cambiar la carpeta: {"heredan": [form_id], "propia": [form_id]}."""
    categoria = db.query(FormCategory).filter(FormCategory.id == category_id).first()
    modo_carpeta = (getattr(categoria, "approval_mode", None) or "sequential") if categoria else "sequential"
    cadena = _cadena_de_carpeta(db, category_id)
    heredan, propia = [], []
    for form in db.query(Form).filter(Form.id_category == category_id).all():
        de_formato = _cadena_de_formato(db, form.id)
        if not de_formato or (
            de_formato == cadena and (form.approval_mode or "sequential") == modo_carpeta
        ):
            heredan.append(form.id)
        else:
            propia.append(form.id)
    return {"heredan": heredan, "propia": propia}


def aplicar_cadena_de_carpeta(db: Session, category_id: int, form_ids: list) -> dict:
    """Copia la cadena ACTUAL de la carpeta a esos formatos. No hace commit."""
    categoria = db.query(FormCategory).filter(FormCategory.id == category_id).first()
    if not categoria or not form_ids:
        return {"actualizados": [], "omitidos": []}
    modo = getattr(categoria, "approval_mode", None) or "sequential"
    aprobadores = db.query(CategoryApproval).filter(
        CategoryApproval.category_id == category_id,
        CategoryApproval.is_active == True,
    ).order_by(CategoryApproval.sequence_number).all()
    usuarios_nuevos = {a.user_id for a in aprobadores}

    actualizados, omitidos = [], []
    for form_id in form_ids:
        form = db.query(Form).filter(Form.id == form_id).first()
        if not form:
            continue
        recibidores = db.query(FormApproval).filter(
            FormApproval.form_id == form_id,
            FormApproval.participant_role == "receiver",
            FormApproval.is_active == True,
        ).all()
        if any(
            {int(u) for u in (r.receives_from_user_ids or []) if str(u).isdigit()} - usuarios_nuevos
            for r in recibidores
        ):
            omitidos.append(form_id)
            continue

        db.query(FormApproval).filter(
            FormApproval.form_id == form_id,
            FormApproval.participant_role == "approver",
        ).delete(synchronize_session=False)
        for a in aprobadores:
            db.add(FormApproval(
                form_id=form_id,
                user_id=a.user_id,
                sequence_number=a.sequence_number,
                is_mandatory=a.is_mandatory,
                deadline_days=a.deadline_days,
                is_active=True,
                firm_mode=a.firm_mode or "button",
                firm_source_question_id=a.firm_source_question_id,
            ))
        if form.approval_mode != modo:
            form.approval_mode = modo
        actualizados.append(form_id)
    return {"actualizados": actualizados, "omitidos": omitidos}


def _propagar_cambio_de_carpeta(db: Session, category_id: int, foto: dict) -> None:
    resultado = aplicar_cadena_de_carpeta(db, category_id, foto.get("heredan", []))
    db.commit()
    logger.info(
        "Carpeta %s: cadena aplicada a formatos %s; omitidos por recibidores %s; "
        "con cadena propia (sin tocar) %s",
        category_id, resultado["actualizados"], resultado["omitidos"], foto.get("propia", []),
    )


def add_category_approver(
    db: Session,
    category_id: int,
    data  # CategoryApprovalCreate
) -> CategoryApproval:
    """Agrega un aprobador a una categoría."""
    # Validar que la categoría existe
    category = db.query(FormCategory).filter(FormCategory.id == category_id).first()
    if not category:
        raise HTTPException(status_code=404, detail="Categoría no encontrada")

    foto = formatos_que_heredan_carpeta(db, category_id)

    # Validar que el usuario existe
    user = db.query(User).filter(User.id == data.user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="Usuario no encontrado")

    # Verificar que no esté duplicado
    existing = db.query(CategoryApproval).filter(
        CategoryApproval.category_id == category_id,
        CategoryApproval.user_id == data.user_id
    ).first()

    if existing:
        # Si ya existe pero estaba inactivo, reactivar
        if not existing.is_active:
            existing.is_active = True
            existing.sequence_number = data.sequence_number
            existing.is_mandatory = data.is_mandatory
            existing.deadline_days = data.deadline_days
            existing.firm_mode = getattr(data, "firm_mode", "button") or "button"
            existing.firm_source_question_id = getattr(data, "firm_source_question_id", None)
            db.commit()
            _propagar_cambio_de_carpeta(db, category_id, foto)
            db.refresh(existing)
            return existing
        raise HTTPException(status_code=400, detail="Este usuario ya es aprobador de esta categoría")

    approver = CategoryApproval(
        category_id=category_id,
        user_id=data.user_id,
        sequence_number=data.sequence_number,
        is_mandatory=data.is_mandatory,
        deadline_days=data.deadline_days,
        firm_mode=getattr(data, "firm_mode", "button") or "button",
        firm_source_question_id=getattr(data, "firm_source_question_id", None),
    )

    db.add(approver)
    db.commit()
    _propagar_cambio_de_carpeta(db, category_id, foto)
    db.refresh(approver)

    # Cargar relación user
    db.refresh(approver, ['user'])
    return approver


def update_category_approver(
    db: Session,
    approval_id: int,
    data  # CategoryApprovalUpdate
) -> CategoryApproval:
    """Actualiza un aprobador de categoría."""
    approver = db.query(CategoryApproval).filter(
        CategoryApproval.id == approval_id
    ).first()

    if not approver:
        raise HTTPException(status_code=404, detail="Aprobador no encontrado")

    foto = formatos_que_heredan_carpeta(db, approver.category_id)

    if data.sequence_number is not None:
        approver.sequence_number = data.sequence_number
    if data.is_mandatory is not None:
        approver.is_mandatory = data.is_mandatory
    if data.deadline_days is not None:
        approver.deadline_days = data.deadline_days
    if data.is_active is not None:
        approver.is_active = data.is_active
    if data.firm_mode is not None:
        approver.firm_mode = data.firm_mode
    # firm_source_question_id: detectar si vino en el payload (puede ser None
    # legítimo cuando se baja a 'button').
    if "firm_source_question_id" in data.model_fields_set:
        approver.firm_source_question_id = data.firm_source_question_id

    # Coherencia: si quedó firm_mode != 'button', exigir pregunta fuente.
    if approver.firm_mode != "button" and approver.firm_source_question_id is None:
        raise HTTPException(
            status_code=400,
            detail=f"firm_source_question_id es obligatorio cuando firm_mode='{approver.firm_mode}'."
        )

    db.commit()
    _propagar_cambio_de_carpeta(db, approver.category_id, foto)
    db.refresh(approver)
    return approver


def remove_category_approver(db: Session, approval_id: int) -> bool:
    """Elimina un aprobador de una categoría."""
    approver = db.query(CategoryApproval).filter(
        CategoryApproval.id == approval_id
    ).first()

    if not approver:
        raise HTTPException(status_code=404, detail="Aprobador no encontrado")

    category_id = approver.category_id
    foto = formatos_que_heredan_carpeta(db, category_id)
    db.delete(approver)
    db.commit()
    _propagar_cambio_de_carpeta(db, category_id, foto)
    return True


def bulk_save_category_approvers(
    db: Session,
    category_id: int,
    approvers_data: list,  # List[CategoryApprovalCreate]
    approval_mode: Optional[str] = None,
) -> List[CategoryApproval]:
    """
    Guarda toda la lista de aprobadores de una categoría.
    Reemplaza los existentes: elimina los que no están en la lista nueva
    y agrega/actualiza los que sí están.

    Si approval_mode viene, también se actualiza form_categories.approval_mode.
    """
    category = db.query(FormCategory).filter(FormCategory.id == category_id).first()
    if not category:
        raise HTTPException(status_code=404, detail="Categoría no encontrada")

    foto = formatos_que_heredan_carpeta(db, category_id)

    # Actualizar el modo si vino — se persiste junto con los aprobadores.
    if approval_mode is not None and approval_mode != category.approval_mode:
        category.approval_mode = approval_mode

    # Validar que todos los usuarios existen
    user_ids = [a.user_id for a in approvers_data]
    existing_users = db.query(User.id).filter(User.id.in_(user_ids)).all()
    existing_user_ids = {u.id for u in existing_users}
    invalid_ids = set(user_ids) - existing_user_ids
    if invalid_ids:
        raise HTTPException(
            status_code=400,
            detail=f"Usuarios no encontrados: {list(invalid_ids)}"
        )

    # Eliminar aprobadores actuales de esta categoría
    db.query(CategoryApproval).filter(
        CategoryApproval.category_id == category_id
    ).delete(synchronize_session=False)

    # Crear nuevos
    new_approvers = []
    for data in approvers_data:
        approver = CategoryApproval(
            category_id=category_id,
            user_id=data.user_id,
            sequence_number=data.sequence_number,
            is_mandatory=data.is_mandatory,
            deadline_days=data.deadline_days,
            firm_mode=getattr(data, "firm_mode", "button") or "button",
            firm_source_question_id=getattr(data, "firm_source_question_id", None),
        )
        db.add(approver)
        new_approvers.append(approver)

    db.commit()
    _propagar_cambio_de_carpeta(db, category_id, foto)

    # Refresh para cargar IDs y relaciones
    for a in new_approvers:
        db.refresh(a)
        db.refresh(a, ['user'])

    return new_approvers


def get_all_categories_with_approvers(db: Session) -> list:
    """Obtiene todas las categorías con sus aprobadores para la vista de gestión."""
    categories = db.query(FormCategory).order_by(
        FormCategory.order, FormCategory.name
    ).all()

    result = []
    for cat in categories:
        approvers = db.query(CategoryApproval).options(
            joinedload(CategoryApproval.user)
        ).filter(
            CategoryApproval.category_id == cat.id,
            CategoryApproval.is_active == True
        ).order_by(CategoryApproval.sequence_number).all()

        result.append({
            "id": cat.id,
            "name": cat.name,
            "description": cat.description,
            "icon": cat.icon,
            "color": cat.color,
            "approval_mode": getattr(cat, "approval_mode", "sequential") or "sequential",
            "approvers": approvers,
        })

    return result


# ─── SYNC: Copiar aprobadores de categoría a formulario ──────

def sync_form_approvals_from_category(
    db: Session,
    form_id: int,
    category_id: Optional[int],
    replace: bool = True
):
    """
    Sincroniza los aprobadores del formulario con los de su categoría.
    
    Llamar esta función cuando:
    - Se crea un formulario con categoría
    - Se cambia la categoría de un formulario
    
    Args:
        db: Sesión de BD
        form_id: ID del formulario
        category_id: ID de la categoría nueva (None si se quita categoría)
        replace: Si True, elimina aprobadores existentes antes de copiar.
                 Si False, solo agrega los que no existen.
    """
    form = db.query(Form).filter(Form.id == form_id).first()
    if not form:
        return

    if category_id is None:
        # Si se quita la categoría, no hacer nada (mantener los que tiene)
        return

    # Modo de aprobación de la categoría — se sobreescribe en el formato.
    # Política decidida: si la categoría dicta los aprobadores, también dicta
    # el modo. Evita estados inconsistentes (aprobadores nuevos + modo viejo).
    category = db.query(FormCategory).filter(FormCategory.id == category_id).first()
    if category:
        cat_mode = getattr(category, "approval_mode", "sequential") or "sequential"
        if form.approval_mode != cat_mode:
            form.approval_mode = cat_mode

    # Obtener aprobadores activos de la categoría
    category_approvers = db.query(CategoryApproval).filter(
        CategoryApproval.category_id == category_id,
        CategoryApproval.is_active == True
    ).order_by(CategoryApproval.sequence_number).all()

    if not category_approvers:
        return

    if replace:
        # Eliminar aprobadores actuales del formulario
        db.query(FormApproval).filter(
            FormApproval.form_id == form_id
        ).delete(synchronize_session=False)

        # Copiar todos los de la categoría
        for cat_approver in category_approvers:
            form_approval = FormApproval(
                form_id=form_id,
                user_id=cat_approver.user_id,
                sequence_number=cat_approver.sequence_number,
                is_mandatory=cat_approver.is_mandatory,
                deadline_days=cat_approver.deadline_days,
                is_active=True,
                firm_mode=getattr(cat_approver, "firm_mode", "button") or "button",
                firm_source_question_id=getattr(cat_approver, "firm_source_question_id", None),
            )
            db.add(form_approval)
    else:
        # Solo agregar los que no existen
        existing_user_ids = set(
            row.user_id for row in
            db.query(FormApproval.user_id).filter(
                FormApproval.form_id == form_id,
                FormApproval.is_active == True
            ).all()
        )

        for cat_approver in category_approvers:
            if cat_approver.user_id not in existing_user_ids:
                form_approval = FormApproval(
                    form_id=form_id,
                    user_id=cat_approver.user_id,
                    sequence_number=cat_approver.sequence_number,
                    is_mandatory=cat_approver.is_mandatory,
                    deadline_days=cat_approver.deadline_days,
                    is_active=True,
                    firm_mode=getattr(cat_approver, "firm_mode", "button") or "button",
                    firm_source_question_id=getattr(cat_approver, "firm_source_question_id", None),
                )
                db.add(form_approval)

    db.commit()


def search_forms_by_user(
    db: Session,
    user_id: int,
    search: str,
    filter_type: str = "all",
    page: int = 1,
    page_size: int = 30,
    include_drafts: bool = False
) -> dict:
    """
    Busca formularios asignados al usuario con búsqueda flexible.

    Busca en: title, description, category.name, palabras_clave
    Soporta búsqueda parcial, case-insensitive, y múltiples palabras.

    `include_drafts=True` incluye los BORRADORES (is_enabled=False). Solo lo pide
    la pantalla de EDICION de formatos: sin esto, un borrador sin categoria no
    aparece en ninguna busqueda y queda inalcanzable desde la UI (incidente
    "Borrador Permiso Alturas" #354, 2026-09-02). Las pantallas de diligenciar y
    de respuestas NO lo pasan, asi que siguen viendo solo formatos activos.
    """

    # ── 1. Base query: formularios habilitados (o tambien borradores) ──
    query = (
        db.query(Form)
        .outerjoin(FormCategory, Form.id_category == FormCategory.id)
        .options(joinedload(Form.category))
    )
    from app.models import FormStatus
    if not include_drafts:
        query = query.filter(Form.is_enabled == True)
        # Un borrador habilitado (lo hacía ArIA) tampoco se diligencia.
        query = query.filter(Form.form_status != FormStatus.borrador)
    # Ocultar enviados de la lista principal (van en "Pendientes de aprobación")
    query = query.filter(Form.form_status != FormStatus.enviado)

    # ── 2. Filtro por tipo de asignación ──
    # Admin ve TODOS los formatos habilitados
    current_user = db.get(User, user_id)
    is_admin = current_user and current_user.user_type == UserType.admin

    if is_admin:
        pass  # Sin filtro de asignacion, ve todos
    elif filter_type == "user":
        # Solo formularios asignados al usuario (como moderador/llenador)
        assigned_form_ids = (
            db.query(FormModerators.form_id)
            .filter(FormModerators.user_id == user_id)
            .subquery()
        )
        query = query.filter(
            or_(
                Form.id.in_(assigned_form_ids),
                Form.user_id == user_id  # También los que él creó
            )
        )
    elif filter_type == "response_user":
        # Solo formularios que el usuario ya respondió
        responded_form_ids = (
            db.query(Response.form_id)
            .filter(Response.user_id == user_id)
            .distinct()
            .subquery()
        )
        query = query.filter(Form.id.in_(responded_form_ids))
    else:
        # "all" — formularios asignados O respondidos
        assigned_form_ids = (
            db.query(FormModerators.form_id)
            .filter(FormModerators.user_id == user_id)
            .subquery()
        )
        responded_form_ids = (
            db.query(Response.form_id)
            .filter(Response.user_id == user_id)
            .distinct()
            .subquery()
        )
        query = query.filter(
            or_(
                Form.id.in_(assigned_form_ids),
                Form.id.in_(responded_form_ids),
                Form.user_id == user_id
            )
        )
    
    # ── 3. Búsqueda por texto ──
    # Obtener IDs de formularios que coinciden por palabras_clave
    keyword_form_ids = (
        db.query(PalabrasClave.form_id)
        .filter(PalabrasClave.keywords.ilike(f"%{search}%"))
        .subquery()
    )
    
    # Separar palabras del término de búsqueda
    search_terms = search.strip().split()
    
    if len(search_terms) == 1:
        # Búsqueda simple: una sola palabra
        term = search_terms[0]
        pattern = f"%{term}%"
        query = query.filter(
            or_(
                Form.title.ilike(pattern),
                Form.description.ilike(pattern),
                FormCategory.name.ilike(pattern),
                Form.id.in_(keyword_form_ids),
                # También buscar por ID si es numérico
                *([Form.id == int(term)] if term.isdigit() else [])
            )
        )
    else:
        # Búsqueda compuesta: TODAS las palabras deben aparecer en algún campo
        # Esto permite buscar "Inspección Diaria" y encontrar "Inspección Diaria de Obra"
        search_conditions = []
        for term in search_terms:
            pattern = f"%{term}%"
            search_conditions.append(
                or_(
                    Form.title.ilike(pattern),
                    Form.description.ilike(pattern),
                    FormCategory.name.ilike(pattern),
                )
            )
        query = query.filter(
            or_(
                and_(*search_conditions),  # Todas las palabras en algún campo
                Form.id.in_(keyword_form_ids),  # O match por palabras clave
            )
        )
    
    # ── 4. Contar total antes de paginar ──
    total = query.count()
    total_pages = math.ceil(total / page_size) if total > 0 else 0
    
    # ── 5. Paginar y ordenar (más relevantes primero) ──
    # Orden: coincidencia exacta en título primero, luego por título
    forms = (
        query
        .order_by(
            # Priorizar coincidencia exacta en título
            func.length(Form.title).asc(),
            Form.title.asc(),
            Form.id.asc(),   # desempate: dos formatos con el mismo título no se cruzan entre páginas
        )
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )
    
    # ── 6. Serializar ──
    items = []
    for form in forms:
        items.append({
            "id": form.id,
            "title": form.title,
            "description": form.description or "",
            "user_id": form.user_id,
            "format_type": form.format_type.value if form.format_type else None,
            "created_at": form.created_at.isoformat() if form.created_at else None,
            "id_category": form.id_category,
            "is_enabled": form.is_enabled,
            "category": {
                "id": form.category.id,
                "name": form.category.name,
                "description": form.category.description
            } if form.category else None
        })
    
    return {
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages,
        "search": search,
        "filter_type": filter_type
    }