from datetime import datetime
from sqlalchemy import (
    Boolean, Column, BigInteger, DateTime, Integer, SmallInteger, String, Text,
    ForeignKey, TIMESTAMP, Enum, UniqueConstraint, Index, func, text, LargeBinary
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import relationship
from app.database import Base
import enum
import logging
import json
from sqlalchemy import TypeDecorator

# ====== DEFINIR EL TIPO AUTOJSON ======

class AutoJSON(TypeDecorator):
    """Tipo que convierte automáticamente dict → JSON string"""
    impl = Text
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        if isinstance(value, str):
            try:
                json.loads(value)
                return value
            except json.JSONDecodeError:
                return json.dumps(value, ensure_ascii=False)
        return json.dumps(value, ensure_ascii=False, default=str)

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        if isinstance(value, (dict, list)):
            return value
        if isinstance(value, str):
            try:
                return json.loads(value)
            except (json.JSONDecodeError, TypeError):
                return value
        return value

class CaseInsensitiveEnum(TypeDecorator):
    """Enum que normaliza valores a minúsculas antes de validar"""
    impl = String
    cache_ok = True

    def __init__(self, enum_class, *args, **kwargs):
        self.enum_class = enum_class
        super().__init__(*args, **kwargs)

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        if isinstance(value, self.enum_class):
            return value.value.lower()
        return str(value).lower()

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        # Convertir a minúsculas y buscar en el enum
        value_lower = str(value).lower()
        try:
            return self.enum_class(value_lower)
        except ValueError:
            # Si no existe, intentar buscar por nombre
            for member in self.enum_class:
                if member.value == value_lower or member.name == value_lower:
                    return member
            # No se reconoce: se sigue mostrando como texto para no romper la
            # pantalla, pero queda escrito en el registro del servidor (SM-93).
            # Un campo de firma con el tipo dañado se vería como texto y nadie
            # se enteraría. GET /estado/salud los cuenta ("tipos_desconocidos").
            logging.getLogger(__name__).warning(
                "Tipo desconocido %r en %s: se trata como 'text'.",
                value, self.enum_class.__name__,
            )
            return self.enum_class.text  # valor por defecto

# ====== ENUMS ======

class UserType(enum.Enum):
    admin = "admin"
    creator = "creator"
    user = "user"

class QuestionType(str, enum.Enum):
    text = "text"
    multiple_choice = "multiple_choice"
    one_choice = "one_choice"
    file = "file"
    table = "table"
    date = "date"
    number = "number"
    time = "time"
    location = "location"
    firm = "firm"
    regisfacial = "regisfacial"
    
class ApprovalStatus(enum.Enum):
    pendiente = "pendiente"
    aprobado = "aprobado"
    rechazado = "rechazado"

class FormatType(enum.Enum):
    abierto = "abierto"
    cerrado = "cerrado"
    semi_abierto = "semi_abierto"

class FormStatus(enum.Enum):
    publicado = "publicado"
    borrador = "borrador"
    enviado = "enviado"
    obsoleto = "obsoleto"
    desactivado = "desactivado"

class DraftClass(enum.Enum):
    nuevo = "nuevo"
    version = "version"

class ResponseStatus(enum.Enum):
    # Solo se usan draft y submitted. approved/rejected existen en el tipo de
    # Postgres pero ninguna respuesta pasa a ellos: la aprobación vive en
    # response_approvals (auditoría 18-nov, A13, opción A). Para saber si una
    # respuesta está aprobada: app/core/respuesta_aprobada.py.
    draft = "draft"
    submitted = "submitted"
    approved = "approved"
    rejected = "rejected"

class EstadoEvento(enum.Enum):
    pendiente = "pendiente"
    finalizado = "finalizado"
    respondido = "respondido"

# ====== MODELOS ======

class User(Base):
    __tablename__ = 'users'
    id = Column(BigInteger, primary_key=True, autoincrement=True)
    num_document = Column(String(50), nullable=False)
    name = Column(String(255), nullable=False)
    email = Column(String(255), unique=True, nullable=False)
    telephone = Column(String(20), nullable=False)
    user_type = Column(Enum(UserType), default=UserType.user, nullable=False)
    nickname = Column(String(100), nullable=True)
    password = Column(Text, nullable=False)
    recognition_id = Column(String(100), nullable=True, unique=True)  
    asign_bitacora = Column(Boolean, default=False, nullable=False)
    is_active = Column(Boolean, default=True, nullable=False, server_default="true")
    id_category = Column(BigInteger, ForeignKey('user_categories.id'), nullable=True)
    # SM-CARGO-02: fecha de creación (vigila picos de creación de usuarios, Cargo 7 Seguridad).
    created_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), nullable=False)

    category = relationship("UserCategory", back_populates="users")
    form_moderators = relationship('FormModerators', back_populates='user')
    forms = relationship('Form', back_populates='user', foreign_keys='Form.user_id')
    responses = relationship('Response', back_populates='user')
    forms_movimientos = relationship(
        'FormMovimientos',
        back_populates='user',
    )
    form_templates = relationship("FormTemplate", back_populates="user")

class UserCategory(Base):
    __tablename__ = 'user_categories'
    id = Column(BigInteger, primary_key=True, autoincrement=True)
    name = Column(String(100), nullable=False, unique=True)
    users = relationship("User", back_populates="category")

class Form(Base):
    __tablename__ = 'forms'
    id = Column(BigInteger, primary_key=True, autoincrement=True)
    user_id = Column(BigInteger, ForeignKey('users.id'), nullable=False)
    title = Column(String(255), nullable=False)
    description = Column(String(255), nullable=True)
    format_type = Column(Enum(FormatType), nullable=False, default=FormatType.abierto)
    created_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), nullable=False)
    # ✅ USA AutoJSON EN LUGAR DE JSON O TEXT
    form_design = Column(AutoJSON, nullable=True, default={})
    id_category = Column(BigInteger, ForeignKey('form_categories.id'), nullable=True)
    is_enabled = Column(Boolean, nullable=False, default=True)
    
    # ✅ NUEVOS CAMPOS
    instructivo_url = Column(Text, nullable=True)
    alert_message = Column(Text, nullable=True)  # Texto de alerta antes de llenar el formato

    # ═══════════════════════════════════════════════════════════════════════
    # ✅ NUEVO: Modo de aprobación
    # ───────────────────────────────────────────────────────────────────────
    #   'sequential' → jerárquico (como siempre). El aprobador #N solo puede
    #                  aprobar si los anteriores (sequence_number menor) ya
    #                  aprobaron. Un rechazo bloquea a los siguientes.
    #   'parallel'   → todos pueden aprobar/rechazar en cualquier orden.
    #                  El estado final sigue el mismo criterio: si alguien
    #                  rechaza el formato queda 'rechazado'; si TODOS los
    #                  obligatorios aprueban, queda 'aprobado'.
    # ═══════════════════════════════════════════════════════════════════════
    approval_mode = Column(String(20), nullable=False, default='sequential')

    # Hotfix QA runner 2026-05-30: el endpoint /projects/by-project/{id} usa
    # Form.project_id pero el modelo no la declaraba (causaba AttributeError).
    project_id = Column(BigInteger, ForeignKey('projects.id'), nullable=True, index=True)

    # ═══════════════════════════════════════════════════════════════════════
    # Editores de respuestas (formatos cerrados)
    # ───────────────────────────────────────────────────────────────────────
    # Controla quién puede editar SUS PROPIAS respuestas en formatos cerrados.
    #   'none' → nadie puede editar respuestas existentes (default).
    #   'all'  → cualquier diligenciador asignado al formato puede editar las suyas.
    #   'list' → solo los user_id presentes en form_answer_editors pueden editar las suyas.
    # En formatos abierto/semi_abierto se ignora (mantienen su comportamiento legacy).
    # En todos los casos, una respuesta YA APROBADA queda inmutable.
    # ═══════════════════════════════════════════════════════════════════════
    answer_editors_mode = Column(String(10), nullable=False, default='none')

    # ═══════════════════════════════════════════════════════════════════════
    # ¿Quien diligenció puede ver lo que respondieron aprobadores y recibidores?
    # ───────────────────────────────────────────────────────────────────────
    # False (default) → su respuesta muestra SOLO lo suyo, y los campos que
    #                   llenan ellos ni le aparecen. Es como funcionó siempre.
    # True            → al consultar SU respuesta ve también lo que ellos
    #                   respondieron, con el nombre de quién escribió cada dato.
    # Se configura por formato en "Administrar aprobadores".
    # ═══════════════════════════════════════════════════════════════════════
    show_approver_answers_to_filler = Column(
        Boolean, nullable=False, default=False, server_default='false'
    )

    # Guía v3 §4: versionamiento
    form_status = Column(Enum(FormStatus), nullable=False, default=FormStatus.publicado, server_default='publicado')
    draft_class = Column(Enum(DraftClass), nullable=True)
    version = Column(Integer, nullable=False, default=1, server_default='1')
    lineage_id = Column(BigInteger, ForeignKey('forms.id'), nullable=True)
    responsible_id = Column(BigInteger, ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    published_by = Column(BigInteger, ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    published_at = Column(TIMESTAMP(timezone=True), nullable=True)
    # Cuándo se envió a aprobación por última vez (se reinicia en cada reenvío).
    # La antigüedad en la bandeja se cuenta desde aquí, no desde created_at.
    sent_at = Column(TIMESTAMP(timezone=True), nullable=True)
    valid_from = Column(TIMESTAMP(timezone=True), nullable=True)
    valid_until = Column(TIMESTAMP(timezone=True), nullable=True)
    change_note = Column(String(500), nullable=True)
    replaced_by_id = Column(BigInteger, ForeignKey('forms.id'), nullable=True)
    transferred_from_id = Column(BigInteger, ForeignKey('users.id', ondelete='SET NULL'), nullable=True)

    user = relationship('User', back_populates='forms', foreign_keys=[user_id])
    responsible = relationship('User', foreign_keys=[responsible_id])
    published_by_user = relationship('User', foreign_keys=[published_by])
    lineage = relationship('Form', foreign_keys=[lineage_id], remote_side='Form.id')
    replaced_by = relationship('Form', foreign_keys=[replaced_by_id], remote_side='Form.id')
    form_moderators = relationship("FormModerators", back_populates="form", cascade="all, delete-orphan")
    answer_editors = relationship("FormAnswerEditor", back_populates="form", cascade="all, delete-orphan")
    questions = relationship("Question", secondary="form_questions", back_populates="forms")
    responses = relationship('Response', back_populates='form', foreign_keys='Response.form_id')
    form_answers = relationship('FormAnswer', back_populates='form')
    category = relationship("FormCategory", back_populates="forms")

class FormCategory(Base):
    __tablename__ = 'form_categories'
    id = Column(BigInteger, primary_key=True, autoincrement=True)
    name = Column(String(100), nullable=False)
    description = Column(String(255), nullable=True)
    parent_id = Column(BigInteger, ForeignKey('form_categories.id'), nullable=True)
    order = Column(Integer, default=0)
    is_expanded = Column(Boolean, default=True)
    icon = Column(String(50), nullable=True)
    color = Column(String(20), nullable=True)
    # Modo de aprobación heredado a los formatos de esta categoría:
    #   'sequential' | 'parallel'. Se sobreescribe Form.approval_mode al
    #   sincronizar aprobadores categoría → formato.
    approval_mode = Column(
        String(20), nullable=False, default='sequential', server_default='sequential'
    )
    created_at = Column(TIMESTAMP(timezone=True), server_default=func.now())
    updated_at = Column(TIMESTAMP(timezone=True), onupdate=func.now())

    forms = relationship("Form", back_populates="category")
    parent = relationship("FormCategory", remote_side=[id], back_populates="children")
    children = relationship("FormCategory", back_populates="parent", cascade="all, delete-orphan", order_by="FormCategory.order")
    forms_movimientos = relationship(
            "FormMovimientos",
            back_populates="category"
        )
    approvals = relationship("CategoryApproval", back_populates="category", cascade="all, delete-orphan")
    
class Question(Base):
    __tablename__ = 'questions'
    id = Column(BigInteger, primary_key=True, autoincrement=True)
    question_text = Column(String(255), nullable=False)
    description = Column(String, nullable=True)
    question_type = Column(CaseInsensitiveEnum(QuestionType), default=QuestionType.text, nullable=False)
    required = Column(Boolean, nullable=False, default=True)
    # Respuestas no repetidas: si True, el valor de esta pregunta (texto/número)
    # no puede coincidir con el de otra respuesta ya registrada (alcance global
    # por pregunta). Se valida en vivo al diligenciar y al guardar.
    unique_answer = Column(Boolean, nullable=False, default=False, server_default='false')
    # Consecutivo automático (informe 22-nov, 3.2). NULL = campo normal. Si
    # tiene valor, el servidor pone el número al ENVIAR el registro y nadie lo
    # escribe ni lo edita. Ver app/core/consecutivos.py para las claves:
    #   {"prefix": "PED-", "digits": 4, "with_year": true,
    #    "reset_yearly": true, "start": 1}
    sequence_config = Column(AutoJSON, nullable=True)
    root = Column(Boolean, nullable=False, default=False)
    id_category = Column(BigInteger, ForeignKey('question_categories.id'), nullable=True)
    # ondelete='SET NULL': borrar un alias no debe impedir borrarlo ni romper la
    # pregunta que lo usaba. Ya era así en prod; se declaró aquí el 2026-08-04 al
    # alinear los dos esquemas.
    id_alias = Column(Integer, ForeignKey("alias.id", ondelete="SET NULL"), nullable=True, index=True)
    id_form = Column(BigInteger, ForeignKey('forms.id', ondelete='SET NULL'), nullable=True, index=True)

    # Guía v3 §5.2: estado del campo
    field_status = Column(String(25), nullable=False, default='vigente', server_default='vigente')
    provisional_since = Column(TIMESTAMP(timezone=True), nullable=True)
    curated_by = Column(BigInteger, ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    curated_at = Column(TIMESTAMP(timezone=True), nullable=True)
    # Guía v3 §7: restricción
    field_restriction = Column(String(20), nullable=False, default='ninguna', server_default='ninguna')

    category = relationship('QuestionCategory', back_populates='questions')
    forms = relationship('Form', secondary='form_questions', back_populates='questions')
    options = relationship('Option', back_populates='question')
    answers = relationship('Answer', back_populates='question', foreign_keys='Answer.question_id')
    form_answers = relationship('FormAnswer', back_populates='question')
    alias = relationship('Alias', backref='questions')
    default_form = relationship('Form', foreign_keys=[id_form])

class QuestionCategory(Base):
    __tablename__ = 'question_categories'
    id = Column(BigInteger, primary_key=True, autoincrement=True)
    name = Column(String(100), nullable=False, unique=True)
    parent_id = Column(BigInteger, ForeignKey('question_categories.id'), nullable=True)
    parent = relationship('QuestionCategory', remote_side=[id], backref='subcategories')
    questions = relationship('Question', back_populates='category')

class FormQuestion(Base):
    __tablename__ = 'form_questions'
    id = Column(BigInteger, primary_key=True, autoincrement=True)
    form_id = Column(BigInteger, ForeignKey('forms.id'))
    question_id = Column(BigInteger, ForeignKey('questions.id'))

class Option(Base):
    __tablename__ = 'options'
    id = Column(BigInteger, primary_key=True, autoincrement=True)
    question_id = Column(BigInteger, ForeignKey('questions.id'), nullable=False)
    option_text = Column(String(255), nullable=False)
    question = relationship('Question', back_populates='options')

class Response(Base):
    __tablename__ = 'responses'
    id = Column(BigInteger, primary_key=True, autoincrement=True)
    form_id = Column(BigInteger, ForeignKey('forms.id'), nullable=False)
    user_id = Column(BigInteger, ForeignKey('users.id'), nullable=False)
    mode = Column(String(20), nullable=False)
    mode_sequence = Column(Integer, nullable=False)
    repeated_id = Column(String(80), nullable=True)
    submitted_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), nullable=False)
    status = Column(Enum(ResponseStatus), default=ResponseStatus.draft, nullable=False)
    # Borrador privado: un borrador que NO aparece en otros formatos (listas,
    # autocompletados, última respuesta, seriales), ni siquiera a su dueño.
    # Solo tiene sentido mientras status = draft: al enviar se pone en False.
    is_private = Column(Boolean, default=False, server_default="false", nullable=False)
    sync_pendiente = Column(Boolean, default=False, nullable=False)
    # Respuesta que ESTA responde. NULL = diligenciamiento normal.
    #
    # Cuando un aprobador llena sus campos, no se toca la respuesta de quien
    # diligenció: se le crea una respuesta propia colgada de ella. Al mostrar el
    # formato se unen las dos y cada dato lleva su autor.
    #
    # OJO: una respuesta hija NO es un diligenciamiento. Todo listado o conteo
    # de respuestas por formato debe excluirlas (ver `solo_diligenciamientos`).
    parent_response_id = Column(
        BigInteger, ForeignKey('responses.id', ondelete='CASCADE'), nullable=True
    )
    # Guía v3 §9: foto que gobierna esta respuesta
    snapshot_id = Column(BigInteger, ForeignKey('form_snapshots.id', ondelete='SET NULL', use_alter=True), nullable=True)

    parent_response = relationship(
        'Response', remote_side=[id], backref='approver_responses'
    )
    form = relationship('Form', back_populates='responses', foreign_keys=[form_id])
    user = relationship('User', back_populates='responses')
    answers = relationship('Answer', back_populates='response', foreign_keys='Answer.response_id')
    approvals = relationship("ResponseApproval", back_populates="response")
    question_rules = relationship(
        "RelationQuestionRule",
        foreign_keys="RelationQuestionRule.id_response",
        back_populates="related_response",
        cascade="all, delete-orphan"    
    )


class Answer(Base):
    __tablename__ = 'answers'
    id = Column(BigInteger, primary_key=True, autoincrement=True)
    response_id = Column(BigInteger, ForeignKey('responses.id'), nullable=False)
    question_id = Column(BigInteger, ForeignKey('questions.id'), nullable=False)
    answer_text = Column(String(255), nullable=True)
    file_path = Column(Text, nullable=True)
    form_design_element_id = Column(String(100), nullable=True)
    # Columnas físicas ya presentes en la tabla (las escribe el backend móvil;
    # ambos backends comparten BD). Se declaran para poder leerlas al reconstruir
    # filas de repetidor en el autocompletado.
    repeated_id = Column(String(80), nullable=True)
    repeater_row_index = Column(Integer, nullable=True)
    parent_repeated_id = Column(String(80), nullable=True)
    # Autor real de la respuesta. NULL = la escribió quien diligenció el formato
    # (Response.user_id), que es el caso de siempre. Se llena solo cuando un
    # aprobador responde un campo que le pertenece (ver form_approval_field_access).
    # Es lo que permite distinguir "del formato / de otros / mío" al visualizar.
    answered_by_user_id = Column(
        BigInteger, ForeignKey('users.id', ondelete='SET NULL'), nullable=True
    )
    # Cuándo se escribió. Solo se llena en las answers de aprobador: las del
    # diligenciador se fechan por Response.submitted_at, como siempre.
    answered_at = Column(TIMESTAMP(timezone=True), nullable=True)

    # Guía v3 §9: procedencia del valor autocompletado
    source_form_id = Column(BigInteger, ForeignKey('forms.id', ondelete='SET NULL'), nullable=True)
    source_response_id = Column(BigInteger, ForeignKey('responses.id', ondelete='SET NULL'), nullable=True)
    source_question_id = Column(BigInteger, ForeignKey('questions.id', ondelete='SET NULL'), nullable=True)
    resolved_at = Column(TIMESTAMP(timezone=True), nullable=True)

    response = relationship('Response', back_populates='answers', foreign_keys=[response_id])
    answered_by = relationship('User', foreign_keys=[answered_by_user_id])
    question = relationship('Question', back_populates='answers', foreign_keys=[question_id])
    file_serial = relationship('AnswerFileSerial', back_populates='answer', uselist=False, cascade='all, delete-orphan')

class Project(Base):
    __tablename__ = 'projects'
    id = Column(BigInteger, primary_key=True, autoincrement=True)
    name = Column(String(255), nullable=False)
    description = Column(Text, nullable=True)
    created_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), nullable=False)

class FormSchedule(Base):
    __tablename__ = 'form_schedules'
    id = Column(BigInteger, primary_key=True, autoincrement=True)
    form_id = Column(BigInteger, ForeignKey('forms.id'), nullable=False)
    user_id = Column(BigInteger, ForeignKey('users.id'), nullable=False)
    frequency_type = Column(String(50), nullable=False)
    repeat_days = Column(String(255), nullable=True)
    interval_days = Column(Integer, nullable=True)
    specific_date = Column(DateTime, nullable=True)
    status = Column(Boolean, default=True, nullable=False)
    form = relationship('Form')
    user = relationship('User')

class FormModerators(Base):
    __tablename__ = 'form_moderators'
    id = Column(BigInteger, primary_key=True, autoincrement=True)
    form_id = Column(BigInteger, ForeignKey('forms.id', ondelete="CASCADE"), nullable=False)
    user_id = Column(BigInteger, ForeignKey('users.id', ondelete="CASCADE"), nullable=False)
    assigned_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), nullable=False)
    form = relationship('Form', back_populates='form_moderators')
    user = relationship('User', back_populates='form_moderators')


class FormAnswerEditor(Base):
    """Usuarios autorizados a editar SUS PROPIAS respuestas en un formato cerrado
    cuando Form.answer_editors_mode == 'list'. Solo aplica a formatos cerrados.
    El motor de aprobaciones bloquea la edición una vez aprobada."""
    __tablename__ = 'form_answer_editors'
    id = Column(BigInteger, primary_key=True, autoincrement=True)
    form_id = Column(BigInteger, ForeignKey('forms.id', ondelete='CASCADE'), nullable=False, index=True)
    user_id = Column(BigInteger, ForeignKey('users.id', ondelete='CASCADE'), nullable=False, index=True)
    assigned_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        UniqueConstraint('form_id', 'user_id', name='uq_form_answer_editor'),
    )

    form = relationship('Form', back_populates='answer_editors')
    user = relationship('User')

class FormAnswer(Base):
    __tablename__ = 'form_answers'
    id = Column(BigInteger, primary_key=True, autoincrement=True)
    form_id = Column(BigInteger, ForeignKey('forms.id'), nullable=False)
    question_id = Column(BigInteger, ForeignKey('questions.id'), nullable=False)
    is_repeated = Column(Boolean, default=False, nullable=False)
    form = relationship('Form', back_populates='form_answers')
    question = relationship('Question', back_populates='form_answers')

class QuestionTableRelation(Base):
    __tablename__ = 'question_table_relations'
    id = Column(BigInteger, primary_key=True, autoincrement=True)
    question_id = Column(BigInteger, ForeignKey('questions.id'), nullable=False, unique=True)
    related_question_id = Column(BigInteger, ForeignKey('questions.id'), nullable=True)
    # ondelete='SET NULL': ya era así en prod; declarado el 2026-08-04 al alinear
    # los dos esquemas. Borrar un formato no debe bloquearse por esta relación.
    related_form_id = Column(BigInteger, ForeignKey('forms.id', ondelete='SET NULL'), nullable=True)
    name_table = Column(String(255), nullable=False)
    field_name = Column(String(255), nullable=True)
    # Si no es NULL, el campo NO lista a todos los usuarios: se rellena con este
    # dato del usuario que está diligenciando. Valores: full_name, first_names,
    # first_surname, second_surname, num_document, email.
    # Migración: scripts/db_migrations/2026-08-04_add_logged_user_part_to_question_table_relations.sql
    logged_user_part = Column(String(30), nullable=True)
    question = relationship('Question', foreign_keys=[question_id], backref='table_relation', uselist=False)
    related_question = relationship('Question', foreign_keys=[related_question_id], backref='related_table_relations', uselist=False)
    related_form = relationship('Form', foreign_keys=[related_form_id], backref='related_form_serial', uselist=False)

class AnswerFileSerial(Base):
    __tablename__ = 'answer_file_serials'
    id = Column(BigInteger, primary_key=True, autoincrement=True)
    serial = Column(String(100), nullable=False)
    answer_id = Column(BigInteger, ForeignKey('answers.id'), nullable=False)
    answer = relationship('Answer', back_populates='file_serial')

# ── UploadedFile — metadata de archivos subidos via /responses/upload-file/ ────
# H-BM-002 (IDOR en download-file): permite validar ownership al descargar.
# Tabla compartida con el backend móvil (mismo modelo). Migración SQL en
# scripts/db_migrations/2026-05-19_create_uploaded_files.sql
class UploadedFile(Base):
    __tablename__ = 'uploaded_files'
    uuid              = Column(String(64), primary_key=True)
    owner_user_id     = Column(BigInteger, ForeignKey('users.id'), nullable=False, index=True)
    original_filename = Column(String(500), nullable=True)
    mime              = Column(String(120), nullable=True)
    size_bytes        = Column(BigInteger, nullable=True)
    uploaded_at       = Column(TIMESTAMP(timezone=True), server_default=func.now(), nullable=False)

class FormApproval(Base):
    __tablename__ = 'form_approvals'
    id = Column(BigInteger, primary_key=True, autoincrement=True)
    form_id = Column(BigInteger, ForeignKey('forms.id'), nullable=False)
    user_id = Column(BigInteger, ForeignKey('users.id'), nullable=False)
    sequence_number = Column(Integer, nullable=False, default=1)
    is_mandatory = Column(Boolean, default=True)
    deadline_days = Column(Integer, nullable=True)
    is_active = Column(Boolean, default=True, nullable=False)
    # Método de firma del aprobador. Valores permitidos (CHECK en BD):
    #   'button'           → solo botón (clásico)
    #   'button_or_facial' → botón o firma facial (aprobador elige)
    #   'facial'           → solo firma facial (obligatoria)
    firm_mode = Column(
        String(20), nullable=False, default='button', server_default='button'
    )
    # Pregunta regisfacial fuente: contra qué pregunta de registro facial se
    # valida al aprobador. Obligatoria cuando firm_mode != 'button' (CHECK en BD).
    firm_source_question_id = Column(
        BigInteger, ForeignKey('questions.id', ondelete='SET NULL'), nullable=True
    )
    # Papel que cumple en la cadena del formato (CHECK en BD):
    #   'approver' → aprueba o rechaza, como siempre (DEFAULT)
    #   'receiver' → RECIBE lo que otro aprobó: mismo flujo y misma secuencia,
    #                pero no es un aprobador y su pendiente sale en su propia
    #                sección ("Formatos por recibir"), no en aprobaciones.
    participant_role = Column(
        String(20), nullable=False, default='approver', server_default='approver'
    )
    # De quiénes recibe (solo para 'receiver'): lista de user_id de los
    # aprobadores de los que cuelga. VARIOS aprobadores pueden compartir el
    # mismo recibidor, y aun así es UNA sola persona en la cadena (una sola
    # config de campos, una sola aprobación por respuesta).
    #
    # Guarda usuarios y no filas de form_approvals porque editar un aprobador
    # recrea su fila y el vínculo se perdería.
    #
    # Su lugar en la cadena es después del ÚLTIMO de sus aprobadores: no puede
    # recibir algo que todavía no han aprobado todos.
    #
    # Vacío = recibidor SUELTO: no cuelga de ningún aprobador sino del
    # diligenciador. Su turno lo decide `receive_timing`.
    receives_from_user_ids = Column(AutoJSON, nullable=True)
    # Cuándo le llega el pendiente a un recibidor SUELTO (CHECK en BD):
    #   'on_submit'       → apenas se envía la respuesta, en paralelo con la
    #                       cadena de aprobación si es que hay alguna.
    #   'after_approvals' → cuando todos los aprobadores obligatorios aprueben
    #                       (DEFAULT). En un formato sin aprobadores es lo mismo
    #                       que 'on_submit': no hay a quién esperar.
    # No aplica a los recibidores que cuelgan de un aprobador: para esos manda
    # `receives_from_user_ids` y esto se ignora.
    receive_timing = Column(
        String(20), nullable=False, default='after_approvals',
        server_default='after_approvals'
    )
    form = relationship("Form", backref="approval_template")
    user = relationship("User", backref="forms_to_approve", foreign_keys=[user_id])
    firm_source_question = relationship("Question", foreign_keys=[firm_source_question_id])

class FormApprovalFieldAccess(Base):
    """Qué campos ve/llena cada aprobador de un formato, y qué filas del
    repetidor le llegan.

    Una fila por (formato, usuario aprobador). `config` es el JSON que arma la
    pantalla "Campos del aprobador":

        {
          "rules": [ {"element_id": "...", "question_id": 12, "mode": "edit"} ],
          "row_filters": [ {"repeater_id": "...", "element_id": "...",
                            "question_id": 34, "values": ["Contado"]} ]
        }

    Modos: 'hidden' | 'read' | 'edit'. Solo se guardan las reglas que difieren
    del default ('read'), así que un formato sin fila aquí se comporta igual que
    antes de esta feature.
    """
    __tablename__ = 'form_approval_field_access'
    id = Column(BigInteger, primary_key=True, autoincrement=True)
    form_id = Column(BigInteger, ForeignKey('forms.id', ondelete='CASCADE'), nullable=False)
    # Nulo cuando la config NO es de un usuario concreto sino de un participante
    # dinámico (ver dynamic_key). Exactamente uno de los dos tiene valor.
    user_id = Column(BigInteger, ForeignKey('users.id', ondelete='CASCADE'), nullable=True)
    # Participante dinámico: id del elemento del form_design marcado como
    # "este campo elige al recibidor". Ese recibidor no se conoce al diseñar el
    # formato —lo escoge alguien al diligenciar—, así que su config de campos se
    # guarda contra el CAMPO y no contra una persona.
    dynamic_key = Column(String(100), nullable=True)
    config = Column(AutoJSON, nullable=False, default=dict)
    created_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(TIMESTAMP(timezone=True), onupdate=func.now(), nullable=True)

    # Un UNIQUE (form_id, user_id) no basta: con user_id nulo dejaría entrar
    # duplicados, porque dos NULL nunca chocan. Se parte en dos índices únicos
    # parciales, uno por cada clase de dueño (ver la migración).
    __table_args__ = (
        Index(
            'uq_form_approval_field_access_user',
            'form_id', 'user_id',
            unique=True,
            postgresql_where=text('dynamic_key IS NULL'),
        ),
        Index(
            'uq_form_approval_field_access_dynamic',
            'form_id', 'dynamic_key',
            unique=True,
            postgresql_where=text('dynamic_key IS NOT NULL'),
        ),
    )

    form = relationship("Form")
    user = relationship("User")


class ResponseApproval(Base):
    __tablename__ = 'response_approvals'
    id = Column(BigInteger, primary_key=True, autoincrement=True)
    response_id = Column(BigInteger, ForeignKey('responses.id'), nullable=False)
    user_id = Column(BigInteger, ForeignKey('users.id'), nullable=False)
    sequence_number = Column(Integer, nullable=False)
    is_mandatory = Column(Boolean, default=True)
    status = Column(Enum(ApprovalStatus), default=ApprovalStatus.pendiente, nullable=False)
    reviewed_at = Column(DateTime(timezone=True), nullable=True)
    message = Column(Text, nullable=True)
    reconsideration_requested = Column(Boolean, nullable=True, default=False)
    # ✅ USA AutoJSON
    attachment_files = Column(AutoJSON, nullable=True, default=None)
    # Heredado de FormApproval.firm_mode al clonar al enviar respuesta.
    # Fija el método con el que el aprobador debe actuar para esta respuesta:
    #   'button' | 'button_or_facial' | 'facial'
    firm_mode = Column(
        String(20), nullable=False, default='button', server_default='button'
    )
    # Evidencia: cuando el aprobador firma facialmente, aquí queda el id del
    # Answer regisfacial usado para validar (auditoría). NULL si aún no
    # aprobó facialmente o si firm_mode='button'.
    firm_answer_id = Column(
        BigInteger, ForeignKey('answers.id', ondelete='SET NULL'), nullable=True
    )
    # Pregunta regisfacial fuente heredada de FormApproval al clonar.
    firm_source_question_id = Column(
        BigInteger, ForeignKey('questions.id', ondelete='SET NULL'), nullable=True
    )
    # Papel heredado de FormApproval al enviar la respuesta ('approver' |
    # 'receiver'). Se congela aquí para que cambiar la plantilla del formato
    # después no reescriba lo que ya pasó.
    participant_role = Column(
        String(20), nullable=False, default='approver', server_default='approver'
    )
    # De quiénes recibe, heredado al enviar la respuesta. Vacío = recibidor
    # suelto (cuelga del diligenciador).
    receives_from_user_ids = Column(AutoJSON, nullable=True)
    # Cuándo le toca al recibidor suelto, heredado al enviar la respuesta:
    # 'on_submit' | 'after_approvals'. Ver FormApproval.receive_timing.
    receive_timing = Column(
        String(20), nullable=False, default='after_approvals',
        server_default='after_approvals'
    )
    # Si a este participante lo eligió alguien en un campo selector, aquí queda
    # el id de ese elemento del form_design. Sirve para dos cosas: aplicarle la
    # config de campos del participante dinámico (por user_id no la encontraría,
    # no tiene una suya) y no volver a crearlo si el paso se guarda dos veces.
    # NULL = participante fijo, venido de la plantilla del formato.
    dynamic_source_element_id = Column(String(100), nullable=True)
    # Quién firmó realmente este paso. Igual a user_id cuando firma el propio
    # aprobador; distinto cuando un admin/creator actúa por él. NULL en filas
    # firmadas antes de existir la columna (auditoría 20-nov #1).
    acted_by_user_id = Column(BigInteger, ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    response = relationship("Response", back_populates="approvals")
    user = relationship("User", foreign_keys=[user_id])
    firm_answer = relationship("Answer", foreign_keys=[firm_answer_id])
    firm_source_question = relationship("Question", foreign_keys=[firm_source_question_id])

class FormApprovalNotification(Base):
    __tablename__ = 'form_approval_notifications'
    id = Column(BigInteger, primary_key=True, autoincrement=True)
    form_id = Column(BigInteger, ForeignKey('forms.id'), nullable=False)
    user_id = Column(BigInteger, ForeignKey('users.id'), nullable=False)
    notify_on = Column(Enum("cada_aprobacion", "aprobacion_final", name="notify_type"), nullable=False)
    form = relationship("Form", backref="notification_rules")
    user = relationship("User")

class EmailConfig(Base):
    __tablename__ = "email_config"
    id = Column(Integer, primary_key=True, index=True)
    email_address = Column(String(255), nullable=False)
    is_active = Column(Boolean, default=True)
    
    

class QuestionFilterCondition(Base):
    __tablename__ = "question_filter_conditions"
    id = Column(BigInteger, primary_key=True, autoincrement=True)
    form_id = Column(BigInteger, ForeignKey('forms.id'), nullable=False)
    filtered_question_id = Column(BigInteger, ForeignKey('questions.id'), nullable=False)
    source_question_id = Column(BigInteger, ForeignKey('questions.id'), nullable=False)
    condition_question_id = Column(BigInteger, ForeignKey('questions.id'), nullable=False)
    expected_value = Column(String(255), nullable=False)
    operator = Column(String(10), nullable=False, default="==")
    # Si True, agrupa las respuestas por el valor de source_question_id y solo
    # considera la MÁS RECIENTE de cada grupo. Útil cuando un mismo valor
    # (ej: un proyecto) puede tener múltiples respuestas con estados diferentes
    # y solo importa el estado actual (la última respuesta enviada).
    use_latest_only = Column(Boolean, nullable=False, default=False, server_default='false')
    # Operador 'no_citado' (informe 22-nov, 3.4): lista solo los valores que
    # todavía NO aparecen en `condition_question_id` de ningún registro enviado
    # del formato `ref_form_id` («pedidos sin entregar»: los pedidos que nadie
    # ha citado en ENTREGA). En ese modo `expected_value` va vacío.
    ref_form_id = Column(BigInteger, ForeignKey('forms.id', ondelete='CASCADE'), nullable=True)
    form = relationship("Form", foreign_keys=[form_id])
    filtered_question = relationship("Question", foreign_keys=[filtered_question_id])
    source_question = relationship("Question", foreign_keys=[source_question_id])
    condition_question = relationship("Question", foreign_keys=[condition_question_id])

class AnswerHistory(Base):
    __tablename__ = 'answer_history'
    id = Column(BigInteger, primary_key=True, autoincrement=True)
    response_id = Column(BigInteger, ForeignKey('responses.id'), nullable=False)
    previous_answer_id = Column(BigInteger, ForeignKey('answers.id'), nullable=True)
    current_answer_id = Column(BigInteger, ForeignKey('answers.id'), nullable=False)
    updated_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), nullable=False)

class FormCloseConfig(Base):
    __tablename__ = 'form_close_configs'
    id = Column(BigInteger, primary_key=True, autoincrement=True)
    form_id = Column(BigInteger, ForeignKey('forms.id'), nullable=False)
    send_download_link = Column(Boolean, default=False, nullable=False)
    send_pdf_attachment = Column(Boolean, default=False, nullable=False)
    generate_report = Column(Boolean, default=False, nullable=False)
    do_nothing = Column(Boolean, default=True, nullable=False)
    send_custom_template = Column(Boolean, default=False, nullable=False)
    custom_template_include_pdf = Column(Boolean, default=False, nullable=False)
    download_link_recipients = Column(AutoJSON, nullable=True, default=None)
    email_recipients = Column(AutoJSON, nullable=True, default=None)
    report_recipients = Column(AutoJSON, nullable=True, default=None)
    custom_template_recipients = Column(AutoJSON, nullable=True, default=None)
    custom_template_id = Column(BigInteger, ForeignKey('download_templates.id'), nullable=True)
    custom_email_subject = Column(String(255), nullable=True)
    custom_email_body = Column(Text, nullable=True)
    # Código fijo que el admin define en la config de cierre y que SIEMPRE se
    # antepone al asunto de todo correo del cierre (sobre el asunto personalizado
    # o el por defecto). No lo modifica quien diligencia. Aditivo, opcional.
    email_subject_code = Column(String(50), nullable=True)
    created_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)
    
class QuestionLocationRelation(Base):
    __tablename__ = 'question_location_relations'
    id = Column(BigInteger, primary_key=True, autoincrement=True)
    form_id = Column(BigInteger, nullable=False)
    origin_question_id = Column(BigInteger, nullable=False)
    target_question_id = Column(BigInteger, nullable=False)
    created_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), nullable=False)

class ApprovalRequirement(Base):
    __tablename__ = "approval_requirements"
    id = Column(BigInteger, primary_key=True, autoincrement=True)
    form_id = Column(BigInteger, ForeignKey("forms.id"), nullable=False)
    approver_id = Column(BigInteger, ForeignKey("users.id"), nullable=False)
    required_form_id = Column(BigInteger, ForeignKey("forms.id"), nullable=False)
    linea_aprobacion = Column(Boolean, default=True, nullable=False)
    form = relationship("Form", foreign_keys=[form_id], backref="approval_requirements")
    approver = relationship("User", backref="approval_requirements")
    required_form = relationship("Form", foreign_keys=[required_form_id])

class ResponseApprovalRequirement(Base):
    __tablename__ = "response_approval_requirements"
    id = Column(BigInteger, primary_key=True, autoincrement=True)
    response_id = Column(BigInteger, ForeignKey("responses.id"), nullable=False)
    approval_requirement_id = Column(BigInteger, ForeignKey("approval_requirements.id"), nullable=False)
    fulfilling_response_id = Column(BigInteger, ForeignKey("responses.id"), nullable=True)
    is_fulfilled = Column(Boolean, default=False, nullable=False)
    created_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)
    response = relationship("Response", foreign_keys=[response_id], backref="approval_requirements_status")
    approval_requirement = relationship("ApprovalRequirement", backref="response_requirements")
    fulfilling_response = relationship("Response", foreign_keys=[fulfilling_response_id])

class RelationBitacora(Base):
    __tablename__ = "relation_bitacora"
    id = Column(BigInteger, primary_key=True, autoincrement=True)
    id_response = Column(BigInteger, nullable=False)
    created_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

class QuestionAndAnswerBitacora(Base):
    __tablename__ = "question_and_answer_bitacora"
    id = Column(BigInteger, primary_key=True, autoincrement=True)
    id_relation_bitacora = Column(BigInteger, ForeignKey("relation_bitacora.id"), nullable=False)
    name_format = Column(String(255), nullable=False)
    name_user = Column(String(255), nullable=False)
    question = Column(String(255), nullable=False)
    answer = Column(Text, nullable=True)
    created_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

class BitacoraLogsSimple(Base):
    __tablename__ = "bitacora_logs_simple"
    id = Column(BigInteger, primary_key=True, autoincrement=True)
    clasificacion = Column(String(100), nullable=False)
    titulo = Column(String(255), nullable=False)
    fecha = Column(String(20), nullable=False)
    hora = Column(String(10), nullable=False)
    ubicacion = Column(String(255), nullable=True)
    participantes = Column(Text, nullable=True)
    descripcion = Column(Text, nullable=True)
    # ✅ USA AutoJSON para archivos
    archivos = Column(AutoJSON, nullable=True, default=None)
    registrado_por = Column(String(255), nullable=False)
    estado = Column(Enum(EstadoEvento), default=EstadoEvento.pendiente, nullable=False)
    atendido_por = Column(String(255), nullable=True)
    evento_responde_id = Column(BigInteger, ForeignKey("bitacora_logs_simple.id"), nullable=True)
    created_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)
    respuestas = relationship("BitacoraLogsSimple", backref="evento_padre", remote_side=[id])

class PalabrasClave(Base):
    __tablename__ = "form_palabras_clave"
    id = Column(BigInteger, primary_key=True, autoincrement=True)
    form_id = Column(BigInteger, nullable=False)
    keywords = Column(String(500), nullable=False)
    created_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

class ClasificacionBitacoraRelacion(Base):
    __tablename__ = "clasificacion_bitacora_relacion"
    id = Column(BigInteger, primary_key=True, autoincrement=True)
    form_id = Column(BigInteger, nullable=False)
    question_id = Column(BigInteger, nullable=False)
    created_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)
    
    
class RelationOperationMath(Base):
    __tablename__ = "relation_operation_math"

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    id_form = Column(BigInteger, ForeignKey("forms.id"), nullable=False)
    id_questions = Column(AutoJSON, nullable=False)  # Almacena lista de IDs de preguntas
    operations = Column(String(500), nullable=False)  # Fórmula u operación matemática
    color_rules = Column(AutoJSON, nullable=True)  # Reglas de color condicional sobre el resultado
    # Si es True, un resultado negativo se presenta y se guarda como 0.
    # Migración: scripts/db_migrations/2026-08-06_add_clamp_negativos_a_math.sql
    clamp_negativos = Column(Boolean, nullable=False, default=False)
    # En qué unidad se devuelve una resta ENTRE FECHAS: 'days' (como siempre),
    # 'years' (años cumplidos: la edad) o 'months'. Se elige en el editor de
    # fórmulas para no tener que escribir el /365.25 a mano.
    # Migración: scripts/db_migrations/2026-09-24_unidad_de_fecha_en_math.sql
    date_unit = Column(String(10), nullable=False, default="days", server_default="days")

    created_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    form = relationship("Form", backref="math_operations")
    
    
    

# Agregar al archivo models.py

class DownloadTemplate(Base):
    __tablename__ = "download_templates"
    
    id = Column(BigInteger, primary_key=True, autoincrement=True)
    user_id = Column(BigInteger, ForeignKey('users.id'), nullable=False)
    name = Column(String(255), nullable=False)
    description = Column(Text, nullable=True)
    
    # Configuración guardada como JSON
    form_ids = Column(AutoJSON, nullable=False)  # Lista de IDs de formularios
    selected_fields = Column(AutoJSON, nullable=False)  # Lista de IDs de campos
    conditions = Column(AutoJSON, nullable=True, default=[])  # Condiciones de filtro
    date_filter = Column(AutoJSON, nullable=True, default={})  # Filtro de fechas
    preferred_format = Column(String(20), nullable=False, default='excel')  # excel, csv, pdf, word
    
    # Metadata
    is_active = Column(Boolean, default=True, nullable=False)
    last_used_at = Column(TIMESTAMP(timezone=True), nullable=True)
    created_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)
    
    # Relación con usuario
    user = relationship("User", backref="download_templates")
    
class Alias(Base):
    __tablename__ = "alias"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(255), unique=True, nullable=False, index=True)
    description = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    def __repr__(self):
        return f"<Alias(id={self.id}, name={self.name})>"

class FormMovimientos(Base):
    __tablename__ = 'forms_movimientos'
    id = Column(BigInteger, primary_key=True, autoincrement=True)
    user_id = Column(BigInteger, ForeignKey('users.id'), nullable=False)
    form_ids = Column(AutoJSON, nullable=False)  # Lista de IDs de formularios
    question_ids = Column(AutoJSON, nullable=False)  # Lista de IDs de preguntas
    # Alias por movimiento (aislado): agrupa campos equivalentes de distintos
    # formatos bajo un mismo nombre, solo dentro de este movimiento. No usa la
    # tabla global `alias`. Estructura: [{"name", "description", "question_ids"}]
    alias_groups = Column(AutoJSON, nullable=True, default=list)
    # Alias por FORMATO (aislado al movimiento): renombra cada formato de origen
    # solo dentro de este movimiento, para mostrarlo en la columna "Formato
    # origen" en vez del título real. Estructura: [{"form_id": int, "alias": str}]
    form_aliases = Column(AutoJSON, nullable=True, default=list)
    # Visores autorizados: lista de user_ids que pueden VER este movimiento
    # (además del dueño y de los admins). Estructura: [int, ...]
    allowed_user_ids = Column(AutoJSON, nullable=True, default=list)
    # Columnas extra de la tabla final (semáforo y observaciones). Se configuran
    # desde la propia tabla y valen para todos los que ven la vista. Estructura:
    # {"color": {"enabled", "mode": "row"|"box", "position": "start"|"end"},
    #  "obs":   {"enabled", "position": "start"|"end"}}
    row_marks_config = Column(AutoJSON, nullable=True)
    title = Column(String(255), nullable=False)
    description = Column(String(255), nullable=True)
    created_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), nullable=False)
    # ✅ USA AutoJSON EN LUGAR DE JSON O TEXT
    id_category = Column(BigInteger, ForeignKey('form_categories.id'), nullable=True)
    is_enabled = Column(Boolean, nullable=False, default=True)

    user = relationship('User', back_populates='forms_movimientos')
    category = relationship("FormCategory", back_populates="forms_movimientos")


class FormMovimientoRowMark(Base):
    """Color de semáforo y observación de UNA fila (un envío) dentro de una
    vista conjunta. Compartido: lo ven todos los visores de la vista."""
    __tablename__ = 'forms_movimiento_row_marks'
    __table_args__ = (
        UniqueConstraint('movimiento_id', 'response_id', name='uq_mov_row_mark'),
    )

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    movimiento_id = Column(BigInteger, ForeignKey('forms_movimientos.id', ondelete='CASCADE'), nullable=False)
    response_id = Column(BigInteger, ForeignKey('responses.id', ondelete='CASCADE'), nullable=False)
    color = Column(String(10), nullable=True)  # rojo | amarillo | verde
    observacion = Column(Text, nullable=True)
    updated_by = Column(BigInteger, ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    updated_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

class RelationQuestionRule(Base):
    __tablename__ = "relation_question_rule"

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    id_form = Column(BigInteger, ForeignKey("forms.id"), nullable=False)
    id_question = Column(BigInteger, ForeignKey("questions.id"), nullable=False)
    id_response = Column(BigInteger, ForeignKey("responses.id"), nullable=True)
    date_notification = Column(DateTime(timezone=True))# Tipo de regla
    time_alert = Column(String(100), nullable=True)  # Hora para alerta o notificación
    enabled = Column(Boolean, default=True, nullable=False)

    # ═══════════════════════════════════════════════════════════════════
    # ✅ NUEVOS CAMPOS — soporte para email_notification combinado con date_notification
    # Cuando `notification_email` tiene valor, el scheduler enviará el recordatorio
    # a ese email en vez de al usuario que diligenció el response.
    # Cuando está en NULL (reglas viejas de campos date_notification),
    # el comportamiento sigue siendo idéntico al de antes: se usa user.email del response.
    # ═══════════════════════════════════════════════════════════════════
    notification_email = Column(String(255), nullable=True)   # Email destinatario custom (campos email_notification)
    notification_message = Column(Text, nullable=True)        # Mensaje personalizado opcional

    # Compromisos (informe 22-nov, 3.1). La regla ya sabía si el correo salió
    # (`enabled`); ahora también si la tarea se hizo y a quién le queda.
    #   done_at / done_by → cuándo y quién lo marcó cumplido (NULL = pendiente)
    #   assigned_to       → a quién le queda; NULL = a quien diligenció
    done_at = Column(TIMESTAMP(timezone=True), nullable=True)
    done_by = Column(BigInteger, ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    assigned_to = Column(BigInteger, ForeignKey('users.id', ondelete='SET NULL'), nullable=True)

    created_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    question = relationship('Question', foreign_keys=[id_question], backref='related_question_rule', uselist=False)
    related_form = relationship('Form', foreign_keys=[id_form], backref='related_form_rule', uselist=False)
    related_response = relationship(
        "Response",
        foreign_keys=[id_response],
        back_populates="question_rules"
    )

class FormSequence(Base):
    """Contador del consecutivo automático (informe 22-nov, 3.2).

    Una fila por (formato, campo, periodo). `period` es el año cuando el
    consecutivo reinicia cada año, o '' si nunca reinicia. Se toma con
    SELECT ... FOR UPDATE dentro de la transacción del envío, así que dos
    envíos simultáneos no pueden sacar el mismo número.
    """
    __tablename__ = 'form_sequences'
    form_id = Column(BigInteger, ForeignKey('forms.id', ondelete='CASCADE'), primary_key=True)
    question_id = Column(BigInteger, ForeignKey('questions.id', ondelete='CASCADE'), primary_key=True)
    period = Column(String(4), primary_key=True, default='', server_default='')
    next_value = Column(BigInteger, nullable=False, default=1, server_default='1')
    updated_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)


class FormSequenceReservation(Base):
    """Número de consecutivo apartado al abrir un formato (3-dic-2026).

    Si quien lo apartó vuelve a abrir el formato, recibe el MISMO número. Si no
    lo usa antes de `expires_at`, el número se le da al siguiente que abra el
    formato (reciclado), para no dejar huecos. `used_at` se llena cuando el
    número queda guardado en un registro. Ver app/core/consecutivos.py.
    """
    __tablename__ = 'form_sequence_reservations'
    id = Column(BigInteger, primary_key=True, autoincrement=True)
    form_id = Column(BigInteger, ForeignKey('forms.id', ondelete='CASCADE'), nullable=False)
    question_id = Column(BigInteger, ForeignKey('questions.id', ondelete='CASCADE'), nullable=False)
    period = Column(String(4), nullable=False, default='', server_default='')
    numero = Column(BigInteger, nullable=False)
    valor = Column(String(255), nullable=False)
    user_id = Column(BigInteger, ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    created_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), nullable=False)
    expires_at = Column(TIMESTAMP(timezone=True), nullable=False)
    used_at = Column(TIMESTAMP(timezone=True), nullable=True)
    response_id = Column(BigInteger, ForeignKey('responses.id', ondelete='SET NULL'), nullable=True)

    __table_args__ = (
        UniqueConstraint('form_id', 'question_id', 'period', 'numero', name='uq_form_seq_reserva_numero'),
        Index('ix_form_seq_reserva_libres', 'form_id', 'question_id', 'period', 'used_at'),
    )


class SignatureCodePerson(Base):
    """Firmante que NO acepta el registro biométrico y firma con un código.

    El registro facial no tiene tabla propia: es una answer de una pregunta
    `regisfacial` cuyo JSON lleva `person_id`, nombre y documento, y de ahí sale
    el directorio de firmantes. Para que esta persona sea un firmante más —y no
    haya que tocar nada de lo facial—, su alta escribe esa MISMA answer, marcada
    `metodo: "codigo"` y con el `person_id` que se guarda aquí. Lo único que
    cambia es el momento de firmar: en vez de la cámara, el código.

    El código es FIJO: se genera al registrar y se queda hasta que un
    administrador genere otro. Por eso se guarda como una contraseña (bcrypt) y
    no se puede volver a leer: si se pierde, se genera uno nuevo y se reenvía.
    """

    __tablename__ = "signature_code_persons"

    id = Column(BigInteger, primary_key=True, autoincrement=True)

    # El id con el que esta persona viaja en las answers, igual que el
    # `person_id` que emite la API facial para los demás.
    person_id = Column(String(64), nullable=False, unique=True)

    full_name = Column(String(255), nullable=False)
    document = Column(String(50), nullable=False)
    email = Column(String(255), nullable=False)

    # bcrypt del código de 6 dígitos. Nunca se guarda en claro ni se devuelve.
    code_hash = Column(String(255), nullable=False)
    code_generated_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), nullable=False)
    code_generated_by_user_id = Column(
        BigInteger, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )

    # Un código fijo de 6 dígitos se adivina si se deja intentar sin freno.
    failed_attempts = Column(Integer, nullable=False, default=0, server_default="0")
    locked_until = Column(TIMESTAMP(timezone=True), nullable=True)
    last_signed_at = Column(TIMESTAMP(timezone=True), nullable=True)

    is_active = Column(Boolean, nullable=False, default=True, server_default="true")

    created_by_user_id = Column(
        BigInteger, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(
        TIMESTAMP(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    created_by = relationship("User", foreign_keys=[created_by_user_id])
    code_generated_by = relationship("User", foreign_keys=[code_generated_by_user_id])

    __table_args__ = (
        Index("ix_signature_code_persons_document", "document"),
        Index("ix_signature_code_persons_email", "email"),
    )


class SignatureCodeEvent(Base):
    """Rastro de lo que pasa con un firmante por código.

    Existe para poder responder después "¿quién firmó esto y cómo?": cada firma
    válida, cada intento fallido y cada vez que se generó un código quedan aquí
    con hora, IP y navegador. Es lo que hace auditable una firma que no tiene
    biometría detrás.
    """

    __tablename__ = "signature_code_events"

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    person_id = Column(String(64), nullable=False)

    # 'code_generated' | 'sign_ok' | 'sign_failed' | 'locked'
    event = Column(String(30), nullable=False)

    response_id = Column(BigInteger, ForeignKey("responses.id", ondelete="SET NULL"), nullable=True)
    form_design_element_id = Column(String(100), nullable=True)
    repeater_row_index = Column(Integer, nullable=True)

    acted_by_user_id = Column(BigInteger, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    client_ip = Column(String(64), nullable=True)
    user_agent = Column(Text, nullable=True)
    detail = Column(Text, nullable=True)

    created_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        Index("ix_signature_code_events_person", "person_id", "created_at"),
        Index("ix_signature_code_events_response", "response_id"),
    )


class TemplateScope(str, enum.Enum):
    private = "private"
    company = "company"
    public = "public"


class FormTemplate(Base):
    __tablename__ = 'form_templates'

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    user_id = Column(BigInteger, ForeignKey('users.id'), nullable=False)
    name = Column(String(255), nullable=False)
    description = Column(String(500), nullable=True)
    id_category = Column(BigInteger, ForeignKey('form_categories.id'), nullable=True)
    tags = Column(AutoJSON, nullable=True, default=[])
    thumbnail_url = Column(Text, nullable=True)
    template_design = Column(AutoJSON, nullable=False, default=[])
    scope = Column(Enum(TemplateScope), nullable=False, default=TemplateScope.private)
    usage_count = Column(BigInteger, nullable=False, default=0)
    is_enabled = Column(Boolean, nullable=False, default=True)
    created_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    # Relationships
    user = relationship('User', back_populates='form_templates')
    category = relationship('FormCategory')


class CategoryApproval(Base):
    __tablename__ = 'category_approvals'

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    category_id = Column(BigInteger, ForeignKey('form_categories.id', ondelete='CASCADE'), nullable=False)
    user_id = Column(BigInteger, ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    sequence_number = Column(Integer, nullable=False, default=1)
    is_mandatory = Column(Boolean, nullable=False, default=True)
    deadline_days = Column(Integer, nullable=True)
    is_active = Column(Boolean, nullable=False, default=True)
    # Método de firma del aprobador (heredado al FormApproval cuando el formato
    # toma sus aprobadores de la categoría):
    #   'button' | 'button_or_facial' | 'facial'
    firm_mode = Column(
        String(20), nullable=False, default='button', server_default='button'
    )
    # Pregunta regisfacial fuente. Obligatoria cuando firm_mode != 'button'.
    firm_source_question_id = Column(
        BigInteger, ForeignKey('questions.id', ondelete='SET NULL'), nullable=True
    )
    created_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    __table_args__ = (
        UniqueConstraint('category_id', 'user_id', name='uq_category_user'),
    )

    # Relationships
    category = relationship('FormCategory', back_populates='approvals')
    user = relationship('User')
    firm_source_question = relationship('Question', foreign_keys=[firm_source_question_id])


class FormApprovalNote(Base):
    """Observaciones sobre un borrador — Guía v3 §5.5. Solo-adición."""
    __tablename__ = 'form_approval_notes'
    id = Column(BigInteger, primary_key=True, autoincrement=True)
    form_id = Column(BigInteger, ForeignKey('forms.id', ondelete='CASCADE'), nullable=False)
    user_id = Column(BigInteger, ForeignKey('users.id'), nullable=False)
    note_text = Column(Text, nullable=False)
    created_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), nullable=False)

    form = relationship('Form')
    user = relationship('User')


class ConsultantScope(str, enum.Enum):
    form = "form"
    user = "user"
    form_user = "form_user"
    category = "category"
    # Cuelga del VALOR, no de un formato ni de un usuario: "todo lo que tenga
    # respondido PORCE III", venga del formato que venga. El valor va en
    # `filter_value`; varios valores = varias asignaciones (el consultor ve la
    # unión de sus reglas).
    answer = "answer"


class ConsultantAssignment(Base):
    __tablename__ = 'consultant_assignments'

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    consultant_id = Column(BigInteger, ForeignKey('users.id', ondelete='CASCADE'), nullable=False, index=True)
    scope = Column(Enum(ConsultantScope), nullable=False)
    form_id = Column(BigInteger, ForeignKey('forms.id', ondelete='CASCADE'), nullable=True)
    target_user_id = Column(BigInteger, ForeignKey('users.id', ondelete='CASCADE'), nullable=True)
    category_id = Column(BigInteger, ForeignKey('form_categories.id', ondelete='CASCADE'), nullable=True)
    created_by = Column(BigInteger, ForeignKey('users.id'), nullable=False)
    is_active = Column(Boolean, nullable=False, default=True)

    # Acotar por la respuesta de una pregunta tipo lista.
    #
    # Sin esto, un consultor con alcance "formato" ve TODAS las respuestas del
    # formato. Con esto se le puede dejar solo un trozo: "las respuestas donde
    # el proyecto sea ALFA". Las dos columnas van juntas o van las dos en nulo
    # (nulo = sin acotar, que es como se comportaba antes).
    #
    # ON DELETE SET NULL: si borran la pregunta, la asignacion deja de acotar
    # en vez de desaparecer o de quedar apuntando a una pregunta que no esta.
    # Ojo: eso ENSANCHA lo que ve el consultor, asi que la pantalla avisa
    # cuando una asignacion tenia filtro y se quedo sin pregunta.
    filter_question_id = Column(
        BigInteger, ForeignKey('questions.id', ondelete='SET NULL'), nullable=True
    )
    filter_value = Column(Text, nullable=True)

    created_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    consultant = relationship('User', foreign_keys=[consultant_id])
    target_user = relationship('User', foreign_keys=[target_user_id])
    creator = relationship('User', foreign_keys=[created_by])
    form = relationship('Form', foreign_keys=[form_id])
    category = relationship('FormCategory', foreign_keys=[category_id])
    filter_question = relationship('Question', foreign_keys=[filter_question_id])


# ═══════════════════════════════════════════════════════════════════════════════
# PROFILES — agrupan usuarios y formatos para que los miembros puedan
# diligenciar los formatos asignados al perfil.
# Solo administradores gestionan estas tablas.
# ═══════════════════════════════════════════════════════════════════════════════

class Profile(Base):
    __tablename__ = 'profiles'

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    name = Column(String(150), nullable=False, unique=True)
    description = Column(Text, nullable=True)
    created_by = Column(BigInteger, ForeignKey('users.id'), nullable=True)
    is_active = Column(Boolean, nullable=False, default=True)
    created_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    creator = relationship('User', foreign_keys=[created_by])
    user_links = relationship('ProfileUser', back_populates='profile', cascade='all, delete-orphan')
    form_links = relationship('ProfileForm', back_populates='profile', cascade='all, delete-orphan')
    category_links = relationship('ProfileCategory', back_populates='profile', cascade='all, delete-orphan')


class ProfileUser(Base):
    __tablename__ = 'profile_users'

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    profile_id = Column(BigInteger, ForeignKey('profiles.id', ondelete='CASCADE'), nullable=False, index=True)
    user_id = Column(BigInteger, ForeignKey('users.id', ondelete='CASCADE'), nullable=False, index=True)
    assigned_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        UniqueConstraint('profile_id', 'user_id', name='uq_profile_user'),
    )

    profile = relationship('Profile', back_populates='user_links')
    user = relationship('User')


class ProfileForm(Base):
    __tablename__ = 'profile_forms'

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    profile_id = Column(BigInteger, ForeignKey('profiles.id', ondelete='CASCADE'), nullable=False, index=True)
    form_id = Column(BigInteger, ForeignKey('forms.id', ondelete='CASCADE'), nullable=False, index=True)
    assigned_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        UniqueConstraint('profile_id', 'form_id', name='uq_profile_form'),
    )

    profile = relationship('Profile', back_populates='form_links')
    form = relationship('Form')


class ProfileCategory(Base):
    __tablename__ = 'profile_categories'

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    profile_id = Column(BigInteger, ForeignKey('profiles.id', ondelete='CASCADE'), nullable=False, index=True)
    category_id = Column(BigInteger, ForeignKey('form_categories.id', ondelete='CASCADE'), nullable=False, index=True)
    assigned_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        UniqueConstraint('profile_id', 'category_id', name='uq_profile_category'),
    )

    profile = relationship('Profile', back_populates='category_links')
    category = relationship('FormCategory')


# ============================================================================
# Integraciones: tabla que define qué formatos puede integrar cada usuario
# vía el endpoint POST /integrations/answers.
# ============================================================================
class IntegratorFormatAccess(Base):
    __tablename__ = 'integrator_format_access'

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    user_id = Column(BigInteger, ForeignKey('users.id', ondelete='CASCADE'), nullable=False, index=True)
    format_id = Column(BigInteger, ForeignKey('forms.id', ondelete='CASCADE'), nullable=False, index=True)
    assigned_by = Column(BigInteger, ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    assigned_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        UniqueConstraint('user_id', 'format_id', name='uq_integrator_format'),
    )

    user = relationship('User', foreign_keys=[user_id], backref='integrator_format_accesses')
    assigner = relationship('User', foreign_keys=[assigned_by])
    form = relationship('Form')


# ═══════════════════════════════════════════════════════════════════════════════
# ACTIVIDADES GENÉRICAS — agrupan formatos y, por cada formato, definen quién lo
# diligencia. El diligenciador se elige a través de un PERFIL (Profile): se elige
# un perfil, se listan sus usuarios y se escoge uno. Un mismo formato puede tener
# varios diligenciadores dentro de la actividad (varias filas form↔usuario).
# Esta capa solo guarda configuración; reutiliza /profiles para leer perfiles.
# Solo administradores gestionan estas tablas.
# ═══════════════════════════════════════════════════════════════════════════════

class GenericActivity(Base):
    __tablename__ = 'generic_activities'

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    name = Column(String(150), nullable=False, unique=True)
    description = Column(Text, nullable=True)
    created_by = Column(BigInteger, ForeignKey('users.id'), nullable=True)
    is_active = Column(Boolean, nullable=False, default=True)

    # ── Clasificación (opcional) ────────────────────────────────────────────
    # La clasificación de la actividad es un valor tomado de las respuestas de
    # una pregunta de un formato (ej: el campo "proyecto" del formato "creación
    # de proyectos"). El admin elige formato + pregunta + valor al crear/editar.
    # El formato de clasificación es independiente de los formatos diligenciados
    # dentro de la actividad. SET NULL para no romper si se borra el formato o
    # la pregunta (el valor de texto queda como respaldo).
    classification_form_id = Column(BigInteger, ForeignKey('forms.id', ondelete='SET NULL'), nullable=True)
    classification_question_id = Column(BigInteger, ForeignKey('questions.id', ondelete='SET NULL'), nullable=True)
    classification_value = Column(String(255), nullable=True)

    # Categoría de formatos donde vive el servicio (una sola, como un formato).
    # En los exploradores y selectores de categoría el servicio sale dentro de
    # ella. SET NULL: borrar la categoría deja el servicio suelto, no lo borra.
    category_id = Column(BigInteger, ForeignKey('form_categories.id', ondelete='SET NULL'), nullable=True, index=True)

    created_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    creator = relationship('User', foreign_keys=[created_by])
    category = relationship('FormCategory', foreign_keys=[category_id])
    classification_form = relationship('Form', foreign_keys=[classification_form_id])
    classification_question = relationship('Question', foreign_keys=[classification_question_id])
    # Diligenciadores asignados (formato↔usuario). OPCIONAL/diferido.
    form_links = relationship('GenericActivityForm', back_populates='activity', cascade='all, delete-orphan')
    # Feature "Servicios" (2026-06-04): formatos que pertenecen al servicio,
    # independiente de si ya tienen diligenciador. Ver GenericActivityFormLink.
    service_form_links = relationship('GenericActivityFormLink', back_populates='activity', cascade='all, delete-orphan')


class GenericActivityForm(Base):
    """Una fila = en la actividad, el formato F lo diligencia el usuario U,
    elegido a través del perfil P. Varios diligenciadores por formato => varias
    filas con el mismo (activity_id, form_id) y distinto user_id.
    profile_id es SET NULL: si el perfil se elimina, la asignación conserva al
    usuario pero pierde la referencia al perfil de origen."""
    __tablename__ = 'generic_activity_forms'

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    activity_id = Column(BigInteger, ForeignKey('generic_activities.id', ondelete='CASCADE'), nullable=False, index=True)
    form_id = Column(BigInteger, ForeignKey('forms.id', ondelete='CASCADE'), nullable=False, index=True)
    profile_id = Column(BigInteger, ForeignKey('profiles.id', ondelete='SET NULL'), nullable=True, index=True)
    user_id = Column(BigInteger, ForeignKey('users.id', ondelete='CASCADE'), nullable=False, index=True)
    assigned_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        UniqueConstraint('activity_id', 'form_id', 'user_id', name='uq_generic_activity_form_user'),
    )

    activity = relationship('GenericActivity', back_populates='form_links')
    form = relationship('Form')
    profile = relationship('Profile')
    user = relationship('User', foreign_keys=[user_id])


class AuthEvent(Base):
    """SM-CARGO-01: eventos de autenticación para el Cargo 7 (Seguridad).
    El backend escribe una fila en cada intento de login; ArIA solo LEE."""
    __tablename__ = 'auth_events'
    id = Column(BigInteger, primary_key=True, autoincrement=True)
    # login_failed | login_success | access_denied | unusual_access | overload
    event_type = Column(String(40), nullable=False, index=True)
    user_id = Column(BigInteger, ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    email = Column(String(255), nullable=True)
    ip = Column(String(64), nullable=True)
    detail = Column(Text, nullable=True)
    created_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), nullable=False, index=True)


# ─────────────────────────────────────────────────────────────────────────────
# Feature "Servicios" (ex actividades genéricas) — 2026-06-04.
# Separa "qué formatos pertenecen al servicio" (usuarios opcionales) de "quién
# diligencia cada formato", agrega la pregunta clasificadora por formato y la
# relación respuesta↔servicio. Schema: _db_changes/2026-06-04_servicios/.
# ─────────────────────────────────────────────────────────────────────────────
class GenericActivityFormLink(Base):
    """Formato que pertenece a un servicio. La asignación de diligenciadores es
    opcional/diferida (vive en generic_activity_forms). Esta tabla responde
    "¿qué formatos tiene el servicio?" aunque aún no tengan diligenciador."""
    __tablename__ = 'generic_activity_form_links'

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    activity_id = Column(BigInteger, ForeignKey('generic_activities.id', ondelete='CASCADE'), nullable=False, index=True)
    form_id = Column(BigInteger, ForeignKey('forms.id', ondelete='CASCADE'), nullable=False, index=True)
    created_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        UniqueConstraint('activity_id', 'form_id', name='uq_generic_activity_form_link'),
    )

    activity = relationship('GenericActivity', back_populates='service_form_links')
    form = relationship('Form')


class FormServiceClassification(Base):
    """La ÚNICA pregunta (texto/select) que un formato usa para clasificar
    servicios. 1 fila por formato (form_id es PK). La marca el creador del
    formato al finalizar (o desde editar formato)."""
    __tablename__ = 'form_service_classification'

    form_id = Column(BigInteger, ForeignKey('forms.id', ondelete='CASCADE'), primary_key=True)
    question_id = Column(BigInteger, ForeignKey('questions.id', ondelete='CASCADE'), nullable=False, index=True)
    created_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    form = relationship('Form')
    question = relationship('Question')


class ResponseServiceLink(Base):
    """Relación respuesta↔servicio: cuando un usuario diligencia un formato con
    pregunta clasificadora, relaciona SU respuesta con uno o varios servicios.
    Reemplaza la "clasificación de la actividad" (que era a nivel de actividad);
    ahora es a nivel de respuesta."""
    __tablename__ = 'response_service_links'

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    response_id = Column(BigInteger, ForeignKey('responses.id', ondelete='CASCADE'), nullable=False, index=True)
    activity_id = Column(BigInteger, ForeignKey('generic_activities.id', ondelete='CASCADE'), nullable=False, index=True)
    # Pregunta clasificadora usada (SET NULL si se borra; el valor queda de respaldo).
    question_id = Column(BigInteger, ForeignKey('questions.id', ondelete='SET NULL'), nullable=True)
    classification_value = Column(String(255), nullable=True)
    created_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        UniqueConstraint('response_id', 'activity_id', name='uq_response_service_link'),
    )

    response = relationship('Response')
    activity = relationship('GenericActivity')
    question = relationship('Question')


class QuestionRequest(Base):
    """Solicitud de creacion de campo enviada por un creator al admin."""
    __tablename__ = 'question_requests'

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    requester_id = Column(BigInteger, ForeignKey('users.id', ondelete='CASCADE'), nullable=False, index=True)
    form_id = Column(BigInteger, ForeignKey('forms.id', ondelete='CASCADE'), nullable=False, index=True)
    question_text = Column(String(255), nullable=False)
    question_type = Column(String(50), nullable=False, default='text')
    description = Column(Text, nullable=True)
    required = Column(Boolean, nullable=False, default=True)
    id_category = Column(BigInteger, ForeignKey('question_categories.id', ondelete='SET NULL'), nullable=True)
    id_alias = Column(BigInteger, ForeignKey('alias.id', ondelete='SET NULL'), nullable=True)
    requester_message = Column(Text, nullable=True)
    status = Column(String(20), nullable=False, default='pending', index=True)
    created_question_id = Column(BigInteger, ForeignKey('questions.id', ondelete='SET NULL'), nullable=True)
    reviewed_by = Column(BigInteger, ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    reviewed_at = Column(TIMESTAMP(timezone=True), nullable=True)
    rejection_reason = Column(Text, nullable=True)
    # ── Modelo del formato ───────────────────────────────────────────────────
    # El creador puede enviar, junto con la solicitud, el diseño del formato en
    # el que trabaja, para que el administrador vea DÓNDE se van a usar los
    # campos que le está pidiendo.
    #
    # Va por invitación: sin esta marca el administrador no puede ver el diseño
    # desde la solicitud. Por eso es un permiso de ESTA solicitud y no un acceso
    # general al formato.
    design_shared = Column(Boolean, nullable=False, default=False, server_default='false')
    design_shared_at = Column(TIMESTAMP(timezone=True), nullable=True)
    created_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    requester = relationship('User', foreign_keys=[requester_id])
    reviewer = relationship('User', foreign_keys=[reviewed_by])
    form = relationship('Form')
    category = relationship('QuestionCategory')
    alias_rel = relationship('Alias')
    created_question = relationship('Question', foreign_keys=[created_question_id])
    fields = relationship('QuestionRequestField', back_populates='request', cascade='all, delete-orphan')


class QuestionRequestField(Base):
    """Campo individual dentro de una solicitud de creacion."""
    __tablename__ = 'question_request_fields'

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    request_id = Column(BigInteger, ForeignKey('question_requests.id', ondelete='CASCADE'), nullable=False, index=True)
    question_text = Column(String(255), nullable=False)
    question_type = Column(String(50), nullable=False, default='text')
    description = Column(Text, nullable=True)
    required = Column(Boolean, nullable=False, default=True)
    id_category = Column(BigInteger, ForeignKey('question_categories.id', ondelete='SET NULL'), nullable=True)
    id_alias = Column(BigInteger, ForeignKey('alias.id', ondelete='SET NULL'), nullable=True)
    status = Column(String(20), nullable=False, default='pending', index=True)
    created_question_id = Column(BigInteger, ForeignKey('questions.id', ondelete='SET NULL'), nullable=True)
    reviewed_by = Column(BigInteger, ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    reviewed_at = Column(TIMESTAMP(timezone=True), nullable=True)
    rejection_reason = Column(Text, nullable=True)
    created_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), nullable=False)

    request = relationship('QuestionRequest', back_populates='fields')
    category = relationship('QuestionCategory')
    alias_rel = relationship('Alias')
    created_question = relationship('Question', foreign_keys=[created_question_id])
    reviewer = relationship('User', foreign_keys=[reviewed_by])


# ═══════════════════════════════════════════════════════════════
# Configuracion de solicitud de RUT por formato
# ═══════════════════════════════════════════════════════════════
class FormRutConfig(Base):
    __tablename__ = 'form_rut_configs'
    id = Column(BigInteger, primary_key=True, autoincrement=True)
    form_id = Column(BigInteger, ForeignKey('forms.id', ondelete='CASCADE'), nullable=False, unique=True)
    email = Column(String(255), nullable=False)
    created_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    form = relationship('Form')


class RutSubmission(Base):
    __tablename__ = 'rut_submissions'
    id = Column(BigInteger, primary_key=True, autoincrement=True)
    form_id = Column(BigInteger, ForeignKey('forms.id', ondelete='CASCADE'), nullable=False)
    user_id = Column(BigInteger, ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    file_path = Column(String(500), nullable=False)
    original_filename = Column(String(500), nullable=True)
    email_sent_to = Column(String(255), nullable=True)
    email_sent = Column(Boolean, default=False, nullable=False)
    submitted_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), nullable=False)

    form = relationship('Form')
    user = relationship('User')
    



# ── Tokens (fase de medición) ────────────────────────────────────────────────
# Los tokens son CAPACIDAD OCUPADA, no consumo: lo que existe ocupa, lo que se
# borra libera. Ver DISENO_tokens_licenciamiento.md en la raíz del proyecto.
# Migración: scripts/db_migrations/2026-08-05_tokens_fase_medicion.sql

class TokenAccount(Base):
    """Saldo de la instalación. Una sola fila (id=1)."""
    __tablename__ = 'token_account'

    id                  = Column(SmallInteger, primary_key=True, default=1)
    tokens_totales      = Column(BigInteger, nullable=False, default=0)
    licencia_firma      = Column(Text, nullable=True)
    licencia_emitida_en = Column(TIMESTAMP(timezone=True), nullable=True)
    licencia_expira_en  = Column(TIMESTAMP(timezone=True), nullable=True)
    verificado_en       = Column(TIMESTAMP(timezone=True), nullable=True)
    # Lo que trae la licencia firmada por la consola y el último intento de
    # reportarle (app/services/consola_reporte.py). Migración 2026-10-19.
    licencia_secuencia   = Column(Integer, nullable=True)
    licencia_estado      = Column(String(20), nullable=True)
    reporte_intentado_en = Column(TIMESTAMP(timezone=True), nullable=True)
    reporte_error        = Column(Text, nullable=True)
    # Licencia v2 (manual maestro v4). Migración 2026-10-20.
    licencia_contenido   = Column(JSONB, nullable=True)   # identidad, canal, plan, módulos, créditos
    tarifas              = Column(JSONB, nullable=False,
                                  server_default=text("'{\"usuario\": 50, \"formato\": 20, \"movimiento\": 20, \"campo\": 2}'::jsonb"))
    creditos_saldo       = Column(BigInteger, nullable=True)
    empresa_logo         = Column(LargeBinary, nullable=True)
    empresa_logo_tipo    = Column(String(30), nullable=True)
    # Interruptor de la fase 2. En FALSE no se bloquea nada: solo se mide.
    bloqueo_activo      = Column(Boolean, nullable=False, default=False)
    actualizado_en      = Column(TIMESTAMP(timezone=True), server_default=func.now(), nullable=False)


class TokenEvent(Base):
    """Registro de altas y bajas de capacidad. Alimenta la detección de fraude
    y permite justificar un cobro ante un reclamo del cliente."""
    __tablename__ = 'token_events'

    id              = Column(BigInteger, primary_key=True, autoincrement=True)
    ocurrido_en     = Column(TIMESTAMP(timezone=True), server_default=func.now(), nullable=False)
    actor_user_id   = Column(BigInteger, ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    entidad_tipo    = Column(String(20), nullable=False)   # usuario|formato|movimiento|vinculo
    entidad_id      = Column(BigInteger, nullable=True)
    accion          = Column(String(10), nullable=False)   # ocupa|libera
    tokens          = Column(Integer, nullable=False)
    ocupado_despues = Column(BigInteger, nullable=True)
    origen          = Column(String(20), nullable=True)    # ui|api|importacion|migracion
    detalle         = Column(Text, nullable=True)
    # Transacción que lo generó. Lo llenan los triggers (migración 2026-10-19)
    # para anular baja+alta del mismo vínculo al guardar un formato.
    txid            = Column(BigInteger, nullable=True)

    actor = relationship('User', foreign_keys=[actor_user_id])


# ═══════════════════════════════════════════════════════════════════════════════
# AVISOS EMERGENTES CONFIGURABLES (Feature #55)
# Un formato puede tener hasta 5 avisos que se disparan en distintos momentos
# y con distintos comportamientos (informativo, advertencia, bloqueante, con
# confirmación obligatoria). El diseñador los configura; el sistema los muestra
# al usuario en el momento preciso.
# Migración: scripts/db_migrations/2026-08-21_form_alerts.sql
# ═══════════════════════════════════════════════════════════════════════════════

class AlertTriggerType(str, enum.Enum):
    on_open = "on_open"              # Al abrir el formato
    on_value = "on_value"            # Al responder cierto valor en un campo
    on_threshold = "on_threshold"    # Al superar un límite numérico
    before_submit = "before_submit"  # Antes de enviar
    on_approve = "on_approve"        # Al aprobar

class AlertDisplayType(str, enum.Enum):
    informative = "informative"                    # Se muestra y se cierra
    warning = "warning"                            # Exige leer antes de seguir
    blocking = "blocking"                          # No deja continuar hasta cumplir condición
    confirmation_required = "confirmation_required"  # Exige marcar «entendido» con registro


class FormAlert(Base):
    """Aviso emergente configurable por el diseñador del formato."""
    __tablename__ = 'form_alerts'

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    form_id = Column(BigInteger, ForeignKey('forms.id', ondelete='CASCADE'), nullable=False, index=True)
    trigger_type = Column(String(20), nullable=False)   # AlertTriggerType
    display_type = Column(String(25), nullable=False)    # AlertDisplayType
    title = Column(String(255), nullable=False)
    message = Column(Text, nullable=False)
    # Campo objetivo (solo para on_value y on_threshold): element_id del form_design
    target_field_id = Column(String(100), nullable=True)
    # Para on_value: valor que dispara el aviso (puede ser texto, opción de select, etc.)
    trigger_value = Column(String(500), nullable=True)
    # Para on_threshold: valor numérico límite y operador de comparación
    threshold_value = Column(String(50), nullable=True)
    threshold_operator = Column(String(5), nullable=True)  # >, <, >=, <=, ==, !=
    is_active = Column(Boolean, nullable=False, default=True)
    # Orden de aparición (si hay varios del mismo trigger_type)
    sort_order = Column(Integer, nullable=False, default=0)
    created_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    form = relationship('Form', backref='alerts')


class FormAlertConfirmation(Base):
    """Registro de quién leyó y confirmó un aviso de tipo confirmation_required.
    Es evidencia legal: nombre, hora y qué aviso confirmó."""
    __tablename__ = 'form_alert_confirmations'

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    alert_id = Column(BigInteger, ForeignKey('form_alerts.id', ondelete='CASCADE'), nullable=False, index=True)
    response_id = Column(BigInteger, ForeignKey('responses.id', ondelete='CASCADE'), nullable=True, index=True)
    user_id = Column(BigInteger, ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    user_name = Column(String(255), nullable=False)
    user_email = Column(String(255), nullable=True)
    confirmed_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), nullable=False)

    alert = relationship('FormAlert', backref='confirmations')
    response = relationship('Response')
    user = relationship('User')


# ═══════════════════════════════════════════════════════════════════════════
# CHAT DE SOPORTE
#
# La conversación vive aquí, en la base de Safemetrics. WhatsApp solo se usa
# para avisarle al agente que hay algo nuevo (app/services/whatsapp.py), nunca
# para transportar la conversación: si Meta no está configurado o se cae, el
# chat sigue funcionando y el agente ve los tickets al entrar a su bandeja.
# ═══════════════════════════════════════════════════════════════════════════

class SupportTicketStatus(enum.Enum):
    """En qué va la solicitud.

    open      → el usuario escribió y nadie ha respondido todavía.
    answered  → un agente ya respondió; se espera al usuario.
    closed    → resuelta. El usuario puede reabrirla escribiendo de nuevo.
    """
    open = "open"
    answered = "answered"
    closed = "closed"


class SupportTicket(Base):
    """Una conversación de soporte entre un usuario y los agentes."""
    __tablename__ = 'support_tickets'

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    user_id = Column(BigInteger, ForeignKey('users.id', ondelete='CASCADE'), nullable=False, index=True)
    # Resumen corto para la bandeja: las primeras palabras del primer mensaje.
    subject = Column(String(255), nullable=False)
    status = Column(
        Enum(SupportTicketStatus, name='support_ticket_status'),
        nullable=False,
        default=SupportTicketStatus.open,
        index=True,
    )
    # Dónde estaba el usuario cuando pidió ayuda: url, formato abierto,
    # navegador. Le ahorra a soporte las tres preguntas de siempre.
    context = Column(AutoJSON, nullable=True)

    assigned_agent_id = Column(BigInteger, ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    # Última vez que un agente abrió esta conversación. De aquí sale la regla
    # antiplaga de los avisos: no se manda WhatsApp si el agente está adentro.
    agent_last_seen_at = Column(TIMESTAMP(timezone=True), nullable=True)
    # Última vez que se avisó por WhatsApp. Evita un mensaje por cada línea
    # que escriba el usuario.
    whatsapp_notified_at = Column(TIMESTAMP(timezone=True), nullable=True)

    created_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)
    # Se mueve con cada mensaje: es el orden natural de la bandeja.
    last_message_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), nullable=False, index=True)
    closed_at = Column(TIMESTAMP(timezone=True), nullable=True)

    user = relationship('User', foreign_keys=[user_id])
    agent = relationship('User', foreign_keys=[assigned_agent_id])
    messages = relationship(
        'SupportMessage',
        back_populates='ticket',
        cascade='all, delete-orphan',
        order_by='SupportMessage.created_at',
    )


class SupportMessage(Base):
    """Un mensaje dentro de una conversación de soporte."""
    __tablename__ = 'support_messages'

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    ticket_id = Column(BigInteger, ForeignKey('support_tickets.id', ondelete='CASCADE'), nullable=False, index=True)
    sender_user_id = Column(BigInteger, ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    # 'user' o 'agent'. Se guarda aparte del rol del usuario porque un admin
    # también puede abrir un ticket como usuario, y entonces escribe de su lado.
    sender_role = Column(String(10), nullable=False)
    # Nombre congelado al momento de escribir: si el usuario se borra, el
    # historial sigue siendo legible.
    sender_name = Column(String(255), nullable=False)
    body = Column(Text, nullable=False)
    created_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), nullable=False)
    # Cuándo lo leyó el otro lado. Alimenta el contador de no leídos.
    read_at = Column(TIMESTAMP(timezone=True), nullable=True)

    ticket = relationship('SupportTicket', back_populates='messages')
    sender = relationship('User')

    __table_args__ = (
        Index('ix_support_messages_ticket_created', 'ticket_id', 'created_at'),
    )


# ═══════════════════════════════════════════════════════════════════════════
# Registro externo por enlace
# ───────────────────────────────────────────────────────────────────────────
# Alguien que NO tiene usuario en Safemetrics (un trabajador de obra) recibe un
# correo con un botón y, al tocarlo, deja su hora y su ubicación en la fila que
# le corresponde de una respuesta ya enviada.
#
# Lo que escribe va como un Answer normal en la respuesta del diligenciador: así
# aparece solo en PDF, Excel, "Consultar respuestas", aprobaciones y móvil. La
# autoría vive aquí, no en el Answer.
# ═══════════════════════════════════════════════════════════════════════════

class FormExternalSignoff(Base):
    """Configuración del registro externo para un formato. Una fila por formato.

    Sin fila = el formato no tiene registro externo y se comporta como siempre.
    """
    __tablename__ = 'form_external_signoff'

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    form_id = Column(BigInteger, ForeignKey('forms.id', ondelete='CASCADE'), nullable=False)
    is_enabled = Column(Boolean, nullable=False, default=True, server_default='true')

    # Repetidor dueño de las filas. NULL = campos sueltos, la solicitud aplica a
    # la respuesta entera y no a una fila.
    repeater_id = Column(String(100), nullable=True)

    # De dónde se saca a quién escribirle.
    email_element_id = Column(String(100), nullable=False)
    name_element_id = Column(String(100), nullable=True)

    # Qué se escribe al confirmar.
    time_element_id = Column(String(100), nullable=False)
    location_element_id = Column(String(100), nullable=True)

    # Condición de fila: solo se le puede pedir el registro a las filas donde
    # este campo tenga uno de estos valores. Nace de "Requiere quedarse = Sí"
    # en una asistencia diaria de 40 trabajadores.
    #
    # NULL = sin condición, todas las filas se pueden pedir (comportamiento
    # anterior a la condición).
    row_condition_element_id = Column(String(100), nullable=True)
    # Arreglo JSON de valores que dejan pasar la fila. Varios = O.
    row_condition_values = Column(AutoJSON, nullable=True)

    # 'on_demand' → lo pide el ingeniero fila por fila (default)
    # 'on_submit' → sale solo al enviar la respuesta, a todo el que tenga la
    #               columna de hora vacía
    trigger_mode = Column(
        String(20), nullable=False, default='on_demand', server_default='on_demand'
    )
    expires_hours = Column(Integer, nullable=False, default=12, server_default='12')
    email_subject = Column(String(255), nullable=True)
    action_label = Column(
        String(80), nullable=False,
        default='Registrar mi salida', server_default='Registrar mi salida',
    )

    created_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(TIMESTAMP(timezone=True), onupdate=func.now(), nullable=True)

    form = relationship('Form')

    __table_args__ = (
        UniqueConstraint('form_id', name='uq_form_external_signoff'),
    )


class ResponseExternalTask(Base):
    """Una solicitud concreta de registro externo, y su evidencia.

    El enlace del correo no lleva el id: lleva un token HMAC firmado sobre él
    (mismo esquema que el QR de verificación del PDF). Se usa una sola vez —
    al confirmar, `status` deja de ser 'pending' y el enlace muere.
    """
    __tablename__ = 'response_external_tasks'

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    response_id = Column(BigInteger, ForeignKey('responses.id', ondelete='CASCADE'), nullable=False)
    form_id = Column(BigInteger, ForeignKey('forms.id', ondelete='CASCADE'), nullable=False)

    # La fila la manda repeater_row_index, nunca la posición visual.
    repeater_id = Column(String(100), nullable=True)
    repeater_row_index = Column(Integer, nullable=True)

    recipient_email = Column(String(255), nullable=False)
    recipient_name = Column(String(255), nullable=True)

    # Congelados al crear la tarea: si reconfiguran el formato después, esta
    # solicitud sigue escribiendo donde se pactó.
    time_element_id = Column(String(100), nullable=False)
    time_question_id = Column(
        BigInteger, ForeignKey('questions.id', ondelete='SET NULL'), nullable=True
    )
    location_element_id = Column(String(100), nullable=True)
    location_question_id = Column(
        BigInteger, ForeignKey('questions.id', ondelete='SET NULL'), nullable=True
    )

    # 'pending' | 'done' | 'expired' | 'cancelled'
    status = Column(String(20), nullable=False, default='pending', server_default='pending')

    requested_by_user_id = Column(
        BigInteger, ForeignKey('users.id', ondelete='SET NULL'), nullable=True
    )
    requested_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), nullable=False)
    expires_at = Column(TIMESTAMP(timezone=True), nullable=False)
    email_sent = Column(Boolean, nullable=False, default=False, server_default='false')

    confirmed_at = Column(TIMESTAMP(timezone=True), nullable=True)
    confirmed_time = Column(String(20), nullable=True)
    confirmed_location = Column(String(100), nullable=True)
    # 'denied' | 'unavailable' | 'timeout' | 'unsupported'. La hora se guarda
    # igual: perderla porque el GPS falló sería peor que no tener coordenadas.
    location_error = Column(String(30), nullable=True)

    client_ip = Column(String(64), nullable=True)
    user_agent = Column(Text, nullable=True)

    response = relationship('Response')
    form = relationship('Form')
    requested_by = relationship('User', foreign_keys=[requested_by_user_id])

    __table_args__ = (
        Index('ix_response_external_tasks_response', 'response_id'),
        Index('ix_response_external_tasks_status', 'status', 'expires_at'),
    )


class ResponseEditRequest(Base):
    """Solicitud de un usuario para editar una respuesta suya ya enviada.

    La pantalla solo deja editar en borrador. Cuando alguien ve un error en algo
    que ya mandó, pide permiso: elige qué campos necesita tocar y el
    administrador aprueba o rechaza desde su bandeja.

    El permiso que concede el administrador es de UN SOLO USO y acotado a los
    campos pedidos. Por eso `status` tiene 'used' aparte de 'approved': sin ese
    estado no se podría distinguir un permiso vigente de uno ya gastado.
    """
    __tablename__ = 'response_edit_requests'

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    response_id = Column(BigInteger, ForeignKey('responses.id', ondelete='CASCADE'), nullable=False)
    form_id = Column(BigInteger, ForeignKey('forms.id', ondelete='CASCADE'), nullable=False)
    # Siempre el dueño de la respuesta: pedir permiso sobre lo ajeno no aplica.
    requester_id = Column(BigInteger, ForeignKey('users.id', ondelete='CASCADE'), nullable=False)

    # 'all' (la respuesta completa) | 'fields' (solo los de `fields`)
    scope = Column(String(10), nullable=False, default='fields', server_default='fields')

    # [{"element_id": "...", "question_id": 12, "label": "Hora de salida"}]
    #
    # Guarda la ETIQUETA junto al id a propósito: si el formato cambia después,
    # el administrador tiene que poder leer qué fue lo que autorizó aunque ese
    # campo ya no exista en el diseño.
    fields = Column(AutoJSON, nullable=True)

    requester_message = Column(Text, nullable=True)

    # Foto de lo que valía cada campo pedido EN EL MOMENTO de la solicitud.
    #
    # Se congela y no se lee en vivo: después de la corrección, leer en vivo
    # mostraría el valor NUEVO y no habría forma de saber qué se cambió. Esta
    # foto es la única prueba de cómo estaba antes, y es lo que hace que el
    # historial sirva de algo.
    #
    # [{"element_id","label","repeater_id","valores":[{"fila","valor"}]}]
    snapshot = Column(AutoJSON, nullable=True)

    # 'pending' | 'approved' | 'rejected' | 'used' | 'cancelled'
    status = Column(String(20), nullable=False, default='pending', server_default='pending')

    reviewed_by = Column(BigInteger, ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    reviewed_at = Column(TIMESTAMP(timezone=True), nullable=True)
    review_message = Column(Text, nullable=True)

    used_at = Column(TIMESTAMP(timezone=True), nullable=True)
    created_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), nullable=False)

    response = relationship('Response')
    form = relationship('Form')
    requester = relationship('User', foreign_keys=[requester_id])
    reviewer = relationship('User', foreign_keys=[reviewed_by])

    __table_args__ = (
        Index('ix_response_edit_requests_response', 'response_id'),
        Index('ix_response_edit_requests_status', 'status', 'created_at'),
    )


class FormVersion(Base):
    """Versión OBSOLETA de un formato: cómo era antes de que el administrador
    aprobara una versión nueva.

    El formato vigente conserva su id (todo lo que lo nombra —relaciones,
    movimientos, perfiles, respuestas— sigue funcionando). Lo que tenía antes
    de aprobarse el borrador se congela aquí: diseño, campos, participantes,
    moderadores y cierre. Solo se lee: no se diligencia ni se edita.

    Sus respuestas son las del formato que se enviaron mientras estuvo vigente
    (valid_from ≤ submitted_at < valid_until).

    Migración: scripts/db_migrations/2026-10-09_form_versions.sql
    """
    __tablename__ = 'form_versions'
    id = Column(BigInteger, primary_key=True, autoincrement=True)
    form_id = Column(BigInteger, ForeignKey('forms.id', ondelete='CASCADE'), nullable=False, index=True)
    version = Column(Integer, nullable=False)
    title = Column(String(255), nullable=True)
    description = Column(Text, nullable=True)
    format_type = Column(String(30), nullable=True)
    approval_mode = Column(String(20), nullable=True)
    form_design = Column(AutoJSON, nullable=True)
    participants = Column(AutoJSON, nullable=True)
    moderators = Column(AutoJSON, nullable=True)
    close_config = Column(AutoJSON, nullable=True)
    change_note = Column(String(500), nullable=True)
    valid_from = Column(TIMESTAMP(timezone=True), nullable=True)
    valid_until = Column(TIMESTAMP(timezone=True), nullable=False)
    published_by = Column(BigInteger, ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    archived_by = Column(BigInteger, ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    archived_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), nullable=False)
    replaced_by_version = Column(Integer, nullable=True)

    form = relationship('Form', foreign_keys=[form_id])
    questions = relationship('FormVersionQuestion', back_populates='form_version',
                             cascade='all, delete-orphan', order_by='FormVersionQuestion.position')

    __table_args__ = (
        UniqueConstraint('form_id', 'version', name='uq_form_versions_form_version'),
    )


class FormVersionQuestion(Base):
    """Copia de cada campo tal como estaba en una versión obsoleta. La pregunta
    puede cambiar o borrarse después; esta foto no."""
    __tablename__ = 'form_version_questions'
    id = Column(BigInteger, primary_key=True, autoincrement=True)
    form_version_id = Column(BigInteger, ForeignKey('form_versions.id', ondelete='CASCADE'), nullable=False, index=True)
    question_id = Column(BigInteger, nullable=False)
    question_text = Column(String(255), nullable=True)
    description = Column(Text, nullable=True)
    question_type = Column(String(50), nullable=True)
    required = Column(Boolean, nullable=True)
    options = Column(AutoJSON, nullable=True)
    position = Column(Integer, nullable=False, default=0)

    form_version = relationship('FormVersion', back_populates='questions')


class ResponsibilityTransfer(Base):
    """Una vez que alguien le pasó responsabilidades a otra persona."""
    __tablename__ = 'responsibility_transfers'
    id = Column(BigInteger, primary_key=True, autoincrement=True)
    from_user_id = Column(BigInteger, ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    to_user_id = Column(BigInteger, ForeignKey('users.id', ondelete='CASCADE'), nullable=False, index=True)
    created_by = Column(BigInteger, ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    created_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), nullable=False)


class ResponsibilityTransferItem(Base):
    """Cada responsabilidad movida, con la persona de quien era al principio.
    Se identifica por tipo + formato + detalle y no por el id de su fila,
    porque editar un formato recrea esas filas."""
    __tablename__ = 'responsibility_transfer_items'
    id = Column(BigInteger, primary_key=True, autoincrement=True)
    transfer_id = Column(BigInteger, ForeignKey('responsibility_transfers.id', ondelete='CASCADE'), nullable=False, index=True)
    kind = Column(String(20), nullable=False)
    form_id = Column(BigInteger, ForeignKey('forms.id', ondelete='CASCADE'), nullable=False)
    response_id = Column(BigInteger, ForeignKey('responses.id', ondelete='CASCADE'), nullable=True)
    detail = Column(String(60), nullable=False, default='', server_default='')
    original_user_id = Column(BigInteger, ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    # Quien la recibió ya la tenía por su cuenta: si la vuelve a pasar, la conserva.
    already_had = Column(Boolean, nullable=False, default=False, server_default='false')
    # NULL = quien la recibió la sigue teniendo.
    passed_transfer_id = Column(BigInteger, ForeignKey('responsibility_transfers.id', ondelete='SET NULL'), nullable=True)
