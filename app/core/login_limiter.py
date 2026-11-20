"""Freno de intentos de login (auditoría 20-nov, hallazgo 5).

Cuenta los intentos FALLIDOS en dos llaves:
  - por correo: 5 fallos en 15 min bloquean ese correo hasta que vence la ventana;
  - por IP:     20 fallos en 15 min bloquean esa IP, sin importar el correo.

Un ingreso correcto borra el contador del correo. El de la IP se deja vencer
solo, para que acertar una cuenta no reabra el barrido sobre las demás.

Usa Redis (contadores compartidos entre workers). Si Redis no está, cae a un
contador en memoria del proceso: protege menos con varios workers, pero el
login nunca se cae por culpa del limitador.
"""
import threading
import time

from fastapi import Request

from app.redis_client import redis_client

VENTANA_SEG = 15 * 60
MAX_FALLOS_CORREO = 5
MAX_FALLOS_IP = 20

_mem: dict[str, tuple[int, float]] = {}
_mem_lock = threading.Lock()


def ip_para_limite(request: Request) -> str:
    """IP para el limitador.

    Se toma la ÚLTIMA entrada de X-Forwarded-For: es la que agrega el proxy de
    CapRover. La primera la manda el cliente y se puede inventar en cada
    intento, lo que dejaría saltarse el límite por IP.
    """
    xff = request.headers.get("x-forwarded-for") if request else None
    if xff:
        ultima = xff.split(",")[-1].strip()
        if ultima:
            return ultima[:64]
    return (request.client.host if request and request.client else "")[:64]


def _llaves(correo: str, ip: str) -> list[tuple[str, int]]:
    llaves = []
    if correo:
        llaves.append((f"login_fail:mail:{correo.strip().lower()}", MAX_FALLOS_CORREO))
    if ip:
        llaves.append((f"login_fail:ip:{ip}", MAX_FALLOS_IP))
    return llaves


def _leer(llave: str) -> tuple[int, int]:
    """(fallos, segundos que faltan para que venza la ventana)."""
    cli = redis_client.client
    if cli is not None:
        try:
            v = cli.get(llave)
            ttl = cli.ttl(llave)
            return (int(v) if v else 0), (ttl if ttl and ttl > 0 else 0)
        except Exception:
            pass
    with _mem_lock:
        n, vence = _mem.get(llave, (0, 0.0))
        resta = int(vence - time.time())
        if resta <= 0:
            _mem.pop(llave, None)
            return 0, 0
        return n, resta


def segundos_bloqueado(correo: str, ip: str) -> int:
    """0 si puede intentar; si no, los segundos que faltan para desbloquear."""
    espera = 0
    for llave, tope in _llaves(correo, ip):
        n, resta = _leer(llave)
        if n >= tope:
            espera = max(espera, resta or VENTANA_SEG)
    return espera


def registrar_fallo(correo: str, ip: str) -> None:
    for llave, _ in _llaves(correo, ip):
        cli = redis_client.client
        if cli is not None:
            try:
                n = cli.incr(llave)
                # La ventana corre desde el primer fallo, no se alarga con cada uno.
                # (Sin EXPIRE NX, que pide Redis 7.) Si quedó sin TTL, se le pone.
                if n == 1 or cli.ttl(llave) < 0:
                    cli.expire(llave, VENTANA_SEG)
                continue
            except Exception:
                pass
        with _mem_lock:
            n, vence = _mem.get(llave, (0, 0.0))
            if vence <= time.time():
                n, vence = 0, time.time() + VENTANA_SEG
            _mem[llave] = (n + 1, vence)


def limpiar_correo(correo: str) -> None:
    if not correo:
        return
    llave = f"login_fail:mail:{correo.strip().lower()}"
    cli = redis_client.client
    if cli is not None:
        try:
            cli.delete(llave)
        except Exception:
            pass
    with _mem_lock:
        _mem.pop(llave, None)
