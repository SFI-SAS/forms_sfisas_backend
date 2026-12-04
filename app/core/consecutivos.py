"""Consecutivo automático por formato (informe 22-nov, 3.2).

Un campo de texto con `questions.sequence_config` no lo escribe nadie: el
servidor le pone el número cuando el registro pasa a ENVIADO y lo guarda como
una respuesta normal, así que se imprime en el PDF, se filtra y sirve de llave
para las listas de otros formatos.

Reglas:
- Se asigna al enviar, no al guardar el borrador, para no gastar números.
- No se reasigna: si el registro ya tiene número, se conserva (también al
  editar o al reenviar un rechazado).
- La numeración es por formato: si el mismo campo se usa en dos formatos, cada
  uno lleva la suya.
- El contador se toma con FOR UPDATE dentro de la transacción del envío: dos
  envíos simultáneos esperan uno al otro y no repiten número.
- Si la transacción del envío se revierte, el número no se gasta.

Configuración (`sequence_config`):
    prefix        texto antes del número, p. ej. "PED-" (máx. 20)
    digits        cantidad mínima de dígitos, se rellena con ceros (1-10, def. 4)
    with_year     incluye el año: PED-2026-0001
    reset_yearly  vuelve a empezar cada año
    start         primer número (def. 1)
    show_next     (ya no se usa al diligenciar en el web: ahora se reserva)

Reserva al abrir (3-dic-2026, pedido del usuario):
    Al abrir el formato para diligenciar, el web llama a `reservar`: el número
    se toma del contador en ese momento y se muestra DENTRO del campo,
    bloqueado, como un texto normal. Lo que se ve es lo que queda guardado.
    Con el número viaja un comprobante firmado por el servidor; al enviar,
    `asignar` usa el número del comprobante en vez de sacar otro. Sin
    comprobante válido (otras pantallas, carga masiva, móvil, comprobante
    vencido o ya usado) se asigna el siguiente libre, como antes.
    Cada reserva queda en `form_sequence_reservations` para no dejar huecos:
      1. Si quien abre ya tiene un número apartado sin usar, recibe ESE mismo
         (abrir, cerrar y volver a abrir no gasta otro).
      2. Si no, recibe el número abandonado más bajo: uno que alguien apartó y
         no usó en `_RESERVA_HORAS` (reciclado).
      3. Si no hay ninguno, se saca el siguiente del contador.
    Consecuencia aceptada: los números pueden quedar fuera de orden en el
    tiempo (el 0057 reciclado puede salir después del 0060).
"""
from datetime import datetime, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from jose import JWTError, jwt
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.models import (
    Answer, Form, FormQuestion, FormSequence, FormSequenceReservation, Question, Response,
)

_ZONA = ZoneInfo("America/Bogota")

_RESERVA_TIPO = "consecutivo_reserva"
# Cuánto se le guarda a alguien su número sin usarlo antes de dárselo a otro.
# Cada vez que la misma persona reabre el formato, el plazo vuelve a empezar.
_RESERVA_HORAS = 12
# Vida del comprobante. Es más larga que la reserva a propósito: lo que manda
# es la fila de la reserva (si ya se le dio a otro, el comprobante no sirve).
_TOKEN_DIAS = 30


def normalizar_config(cfg) -> Optional[dict]:
    """Valida y completa la configuración. None/{} o enabled=false = sin consecutivo."""
    if not cfg or not isinstance(cfg, dict) or cfg.get("enabled") is False:
        return None
    prefijo = str(cfg.get("prefix") or "")
    if len(prefijo) > 20:
        raise HTTPException(422, "El prefijo del consecutivo puede tener máximo 20 caracteres.")
    try:
        digitos = int(cfg.get("digits") or 4)
        inicio = int(cfg.get("start") or 1)
    except (TypeError, ValueError):
        raise HTTPException(422, "Los dígitos y el número inicial del consecutivo deben ser números enteros.")
    if not 1 <= digitos <= 10:
        raise HTTPException(422, "El consecutivo debe tener entre 1 y 10 dígitos.")
    if inicio < 1:
        raise HTTPException(422, "El número inicial del consecutivo debe ser 1 o mayor.")
    return {
        "prefix": prefijo,
        "digits": digitos,
        "with_year": bool(cfg.get("with_year")),
        "reset_yearly": bool(cfg.get("reset_yearly")),
        "start": inicio,
        "show_next": bool(cfg.get("show_next")),
    }


def formatear(cfg: dict, numero: int, anio: int) -> str:
    cuerpo = str(numero).zfill(int(cfg.get("digits") or 4))
    anio_txt = f"{anio}-" if cfg.get("with_year") else ""
    return f'{cfg.get("prefix") or ""}{anio_txt}{cuerpo}'


def ejemplo(cfg: dict) -> str:
    """Cómo se verá el primer número; para mostrarlo en pantalla."""
    c = normalizar_config(cfg) or {}
    return formatear(c, c.get("start", 1), datetime.now(_ZONA).year) if c else ""


def _periodo(cfg: dict) -> str:
    return str(datetime.now(_ZONA).year) if cfg.get("reset_yearly") else ""


def _bloquear_contador(db: Session, form_id: int, question_id: int, cfg: dict) -> FormSequence:
    """Fila del contador, creada si falta y bloqueada hasta el commit.

    Todo lo que reparte números de un (formato, campo, periodo) pasa por aquí
    primero, así que reservar, reciclar y asignar no se pisan entre sí.
    """
    periodo = _periodo(cfg)
    db.execute(
        pg_insert(FormSequence)
        .values(form_id=form_id, question_id=question_id, period=periodo,
                next_value=int(cfg.get("start") or 1))
        .on_conflict_do_nothing(index_elements=["form_id", "question_id", "period"])
    )
    return (
        db.query(FormSequence)
        .filter_by(form_id=form_id, question_id=question_id, period=periodo)
        .with_for_update()
        .one()
    )


def _tomar_numero(db: Session, form_id: int, question_id: int, cfg: dict) -> int:
    fila = _bloquear_contador(db, form_id, question_id, cfg)
    numero = fila.next_value
    fila.next_value = numero + 1
    db.flush()
    return numero


def siguiente(db: Session, form_id: int, question_id: int, cfg: dict) -> str:
    """Toma el siguiente número del contador (con bloqueo). No hace commit."""
    numero = _tomar_numero(db, form_id, question_id, cfg)
    return formatear(cfg, numero, datetime.now(_ZONA).year)


def _ya_guardado(db: Session, form_id: int, question_id: int, valor: str) -> bool:
    """¿Algún registro del formato ya tiene este valor en el campo?"""
    return db.query(Answer.id).join(Response, Response.id == Answer.response_id).filter(
        Response.form_id == form_id,
        Answer.question_id == question_id,
        Answer.answer_text == valor,
    ).first() is not None


def _tomar_abandonado(db: Session, form_id: int, question_id: int, cfg: dict,
                      ahora: datetime) -> Optional[FormSequenceReservation]:
    """La reserva vencida y sin usar de número más bajo (para reciclarla).
    Llamar con el contador ya bloqueado."""
    candidatas = (
        db.query(FormSequenceReservation)
        .filter(
            FormSequenceReservation.form_id == form_id,
            FormSequenceReservation.question_id == question_id,
            FormSequenceReservation.period == _periodo(cfg),
            FormSequenceReservation.used_at.is_(None),
            FormSequenceReservation.expires_at <= ahora,
        )
        .order_by(FormSequenceReservation.numero.asc())
        .with_for_update()
        .all()
    )
    for r in candidatas:
        # Por si el número se guardó por otro camino (no debería pasar).
        if _ya_guardado(db, form_id, question_id, r.valor):
            r.used_at = ahora
            continue
        return r
    return None


def reservar(db: Session, form_id: int, user_id: int) -> dict:
    """Aparta un número para cada campo consecutivo del formato.

    Devuelve {question_id: {"valor": "PED-0058", "token": "<jwt>"}}. Quien
    llama hace el commit. Orden: el que ya tenía esta persona, uno abandonado
    (reciclado) o uno nuevo del contador.
    """
    from app.core.security import ALGORITHM, SECRET_KEY

    salida = {}
    ahora = datetime.now(timezone.utc)
    vence = ahora + timedelta(hours=_RESERVA_HORAS)
    anio = datetime.now(_ZONA).year
    for qid, cfg in preguntas_consecutivo(db, form_id):
        _bloquear_contador(db, form_id, qid, cfg)
        periodo = _periodo(cfg)

        # 1. El que ya tengo apartado (aunque haya vencido, si nadie lo tomó).
        reserva = (
            db.query(FormSequenceReservation)
            .filter(
                FormSequenceReservation.form_id == form_id,
                FormSequenceReservation.question_id == qid,
                FormSequenceReservation.period == periodo,
                FormSequenceReservation.user_id == user_id,
                FormSequenceReservation.used_at.is_(None),
            )
            .order_by(FormSequenceReservation.numero.asc())
            .with_for_update()
            .first()
        )
        if reserva and _ya_guardado(db, form_id, qid, reserva.valor):
            reserva.used_at = ahora
            reserva = None
        # 2. Uno abandonado por otro.
        if reserva is None:
            reserva = _tomar_abandonado(db, form_id, qid, cfg, ahora)
        # 3. Uno nuevo.
        if reserva is None:
            numero = _tomar_numero(db, form_id, qid, cfg)
            reserva = FormSequenceReservation(
                form_id=form_id, question_id=qid, period=periodo, numero=numero,
                valor=formatear(cfg, numero, anio), expires_at=vence,
            )
            db.add(reserva)

        reserva.user_id = user_id
        reserva.expires_at = vence
        # Se formatea con la configuración de hoy (pudo cambiar el prefijo).
        reserva.valor = formatear(cfg, reserva.numero, anio)
        db.flush()

        token = jwt.encode(
            {
                "typ": _RESERVA_TIPO,
                "rid": reserva.id,
                "form_id": form_id,
                "qid": qid,
                "uid": user_id,
                "iat": ahora,
                "exp": ahora + timedelta(days=_TOKEN_DIAS),
            },
            SECRET_KEY,
            algorithm=ALGORITHM,
        )
        salida[qid] = {"valor": reserva.valor, "token": token}
    return salida


def _reserva_valida(token: Optional[str], form_id: int, question_id: int,
                    user_id: Optional[int]) -> Optional[dict]:
    """Datos del comprobante si es auténtico y corresponde a este formato,
    campo y usuario. Si no, None (y se asigna otro número)."""
    if not token:
        return None
    from app.core.security import ALGORITHM, SECRET_KEY
    try:
        datos = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
    except JWTError:
        return None
    if (
        datos.get("typ") != _RESERVA_TIPO
        or not datos.get("rid")
        or datos.get("form_id") != form_id
        or datos.get("qid") != question_id
        or (user_id is not None and datos.get("uid") != user_id)
    ):
        return None
    return datos


def _usar_reserva(db: Session, form_id: int, question_id: int, cfg: dict,
                  datos: dict, response_id: int) -> Optional[str]:
    """El número reservado, si sigue siendo de quien lo manda y nadie lo usó.

    Con el contador bloqueado: dos envíos con el mismo comprobante (doble clic,
    reenvío) se ponen en fila y el segundo ve la reserva ya usada. Si la
    reserva se le dio a otro (venció y se recicló), tampoco sirve.
    """
    _bloquear_contador(db, form_id, question_id, cfg)
    reserva = (
        db.query(FormSequenceReservation)
        .filter(
            FormSequenceReservation.id == datos["rid"],
            FormSequenceReservation.form_id == form_id,
            FormSequenceReservation.question_id == question_id,
            FormSequenceReservation.user_id == datos.get("uid"),
            FormSequenceReservation.used_at.is_(None),
        )
        .with_for_update()
        .first()
    )
    if not reserva or _ya_guardado(db, form_id, question_id, reserva.valor):
        return None
    reserva.used_at = datetime.now(timezone.utc)
    reserva.response_id = response_id
    return reserva.valor


def _reciclado_o_siguiente(db: Session, form_id: int, question_id: int, cfg: dict,
                           response_id: int) -> str:
    """Para envíos sin reserva (otras pantallas, carga masiva, móvil): primero
    un número abandonado, si hay, para no dejar huecos; si no, el siguiente."""
    _bloquear_contador(db, form_id, question_id, cfg)
    ahora = datetime.now(timezone.utc)
    r = _tomar_abandonado(db, form_id, question_id, cfg, ahora)
    if r is None:
        return siguiente(db, form_id, question_id, cfg)
    r.valor = formatear(cfg, r.numero, datetime.now(_ZONA).year)
    r.used_at = ahora
    r.response_id = response_id
    return r.valor


def proximo(db: Session, form_id: int, question_id: int, cfg: dict) -> str:
    """El número que saldría si se enviara ahora. Solo lee: no bloquea, no
    crea la fila del contador ni gasta el número."""
    anio = datetime.now(_ZONA).year
    periodo = str(anio) if cfg.get("reset_yearly") else ""
    valor = (
        db.query(FormSequence.next_value)
        .filter_by(form_id=form_id, question_id=question_id, period=periodo)
        .scalar()
    )
    return formatear(cfg, valor if valor is not None else int(cfg.get("start") or 1), anio)


def preguntas_consecutivo(db: Session, form_id: int) -> list:
    """[(question_id, config)] de los campos consecutivos de un formato."""
    filas = (
        db.query(Question.id, Question.sequence_config)
        .join(FormQuestion, FormQuestion.question_id == Question.id)
        .filter(FormQuestion.form_id == form_id, Question.sequence_config.isnot(None))
        .all()
    )
    salida = []
    for qid, cfg in filas:
        try:
            c = normalizar_config(cfg)
        except HTTPException:
            c = None
        if c:
            salida.append((qid, c))
    return salida


def es_consecutivo(db: Session, question_id) -> bool:
    try:
        qid = int(question_id)
    except (TypeError, ValueError):
        return False
    cfg = db.query(Question.sequence_config).filter(Question.id == qid).scalar()
    return bool(cfg) and isinstance(cfg, dict) and cfg.get("enabled") is not False


def _elemento_del_diseño(diseño, question_id: int) -> Optional[str]:
    """id del elemento del diseño que muestra la pregunta (para que el registro
    lo pinte en su sitio, igual que una respuesta escrita a mano)."""
    pendientes = [diseño]
    objetivo = str(question_id)
    while pendientes:
        x = pendientes.pop()
        if isinstance(x, dict):
            if str(x.get("linkExternalId", "")) == objetivo and x.get("id"):
                return str(x["id"])
            pendientes.extend(x.values())
        elif isinstance(x, list):
            pendientes.extend(x)
    return None


def asignar(db: Session, response_id: int, form_id: int,
            reservas: Optional[dict] = None, user_id: Optional[int] = None,
            solo_reservados: bool = False) -> dict:
    """Pone el número a cada campo consecutivo del registro que todavía no lo
    tenga. Llamar justo cuando el registro pasa a enviado, ANTES del commit.
    Devuelve {question_id: valor} de lo asignado ahora.

    `reservas`: {question_id: comprobante} de los números apartados al abrir
    el formato (ver `reservar`). Si el comprobante vale, se usa ese número.
    `solo_reservados`: para el borrador. Solo se guardan los números ya
    reservados (ya están gastados); los demás esperan al envío, como antes.
    """
    campos = preguntas_consecutivo(db, form_id)
    if not campos:
        return {}
    reservas = reservas or {}
    # Se bloquea el registro ANTES de mirar si ya tiene número: con dos envíos
    # a la vez (doble clic), el segundo espera a que el primero confirme y ya
    # ve el número puesto. Sin esto cada uno tomaba un número (auditoría 4-dic,
    # W-N3).
    db.query(Response.id).filter(Response.id == response_id).with_for_update().first()
    diseño = db.query(Form.form_design).filter(Form.id == form_id).scalar()
    if isinstance(diseño, str):
        import json
        try:
            diseño = json.loads(diseño)
        except ValueError:
            diseño = None
    asignados = {}
    for qid, cfg in campos:
        ya = (
            db.query(Answer.id, Answer.answer_text)
            .filter(Answer.response_id == response_id, Answer.question_id == qid,
                    Answer.repeated_id.is_(None))
            .all()
        )
        if any((t or "").strip() for _, t in ya):
            continue
        datos = _reserva_valida(reservas.get(qid), form_id, qid, user_id)
        valor = _usar_reserva(db, form_id, qid, cfg, datos, response_id) if datos else None
        if valor is None and solo_reservados:
            continue
        # Un vacío que haya quedado de antes se reemplaza, para no dejar dos.
        for aid, _ in ya:
            db.query(Answer).filter(Answer.id == aid).delete(synchronize_session=False)
        if valor is None:
            valor = _reciclado_o_siguiente(db, form_id, qid, cfg, response_id)
        db.add(Answer(
            response_id=response_id,
            question_id=qid,
            answer_text=valor,
            form_design_element_id=_elemento_del_diseño(diseño, qid) if diseño else None,
        ))
        asignados[qid] = valor
    if asignados:
        db.flush()
    return asignados


def valores_del_registro(db: Session, response_id: int, form_id: int) -> dict:
    """{question_id: valor} de los consecutivos ya puestos en el registro."""
    campos = [qid for qid, _ in preguntas_consecutivo(db, form_id)]
    if not campos:
        return {}
    filas = (
        db.query(Answer.question_id, Answer.answer_text)
        .filter(Answer.response_id == response_id, Answer.question_id.in_(campos))
        .all()
    )
    return {qid: t for qid, t in filas if (t or "").strip()}
