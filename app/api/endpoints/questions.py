# Changes to be committed:
#	modified:   app/api/endpoints/questions.py
#

import json
import logging
import unicodedata
import re
from collections import defaultdict
import hashlib
from datetime import datetime
from fastapi import APIRouter, Depends, HTTPException, status

logger = logging.getLogger(__name__)
from fastapi.params import Query
from pydantic import BaseModel, Field
from pymysql import IntegrityError
from sqlalchemy import String, cast, distinct, exists, func, or_, select, text
from sqlalchemy.orm import Session, joinedload, selectinload, load_only
from typing import List, Optional
from app.database import get_db
from app.models import Answer, Response, Form, FormQuestion, Question, QuestionCategory, QuestionLocationRelation, QuestionTableRelation, QuestionType, RelationQuestionRule, User, UserType
from app.crud import (
    _con_pregunta_relacionada,
    create_question_table_relation_logic,
    update_question_table_relation_logic,
    delete_question_table_relation_logic,
    delete_question_from_db,
    get_filtered_questions,
    get_question_by_id_with_category,
    get_questions_by_category_id,
    get_related_or_filtered_answers_optimized,
    get_unrelated_questions,
    update_question,
    get_questions,
    get_question_by_id,
    create_options,
    get_options_by_question_id,
)
from app.schemas import (
    DetectSelectRelationsRequest,
    QuestionCategoryCreate,
    QuestionCategoryOut,
    QuestionCreate,
    QuestionLocationRelationCreate,
    QuestionLocationRelationOut,
    QuestionTableRelationCreate,
    QuestionTableRelationUpdate,
    QuestionUpdate,
    QuestionResponse,
    OptionResponse,
    OptionCreate,
    QuestionUpdatePayload,
    QuestionWithCategory,
    RelationQuestionRuleCreate,
    RelationQuestionRuleResponse,
    UpdateQuestionCategory,
)
from app.core.security import get_current_user, require_roles
from app.core import cache_listas, consecutivos, unique_answers

router = APIRouter()


# ─────────────────────────────────────────────────────────────────────────────
# Unicidad de question_text (insensible a mayúsculas, acentos y espacios).
# No se permite crear/editar una pregunta cuyo texto ya exista. No hay constraint
# en BD (existen duplicados históricos); la regla se aplica solo a NUEVAS
# colisiones a nivel de aplicación.
# ─────────────────────────────────────────────────────────────────────────────

def _normalize_question_text(text: Optional[str]) -> str:
    """Normaliza para comparar unicidad: minúsculas, sin acentos, espacios
    colapsados/recortados."""
    if not text:
        return ""
    t = unicodedata.normalize("NFKD", text)
    t = "".join(c for c in t if not unicodedata.combining(c))
    return " ".join(t.lower().split())


def _find_duplicate_question(db: Session, text: str, exclude_id: Optional[int] = None):
    """Devuelve (id, texto) de la primera pregunta con texto normalizado idéntico,
    o None. Compara en Python para honrar la insensibilidad a acentos sin depender
    de extensiones de Postgres."""
    norm = _normalize_question_text(text)
    if not norm:
        return None
    q = db.query(Question.id, Question.question_text)
    if exclude_id is not None:
        q = q.filter(Question.id != exclude_id)
    for qid, qtext in q.all():
        if _normalize_question_text(qtext) == norm:
            return (qid, qtext)
    return None


@router.get("/check-text")
def check_question_text(
    question_text: str = Query(..., min_length=1),
    exclude_id: Optional[int] = Query(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Indica si ya existe una pregunta con el mismo texto (comparación insensible
    a mayúsculas, acentos y espacios). Para validación en vivo en el frontend.
    `exclude_id` excluye la propia pregunta al editar. Debe ir ANTES de cualquier
    ruta GET `/{question_id}` para no colisionar con el parámetro de ruta."""
    dup = _find_duplicate_question(db, question_text, exclude_id)
    if dup:
        return {"exists": True, "existing_id": dup[0], "existing_text": dup[1]}
    return {"exists": False}


@router.get("/{question_id}/answer-exists")
def check_answer_exists(
    question_id: int,
    value: str = Query(..., min_length=1),
    exclude_response_id: Optional[int] = Query(None),
    form_id: Optional[int] = Query(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Indica si `value` ya fue registrado para esta pregunta en otra respuesta
    enviada (los borradores no cuentan). Alimenta la validación de "respuestas
    no repetidas" al diligenciar. Con `form_id` el alcance es ese formato, que
    es el mismo que exige el servidor al guardar (app/core/unique_answers.py);
    sin él, toda la instalación. `exclude_response_id` ignora la propia
    respuesta al editar."""
    rid = unique_answers.buscar_repetido(db, question_id, value, form_id, exclude_response_id)
    if rid is not None:
        return {"exists": True, "response_id": rid}
    return {"exists": False}


# Formatos vinculados a cada pregunta: en consulta aparte y solo id + título
# (lo único que pide FormBasicInfo). Con joinedload viajaba la fila completa
# del formato —form_design incluido— repetida por cada pregunta suya
# (auditoría 20-nov #13).
_FORMS_LIVIANOS = selectinload(Question.forms).load_only(Form.id, Form.title)


@router.get("/forms/available")
def get_available_forms(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Retorna la lista de formatos disponibles para asignar a una pregunta.
    Usado en el modal de selección de formato al crear una pregunta.
    """

    en_cache = cache_listas.obtener("formatos_disponibles")
    if en_cache is not None:
        return en_cache

    forms = (
        db.query(Form.id, Form.title, Form.description, Form.format_type)
        .filter(Form.is_enabled == True)
        .order_by(Form.title)
        .all()
    )

    return cache_listas.guardar("formatos_disponibles", [
        {
            "id": f.id,
            "title": f.title,
            "description": f.description,
            "format_type": f.format_type.value if f.format_type else None,
        }
        for f in forms
    ])


@router.get("/by-form/{form_id}")
def get_questions_by_form(
    form_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Retorna todas las preguntas que tienen id_form igual al form_id recibido.
    Permite saber qué preguntas pertenecen originalmente a un formato.
    """

    questions = (
        db.query(Question)
        .options(
            joinedload(Question.category),
            joinedload(Question.options),
        )
        .filter(Question.id_form == form_id)
        .order_by(Question.id)
        .all()
    )

    return questions


def _validar_tipo(tipo: str):
    """Un tipo que no existe reventaba al guardar (500 "error interno", sin pista): ArIA pidió
    'datetime', que es un COMPONENTE de pantalla sobre una pregunta de tipo date."""
    from app.models import QuestionType
    validos = [t.value for t in QuestionType]
    if tipo not in validos:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"El tipo de pregunta '{tipo}' no existe. Tipos válidos: {', '.join(validos)}.")


@router.post("/", response_model=QuestionResponse, status_code=status.HTTP_201_CREATED)
def create_question_endpoint(
    question: QuestionCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Crea una nueva pregunta.
    """
    # Guía v3 §5.1: admin y creator pueden crear campos directamente.
    if current_user.user_type.name not in ("admin", "creator"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Se requiere ser admin o creator para crear campos"
        )
    
    _validar_tipo(question.question_type)

    # Validar que el formato exista si se especifica
    if question.id_form:
        form_exists = db.query(Form).filter(Form.id == question.id_form).first()
        if not form_exists:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="El formato especificado no existe"
            )

    # No permitir texto duplicado (insensible a mayúsculas/acentos/espacios).
    dup = _find_duplicate_question(db, question.question_text)
    if dup:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Ya existe una pregunta con ese texto (#{dup[0]}). No se permiten preguntas duplicadas."
        )

    # Categoría inexistente: antes reventaba la llave foránea y salía un 500 "Error interno" sin
    # pista; quien llamaba (ArIA) no podía corregirse (guion AGO, corrida 4: id_category=44).
    if question.id_category is not None and not db.query(QuestionCategory.id).filter(
            QuestionCategory.id == question.id_category).first():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"La categoría de campos {question.id_category} no existe.")

    try:
        db_question = Question(
            question_text=question.question_text.upper().strip() if question.question_text else question.question_text,
            description=question.description.upper().strip() if question.description else question.description,
            question_type=question.question_type,
            required=question.required,
            unique_answer=getattr(question, "unique_answer", False),
            sequence_config=_config_consecutivo(question.question_type, getattr(question, "sequence_config", None)),
            root=question.root,
            id_category=question.id_category,
            id_form=question.id_form,
        )
        db.add(db_question)
        db.commit()
        db.refresh(db_question)
        # Los conteos y los listados en caché cambiaron.
        cache_listas.invalidar()
        return db_question
    except IntegrityError:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Error to create a question with the provided information"
        )

@router.put("/{question_id}", response_model=QuestionResponse)
def update_question_endpoint(
    question_id: int,
    question: QuestionUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles([UserType.admin, UserType.creator]))
):
    """
    Actualiza una pregunta existente en el sistema.

    Solo los usuarios con rol de **administrador** pueden modificar preguntas.  
    Este endpoint permite actualizar uno o más campos de una pregunta existente, como su texto, tipo o si es obligatoria.

    Parámetros:
    -----------
    question_id : int
        ID de la pregunta que se desea actualizar.

    question : QuestionUpdate
        Objeto con los nuevos datos de la pregunta. Solo se actualizarán los campos proporcionados:
        - `question_text` (str, opcional): Nuevo texto de la pregunta.
        - `question_type` (str, opcional): Nuevo tipo de pregunta.
        - `required` (bool, opcional): Nuevo valor que indica si es obligatoria.
        - `root` (bool, opcional): Nuevo valor que indica si es pregunta raíz.

    db : Session
        Sesión de base de datos proporcionada por la dependencia `get_db`.

    current_user : User
        Usuario autenticado, extraído mediante `get_current_user`.

    Retorna:
    --------
    QuestionResponse:
        Objeto con los datos actualizados de la pregunta.

    Lanza:
    ------
    
    HTTPException:
        - 403: Si el usuario no tiene permisos para actualizar preguntas.
        - 404: Si la pregunta con el ID especificado no existe.
        - 400: Si ocurre un error de integridad al actualizar la pregunta.
    """
    # Restringir la actualización de preguntas solo a usuarios permitidos (e.g., admin)
    if current_user.user_type.name != UserType.admin.name:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User does not have permission to update questions"
        )
    
    db_question = get_question_by_id(db, question_id)
    if not db_question:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Question not found")
    if question.question_type is not None:
        _validar_tipo(question.question_type)

    # No permitir texto duplicado SOLO si el texto realmente cambia. Si se deja
    # igual (incluido un duplicado histórico), se permite guardar sin tocarlo.
    if (
        question.question_text is not None
        and _normalize_question_text(question.question_text)
        != _normalize_question_text(db_question.question_text)
    ):
        dup = _find_duplicate_question(db, question.question_text, exclude_id=question_id)
        if dup:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Ya existe otra pregunta con ese texto (#{dup[0]}). No se permiten preguntas duplicadas."
            )

    actualizada = update_question(db=db, question_id=question_id, question=question)
    cache_listas.invalidar()
    return actualizada

@router.get("/search", response_model=List[QuestionWithCategory])
def search_questions(
    q: str = Query("", description="Texto a buscar en el nombre o la descripción; si es un número, también busca por id"),
    limit: int = Query(100, ge=1, le=500, description="Cuántos resultados como máximo"),
    question_type: Optional[str] = Query(None, description="Filtrar por tipo de pregunta"),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Busca preguntas en todo el sistema, EN LA BASE.

    La pantalla de Campos hacía esta búsqueda en el navegador, y para eso tenía
    que haberse traído antes las miles de preguntas del sistema (1,4 MB). Aquí
    busca la base y devuelve un máximo acotado de resultados.

    Busca en el nombre y en la descripción, sin distinguir mayúsculas, y si lo
    escrito es un número también trae la pregunta con ese id.
    """
    texto = (q or "").strip()

    consulta = db.query(Question).options(
        joinedload(Question.category),
        _FORMS_LIVIANOS,
    )

    if question_type:
        consulta = consulta.filter(cast(Question.question_type, String) == question_type)

    if texto:
        patron = f"%{texto}%"
        condiciones = [
            Question.question_text.ilike(patron),
            Question.description.ilike(patron),
        ]
        if texto.isdigit():
            condiciones.append(Question.id == int(texto))
        preguntas = consulta.filter(or_(*condiciones)).order_by(Question.id).limit(limit).all()
    else:
        # Sin texto: las últimas creadas. Es lo que se muestra en el selector de
        # pregunta de origen mientras nadie ha escrito nada, para que la lista no
        # aparezca vacía sin traerse el banco entero.
        preguntas = consulta.order_by(Question.id.desc()).limit(limit).all()

    return _con_pregunta_relacionada(db, preguntas)


@router.get("/picker/formats")
def get_picker_formats(
    question_type: Optional[str] = Query(
        None,
        description="Filtrar por tipo de pregunta (p. ej. `regisfacial` para los campos de firma)",
    ),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Paso 1 del selector de pregunta de origen: en qué formato buscar.

    Devuelve los formatos que TIENEN preguntas vinculadas, con cuántas tiene cada
    uno, más los dos atajos del selector: cuántas preguntas hay en total y
    cuántas no están en ningún formato.

    Antes esto se calculaba en el navegador recorriendo TODAS las preguntas del
    sistema (1.114 ms y 1,4 MB de descarga cada vez que se abría el selector).
    Aquí son dos consultas con GROUP BY que no traen ninguna pregunta.
    """
    clave_cache = f"picker_formatos:{question_type or 'todos'}"
    en_cache = cache_listas.obtener(clave_cache)
    if en_cache is not None:
        return en_cache

    filtros = []
    if question_type:
        # `cast` y no comparación directa con el enum: así funciona igual con el
        # enum nativo de Postgres sin depender del driver.
        filtros.append(cast(Question.question_type, String) == question_type)

    formatos = (
        db.query(Form.id, Form.title, func.count(distinct(Question.id)).label("cuantas"))
        .join(FormQuestion, FormQuestion.form_id == Form.id)
        .join(Question, Question.id == FormQuestion.question_id)
        .filter(*filtros)
        .group_by(Form.id, Form.title)
        .order_by(Form.title)
        .all()
    )

    sin_formato = (
        db.query(func.count(Question.id))
        .filter(
            ~exists().where(FormQuestion.question_id == Question.id),
            *filtros,
        )
        .scalar()
    ) or 0

    total = (db.query(func.count(Question.id)).filter(*filtros).scalar()) or 0

    return cache_listas.guardar(clave_cache, {
        "formatos": [
            {"id": f.id, "title": f.title, "count": int(f.cuantas)}
            for f in formatos
        ],
        "sin_formato": int(sin_formato),
        "total": int(total),
    })


@router.get("/picker/questions", response_model=List[QuestionWithCategory])
def get_picker_questions(
    form_id: Optional[int] = Query(None, description="Formato del que traer las preguntas"),
    sin_formato: bool = Query(False, description="Traer las que no están en ningún formato"),
    question_type: Optional[str] = Query(None, description="Filtrar por tipo de pregunta"),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Paso 2 del selector: las preguntas del formato elegido.

    Devuelve lo mismo que el listado completo (categoría, formatos vinculados y
    la pregunta de la que trae datos), así que el cliente las puede usar igual.
    """
    query = db.query(Question).options(
        joinedload(Question.category),
        _FORMS_LIVIANOS,
    )

    if sin_formato:
        query = query.filter(~exists().where(FormQuestion.question_id == Question.id))
    elif form_id is not None:
        query = query.filter(
            Question.id.in_(
                select(FormQuestion.question_id).where(FormQuestion.form_id == form_id)
            )
        )

    if question_type:
        query = query.filter(cast(Question.question_type, String) == question_type)

    return _con_pregunta_relacionada(db, query.order_by(Question.id).all())


@router.get("/", response_model=List[QuestionWithCategory])
def get_all_questions(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Obtiene todas las preguntas registradas en el sistema.

    Este endpoint permite recuperar una lista de todas las preguntas disponibles en la base de datos.  
    El usuario debe estar autenticado para poder acceder a esta información.

    Parámetros:
    -----------
    db : Session
        Sesión de base de datos proporcionada por la dependencia `get_db`.

    current_user : User
        Usuario autenticado, extraído mediante `get_current_user`.

    Retorna:
    --------
    List[QuestionResponse]:
        Lista de objetos que representan las preguntas almacenadas.

    Lanza:
    ------
    HTTPException:
        - 403: Si el usuario no está autenticado.
    """
    if current_user is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User does not have permission to get all questions"
        )
    else:
        # Traer todas las preguntas de la base de datos
        questions = get_questions(db)
        return questions

@router.get("/regisfacial/available")
def list_regisfacial_questions(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Lista todas las preguntas tipo `regisfacial` del sistema con el formato
    al que están asociadas.

    Lo usa la UI de configuración de aprobadores: el admin selecciona aquí
    de qué pregunta de registro facial se validará al aprobador, igual que
    un campo `firm` selecciona su `sourceQuestionId`.

    Retorna:
        [{ id, question_text, form_id, form_name }, ...]
    """

    rows = (
        db.query(
            Question.id.label("id"),
            Question.question_text.label("question_text"),
            Form.id.label("form_id"),
            Form.title.label("form_name"),
        )
        .outerjoin(FormQuestion, FormQuestion.question_id == Question.id)
        .outerjoin(Form, Form.id == FormQuestion.form_id)
        .filter(Question.question_type == QuestionType.regisfacial)
        .order_by(Form.title.nulls_last(), Question.question_text)
        .all()
    )

    # Una misma pregunta puede aparecer en varios formatos vía FormQuestion;
    # devolvemos cada combinación. La UI puede mostrarlo como "Pregunta — Formato".
    return [
        {
            "id": r.id,
            "question_text": r.question_text,
            "form_id": r.form_id,
            "form_name": r.form_name,
        }
        for r in rows
    ]


@router.get("/get_question_by_id_with_category/{question_id}", response_model=QuestionWithCategory)
def get_question_by_id_endpoint(
    question_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Obtiene una pregunta específica por su ID.

    Parámetros:
    -----------
    question_id : int
        ID de la pregunta a consultar.
    
    db : Session
        Sesión de base de datos proporcionada por la dependencia `get_db`.

    current_user : User
        Usuario autenticado, extraído mediante `get_current_user`.

    Retorna:
    --------
    QuestionWithCategory:
        Objeto que representa la pregunta con su categoría.

    Lanza:
    ------
    HTTPException:
        - 403: Si el usuario no está autenticado.
        - 404: Si la pregunta no existe.
    """

    
    question = get_question_by_id_with_category(db, question_id)
    
    if question is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Question with id {question_id} not found"
        )
    
    return question
    
@router.post("/options/", response_model=List[OptionResponse])
def create_multiple_options(options: List[OptionCreate], db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """
    Crea múltiples opciones para una o varias preguntas.

    Este endpoint permite crear varias opciones de respuesta asociadas a preguntas existentes.  
    El usuario debe estar autenticado para realizar esta operación.

    Parámetros:
    -----------
    options : List[OptionCreate]
        Lista de objetos con los datos de cada opción a crear:
        - `question_id` (int): ID de la pregunta a la que pertenece la opción.
        - `option_text` (str): Texto de la opción.

    db : Session
        Sesión activa de la base de datos proporcionada por la dependencia `get_db`.

    current_user : User
        Usuario autenticado mediante `get_current_user`.

    Retorna:
    --------
    List[OptionResponse]:
        Lista con las opciones creadas exitosamente.

    Lanza:
    ------
    HTTPException:
        - 403: Si el usuario no está autenticado.
        - 400: Si ocurre un error de integridad al crear las opciones.
    """
    if current_user is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User does not have permission to create options"
        )
    else: 
        return create_options(db=db, options=options)

@router.get("/options/{question_id}", response_model=List[OptionResponse])
def read_options_by_question(question_id: int, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """
    Obtiene todas las opciones asociadas a una pregunta específica.

    Este endpoint permite recuperar la lista de opciones de respuesta vinculadas a una pregunta determinada por su ID.  
    El usuario debe estar autenticado para acceder a esta información.

    Parámetros:
    -----------
    question_id : int
        ID de la pregunta de la cual se desean obtener las opciones.

    db : Session
        Sesión activa de la base de datos, inyectada mediante la dependencia `get_db`.

    current_user : User
        Usuario autenticado mediante la dependencia `get_current_user`.

    Retorna:
    --------
    List[OptionResponse]:
        Lista de opciones asociadas a la pregunta especificada.

    Lanza:
    ------
    HTTPException:
        - 403: Si el usuario no está autenticado.
    """
    if current_user is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User does not have permission to get options"
        )
    else: 
        return get_options_by_question_id(db=db, question_id=question_id)

@router.delete("/options/{option_id}")
def delete_option(option_id: int, db: Session = Depends(get_db), current_user: User = Depends(require_roles([UserType.admin, UserType.creator]))):
    """Quita una opción de una pregunta. Las respuestas guardan el texto, no el id de la opción."""
    from app.models import Option
    option = db.get(Option, option_id)
    if option is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Option with id {option_id} not found")
    db.delete(option)
    db.commit()
    cache_listas.invalidar()
    return {"ok": True, "option_id": option_id}

@router.delete("/delete/{question_id}")
def delete_question(question_id: int, db: Session = Depends(get_db), current_user: User = Depends(require_roles([UserType.admin, UserType.creator]))):
    """
    Elimina una pregunta y todas sus relaciones en cascada.

    Este endpoint permite eliminar una pregunta del sistema junto con todas sus dependencias, como respuestas, opciones, relaciones y filtros.  
    El usuario debe estar autenticado para ejecutar esta operación.

    Parámetros:
    -----------
    question_id : int
        ID de la pregunta que se desea eliminar.

    db : Session
        Sesión activa de la base de datos proporcionada por `get_db`.

    current_user : User
        Usuario autenticado mediante `get_current_user`.

    Retorna:
    --------
    dict:
        Mensaje de confirmación o resultado de la operación.

    Lanza:
    ------
    HTTPException:
        - 403: Si el usuario no está autenticado.
    """
    # SECURITY (IDOR H): gestionar preguntas es administrativo; el gating de rol
    # lo aplica require_roles en la firma (admin/creator). Se elimina el check
    # muerto. Los consumidores (Welcome.tsx, CreateQuestion.tsx) son flujos de
    # gestión de preguntas usados por admin/creator.
    # Guía v3 §6.2: campo consumido no se borra
    from app.services.integrity import check_can_delete_question
    check = check_can_delete_question(db, question_id)
    if not check["allowed"]:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail={"message": check["message"], "consumers": check["consumers"]})

    borrada = delete_question_from_db(db, question_id)
    cache_listas.invalidar()
    return borrada


        
@router.get("/unrelated_questions/{form_id}")
def get_unrelated_questions_endpoint(
    form_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles([UserType.admin, UserType.creator])),
):
    """
    Obtiene todas las preguntas que no están relacionadas con un formulario específico.

    SECURITY (ID-005): requiere admin o creator (herramienta de diseño de forms).

    Este endpoint devuelve una lista de preguntas que aún no están asociadas al formulario con el `form_id` proporcionado.
    Es útil para agregar nuevas preguntas a un formulario sin duplicar las ya relacionadas.

    Parámetros:
    -----------
    form_id : int
        ID del formulario al que se desea buscar preguntas no relacionadas.

    db : Session
        Sesión activa de base de datos proporcionada por la dependencia `get_db`.

    Retorna:
    --------
    List[Question]:
        Lista de preguntas que no están asociadas al formulario indicado.
    """
    unrelated_questions = get_unrelated_questions(db, form_id)
    return unrelated_questions


@router.get("/filtered")
def fetch_filtered_questions(db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """
    Obtiene preguntas raíz, sus respuestas únicas y formularios no raíz asignados al usuario.

    Este endpoint devuelve:
    - Preguntas donde `root=True`.
    - Respuestas únicas asociadas a esas preguntas.
    - Formularios donde `is_root=False` y que estén asignados al usuario autenticado.

    El usuario debe estar autenticado para acceder a este recurso.

    Parámetros:
    -----------
    db : Session
        Sesión activa de la base de datos.

    current_user : User
        Usuario autenticado extraído mediante la dependencia `get_current_user`.

    Retorna:
    --------
    dict:
        Un diccionario con:
        - `default_questions`: Lista de preguntas raíz (`root=True`).
        - `answers`: Diccionario con respuestas únicas agrupadas por pregunta.
        - `non_root_forms`: Lista de formularios asignados al usuario (`is_root=False`).

    Lanza:
    ------
    HTTPException:
        - 403: Si el usuario no está autenticado.
    """
    if current_user is None:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="User does not have permission to get options"
            )
    else: 

        return get_filtered_questions(db, current_user.id)


@router.post("/question-table-relation/")
def create_question_table_relation(
    relation_data: QuestionTableRelationCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles([UserType.admin, UserType.creator])),
):
    """
    Crea una relación entre una pregunta y una tabla externa.

    Este endpoint permite establecer una relación entre una pregunta y una tabla externa
    (por ejemplo, para cargar datos dinámicamente) mediante un campo específico.
    Opcionalmente, también puede relacionarse con otra pregunta.

    SECURITY (ID-005 / ID-006): solo admin/creator pueden crear relaciones; además
    se bloquean campos sensibles (password, recognition_id, ...) en capa de creación
    y de lectura (ver app/crud.py: _BLOCKED_RELATION_FIELDS).

    Parámetros:
    -----------
    relation_data : QuestionTableRelationCreate
        Objeto con la información necesaria para crear la relación:
        - `question_id` (int): ID de la pregunta origen.
        - `name_table` (str): Nombre de la tabla relacionada.
        - `related_question_id` (Optional[int]): ID de la pregunta relacionada (si aplica).
        - `field_name` (Optional[str]): Campo específico que se utilizará en la relación.

    db : Session
        Sesión activa de base de datos proporcionada por la dependencia `get_db`.

    Retorna:
    --------
    dict:
        Diccionario con un mensaje de éxito y los datos de la relación creada.

    Lanza:
    ------
    HTTPException:
        - 404: Si no se encuentra la pregunta o la pregunta relacionada.
        - 400: Si ya existe una relación para la pregunta dada.
        - 403: Si el usuario no es admin o creator.
    """
    if current_user.user_type not in (UserType.admin, UserType.creator):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Solo admin o creator pueden crear relaciones de tabla",
        )
    relation = create_question_table_relation_logic(
        db=db,
        question_id=relation_data.question_id,
        name_table=relation_data.name_table,
        related_question_id=relation_data.related_question_id,
        related_form_id=relation_data.related_form_id,
        field_name=relation_data.field_name,  # <-- NUEVO
        logged_user_part=relation_data.logged_user_part
    )

    return {
        "message": "Relation created successfully",
        "data": {
            "id": relation.id,
            "question_id": relation.question_id,
            "related_question_id": relation.related_question_id,
            "related_form_id": relation.related_form_id,
            "name_table": relation.name_table,
            "field_name": relation.field_name,  # <-- NUEVO
            "logged_user_part": relation.logged_user_part
        }
    }


@router.put("/question-table-relation/{question_id}")
def update_question_table_relation(
    question_id: int,
    relation_data: QuestionTableRelationUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles([UserType.admin, UserType.creator])),
):
    """
    RE-APUNTA la lista de una pregunta a otro origen (o la crea si no tenía).

    Hasta ahora la relación se creaba UNA vez y quedaba congelada: el POST responde
    `400 Relation already exists` y no había forma de cambiarla. Eso obligaba a borrar
    el campo y rehacerlo —perdiendo su posición en el diseño y sus respuestas— cada vez
    que el origen cambiaba ("el precio ahora sale de F3 y no de F7"), y dejaba mudos los
    campos de un formato reconstruido, que reusa las preguntas del anterior con su
    relación vieja apuntando a un formato ya borrado.

    Es UPSERT: si la pregunta no tenía relación, la crea. Idempotente.

    Permisos: admin o creator (igual que el POST — muta el diseño del formato).
    """
    if current_user.user_type not in (UserType.admin, UserType.creator):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Solo admin o creator pueden modificar relaciones de tabla",
        )
    relation = update_question_table_relation_logic(
        db=db,
        question_id=question_id,
        name_table=relation_data.name_table,
        related_question_id=relation_data.related_question_id,
        related_form_id=relation_data.related_form_id,
        field_name=relation_data.field_name,
        logged_user_part=relation_data.logged_user_part,
    )
    return {
        "message": "Relation updated successfully",
        "data": {
            "id": relation.id,
            "question_id": relation.question_id,
            "related_question_id": relation.related_question_id,
            "related_form_id": relation.related_form_id,
            "name_table": relation.name_table,
            "field_name": relation.field_name,
            "logged_user_part": relation.logged_user_part,
        },
    }


@router.delete("/question-table-relation/{question_id}")
def delete_question_table_relation(
    question_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles([UserType.admin, UserType.creator])),
):
    """
    Quita la relación de una pregunta: el campo deja de listar y vuelve a ser normal.

    Idempotente: si la pregunta no tenía relación responde 200 con `deleted: false`
    (el estado deseado ya está) en vez de 404. Sirve además para limpiar relaciones
    que quedaron apuntando a formatos borrados.

    Permisos: admin o creator.
    """
    if current_user.user_type not in (UserType.admin, UserType.creator):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Solo admin o creator pueden borrar relaciones de tabla",
        )
    borrada = delete_question_table_relation_logic(db=db, question_id=question_id)
    return {
        "message": ("Relation deleted successfully" if borrada
                    else "La pregunta no tenía relación; no hay nada que borrar"),
        "deleted": borrada,
        "question_id": question_id,
    }


# Endpoint actualizado
@router.get("/question-table-relation/files/{question_id}")
def get_file_answers(
    question_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Devuelve los archivos subidos como respuesta a una pregunta tipo file.
    Sigue la relacion question_table_relations para buscar archivos en la
    pregunta relacionada si la pregunta directa no tiene archivos.
    """
    from app.models import Answer, Response, User as UserModel, QuestionTableRelation

    # Buscar la pregunta donde estan los archivos:
    # 1. Directamente en esta pregunta
    # 2. En la pregunta relacionada (question_table_relations.related_question_id)
    # 3. En preguntas que apuntan a esta (relacion inversa)
    target_ids = [question_id]

    relation = db.query(QuestionTableRelation).filter(
        QuestionTableRelation.question_id == question_id
    ).first()
    if relation and relation.related_question_id:
        target_ids.append(relation.related_question_id)

    # Relacion inversa: si otra pregunta apunta a esta
    inverse_rels = db.query(QuestionTableRelation).filter(
        QuestionTableRelation.related_question_id == question_id
    ).all()
    for inv in inverse_rels:
        target_ids.append(inv.question_id)

    target_ids = list(set(target_ids))

    rows = (
        db.query(
            Answer.id,
            Answer.answer_text,
            Answer.file_path,
            Answer.response_id,
            Response.submitted_at,
            UserModel.name.label("user_name"),
        )
        .join(Response, Response.id == Answer.response_id)
        .join(UserModel, UserModel.id == Response.user_id)
        .filter(Answer.question_id.in_(target_ids))
        .filter(Answer.file_path.isnot(None))
        .filter(Answer.file_path != "")
        .filter(Response.is_private.is_(False))  # borrador privado: no sale en otros formatos
        .order_by(Response.submitted_at.desc())
        .all()
    )

    files = []
    seen = set()
    for row in rows:
        if row.file_path in seen:
            continue
        seen.add(row.file_path)
        # Nombre legible: usar answer_text si existe, sino el nombre del archivo
        file_name = row.file_path.split("/")[-1].split("\\")[-1] if row.file_path else ""
        display_name = row.answer_text or file_name
        files.append({
            "id": row.id,
            "name": display_name,
            "file_path": row.file_path,
            "file_name": file_name,
            "response_id": row.response_id,
            "user_name": row.user_name,
            "submitted_at": row.submitted_at.isoformat() if row.submitted_at else None,
        })

    return {
        "source": "file_answers",
        "data": files,
        "total": len(files),
    }


@router.get("/question-table-relation/answers/{question_id}")
def get_related_answers(
    question_id: int,
    only_latest: bool = Query(
        False,
        description="Traer solo la respuesta más reciente en vez del listado completo",
    ),
    unique: bool = Query(
        False,
        description=(
            "Devolver `data` sin repetidos. Lo usa quien solo necesita las "
            "correlaciones (autocompletado por grupo): el listado completo puede "
            "traer miles de items repetidos que el cliente descarta igual."
        ),
    ),
    needed: Optional[str] = Query(
        None,
        description=(
            "question_ids separados por coma: las preguntas que el grupo de "
            "autocompletado va a llenar. Acota lo que hay que leer del formato "
            "de origen."
        ),
    ),
    only_map: bool = Query(
        False,
        description=(
            "Armar el mapa de correlaciones en la BASE y no devolver `data`. "
            "Lo usa el autocompletado por grupo, que solo lee `correlations`."
        ),
    ),
    db: Session = Depends(get_db), 
    current_user: User = Depends(get_current_user)
):
    """
    Obtiene respuestas dinámicas relacionadas o filtradas para una pregunta específica.
    
    OPTIMIZACIÓN: Solo retorna data esencial (respuestas únicas + correlaciones).
    NO incluye formularios completos para reducir el payload drásticamente.

    Retorna:
    --------
    dict:
        - `source`: origen de los datos
        - `data`: lista de respuestas únicas con el campo `name`
        - `correlations`: mapeo de correlaciones entre respuestas
    """
    
    # Auditoría 18-nov A4: solo quien tiene relación con un formato que usa
    # este campo (lo llena, lo aprueba, lo consulta...) ve sus respuestas.
    from app.core.acceso_campos import puede_leer_campo_relacionado
    if not puede_leer_campo_relacionado(current_user, question_id, db):
        raise HTTPException(status_code=403, detail="No tienes acceso a las respuestas de este campo")

    ids_necesarios = None
    if needed:
        ids_necesarios = []
        for trozo in needed.split(","):
            trozo = trozo.strip()
            if trozo.isdigit():
                ids_necesarios.append(int(trozo))

    return get_related_or_filtered_answers_optimized(
        db, question_id,
        only_latest=only_latest,
        unique_data=unique,
        necesarias=ids_necesarios,
        solo_mapa=only_map,
    )


@router.post("/location-relation", status_code=201)
def create_location_relation(
    relation: QuestionLocationRelationCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles([UserType.admin, UserType.creator])),
):
    """
    Crea una relación de ubicación entre dos preguntas dentro de un formulario.

    SECURITY (ID-005): requiere admin o creator (mutación de diseño de forms).

    Este endpoint permite registrar una relación entre una pregunta origen y una pregunta destino
    dentro de un formulario específico. Sirve para vincular campos que representan ubicaciones
    geográficas o dependencias entre preguntas.

    Parámetros:
    -----------
    relation : QuestionLocationRelationCreate
        Objeto con los datos necesarios para crear la relación:
        - `form_id` (int): ID del formulario donde se establece la relación.
        - `origin_question_id` (int): ID de la pregunta origen (por ejemplo, departamento).
        - `target_question_id` (int): ID de la pregunta destino (por ejemplo, municipio).

    db : Session
        Sesión de base de datos proporcionada por la dependencia `get_db`.

    Retorna:
    --------
    dict:
        - `message`: Mensaje de confirmación.
        - `id`: ID de la relación creada.

    Lanza:
    ------
    HTTPException:
        - 400: Si ya existe una relación con los mismos `form_id`, `origin_question_id` y `target_question_id`.
        - 403: Si el usuario no es admin o creator.
    """
    # Validación opcional: evita duplicados exactos
    existing = db.query(QuestionLocationRelation).filter_by(
        form_id=relation.form_id,
        origin_question_id=relation.origin_question_id,
        target_question_id=relation.target_question_id
    ).first()

    if existing:
        raise HTTPException(status_code=400, detail="Relation already exists.")

    new_relation = QuestionLocationRelation(
        form_id=relation.form_id,
        origin_question_id=relation.origin_question_id,
        target_question_id=relation.target_question_id
    )

    db.add(new_relation)
    db.commit()
    db.refresh(new_relation)
    return {"message": "Relation created successfully", "id": new_relation.id}

@router.get("/location-relation/{form_id}", response_model=List[QuestionLocationRelationOut])
def get_location_relations_by_form_id(
    form_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Obtiene las relaciones de ubicación asociadas a un formulario específico.

    SECURITY (ID-005): requiere autenticación (lectura para diligenciamiento de forms).

    Este endpoint retorna todas las relaciones entre preguntas de ubicación (por ejemplo,
    departamento → municipio) registradas para un formulario dado.

    Parámetros:
    -----------
    form_id : int
        ID del formulario del cual se desean obtener las relaciones de ubicación.

    db : Session
        Sesión activa de la base de datos proporcionada por la dependencia `get_db`.

    Lanza:
    ------
    HTTPException:
        - 404: Si no se encuentran relaciones para el formulario especificado.
    """
    relations = db.query(QuestionLocationRelation).filter_by(form_id=form_id).all()

    if not relations:
        raise HTTPException(status_code=404, detail="No se encontraron relaciones para este formulario")

    return relations

@router.post("/categories", status_code=201)
def create_question_category(
    category: QuestionCategoryCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles([UserType.admin, UserType.creator]))
):

    existing = db.query(QuestionCategory).filter(QuestionCategory.name == category.name).first()
    if existing:
        raise HTTPException(status_code=400, detail="La categoría ya existe")

    new_category = QuestionCategory(name=category.name.upper().strip() if category.name else category.name, parent_id=category.parent_id)
    db.add(new_category)
    db.commit()
    db.refresh(new_category)

    return {"id": new_category.id, "name": new_category.name, "parent_id": new_category.parent_id}


@router.get("/categories", response_model=List[QuestionCategoryOut])
def get_all_categories(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):

    # Solo las categorías raíz (padre None)
    root_categories = db.query(QuestionCategory).filter(QuestionCategory.parent_id == None).all()
    return root_categories


@router.delete("/categories/{category_id}", status_code=204)
def delete_category(category_id: int, db: Session = Depends(get_db),current_user: User = Depends(require_roles([UserType.admin, UserType.creator]))):
    category = db.query(QuestionCategory).filter(QuestionCategory.id == category_id).first()
    
    if not category:
        raise HTTPException(status_code=404, detail="Categoría no encontrada")

    # Poner id_category = NULL en las preguntas relacionadas
    db.query(Question).filter(Question.id_category == category_id).update(
        {Question.id_category: None}
    )

    # Eliminar la categoría
    db.delete(category)
    db.commit()
    return


@router.get("/categories/counts")
def get_question_counts_by_category(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Cuántas preguntas hay en cada carpeta, sin traer ninguna pregunta.

    La pantalla de Campos necesita los números de cada carpeta para pintar el
    listado, pero NO las preguntas: esas se cargan cuando se entra a la carpeta.
    Antes, para tener esos números, se traían TODAS las preguntas del sistema con
    sus formatos (medido: ~40 MB y 1,3 MB de descarga con 5.000 preguntas).

    Devuelve:
        por_categoria: {"<id>": cuantas}   — la llave "null" son las sin carpeta
        sin_categoria: cuantas no tienen carpeta
        total:         cuántas hay en todo el sistema
    """
    # En caché: es el primer dato que pide la pantalla de Campos y cambia solo
    # cuando alguien crea, mueve o borra una pregunta (ahí se invalida).
    en_cache = cache_listas.obtener("conteos_preguntas")
    if en_cache is not None:
        return en_cache

    filas = (
        db.query(Question.id_category, func.count(Question.id))
        .group_by(Question.id_category)
        .all()
    )

    por_categoria = {}
    sin_categoria = 0
    total = 0
    for id_categoria, cuantas in filas:
        total += cuantas
        if id_categoria is None:
            sin_categoria = cuantas
            por_categoria["null"] = cuantas
        else:
            por_categoria[str(id_categoria)] = cuantas

    return cache_listas.guardar("conteos_preguntas", {
        "por_categoria": por_categoria,
        "sin_categoria": sin_categoria,
        "total": total,
    })


@router.get("/categories/all", response_model=List[QuestionCategoryOut])
def get_all_categories_including_subcategories(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    
    # Obtener todas las categorías (incluyendo subcategorías)
    all_categories = db.query(QuestionCategory).all()
    return all_categories

@router.put("/{question_id}/category")
def update_question_category(
    question_id: int,
    category_data: UpdateQuestionCategory,
    db: Session = Depends(get_db),current_user: User = Depends(require_roles([UserType.admin, UserType.creator]))
):
    question = db.query(Question).filter(Question.id == question_id).first()
    if not question:
        raise HTTPException(status_code=404, detail="Pregunta no encontrada")

    if category_data.id_category is not None:
        category = db.query(QuestionCategory).filter(QuestionCategory.id == category_data.id_category).first()
        if not category:
            raise HTTPException(status_code=404, detail="Categoría no encontrada")

    question.id_category = category_data.id_category
    db.commit()
    db.refresh(question)
    cache_listas.invalidar()

    return {
        "message": "Categoría actualizada correctamente",
        "question_id": question.id,
        "new_category_id": question.id_category
    }
    
@router.get("/get_questions_by_category/", response_model=List[QuestionWithCategory])
def get_questions_by_category(
    category_id: Optional[int] = Query(None, description="ID de la categoría. Si es null, trae preguntas sin categoría"),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Obtiene las preguntas filtradas por categoría.

    Este endpoint permite recuperar preguntas de una categoría específica.
    - Si se proporciona category_id: trae preguntas de esa categoría
    - Si category_id es null: trae preguntas sin categoría asignada

    Parámetros:
    -----------
    category_id : Optional[int]
        ID de la categoría para filtrar. Si es None, trae preguntas sin categoría.
    
    db : Session
        Sesión de base de datos proporcionada por la dependencia `get_db`.

    current_user : User
        Usuario autenticado, extraído mediante `get_current_user`.

    Retorna:
    --------
    List[QuestionWithCategory]:
        Lista de preguntas filtradas según la categoría.

    Lanza:
    ------
    HTTPException:
        - 403: Si el usuario no está autenticado.
    """
    
    # Traer preguntas filtradas por categoría
    questions = get_questions_by_category_id(db, category_id)
    return questions


def generate_deterministic_color(source_id: int) -> str:
    """
    Genera un color único y consistente basado en el ID del formato origen.
    El mismo formato siempre tendrá el mismo color.
    """
    # Paleta de colores
    color_palette = [
        "#FF6B6B",  # Rojo coral
        "#4ECDC4",  # Turquesa
        "#45B7D1",  # Azul cielo
         "#FFD93D",  # Amarillo brillante
        "#FFA07A",  # Salmón
        "#98D8C8",  # Verde menta
        "#F7DC6F",  # Amarillo suave
        "#BB8FCE",  # Púrpura
        "#85C1E2",  # Azul claro
        "#F8B195",  # Durazno
        "#C06C84",  # Rosa oscuro
        "#A8E6CF",  # Verde agua pastel
       
        "#6BCF7F",  # Verde lima
        "#FF85A2",  # Rosa chicle
        "#95E1D3",  # Turquesa claro
    ]
    
    # Generar hash del ID y convertir a índice
    hash_object = hashlib.md5(str(source_id).encode())
    hash_int = int(hash_object.hexdigest(), 16)
    color_index = hash_int % len(color_palette)
    
    return color_palette[color_index]

@router.post("/detect-select-relations")
def detect_select_relations(
    payload: DetectSelectRelationsRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    question_ids = payload.question_ids
    
    # 📊 PASO 1: Obtener preguntas TABLE y SELECT
    questions = db.query(Question).filter(
        Question.id.in_(question_ids),
        Question.question_type.in_([
            QuestionType.table.value,
            QuestionType.one_choice.value
        ])
    ).all()

    # 🗺️ PASO 2: Construir mapa de relaciones POR FORMATO ORIGEN
    formats_map = {}
    
    for question in questions:
        # Buscar la relación de esta pregunta
        relation = db.query(QuestionTableRelation).filter(
            QuestionTableRelation.question_id == question.id
        ).first()

        if not relation:
            continue

        # ── Campo de SERIALES ────────────────────────────────────────────────
        # No trae una pregunta suelta: trae ENVÍOS enteros de un formato
        # (`related_form_id`), así que no tiene `related_question_id` y por eso
        # nunca entraba en ningún grupo. Pertenece al grupo de ESE formato: si
        # el maestro del grupo se llena desde el mismo origen, el serial que le
        # corresponde es el del envío de donde salieron los demás valores.
        #
        # Va sin `related_question_id` —no hay pregunta que copiar— y marcado
        # con `is_serial`, que es lo que el cliente mira para resolverlo por
        # `_serialMap` en vez de por correlación de pregunta.
        if not relation.related_question_id:
            if not relation.related_form_id:
                continue

            form_key = relation.related_form_id
            formats_map.setdefault(form_key, [])
            if not any(f["question_id"] == question.id for f in formats_map[form_key]):
                formats_map[form_key].append({
                    "question_id":           question.id,
                    "question_text":         question.question_text,
                    "question_type":         question.question_type,
                    "related_question_id":   None,
                    "related_question_text": "Serial del envío",
                    "is_serial":             True,
                })
            continue

        # 🔍 VERIFICAR: ¿La pregunta relacionada está en OTRO formato?
        form_question = db.query(FormQuestion).filter(
            FormQuestion.question_id == relation.related_question_id
        ).first()

        if not form_question:
            continue

        # Obtener datos de la pregunta relacionada
        related_question = db.query(Question).filter(
            Question.id == relation.related_question_id
        ).first()

        if not related_question:
            continue

        # ✅ AGRUPAR POR FORMATO ORIGEN (form_id)
        form_key = form_question.form_id
        
        if form_key not in formats_map:
            formats_map[form_key] = []

        # Evitar duplicados
        field_data = {
            "question_id": question.id,
            "question_text": question.question_text,
            "question_type": question.question_type,
            "related_question_id": related_question.id,
            "related_question_text": related_question.question_text
        }
        
        # Verificar si ya existe este campo
        exists = any(
            f["question_id"] == question.id 
            for f in formats_map[form_key]
        )
        
        if not exists:
            formats_map[form_key].append(field_data)

    # 🎨 PASO 3: Crear grupos con colores DETERMINÍSTICOS
    autocomplete_groups = []
    
    # Ordenar por form_id para consistencia
    sorted_form_ids = sorted(formats_map.keys())
    
    for form_id in sorted_form_ids:
        fields = formats_map[form_id]
        
        if len(fields) >= 2:
            # ✅ Color determinístico basado en form_id
            assigned_color = generate_deterministic_color(form_id)
            
            autocomplete_groups.append({
                "relation_group_id": f"group_{form_id}",  # ID consistente
                "source_form_id": form_id,
                "color": assigned_color,
                "total_fields": len(fields),
                "fields": fields
            })

    return {
        "can_autocomplete": bool(autocomplete_groups),
        "total_groups": len(autocomplete_groups),
        "autocomplete_groups": autocomplete_groups
    }


def _resolver_asignado(db: Session, user_id: Optional[int], ref: Optional[str]) -> Optional[int]:
    """Usuario al que le queda un compromiso. `ref` es lo que trae un campo del
    registro: "Nombre (correo)" o "Nombre (#id)" (los selectores de personas),
    un correo, un número de documento, un id o el nombre exacto."""
    if user_id:
        return db.query(User.id).filter(User.id == user_id).scalar()
    texto = (ref or "").strip()
    if not texto:
        return None
    m = re.search(r"\(([^()]*)\)\s*$", texto)
    if m:
        texto = m.group(1).strip()
    if texto.startswith("#") and texto[1:].isdigit():
        return db.query(User.id).filter(User.id == int(texto[1:])).scalar()
    if "@" in texto:
        return db.query(User.id).filter(func.lower(User.email) == texto.lower()).scalar()
    if texto.isdigit():
        por_doc = db.query(User.id).filter(User.num_document == texto).all()
        if len(por_doc) == 1:
            return por_doc[0][0]
        return db.query(User.id).filter(User.id == int(texto)).scalar()
    por_nombre = db.query(User.id).filter(func.lower(func.trim(User.name)) == texto.lower()).all()
    return por_nombre[0][0] if len(por_nombre) == 1 else None


def _dias_de_antelacion_validos(valor) -> bool:
    """time_alert son días de antelación: entero >= 0 (como texto o número)."""
    return str(valor).strip().isdigit()


def _exigir_recordatorio_valido(id_response, date_notification, time_alert) -> None:
    if id_response is None or date_notification is None:
        raise HTTPException(422, "El recordatorio necesita el registro (id_response) y la fecha (date_notification).")
    if time_alert is None or not _dias_de_antelacion_validos(time_alert):
        raise HTTPException(422, "time_alert son los días de antelación: un número entero, por ejemplo \"3\".")


@router.post(
    "/relation-question-rule",
    response_model=RelationQuestionRuleResponse
)
def create_relation_question_rule(
    payload: RelationQuestionRuleCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):

    # 🔥 VALIDACIÓN PRO (evita basura en DB)

    # La tarea diaria solo procesa reglas con registro, fecha y días, y hace
    # int() sobre time_alert: una regla sin esos datos, o con «08:00», se
    # quedaba guardada como activa y nunca avisaba (informe 22-nov, 4.2).
    _exigir_recordatorio_valido(payload.id_response, payload.date_notification, payload.time_alert)

    form_exists = db.query(Form.id).filter(
        Form.id == payload.id_form
    ).first()

    if not form_exists:
        raise HTTPException(404, "El formulario no existe")


    question_exists = db.query(Question.id).filter(
        Question.id == payload.id_question
    ).first()

    if not question_exists:
        raise HTTPException(404, "La pregunta no existe")


    if payload.id_response:
        response_exists = db.query(Response.id).filter(
            Response.id == payload.id_response
        ).first()

        if not response_exists:
            raise HTTPException(404, "La response no existe")


    # A quién le queda el compromiso (3.1). Si no se puede resolver a un
    # usuario, le queda a quien diligenció, como siempre.
    asignado = _resolver_asignado(db, payload.assigned_to, payload.assigned_to_ref)
    if asignado is not None and payload.id_response:
        dueno = db.query(Response.user_id).filter(Response.id == payload.id_response).scalar()
        if dueno == asignado:
            asignado = None

    # 🔥 CREAR REGLA
    new_rule = RelationQuestionRule(
        id_form=payload.id_form,
        id_question=payload.id_question,
        id_response=payload.id_response,
        date_notification=payload.date_notification,
        time_alert=payload.time_alert,
        enabled=payload.enabled,
        assigned_to=asignado,
    )

    db.add(new_rule)
    db.commit()
    db.refresh(new_rule)

    return new_rule


# ═══════════════════════════════════════════════════════════════════════════
# ✅ NUEVO: ENDPOINT BULK PARA REGLAS DE RECORDATORIO POR EMAIL
# ───────────────────────────────────────────────────────────────────────────
# Este endpoint recibe N reglas de una sola vez, provenientes de los campos
# con `email_notification = true` del formato. Cada regla contiene:
#   - id_question       → la pregunta tipo email
#   - notification_email→ el correo digitado (destinatario del recordatorio)
#   - date_notification → fecha programada del recordatorio
#   - time_alert        → días de anticipación (frontend envía "0")
#   - notification_message → mensaje personalizado (opcional)
#
# NO reemplaza ni modifica el endpoint /relation-question-rule existente
# (que sigue funcionando igual para los campos tipo date_notification).
#
# NO bloquea el envío inmediato por correo — ese flujo ocurre antes,
# vía /forms/send-answers-by-email, y sigue funcionando como siempre.
# ═══════════════════════════════════════════════════════════════════════════

class BulkEmailNotificationRuleItem(BaseModel):
    id_question: int
    notification_email: str
    date_notification: datetime
    time_alert: str = "0"
    notification_message: Optional[str] = None
    enabled: bool = True


class BulkEmailNotificationRulesCreate(BaseModel):
    id_form: int
    id_response: Optional[int] = None
    rules: List[BulkEmailNotificationRuleItem] = Field(default_factory=list)


@router.post("/relation-question-rule/bulk-email-notifications")
def create_bulk_email_notification_rules(
    payload: BulkEmailNotificationRulesCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Crea en una sola transacción múltiples reglas de recordatorio por email,
    provenientes de campos con props.email_notification = true.

    Cada regla se guarda en la tabla `relation_question_rule` con
    `notification_email` poblado, lo que indica al scheduler diario
    (`notification_rules_task`) que el destinatario del recordatorio
    es ese correo específico (no el user.email del response).
    """

    # 🔥 Validación del formato
    form_exists = db.query(Form.id).filter(Form.id == payload.id_form).first()
    if not form_exists:
        raise HTTPException(404, "El formulario no existe")

    # 🔥 Validación de la response. Es obligatoria: sin ella la tarea diaria
    # no procesa la regla (informe 22-nov, 4.2).
    if payload.id_response is None:
        raise HTTPException(422, "El recordatorio necesita el registro (id_response).")
    # Auditoría 18-nov A3: el registro debe ser del usuario (o admin/creator)
    # y de este formato, y cada correo tiene que estar en sus respuestas
    # guardadas. Antes se podían programar recordatorios a cualquier correo.
    from app.core.correos_seguros import respuesta_del_usuario, datos_guardados
    registro = respuesta_del_usuario(db, payload.id_response, current_user)
    if registro.form_id != payload.id_form:
        raise HTTPException(422, "El registro no pertenece a este formato")
    texto_guardado, _ = datos_guardados(db, registro.id)

    if not payload.rules:
        return {
            "created": 0,
            "skipped": 0,
            "message": "No se recibieron reglas para crear",
            "rule_ids": []
        }

    # 🔥 Validar todas las question_ids en un solo query
    question_ids = [r.id_question for r in payload.rules]
    existing_questions = {
        q.id for q in db.query(Question.id).filter(
            Question.id.in_(question_ids)
        ).all()
    }

    created_rules = []
    skipped = []

    for rule_in in payload.rules:
        if rule_in.id_question not in existing_questions:
            skipped.append({
                "id_question": rule_in.id_question,
                "reason": "Question no existe"
            })
            continue

        # Validación básica del email (el front ya valida, esto es defensa)
        email_clean = (rule_in.notification_email or "").strip()
        if not email_clean or "@" not in email_clean:
            skipped.append({
                "id_question": rule_in.id_question,
                "reason": "Email inválido"
            })
            continue

        if email_clean.lower() not in texto_guardado:
            skipped.append({
                "id_question": rule_in.id_question,
                "reason": "El correo no está en las respuestas del registro"
            })
            continue

        if not _dias_de_antelacion_validos(rule_in.time_alert or "0"):
            skipped.append({
                "id_question": rule_in.id_question,
                "reason": "time_alert debe ser un número entero de días"
            })
            continue

        new_rule = RelationQuestionRule(
            id_form=payload.id_form,
            id_question=rule_in.id_question,
            id_response=payload.id_response,
            date_notification=rule_in.date_notification,
            time_alert=rule_in.time_alert or "0",
            enabled=rule_in.enabled,
            notification_email=email_clean,
            notification_message=rule_in.notification_message,
        )
        db.add(new_rule)
        created_rules.append(new_rule)

    try:
        db.commit()
    except Exception as e:
        db.rollback()
        raise HTTPException(
            status_code=500,
            detail="Error guardando reglas"
        )

    # Refrescar para obtener IDs
    rule_ids = []
    for r in created_rules:
        db.refresh(r)
        rule_ids.append(r.id)

    return {
        "created": len(created_rules),
        "skipped": len(skipped),
        "skipped_detail": skipped,
        "rule_ids": rule_ids,
        "message": (
            f"Se crearon {len(created_rules)} regla(s) de recordatorio por email"
            + (f" — se omitieron {len(skipped)}" if skipped else "")
        )
    }


from app.models import ResponseStatus  # agregar a los imports existentes si no está

@router.get("/question-table-relation/serials/{question_id}")
def get_serials_for_field(
    question_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):

    relation = (
        db.query(QuestionTableRelation)
        .filter(QuestionTableRelation.question_id == question_id)
        .first()
    )

    if not relation or not relation.related_form_id:
        return {"serials": [], "question_id": question_id}

    responses = (
        db.query(Response)
        .filter(
            Response.form_id == relation.related_form_id,
            # Los BORRADORES también se listan.
            #
            # En un formato abierto, "guardar como borrador" ya escribe las
            # answers: el trabajo está hecho aunque no se haya cerrado con
            # "enviar y cerrar". Dejarlos fuera obligaba a cerrar el formato para
            # poder consumir desde otro formato lo que se venía digitando, que es
            # justo lo contrario de para qué sirve un formato abierto.
            #
            # El resto del camino ya los admitía: ni /serial-autofill ni las
            # relaciones por pregunta (crud.get_related_or_filtered_answers_*)
            # filtran por estado. Este era el único punto que los excluía.
            Response.status.in_([
                ResponseStatus.draft,
                ResponseStatus.submitted,
            ]),
            # El borrador PRIVADO sí se excluye: no sale en otros formatos.
            Response.is_private.is_(False),
        )
        .order_by(Response.submitted_at.desc())
        .all()
    )

    serials = []
    for resp in responses:
        label = str(resp.id)
        if relation.field_name:
            try:
                label_q_id = int(relation.field_name)
                label_answer = next(
                    (a.answer_text for a in resp.answers
                     if a.question_id == label_q_id and a.answer_text),
                    None
                )
                if label_answer:
                    label = f"#{resp.id} — {label_answer}"
            except (ValueError, TypeError):
                pass

        serials.append({
            "response_id": resp.id,
            "label": label,
            "submitted_at": str(resp.submitted_at)[:19]
        })

    return {
        "serials": serials,
        "question_id": question_id,
        "related_form_id": relation.related_form_id
    }
    
    
@router.get("/registro-por-valor/{question_id}")
def get_registro_por_valor(
    question_id: int,
    value: str = Query(..., description="Valor elegido en la lista vinculada"),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Registro de origen de un valor elegido en una lista vinculada.

    Una lista vinculada (p. ej. NÚMERO DE PEDIDO ← PEDIDOS) solo trae VALORES: el
    autocompletado por grupo llena con ellos los campos sueltos, pero las filas de
    un repetidor viven en el envío de origen. Con el response_id que devuelve este
    endpoint, el diligenciar pide `/serial-autofill` y llena también los
    repetidores. Si el valor está en varios envíos se toma el más reciente.
    """
    from app.core.acceso_campos import puede_leer_campo_relacionado
    if not puede_leer_campo_relacionado(current_user, question_id, db):
        raise HTTPException(status_code=403, detail="No tienes acceso a las respuestas de este campo")

    rel = db.query(QuestionTableRelation).filter(QuestionTableRelation.question_id == question_id).first()
    valor = (value or "").strip()
    if not rel or not rel.related_question_id or not valor:
        return {"response_id": None}

    fila = (
        db.query(Response.id)
        .join(Answer, Answer.response_id == Response.id)
        .filter(
            Answer.question_id == rel.related_question_id,
            func.trim(Answer.answer_text) == valor,
            Response.status.in_([ResponseStatus.draft, ResponseStatus.submitted]),
            Response.is_private.is_(False),
        )
        .order_by(Response.id.desc())
        .first()
    )
    return {"response_id": fila.id if fila else None}


@router.get("/serial-autofill/{response_id}")
def get_answers_map_for_serial(
    response_id: int,
    target_form_id: Optional[int] = Query(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):

    # Borrador privado: no se presta a otro formato (sí a su propio formato).
    _origen = db.query(Response.form_id, Response.is_private).filter(Response.id == response_id).first()
    if _origen and _origen.is_private and (target_form_id is None or int(target_form_id) != int(_origen.form_id)):
        raise HTTPException(status_code=404, detail=f"No hay respuestas para el serial {response_id}")

    answers = (
        db.query(Answer)
        .filter(Answer.response_id == response_id)
        .all()
    )

    if not answers:
        raise HTTPException(status_code=404, detail=f"No hay respuestas para el serial {response_id}")

    def is_useful(a) -> bool:
        txt = getattr(a, 'answer_text', None)
        if not txt or not str(txt).strip():
            return False
        if str(txt).strip().startswith(("{", "[")):
            return False
        return True

    def get_pk(a) -> int:
        """Obtiene la PK del answer para ordenar por inserción."""
        for attr in ('id', 'id_answer', 'pk'):
            val = getattr(a, attr, None)
            if val is not None:
                return int(val)
        return 0

    useful = [a for a in answers if is_useful(a)]

    # ── Apartar lo que viene de un SUB-repetidor ─────────────────────────────
    # Sus answers son las unicas que traen `parent_repeated_id`: lo escribe el
    # diligenciar al serializar el sub-repetidor, con el id de la fila del padre
    # de la que cuelgan. Si se dejan mezcladas, el conteo de abajo las toma por
    # filas del repetidor padre y el autollenado sale desalineado (el padre se
    # queda con las filas del hijo y el hijo, vacio).
    #
    # Para un envio SIN sub-repetidores esta lista queda vacia y todo lo que
    # sigue se comporta exactamente igual que antes.
    def is_sub(a) -> bool:
        v = getattr(a, "parent_repeated_id", None)
        return v is not None and str(v).strip() not in ("", "null", "None")

    from collections import Counter
    # Conteo sobre TODO el envio, antes de apartar nada: hace falta mas abajo
    # para no cambiarle el trato a las preguntas que solo aparecen una vez.
    conteo_total = Counter(a.question_id for a in useful)

    sub_answers = [a for a in useful if is_sub(a)]
    useful = [a for a in useful if not is_sub(a)]

    # ── Detectar campos de repetidor ─────────────────────────────────────────
    # Un question_id que aparece MÁS DE UNA VEZ en el mismo response
    # necesariamente proviene de filas de un repetidor.
    q_count = Counter(a.question_id for a in useful)
    repeater_qids = {qid for qid, cnt in q_count.items() if cnt > 1}

    flat_answers     = [a for a in useful if a.question_id not in repeater_qids]
    repeater_answers = [a for a in useful if a.question_id in repeater_qids]

    # Mapa plano: question_id → answer_text  (solo campos no-repetidor)
    source_map = {str(a.question_id): a.answer_text for a in flat_answers}

    # Compatibilidad: una pregunta que aparece UNA sola vez en todo el envio se
    # trataba como campo suelto aunque esa unica answer viniera de un
    # sub-repetidor, y asi llenaba un campo suelto del formato destino. Apartar
    # el sub-repetidor se la habria quitado. Se conserva, y ademas sigue yendo
    # en su bloque de filas: quien la use como columna la recibe por ahi.
    for a in sub_answers:
        if conteo_total.get(a.question_id) == 1:
            source_map.setdefault(str(a.question_id), a.answer_text)

    # ── Reconstruir las filas del repetidor ─────────────────────────────────
    #
    # Manda `repeater_row_index` cuando lo traen TODAS las answers del envio,
    # porque es el unico dato fiable: el diligenciar manda las answers EN
    # PARALELO (`responses.map(async …)` en ListForms), asi que el orden en que
    # el servidor las inserta —y por tanto el de las PK— no es el de las filas.
    # Ordenar por PK devolvia las filas barajadas.
    #
    # Si a alguna le falta el indice (respuestas viejas, de antes de que se
    # guardara), se cae al orden de insercion, que es como funcionaba antes.
    # Asi los envios antiguos siguen comportandose igual.
    repeater_rows_raw: list = []

    todas_con_indice = bool(repeater_answers) and all(
        getattr(a, "repeater_row_index", None) is not None for a in repeater_answers
    )

    if todas_con_indice:
        por_fila: dict = defaultdict(dict)
        for a in repeater_answers:
            por_fila[int(a.repeater_row_index)][str(a.question_id)] = a.answer_text
        repeater_rows_raw = [por_fila[i] for i in sorted(por_fila) if por_fila[i]]
    else:
        # Para cada question_id repetido, ordenar sus answers por PK (orden de
        # insercion). La i-esima answer de cada campo es la fila i.
        per_q: dict = defaultdict(list)
        for a in repeater_answers:
            per_q[a.question_id].append(a)

        for qid in per_q:
            per_q[qid].sort(key=get_pk)

        num_rows = max((len(v) for v in per_q.values()), default=0)

        for row_idx in range(num_rows):
            row: dict = {}
            for qid, ans_list in per_q.items():
                if row_idx < len(ans_list):
                    row[str(qid)] = ans_list[row_idx].answer_text
            if row:
                repeater_rows_raw.append(row)

    repeater_rows_source = (
        {"__repeater__": repeater_rows_raw} if repeater_rows_raw else {}
    )

    # ── Filas del SUB-repetidor, agrupadas por la fila del padre ─────────────
    # `parent_repeated_id` identifica la FILA del padre y lo comparten todas las
    # filas del hijo que cuelgan de ella. Ese id no aparece en las answers del
    # padre, asi que el ORDEN de los grupos se resuelve por la PK mas baja de
    # cada uno: las answers se insertan fila por fila, de modo que ese es el
    # orden en que se diligenciaron. Es el mismo criterio que ya usa el resto
    # del endpoint para ordenar filas.
    #
    # El resultado es una lista por CADA fila del padre:
    #   sub_rows_raw[i] = [ {question_id: valor}, ... ]  ← filas del hijo de la
    #                                                      fila i del padre
    def _filas_del_grupo(lista: list) -> list:
        """Filas de un grupo del hijo.

        Manda `repeater_row_index` cuando lo traen TODAS las answers del grupo;
        si le falta a alguna (respuestas viejas, que es el motivo por el que
        este endpoint ordena por PK), se cae al orden de insercion por pregunta.
        """
        if lista and all(getattr(a, "repeater_row_index", None) is not None for a in lista):
            por_indice: dict = defaultdict(dict)
            for a in lista:
                por_indice[int(a.repeater_row_index)][str(a.question_id)] = a.answer_text
            return [por_indice[i] for i in sorted(por_indice)]

        por_q: dict = defaultdict(list)
        for a in lista:
            por_q[a.question_id].append(a)
        for qid in por_q:
            por_q[qid].sort(key=get_pk)
        total = max((len(v) for v in por_q.values()), default=0)
        filas = []
        for i in range(total):
            fila = {str(q): l[i].answer_text for q, l in por_q.items() if i < len(l)}
            if fila:
                filas.append(fila)
        return filas

    def _id_del_sub(a) -> str:
        """Id del sub-repetidor en el diseño de ORIGEN.

        El diligenciar guarda `repeated_id = "<id del sub>-<id de la fila del
        padre>"`, asi que se le quita el sufijo. Si no encaja —otra convencion,
        p. ej. la del movil— vale el `repeated_id` entero: lo unico que importa
        aqui es distinguir un sub-repetidor de otro.
        """
        rep = str(getattr(a, "repeated_id", "") or "")
        padre = str(a.parent_repeated_id or "")
        if padre and rep.endswith("-" + padre):
            return rep[: -(len(padre) + 1)]
        return rep

    # Un envio puede traer VARIOS sub-repetidores y el id de la fila del padre
    # NO es unico entre ellos: en produccion se ve `row-0` repetido en el mismo
    # envio con dos sub-repetidores distintos. Por eso se agrupa por
    # (sub-repetidor, fila del padre) y cada sub-repetidor ordena SUS grupos por
    # su cuenta; despues se juntan por posicion. Asi uno no le corre las filas
    # al otro.
    grupos: dict = defaultdict(list)
    for a in sub_answers:
        grupos[(_id_del_sub(a), str(a.parent_repeated_id))].append(a)

    def _indice_de_la_fila_padre(clave: str):
        """Numero de fila que lleva dentro el id de la fila del padre.

        El diligenciar las nombra `row-0`, `row-1-<timestamp>`, `row-11-<ts>`…
        asi que el numero de delante ES la fila. Vale mas que el orden de
        insercion: las answers se mandan EN PARALELO y las PK salen barajadas.
        Devuelve None si el id no sigue ese patron (otra convencion).
        """
        m = re.match(r"^row-(\d+)", str(clave or ""))
        return int(m.group(1)) if m else None

    por_sub: dict = defaultdict(list)
    for (sub_id, fila_padre), lista in grupos.items():
        por_sub[sub_id].append((fila_padre, lista))

    for sub_id in por_sub:
        entradas = por_sub[sub_id]
        indices = [_indice_de_la_fila_padre(k) for k, _ in entradas]
        if all(i is not None for i in indices):
            entradas.sort(key=lambda kv: _indice_de_la_fila_padre(kv[0]))
        else:
            entradas.sort(key=lambda kv: min(get_pk(a) for a in kv[1]))
        por_sub[sub_id] = [lista for _clave, lista in entradas]

    # Bloque i = lo que los sub-repetidores aportan a la fila i del padre. Van
    # juntos porque el formato DESTINO puede tener otros ids de diseño; quien
    # los recibe reparte cada fila por sus columnas.
    total_bloques = max((len(v) for v in por_sub.values()), default=0)
    sub_rows_raw: list = []
    for i in range(total_bloques):
        bloque: list = []
        for sub_id in sorted(por_sub):
            if i < len(por_sub[sub_id]):
                bloque.extend(_filas_del_grupo(por_sub[sub_id][i]))
        sub_rows_raw.append(bloque)

    # ── Filas separadas por repetidor (aditivo) ──────────────────────────────
    # El bloque `__repeater__` de arriba mezcla las filas de TODOS los
    # repetidores del envio y no ve un repetidor de una sola fila. Aqui va una
    # entrada por repetidor, agrupada por `repeated_id`.
    from app.core.repetidores_autofill import agrupar_por_repetidor, a_destino
    repeaters_source = agrupar_por_repetidor(answers)
    repeaters_local: list = []

    # ── Resolver hacia IDs del formulario destino ─────────────────────────────
    local_map: dict = {}
    repeater_rows_local: list = []
    # Una lista de filas del hijo POR CADA fila del padre (mismo indice).
    subrepeater_rows_local: list = []

    if target_form_id:
        form_q_ids = [
            fq.question_id for fq in
            db.query(FormQuestion).filter(FormQuestion.form_id == target_form_id).all()
        ]
        form_q_ids_set = set(str(q) for q in form_q_ids)

        relations = db.query(QuestionTableRelation).filter(
            QuestionTableRelation.question_id.in_(form_q_ids)
        ).all()

        # related_question_id (origen) → question_id (destino local)
        rel_map = {
            str(r.related_question_id): str(r.question_id)
            for r in relations if r.related_question_id
        }

        # Mapa plano resuelto (campos flat)
        for rel in relations:
            if rel.related_question_id:
                val = source_map.get(str(rel.related_question_id))
                if val:
                    local_map[str(rel.question_id)] = val

        for src_qid, val in source_map.items():
            if src_qid in form_q_ids_set and src_qid not in local_map:
                local_map[src_qid] = val

        # Filas del repetidor resueltas
        def _a_ids_locales(source_row: dict) -> dict:
            local_row: dict = {}
            for src_qid, val in source_row.items():
                local_qid = rel_map.get(src_qid)
                if local_qid:
                    local_row[local_qid] = val
                elif src_qid in form_q_ids_set:
                    local_row[src_qid] = val
            return local_row

        for source_row in repeater_rows_raw:
            local_row = _a_ids_locales(source_row)
            if local_row:
                repeater_rows_local.append(local_row)

        _destino = db.query(Form).filter(Form.id == target_form_id).first()
        repeaters_local = a_destino(
            repeaters_source, rel_map, form_q_ids_set,
            getattr(_destino, "form_design", None) if _destino else None,
        )

        # Filas del sub-repetidor: misma traduccion, conservando el anidado.
        # El bloque vacio SI se conserva: la posicion en la lista es la fila del
        # padre a la que pertenece, y saltarsela correria todas las de despues.
        for filas_del_padre in sub_rows_raw:
            subrepeater_rows_local.append(
                [fila for fila in map(_a_ids_locales, filas_del_padre) if fila]
            )

    return {
        "response_id": response_id,
        "answers_by_question_id": source_map,
        "answers_by_local_question_id": local_map,
        "repeater_rows_local": repeater_rows_local,
        "repeater_rows_source": {str(k): v for k, v in repeater_rows_source.items()},
        # Aditivo: un cliente viejo que no lo lea se comporta como antes.
        "subrepeater_rows_local": subrepeater_rows_local,
        "subrepeater_rows_source": sub_rows_raw,
        # Aditivo: una entrada por repetidor del origen, con el repetidor del
        # destino que la recibe. El diligenciar debe llenar cada repetidor con
        # su bloque en vez de volcar `repeater_rows_local` en el primero.
        "repeaters_source": repeaters_source,
        "repeaters_local": repeaters_local,
    }
    
    
def _diseño_usa_pregunta(diseño, question_id: int) -> bool:
    """¿Algún elemento del diseño (a cualquier profundidad) apunta a la pregunta?"""
    if isinstance(diseño, str):
        try:
            diseño = json.loads(diseño)
        except (TypeError, ValueError):
            return False
    pendientes = [diseño]
    objetivo = str(question_id)
    while pendientes:
        x = pendientes.pop()
        if isinstance(x, dict):
            if str(x.get("linkExternalId", "")) == objetivo:
                return True
            pendientes.extend(x.values())
        elif isinstance(x, list):
            pendientes.extend(x)
    return False


def _motivo_bloqueo_cambio_de_tipo(db: Session, question_id: int) -> Optional[str]:
    """Texto del motivo si no se puede cambiar el tipo de la pregunta, o None."""
    if db.query(Answer.id).filter(Answer.question_id == question_id).first():
        return "el campo ya tiene respuestas guardadas."
    vinculados = (
        db.query(Form.id, Form.title, Form.form_design)
        .join(FormQuestion, FormQuestion.form_id == Form.id)
        .filter(FormQuestion.question_id == question_id)
        .all()
    )
    con_diseño = [f.title for f in vinculados if f.form_design and _diseño_usa_pregunta(f.form_design, question_id)]
    if con_diseño:
        return ("el campo ya está ubicado en el diseño de " + ", ".join(f"«{t}»" for t in con_diseño)
                + ". Quítalo de ese diseño o crea un campo nuevo con el tipo que necesitas.")
    return None


def _config_consecutivo(question_type, cfg):
    """Valida el consecutivo automático: solo en campos de texto (informe 22-nov, 3.2)."""
    c = consecutivos.normalizar_config(cfg)
    if c is None:
        return None
    tipo = getattr(question_type, "value", question_type)
    if str(tipo).lower() != "text":
        raise HTTPException(status_code=422, detail="El consecutivo automático solo se puede usar en campos de texto.")
    # Reiniciar cada año sin el año en el número repetía «PED-0001» en 2026 y
    # en 2027. Al guardar se incluye el año (auditoría 4-dic). Solo aquí, al
    # guardar: las configuraciones ya guardadas no cambian de formato solas.
    if c["reset_yearly"] and not c["with_year"]:
        c["with_year"] = True
    return c


@router.get("/{question_id}/type-change-check")
def check_type_change(
    question_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """¿Se puede cambiar el tipo de este campo? Lo usa la pantalla de editar
    campos para habilitar o no el selector, con la misma regla que aplica
    update_question_endpoint."""
    if not db.query(Question.id).filter(Question.id == question_id).first():
        raise HTTPException(status_code=404, detail="Pregunta no encontrada")
    motivo = _motivo_bloqueo_cambio_de_tipo(db, question_id)
    return {"allowed": motivo is None, "reason": motivo}


@router.put("/update_question_endpoint/{question_id}")
def update_question_endpoint(
    question_id: int,
    payload: QuestionUpdatePayload,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles([UserType.admin, UserType.creator]))
):

    # 1. Verificar que la pregunta existe
    question = db.query(Question).filter(Question.id == question_id).first()
    if not question:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Pregunta no encontrada"
        )

    # 2. El cambio de TIPO se bloquea solo cuando haría daño (informe 22-nov,
    #    4.5). Antes bastaba con que estuviera vinculada a un formato, y eso
    #    obligaba a borrar y recrear un campo recién creado, perdiendo las
    #    operaciones, condiciones y recordatorios que apuntaban a él. Se bloquea si:
    #    - ya tiene respuestas (quedarían guardadas con el tipo viejo), o
    #    - ya está ubicada en el diseño de un formato: el elemento del diseño
    #      guarda su propio tipo y quedaría desfasado.
    #    Nombre y descripción siempre se pueden editar.
    if payload.question_type is not None and payload.question_type != question.question_type:
        motivo = _motivo_bloqueo_cambio_de_tipo(db, question_id)
        if motivo:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"No se puede cambiar el tipo: {motivo}"
            )

    # 2b. No permitir texto duplicado SOLO si el texto realmente cambia. Dejarlo
    # igual (incluido un duplicado histórico) se permite sin tocarlo.
    if (
        payload.question_text is not None
        and _normalize_question_text(payload.question_text)
        != _normalize_question_text(question.question_text)
    ):
        dup = _find_duplicate_question(db, payload.question_text, exclude_id=question_id)
        if dup:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Ya existe otra pregunta con ese texto (#{dup[0]}). No se permiten preguntas duplicadas."
            )

    # 3. Aplicar los campos del payload
    if payload.question_text is not None:
        question.question_text = payload.question_text.strip().upper()
    if payload.description is not None:
        question.description = payload.description.strip().upper()
    if payload.question_type is not None:
        question.question_type = payload.question_type
    if payload.id_category is not None:
        question.id_category = payload.id_category
    if "sequence_config" in (payload.model_fields_set or set()):
        question.sequence_config = _config_consecutivo(question.question_type, payload.sequence_config)
    elif payload.question_type is not None and question.sequence_config:
        # Si deja de ser texto, deja de ser consecutivo.
        if str(getattr(question.question_type, "value", question.question_type)).lower() != "text":
            question.sequence_config = None
    if payload.id_form is not None:
        form_exists = db.query(Form).filter(Form.id == payload.id_form).first()
        if not form_exists:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="El formato especificado no existe"
            )
        question.id_form = payload.id_form
    elif "id_form" in (payload.model_fields_set or set()):
        question.id_form = None

    db.commit()
    db.refresh(question)
    cache_listas.invalidar()
    # Las preguntas de cada formato se guardan en caché (1 h): sin esto, un
    # cambio del campo (p. ej. el consecutivo) no se veía al diligenciar.
    try:
        from app.crud import invalidate_form_cache
        for (fid,) in db.query(FormQuestion.form_id).filter(FormQuestion.question_id == question.id).distinct():
            invalidate_form_cache(fid)
    except Exception as e:  # la caché no debe impedir guardar
        logger.warning(f"No se pudo limpiar la caché de formatos de la pregunta {question.id}: {e}")

    return {
        "message": "Pregunta actualizada correctamente",
        "id": question.id,
        "question_text": question.question_text
    }


# ── Campos huérfanos (sin uso) ───────────────────────────────────────────────

def _extract_question_ids_from_design(items: list, result: set):
    """Recorre recursivamente el form_design y extrae todos los id_question.

    Ya no lo usa `/orphaned/list` —eso ahora lo resuelve la base—, pero se deja
    porque es la forma de hacerlo cuando ya se tiene un diseño en memoria.
    """
    for item in items:
        if isinstance(item, dict):
            qid = item.get("id_question")
            if qid is not None:
                try:
                    result.add(int(qid))
                except (ValueError, TypeError):
                    pass
            children = item.get("children")
            if isinstance(children, list):
                _extract_question_ids_from_design(children, result)


@router.get("/orphaned/list", summary="Campos creados que no están en uso")
def list_orphaned_questions(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles([UserType.admin])),
):
    """
    Devuelve las preguntas que NO están vinculadas a ningún formulario,
    ni referenciadas en ningún form_design, ni tienen respuestas,
    ni tienen reglas de notificación.
    """
    # Una sola consulta, y devuelve SOLO las huérfanas.
    #
    # Antes esto traía a memoria todas las preguntas, todos los vínculos con
    # formatos, el JSON del diseño de TODOS los formatos (para recorrerlo en
    # Python) y un DISTINCT sobre toda la tabla de answers. Con un sistema
    # mediano eso son decenas de MB por petición.
    #
    # Los ids que aparecen en los diseños se sacan con una expresión regular y
    # no casteando a jsonb: `form_design` es una columna de TEXTO, y si un solo
    # formato tuviera el JSON mal formado el cast tumbaría la consulta entera.
    # La regex acepta tanto `"id_question": 123` como `"id_question": "123"`.
    # Si por casualidad un texto contuviera algo así, la pregunta se daría por
    # usada: es el lado seguro del error (no se borra nada por equivocación).
    filas = db.execute(text(r"""
        WITH ids_en_disenos AS (
            SELECT DISTINCT (coincidencia[1])::bigint AS qid
            FROM forms f,
                 LATERAL regexp_matches(
                     f.form_design, '"id_question"\s*:\s*"?(\d+)"?', 'g'
                 ) AS coincidencia
            WHERE f.form_design IS NOT NULL
        )
        SELECT q.id,
               q.question_text,
               cast(q.question_type AS varchar) AS question_type,
               q.description,
               q.required,
               q.id_form,
               c.id   AS categoria_id,
               c.name AS categoria_nombre
        FROM questions q
        LEFT JOIN question_categories c ON c.id = q.id_category
        WHERE NOT EXISTS (SELECT 1 FROM form_questions fq WHERE fq.question_id = q.id)
          AND NOT EXISTS (SELECT 1 FROM answers a WHERE a.question_id = q.id)
          AND NOT EXISTS (SELECT 1 FROM relation_question_rule r WHERE r.id_question = q.id)
          AND NOT EXISTS (SELECT 1 FROM ids_en_disenos d WHERE d.qid = q.id)
        ORDER BY q.id
    """)).all()

    orphaned = [
        {
            "id": fila.id,
            "question_text": fila.question_text,
            "question_type": fila.question_type,
            "description": fila.description,
            "required": fila.required,
            "id_form": fila.id_form,
            "category": (
                {"id": fila.categoria_id, "name": fila.categoria_nombre}
                if fila.categoria_id is not None else None
            ),
        }
        for fila in filas
    ]

    return {"count": len(orphaned), "questions": orphaned}


@router.delete("/orphaned/delete-all", summary="Eliminar todos los campos huérfanos")
def delete_all_orphaned_questions(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles([UserType.admin])),
):
    """
    Elimina TODOS los campos que no están en uso en ningún lugar del sistema.
    """
    orphaned_response = list_orphaned_questions(db, current_user)
    orphaned = orphaned_response["questions"]

    if not orphaned:
        return {"message": "No hay campos huérfanos para eliminar", "deleted_count": 0}

    ids = [q["id"] for q in orphaned]

    # En bloque, no de uno en uno.
    #
    # Antes esto era, por CADA campo, siete consultas y un commit. Con la base en
    # otra máquina son ocho viajes de ida y vuelta por campo: con doscientos
    # campos, mil seiscientos viajes para un trabajo que en realidad es mínimo
    # (un huérfano, por definición, no tiene respuestas ni está en ningún
    # formato). Lo que costaba era el ir y venir, no el borrado.
    #
    # Ahora son siete sentencias en total, vaya uno o vayan mil, y UNA sola
    # transacción: o se borran todos o no se borra ninguno.
    #
    # Estas son exactamente las tablas que apuntan a `questions` con ON DELETE
    # NO ACTION, o sea las que hay que limpiar a mano. Las demás
    # (`relation_question_rule`, `form_service_classification`) caen solas por
    # CASCADE, y las que solo guardan una referencia suelta quedan en NULL.
    borrados = [
        "DELETE FROM answers                    WHERE question_id = ANY(:ids)",
        "DELETE FROM form_answers               WHERE question_id = ANY(:ids)",
        "DELETE FROM form_questions             WHERE question_id = ANY(:ids)",
        "DELETE FROM options                    WHERE question_id = ANY(:ids)",
        "DELETE FROM question_table_relations   WHERE question_id = ANY(:ids) OR related_question_id = ANY(:ids)",
        """DELETE FROM question_filter_conditions
              WHERE filtered_question_id  = ANY(:ids)
                 OR source_question_id    = ANY(:ids)
                 OR condition_question_id = ANY(:ids)""",
        "DELETE FROM questions                  WHERE id = ANY(:ids)",
    ]

    try:
        for sentencia in borrados:
            db.execute(text(sentencia), {"ids": ids})
        db.commit()
    except Exception as e:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"No se pudo eliminar los campos sin uso: {e}",
        )

    cache_listas.invalidar()

    return {
        "message": f"Se eliminaron {len(ids)} campos huérfanos",
        "deleted_count": len(ids),
        "deleted_ids": ids,
        "errors": [],
    }