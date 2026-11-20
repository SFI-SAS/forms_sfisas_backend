"""Validación común de archivos subidos.

Nació en responses.py (H-BM-002: tipo real por magic bytes y tope de tamaño
leyendo por trozos). Se movió aquí para que el RUT y los instructivos usen lo
mismo (auditoría 20-nov, hallazgo 9): antes leían el archivo entero a memoria
y, en instructivos, sin tope ni lista de tipos.
"""
import os
from typing import Optional

from fastapi import HTTPException, UploadFile

MAX_UPLOAD_SIZE = 25 * 1024 * 1024   # 25 MB
UPLOAD_CHUNK    = 64 * 1024          # 64 KB
UPLOAD_HEAD     = 1024               # bytes para magic/text sniffing

# Whitelist por magic bytes binarios → (mime, extensión forzada)
ALLOWED_MAGIC = [
    (b"\x89PNG\r\n\x1a\n", "image/png",  ".png"),
    (b"\xff\xd8\xff",      "image/jpeg", ".jpg"),
    (b"GIF87a",            "image/gif",  ".gif"),
    (b"GIF89a",            "image/gif",  ".gif"),
    (b"%PDF-",             "application/pdf", ".pdf"),
    (b"PK\x03\x04",        "application/zip", ".zip"),  # Office (DOCX/XLSX/PPTX)
]
ALLOWED_OFFICE_EXTS = {".docx", ".xlsx", ".pptx"}
ALLOWED_TEXT_EXTS   = {".txt", ".csv"}

# Extras que solo se aceptan donde se pidan (instructivos): Office viejo y video.
_OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_OLE_EXTS = {".doc": "application/msword", ".xls": "application/vnd.ms-excel",
             ".ppt": "application/vnd.ms-powerpoint"}

# Tipos que admite el RUT: es un documento escaneado o en PDF.
RUT_MIMES = {"application/pdf", "image/png", "image/jpeg", "image/webp"}


def detect_upload_type(head: bytes, original_name: str, *, extras: bool = False) -> Optional[tuple]:
    """
    Devuelve (mime, extensión) si el archivo es de un tipo permitido, o None.
    - Binarios: matcheo de magic bytes.
    - PK\\x03\\x04 (ZIP): solo se acepta si la extensión original es Office.
    - WebP: RIFF....WEBP (offset 8).
    - Texto (.txt/.csv): el contenido inicial debe ser UTF-8 imprimible.
    - extras=True: además Office 97-2003 (.doc/.xls/.ppt) y video MP4/MOV.
    """
    orig_ext = os.path.splitext(original_name or "")[1].lower()

    # WebP: RIFF<4 bytes>WEBP
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp", ".webp"

    for magic, mime, ext in ALLOWED_MAGIC:
        if head.startswith(magic):
            if magic == b"PK\x03\x04":
                if orig_ext in ALLOWED_OFFICE_EXTS:
                    return mime, orig_ext
                return None
            return mime, ext

    if extras:
        if head.startswith(_OLE_MAGIC) and orig_ext in _OLE_EXTS:
            return _OLE_EXTS[orig_ext], orig_ext
        # ISO base media: <4 bytes tamaño>ftyp<marca>
        if head[4:8] == b"ftyp":
            marca = head[8:12]
            if marca == b"qt  ":
                return "video/quicktime", ".mov"
            return "video/mp4", ".mp4"

    # Texto: ext .txt/.csv + decodificable UTF-8 sin bytes de control raros
    if orig_ext in ALLOWED_TEXT_EXTS:
        sample = head.lstrip(b"\xef\xbb\xbf")  # quitar BOM UTF-8 si existe
        try:
            decoded = sample.decode("utf-8", errors="strict")
        except UnicodeDecodeError:
            # La cabecera pudo cortar un carácter multibyte a la mitad.
            try:
                decoded = sample[:-3].decode("utf-8", errors="strict")
            except UnicodeDecodeError:
                return None
        # bytes de control prohibidos (excepto TAB, LF, CR)
        if any(ord(c) < 0x09 or ord(c) in (0x0B, 0x0C) or (0x0E <= ord(c) < 0x20)
               for c in decoded):
            return None
        mime = "text/csv" if orig_ext == ".csv" else "text/plain"
        return mime, orig_ext

    return None


def _mb(n: int) -> str:
    return f"{n // (1024 * 1024)} MB"


async def save_upload_limited(file: UploadFile, file_path: str, head: bytes,
                              max_size: int = MAX_UPLOAD_SIZE) -> int:
    """Escribe `head` + el resto del archivo a `file_path` leyendo por trozos.

    Corta con 413 apenas pasa `max_size` (y borra lo escrito), así un archivo
    enorme nunca entra entero a memoria. Devuelve el tamaño en bytes.
    """
    size = len(head)
    if size > max_size:
        raise HTTPException(status_code=413, detail=f"Archivo excede {_mb(max_size)}")
    completo = False
    try:
        with open(file_path, "wb") as out:
            out.write(head)
            while True:
                chunk = await file.read(UPLOAD_CHUNK)
                if not chunk:
                    break
                size += len(chunk)
                if size > max_size:
                    raise HTTPException(status_code=413, detail=f"Archivo excede {_mb(max_size)}")
                out.write(chunk)
        completo = True
    finally:
        # Pasado el tope, error de disco o cliente que cortó: no dejar medio archivo.
        if not completo and os.path.exists(file_path):
            try:
                os.unlink(file_path)
            except OSError:
                pass
    return size
