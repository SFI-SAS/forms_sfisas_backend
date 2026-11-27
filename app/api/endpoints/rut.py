"""
rut.py - Endpoints para solicitud y gestion de RUT por formato.
"""
import os
import uuid
import logging
from datetime import datetime

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from pydantic import BaseModel, EmailStr
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import FormRutConfig, RutSubmission, User
from app.core.security import get_current_user
from app.core.permissions import can_user_manage_form
from app.core.uploads import (
    MAX_UPLOAD_SIZE, RUT_MIMES, UPLOAD_HEAD, detect_upload_type, save_upload_limited,
)
from app.api.controllers.mail import (
    _base_email_html, _p, _callout, _new_msg, _send_msg,
)

logger = logging.getLogger(__name__)
router = APIRouter(tags=["RUT"])

UPLOAD_FOLDER = os.getenv("UPLOAD_FOLDER", "uploaded_files")


# ── Schemas ──────────────────────────────────────────────────
class RutConfigIn(BaseModel):
    email: str


class RutConfigOut(BaseModel):
    id: int
    form_id: int
    email: str
    created_at: datetime | None = None
    updated_at: datetime | None = None

    class Config:
        from_attributes = True


class RutSubmissionOut(BaseModel):
    id: int
    form_id: int
    user_id: int
    file_path: str
    original_filename: str | None = None
    email_sent_to: str | None = None
    email_sent: bool
    submitted_at: datetime | None = None
    user_name: str | None = None

    class Config:
        from_attributes = True


# ── 1. Configuracion de correo RUT ──────────────────────────
# Auditoría 18-nov A5: antes cualquier usuario podía poner su correo aquí y
# recibir los RUT que suben los demás. Solo quien gestiona el formato
# (admin, creator o dueño) ve o cambia este correo.


def _exigir_gestion(current_user: User, form_id: int, db: Session) -> None:
    if not can_user_manage_form(current_user, form_id, db):
        raise HTTPException(status_code=403, detail="No tienes permiso para configurar el RUT de este formato")


@router.get("/config/{form_id}", response_model=RutConfigOut | None)
def get_rut_config(
    form_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _exigir_gestion(current_user, form_id, db)
    config = db.query(FormRutConfig).filter(FormRutConfig.form_id == form_id).first()
    if not config:
        return None
    return config


@router.put("/config/{form_id}", response_model=RutConfigOut)
def upsert_rut_config(
    form_id: int,
    body: RutConfigIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _exigir_gestion(current_user, form_id, db)
    config = db.query(FormRutConfig).filter(FormRutConfig.form_id == form_id).first()
    if config:
        config.email = body.email
    else:
        config = FormRutConfig(form_id=form_id, email=body.email)
        db.add(config)
    db.commit()
    db.refresh(config)
    return config


@router.delete("/config/{form_id}")
def delete_rut_config(
    form_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _exigir_gestion(current_user, form_id, db)
    config = db.query(FormRutConfig).filter(FormRutConfig.form_id == form_id).first()
    if config:
        db.delete(config)
        db.commit()
    return {"ok": True}


# ── 2. Subir RUT (desde diligenciamiento) ───────────────────

@router.post("/upload/{form_id}")
async def upload_rut(
    form_id: int,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    # Guardar archivo (auditoría 20-nov #9): tipo real por magic bytes (PDF o
    # imagen), la extensión sale de ahí y no del nombre que manda el cliente,
    # y se escribe por trozos cortando a los 25 MB sin cargarlo entero.
    head = await file.read(UPLOAD_HEAD)
    detected = detect_upload_type(head, file.filename or "")
    if detected is None or detected[0] not in RUT_MIMES:
        raise HTTPException(status_code=415, detail="El RUT debe ser un PDF o una imagen (PNG, JPG o WebP).")
    ext = detected[1]
    unique_name = f"rut_{uuid.uuid4().hex}{ext}"
    file_path = os.path.join(UPLOAD_FOLDER, unique_name)

    os.makedirs(UPLOAD_FOLDER, exist_ok=True)
    await save_upload_limited(file, file_path, head, MAX_UPLOAD_SIZE)

    # Buscar config de correo
    config = db.query(FormRutConfig).filter(FormRutConfig.form_id == form_id).first()
    email_sent = False
    email_target = None

    if config and config.email:
        email_target = config.email
        try:
            body_html = _p(
                f'El usuario <strong>{current_user.name}</strong> '
                f'(Doc: {current_user.num_document}) ha subido su RUT '
                f'desde el formato <strong>ID {form_id}</strong>.'
            )
            body_html += _callout(
                f'Archivo adjunto: <strong>{file.filename}</strong>', 'info'
            )
            body_html += _p(
                f'<span style="color:#9CA3AF;font-size:12px;">'
                f'Fecha: {datetime.now().strftime("%Y-%m-%d %H:%M:%S")}'
                f'</span>'
            )
            html = _base_email_html("Solicitud de RUT", body_html)
            msg = _new_msg(
                f"RUT recibido - {current_user.name}",
                config.email,
                "Administrador",
            )
            msg.set_content(
                f"RUT recibido de {current_user.name} - Formato {form_id}"
            )
            msg.add_alternative(html, subtype="html")

            # Ya validado y con tope de 25 MB: se relee del disco para adjuntarlo.
            with open(file_path, "rb") as fh:
                content = fh.read()
            main, sub = detected[0].split("/")
            msg.add_attachment(
                content, maintype=main, subtype=sub,
                filename=file.filename or unique_name,
            )
            email_sent = _send_msg(msg)
        except Exception as e:
            logger.warning(f"Error enviando RUT por correo: {e}")
            email_sent = False

    # Guardar en historial
    submission = RutSubmission(
        form_id=form_id,
        user_id=current_user.id,
        file_path=unique_name,
        original_filename=(file.filename or "")[:500],
        email_sent_to=email_target,
        email_sent=email_sent,
    )
    db.add(submission)
    db.commit()

    return {
        "ok": True,
        "email_sent": email_sent,
        "email_target": email_target,
        "message": (
            f"RUT enviado al correo {email_target}"
            if email_sent
            else "RUT guardado. No hay correo configurado o fallo el envio."
            if not email_target
            else "RUT guardado pero fallo el envio del correo."
        ),
    }


# ── 3. Historial de RUTs enviados ───────────────────────────

@router.get("/history/{form_id}", response_model=list[RutSubmissionOut])
def get_rut_history(
    form_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    rows = (
        db.query(RutSubmission, User.name.label("user_name"))
        .join(User, User.id == RutSubmission.user_id)
        .filter(RutSubmission.form_id == form_id)
        .order_by(RutSubmission.submitted_at.desc())
        .limit(100)
        .all()
    )
    result = []
    for sub, uname in rows:
        d = {
            "id": sub.id,
            "form_id": sub.form_id,
            "user_id": sub.user_id,
            "file_path": sub.file_path,
            "original_filename": sub.original_filename,
            "email_sent_to": sub.email_sent_to,
            "email_sent": sub.email_sent,
            "submitted_at": sub.submitted_at,
            "user_name": uname,
        }
        result.append(d)
    return result
