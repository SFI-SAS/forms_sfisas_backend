import logging

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse
from jinja2 import Environment, FileSystemLoader
from sqlalchemy import text
from app.api.controllers.mail import send_rule_notification_email
from app.redis_client import redis_client
from app.crud import (
    get_response_details_logic,
    get_schedules_by_frequency,
    get_pending_notification_rules,
    disable_notification_rule
)

from app.database import SessionLocal, engine
from app.models import Base, EmailConfig
import app.models_audit  # noqa: F401  — registra NotificationSendLog en Base
from app.api.endpoints import (
    alias, approvers, consultants, download_template, form_alerts, home_dashboard, integrations, list_form, pdf_router, profiles, projects, responses,
    responsibilitytransfer, users, forms, auth, questions, generic_activities, security, question_requests, rut,
    tokens, support, public_view, external_signoff, edit_requests, signature_codes, estado_formato,
    formatos_automaticos, conteos_menu
)

from apscheduler.schedulers.background import BackgroundScheduler

logger = logging.getLogger(__name__)

# /docs, /redoc y /openapi.json solo en desarrollo: en producción entregaban
# sin sesión el mapa completo de rutas y esquemas. Mismo criterio (ENV) que
# create_all y el CORS de localhost más abajo.
import os
_DOCS_ABIERTOS = os.getenv("ENV") == "development"

app = FastAPI(
    title="Safemetrics Forms API",
    version="1.0.0",
    description="API para gestión de formularios",
    openapi_version="3.1.0",
    docs_url="/docs" if _DOCS_ABIERTOS else None,
    redoc_url="/redoc" if _DOCS_ABIERTOS else None,
    openapi_url="/openapi.json" if _DOCS_ABIERTOS else None,
)


# ─────────────────────────────────────────────────────────────────────────────
# Manejador global de errores (M-4): para respuestas 5xx NO se expone el detalle
# interno al cliente (los `detail=str(e)` filtran esquema de BD, rutas y driver).
# Se loguea el detalle real en el servidor y se devuelve un mensaje genérico.
# Los 4xx conservan su mensaje (el frontend los necesita) delegando al manejador
# por defecto de FastAPI. Cubre TODOS los endpoints sin editar su código.
# ─────────────────────────────────────────────────────────────────────────────
from starlette.exceptions import HTTPException as _StarletteHTTPException
from starlette.requests import Request as _Request
from fastapi.exception_handlers import http_exception_handler as _default_http_exception_handler


@app.exception_handler(_StarletteHTTPException)
async def _sanitized_http_exception_handler(request: _Request, exc: _StarletteHTTPException):
    if exc.status_code >= 500:
        logger.error(
            "5xx en %s %s -> %s: %s",
            request.method, request.url.path, exc.status_code, exc.detail,
        )
        return JSONResponse(
            status_code=exc.status_code,
            content={"detail": "Error interno del servidor."},
            headers=getattr(exc, "headers", None),
        )
    return await _default_http_exception_handler(request, exc)


# 1. CORS debe ir primero
import os
_default_origins = "https://safemetrics-sfi-dev.service.saferut.com,https://forms.sfisas.com.co,http://localhost:4321,http://localhost:4323"
_origins_env = os.getenv("CORS_ORIGINS", _default_origins)
origins = [o.strip() for o in _origins_env.split(",") if o.strip()]

# En DESARROLLO, aceptar cualquier puerto de localhost. Astro cambia de puerto
# solo cuando el 4321 está ocupado (4322, 4323...), y entonces el navegador
# bloqueaba TODAS las llamadas por CORS. Peor aún: el error que se ve en consola
# dice "CORS" aunque el fallo real sea otro, porque una respuesta 500 sin las
# cabeceras permitidas se reporta igual. En producción no aplica: allí la lista
# blanca sigue siendo estricta.
_origin_regex = r"http://(localhost|127\.0\.0\.1):\d+" if os.getenv("ENV") == "development" else None

# 0. Red de seguridad para excepciones NO controladas.
#    Sin esto, un error inesperado sube hasta ServerErrorMiddleware, que está
#    POR ENCIMA del middleware de CORS: la respuesta 500 sale sin cabeceras
#    Access-Control-Allow-Origin y el navegador reporta "bloqueado por CORS",
#    escondiendo el error real. Este middleware se registra ANTES que el de CORS
#    para quedar POR DENTRO de él, así el 500 sí pasa por CORS.
#    El detalle real solo va al log del servidor (M-4: no se expone al cliente).
@app.middleware("http")
async def _catch_unhandled_errors(request, call_next):
    try:
        return await call_next(request)
    except Exception:
        logger.exception(
            "Excepción no controlada en %s %s", request.method, request.url.path
        )
        return JSONResponse(
            status_code=500,
            content={"detail": "Error interno del servidor."},
        )


# 1. CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,                     # NUNCA "*" con credentials
    allow_origin_regex=_origin_regex,          # solo en desarrollo (localhost:*)
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"],
    allow_headers=["Authorization", "Content-Type", "Accept", "Origin", "User-Agent"],
    max_age=600,
)

# 2. GZIP
app.add_middleware(
    GZipMiddleware,
    minimum_size=1000
)

# Quién hace cada cambio, para los triggers de token_events.
from app.services.token_actor import middleware_actor
app.middleware("http")(middleware_actor)

# 3. ✅ SECURITY HEADERS
@app.middleware("http")
async def add_security_headers(request, call_next):
    response = await call_next(request)

    # Forzar HTTPS en el navegador por 1 año
    response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"

    # Bloquear embedding en iframes (previene clickjacking)
    response.headers["X-Frame-Options"] = "DENY"

    # Evitar que el browser adivine el MIME type
    response.headers["X-Content-Type-Options"] = "nosniff"

    # No enviar referrer a sitios externos
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"

    # H-BW-012: X-XSS-Protection deprecado — removido. CSP cubre este caso.

    # No permitir acceso a cámara, micrófono, geolocation, etc.
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"

    # Content Security Policy — ajusta los dominios a los tuyos
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        "script-src 'self'; "
        "style-src 'self'; "
        "img-src 'self' data: https:; "
        "font-src 'self'; "
        "connect-src 'self' https://app.safemetrics.co https://forms.sfisas.com.co; "
        "frame-ancestors 'none';"
    )

    return response
# ========================================
# CONFIGURACIÓN DE TEMPLATES
# ========================================
templates_env = Environment(loader=FileSystemLoader("app/api/templates"))
app.state.templates_env = templates_env

# ========================================
# GUARDAR REDIS EN APP STATE
# ========================================
app.state.redis_client = redis_client

# ========================================
# ROUTERS
# ========================================
app.include_router(pdf_router.router, prefix="/pdf", tags=["pdf"])
app.include_router(users.router, prefix="/users", tags=["users"])
app.include_router(forms.router, prefix="/forms", tags=["forms"])
app.include_router(approvers.router, prefix="/approvers", tags=["approvers"])
app.include_router(questions.router, prefix="/questions", tags=["questions"])
app.include_router(auth.router, prefix="/auth", tags=["auth"])
app.include_router(projects.router, prefix="/projects", tags=["projects"])
app.include_router(responses.router, prefix="/responses", tags=["responses"])
app.include_router(list_form.router, prefix="/list_form", tags=["list_form"])
app.include_router(
    responsibilitytransfer.router, 
    prefix="/responsibilitytransfer", 
    tags=["responsibility_transfer"]
)
app.include_router(download_template.router, prefix="/download_template", tags=["Download Templates"])
app.include_router(alias.router, prefix="/alias", tags=["alias"])
app.include_router(consultants.router, prefix="/consultants", tags=["consultants"])
app.include_router(profiles.router, prefix="/profiles", tags=["profiles"])
app.include_router(generic_activities.router, prefix="/generic-activities", tags=["generic-activities"])
app.include_router(integrations.router, prefix="/integrations", tags=["integrations"])
app.include_router(home_dashboard.router, prefix="/home", tags=["home"])
app.include_router(security.router, prefix="/security", tags=["security"])
app.include_router(question_requests.router, prefix="/question-requests", tags=["Question Requests"])
app.include_router(rut.router, prefix="/rut", tags=["RUT"])
app.include_router(support.router, prefix="/support", tags=["Soporte"])
# Tokens — fase de medición: solo mide y muestra, no bloquea nada.
app.include_router(tokens.router, prefix="/tokens", tags=["tokens"])
# Feature #55: avisos emergentes configurables por el disenador.
app.include_router(form_alerts.router, tags=["Form Alerts"])
# Vista publica de respuestas via QR (sin autenticacion)
app.include_router(public_view.router, prefix="/public", tags=["Public View"])
# Registro externo por enlace: el trabajador sin usuario deja su hora y su
# ubicacion desde el boton de un correo. Las rutas /registro/** de este router
# son PUBLICAS a proposito (se autentican con el token HMAC del enlace); las de
# /config y /tasks piden sesion.
app.include_router(external_signoff.router, prefix="/external", tags=["Registro externo"])
# Solicitudes de edicion: un usuario pide permiso al admin para corregir una
# respuesta suya ya enviada, eligiendo que campos necesita tocar.
app.include_router(edit_requests.router, prefix="/edit-requests", tags=["Solicitudes de edicion"])
# Firma por codigo: alternativa para quien no acepta el registro biometrico.
# No toca el camino facial; convive con el.
app.include_router(signature_codes.router, prefix="/signature-codes", tags=["Firma por codigo"])
# Estado completo de un formato en una lectura (ArIA compara lo pedido con lo que quedó).
app.include_router(estado_formato.router, prefix="/estado", tags=["Estado"])
# Formatos automáticos: un registro enviado crea solo el de otro formato (PEDIDO → COMANDA).
app.include_router(formatos_automaticos.router, prefix="/formatos-automaticos", tags=["Formatos automáticos"])
# Contadores del menú lateral (Aprobar, Recibir, Bitácora): rutas completas, sin prefijo.
app.include_router(conteos_menu.router, tags=["Contadores del menú"])

# ========================================
# CREAR TABLAS
# ========================================
# H-BW-008: create_all solo en desarrollo. En prod usar migraciones manuales (carpeta migrations/).
# Excepcion: tablas nuevas que deben existir siempre se crean con checkfirst=True.
from app.models import FormRutConfig, RutSubmission
for _tbl in (FormRutConfig.__table__, RutSubmission.__table__):
    _tbl.create(bind=engine, checkfirst=True)
logger.info("✅ Tablas de RUT verificadas/creadas (checkfirst)")

if os.getenv("ENV") == "development":
    Base.metadata.create_all(bind=engine)
    logger.info("✅ Tablas creadas/verificadas (modo desarrollo)")
else:
    logger.info("ℹ️ Producción: create_all omitido — usá migraciones manuales (migrations/)")

# ========================================
# EVENTOS DE INICIO Y CIERRE
# ========================================
# H-BW-009: startup_event consolidado (email seed + Redis check) está más abajo.

@app.on_event("shutdown")
async def shutdown_event():
    """Se ejecuta al apagar la aplicación"""
    logger.info("🛑 Apagando aplicación...")
    scheduler.shutdown()

# ========================================
# ENDPOINTS
# ========================================
@app.get("/")
def read_root():
    return {"message": "Bienvenido a Formularios de SFI"}

@app.get("/health")
def health_check():
    """Endpoint para verificar estado de la API, Redis y BD.

    SECURITY (ID-026): retorna HTTP 503 si Redis o BD están caídos para que
    orquestadores (k8s, ELB, nginx upstream) hagan failover automático.
    El body mantiene el mismo shape en éxito y degradación para facilitar debug.
    """
    redis_status = redis_client.check_connection()
    db_status = False
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        db_status = True
    except Exception as e:
        # No exponer detalles internos al cliente; solo loguear tipo de excepción.
        logger.warning("ID-026: health DB ping fallido (%s)", type(e).__name__)
    healthy = redis_status and db_status
    body = {
        "status": "ok" if healthy else "degraded",
        "redis_connected": redis_status,
        "db_connected": db_status,
    }
    return JSONResponse(content=body, status_code=200 if healthy else 503)

# ========================================
# SCHEDULER PARA TAREAS PROGRAMADAS
# ========================================
DIAS_SEMANA = {
    "monday": "lunes",
    "tuesday": "martes",
    "wednesday": "miercoles",
    "thursday": "jueves",
    "friday": "viernes",
    "saturday": "sabado",
    "sunday": "domingo"
}

def daily_schedule_task():
    """Obtiene los registros activos para el día actual y ejecuta la lógica necesaria."""
    logger.info("⏳ Ejecutando tarea diaria de formularios programados...")

    db = SessionLocal()
    try:
        schedules = get_schedules_by_frequency(db)
        logger.info(f"📆 Registros obtenidos para hoy: {len(schedules)}")

        response_details = get_response_details_logic(db)
        logger.info(f"📌 Detalles de respuestas obtenidos: {len(response_details)}")

    except Exception as e:
        logger.error(f"⚠️ Error en la tarea diaria de formularios: {str(e)}")
    finally:
        db.close()


@app.on_event("startup")
async def startup_seed_email_config():
    """H-BW-009: Inicializa email_config (solo dev) y verifica Redis al iniciar."""
    logger.info("🚀 Iniciando aplicación...")
    
    # ====== INICIALIZAR EMAIL_CONFIG ======
    db = SessionLocal()
    try:
        # Verificar si ya existen registros
        email_count = db.query(EmailConfig).count()
        
        if email_count == 0:
            # H-BW-010: Solo seed en desarrollo; en prod se debe ejecutar script manual.
            if os.getenv("ENV") == "development":
                db.add_all([
                    EmailConfig(email_address="example1@domain.com", is_active=False),
                    EmailConfig(email_address="example2@domain.com", is_active=False),
                ])
                db.commit()
                logger.info("✅ Registros de email_config inicializados (seed development)")
            else:
                logger.info("ℹ️ email_config vacía — si es primer deploy, ejecutá el script de seed manualmente")
        else:
            logger.info(f"ℹ️ email_config ya contiene {email_count} registros")
    except Exception as e:
        db.rollback()
        logger.error(f"❌ Error al inicializar email_config: {str(e)}")
    finally:
        db.close()
    
    # Verificar conexión a Redis
    if redis_client.check_connection():
        logger.info("✅ Redis conectado correctamente")
    else:
        logger.warning("⚠️ Advertencia: Redis no está disponible")
        
def notification_rules_task():
    """
    Tarea programada para enviar notificaciones de reglas de vencimiento.
    Se ejecuta diariamente y:
    1. Busca reglas que deben notificarse hoy
    2. Envía correos de alerta
    3. Deshabilita las reglas ya notificadas
    """
    logger.info("\n" + "="*60)
    logger.info("⏰ Ejecutando tarea de notificaciones de reglas...")
    logger.info("="*60)

    db = SessionLocal()
    emails_sent = 0
    emails_failed = 0
    
    try:
        # Obtener notificaciones pendientes
        notifications = get_pending_notification_rules(db)
        
        if not notifications:
            logger.info("✅ No hay notificaciones pendientes para hoy")
            return
        
        logger.info(f"\n📬 Procesando {len(notifications)} notificaciones...")
        
        # Procesar cada notificación
        for notification in notifications:
            try:
                logger.info(f"\n📧 Enviando correo a {notification['user_email']}...")
                
                # Enviar correo
                email_sent = send_rule_notification_email(
                    user_email=notification['user_email'],
                    user_name=notification['user_name'],
                    form_title=notification['form_title'],
                    form_description=notification['form_description'],
                    response_id=notification['response_id'],
                    date_limit=notification['date_limit'],
                    days_remaining=notification['days_remaining'],
                    days_before_alert=notification['days_before_alert'],
                    question_text=notification['question_text'],
                    user_document=notification['user_document'],
                    user_telephone=notification['user_telephone']
                )
                
                # --- Log de auditoría ---
                try:
                    from app.models_audit import NotificationSendLog
                    db.add(NotificationSendLog(
                        form_id=notification.get('form_id'),
                        response_id=notification.get('response_id'),
                        event_type="scheduled_reminder",
                        recipient_email=notification['user_email'],
                        status="sent" if email_sent else "failed",
                    ))
                    db.commit()
                except Exception:
                    db.rollback()

                if email_sent:
                    emails_sent += 1

                    # DESHABILITAR LA REGLA DESPUES DE ENVIAR EL CORREO
                    disabled = disable_notification_rule(db, notification['rule_id'])

                    if disabled:
                        logger.info(f"   ✅ Correo enviado y regla ID {notification['rule_id']} deshabilitada")
                    else:
                        logger.warning(f"   ⚠️ Correo enviado pero no se pudo deshabilitar la regla ID {notification['rule_id']}")
                else:
                    emails_failed += 1
                    logger.error(f"   ❌ No se pudo enviar el correo a {notification['user_email']}")
                    
            except Exception as e:
                emails_failed += 1
                logger.error(f"   ❌ Error procesando notificación para {notification.get('user_email', 'email desconocido')}: {str(e)}")
                continue
        
        # Resumen final
        logger.info("\n" + "="*60)
        logger.info("📊 RESUMEN DE NOTIFICACIONES")
        logger.info("="*60)
        logger.info(f"✅ Correos enviados exitosamente: {emails_sent}")
        logger.error(f"❌ Correos fallidos: {emails_failed}")
        logger.info(f"📨 Total procesados: {len(notifications)}")
        logger.info("="*60 + "\n")
        
    except Exception as e:
        logger.error(f"❌ Error general en la tarea de notificaciones: {str(e)}")
    finally:
        db.close()


def pending_approval_reminder_task():
    """
    Resumen diario de formatos pendientes de aprobación — Guía v3 §5.6.

    Corre una vez al día. Busca formatos en estado 'enviado' con más de 48h.
    - >48h → correo al aprobador de la carpeta (o admin)
    - >5 días → escalamiento: correo también al admin
    """
    from app.models import Form, FormStatus, User, UserType, CategoryApproval
    from datetime import datetime, timezone, timedelta
    from sqlalchemy import func

    logger.info("[v3] Ejecutando tarea de recordatorio de pendientes...")
    db = SessionLocal()
    try:
        now = datetime.now(timezone.utc)
        threshold_48h = now - timedelta(hours=48)
        threshold_5d = now - timedelta(days=5)

        # Formatos enviados hace más de 48h
        overdue = (
            db.query(Form)
            .filter(Form.form_status == FormStatus.enviado)
            .filter(func.coalesce(Form.sent_at, Form.created_at) < threshold_48h)
            .all()
        )

        if not overdue:
            logger.info("[v3] Sin pendientes vencidos.")
            return

        logger.info(f"[v3] {len(overdue)} formato(s) pendiente(s) vencido(s).")

        # Agrupar por aprobador (responsable de carpeta o admin)
        from collections import defaultdict
        by_approver: dict[int, list[dict]] = defaultdict(list)
        escalamiento: list[dict] = []

        # Encontrar admins
        admins = db.query(User).filter(User.user_type == UserType.admin, User.is_active == True).all()
        admin_ids = {a.id for a in admins}

        for f in overdue:
            desde = f.sent_at or f.created_at
            age_days = (now - desde).days if desde else 0
            item = {
                "id": f.id,
                "title": f.title,
                "age_days": age_days,
                "user_name": f.user.name if f.user else f"#{f.user_id}",
            }

            # Determinar aprobador
            approver_id = None
            if f.id_category:
                cat_approver = (
                    db.query(CategoryApproval)
                    .filter(CategoryApproval.category_id == f.id_category, CategoryApproval.is_active == True)
                    .order_by(CategoryApproval.sequence_number)
                    .first()
                )
                if cat_approver:
                    approver_id = cat_approver.user_id

            if not approver_id:
                # Sin aprobador de carpeta → va al admin
                for admin in admins:
                    by_approver[admin.id].append(item)
            else:
                by_approver[approver_id].append(item)

            # Escalamiento: >5 días → también al admin (si no es el aprobador)
            if age_days >= 5 and approver_id and approver_id not in admin_ids:
                escalamiento.append(item)

        # Enviar correos
        from app.core.aviso_formato import avisar_pendientes_vencidos

        for user_id, items in by_approver.items():
            user = db.query(User).filter(User.id == user_id).first()
            if user and user.email:
                avisar_pendientes_vencidos(
                    nombre_aprobador=user.name or "",
                    correo_aprobador=user.email,
                    pendientes=items,
                    es_escalamiento=False,
                )
                logger.info(f"[v3] Resumen enviado a {user.email}: {len(items)} pendiente(s)")

        # Escalamiento al admin
        if escalamiento:
            for admin in admins:
                if admin.email:
                    avisar_pendientes_vencidos(
                        nombre_aprobador=admin.name or "",
                        correo_aprobador=admin.email,
                        pendientes=escalamiento,
                        es_escalamiento=True,
                    )
                    logger.info(f"[v3] Escalamiento enviado a {admin.email}: {len(escalamiento)} formato(s)")

    except Exception as e:
        logger.error(f"[v3] Error en tarea de pendientes: {e}", exc_info=True)
    finally:
        db.close()


# Configurar el scheduler
# Hora de Bogotá explícita (auditoría 18-nov A11): el contenedor corre en UTC
# y sin esto los jobs "de las 7:00" corrían a las 2:00 de Bogotá.
scheduler = BackgroundScheduler(timezone="America/Bogota")

# ── M10 (cutover Acompañante) ────────────────────────────────────────────
# Los DOS recordatorios proactivos programados (formularios recurrentes no
# diligenciados + alerta de vencimiento por reglas) se solapan con el
# Acompañante (Cargo 10) de ArIA → si ambos corren, hay DOBLE AVISO. Este flag
# permite el cutover explícito: apagar estos triggers cuando el push del
# Acompañante esté encendido y cubra los mismos avisos.
#   Default ON  = comportamiento actual (cero cambio).
#   Apagar SOLO tras encender el Acompañante: LEGACY_REMINDER_TRIGGERS_ENABLED=false
# Los correos TRANSACCIONales (aprobación/rechazo/bienvenida/cierre) NO se tocan:
# no son monitoreo proactivo y el Acompañante no los reemplaza.
_LEGACY_REMINDERS_ON = os.getenv(
    "LEGACY_REMINDER_TRIGGERS_ENABLED", "true"
).strip().lower() not in ("0", "false", "no", "off")

if _LEGACY_REMINDERS_ON:
    # Tarea diaria de formularios programados (7:00 AM)
    scheduler.add_job(
        daily_schedule_task,
        "cron",
        hour=7,
        minute=0,
        id="daily_forms_task"
    )
    # Notificaciones de reglas (vencimientos) (15:29)
    scheduler.add_job(
        notification_rules_task,
        "cron",
        hour=15,
        minute=29,
        id="notification_rules_task"
    )
    logger.info("[M10] Recordatorios heredados ACTIVOS (daily_forms_task + notification_rules_task).")
else:
    logger.info("[M10] Recordatorios heredados APAGADOS — cutover al Acompañante de ArIA.")

# Resumen diario de formatos pendientes de aprobación — Guía v3 §5.6
scheduler.add_job(
    pending_approval_reminder_task,
    "cron",
    hour=8,
    minute=0,
    id="pending_approval_reminder"
)
logger.info("[v3] Recordatorio de pendientes de aprobación: Diario a las 8:00 AM")

# Reporte a la consola de Safemetrics cada 6 h (y uno al minuto de arrancar).
# Sin CONSOLA_URL / CONSOLA_CLAVE_INSTALACION no se programa: solo mide.
from datetime import datetime, timedelta, timezone
from app.services import consola_reporte
if consola_reporte.configurado():
    scheduler.add_job(
        consola_reporte.tarea_programada,
        "interval",
        hours=6,
        next_run_time=datetime.now(timezone.utc) + timedelta(minutes=1),  # con zona: el scheduler va en hora de Bogotá
        id="reporte_consola",
    )
    logger.info("[consola] Reporte a %s cada 6 h", consola_reporte.CONSOLA_URL)
else:
    logger.info("[consola] Sin CONSOLA_URL: no se reporta a la consola")

# Iniciar el scheduler
scheduler.start()

logger.info("\n" + "="*60)
logger.info("📅 TAREAS PROGRAMADAS CONFIGURADAS")
logger.info("="*60)
logger.info("⏰ Formularios programados: Diario a las 7:00 AM")
logger.info("⏰ Notificaciones de reglas: Diario a las 8:00 AM")
logger.info("="*60 + "\n")