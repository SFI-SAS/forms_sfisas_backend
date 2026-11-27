"""Reglas compartidas para las rutas que mandan correos con datos del cliente.

Auditoría 18-nov, A3: send-answers-by-email, send-file-emails y
bulk-email-notifications dejaban usar el SMTP de la empresa para mandar
cualquier contenido a cualquier correo. Estas rutas las usan usuarios normales
(diligenciar y «Mis respuestas»), así que no se cierran por rol: se ata cada
correo a un registro que el usuario puede usar y se limpia el contenido.
"""

import html
import re
from typing import Iterable, List, Set, Tuple

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.models import Answer, Response, User, UserType

_CORREO = re.compile(r"^[^@\s<>\"'(),;:]+@[^@\s<>\"'(),;:]+\.[^@\s<>\"'(),;:]+$")


def es_gestor(user: User) -> bool:
    return user is not None and user.user_type in (UserType.admin, UserType.creator)


def respuesta_del_usuario(db: Session, response_id: int, user: User) -> Response:
    """El registro existe y es del usuario (o el usuario es admin/creator)."""
    respuesta = db.query(Response).filter(Response.id == response_id).first()
    if respuesta is None:
        raise HTTPException(status_code=404, detail="El registro no existe")
    if respuesta.user_id != user.id and not es_gestor(user):
        raise HTTPException(status_code=403, detail="Este registro no es tuyo")
    return respuesta


def datos_guardados(db: Session, response_id: int) -> Tuple[str, Set[str]]:
    """Texto de todas las respuestas guardadas (en minúsculas) y sus archivos."""
    filas = db.query(Answer.answer_text, Answer.file_path).filter(Answer.response_id == response_id).all()
    texto = "\n".join((t or "") for t, _ in filas).lower()
    archivos = {f for _, f in filas if f}
    return texto, archivos


def normalizar_correos(valores: Iterable[str], maximo: int) -> List[str]:
    """Separa por coma, punto y coma o espacio; valida y quita repetidos."""
    vistos, salida = set(), []
    for v in valores or []:
        for c in re.split(r"[,;\s]+", v or ""):
            c = c.strip()
            if not c:
                continue
            if not _CORREO.match(c):
                raise HTTPException(status_code=422, detail=f"Correo inválido: {c[:80]}")
            if c.lower() not in vistos:
                vistos.add(c.lower())
                salida.append(c)
    if not salida:
        raise HTTPException(status_code=422, detail="No hay correos destinatarios")
    if len(salida) > maximo:
        raise HTTPException(status_code=422, detail=f"Máximo {maximo} destinatarios por envío")
    return salida


def correos_fuera_del_registro(correos: Iterable[str], texto_guardado: str) -> List[str]:
    """Los correos que NO aparecen en las respuestas guardadas del registro."""
    return [c for c in correos if c.lower() not in texto_guardado]


def escapar(valor) -> str:
    """Para texto del cliente que va dentro del HTML del correo."""
    return html.escape(str(valor or ""), quote=True)


def sin_marcado(valor, largo: int = 200) -> str:
    """Para texto que va en el asunto y en el HTML: quita caracteres de marcado."""
    return re.sub(r"[<>\"'&\r\n]", "", str(valor or "")).strip()[:largo]
