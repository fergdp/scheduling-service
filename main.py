import logging
import os
import base64
from contextlib import asynccontextmanager
from datetime import datetime
from fastapi import FastAPI, Depends, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded
from sqlalchemy import text
import jwt
from jwt import InvalidTokenError
from dotenv import load_dotenv
from prometheus_fastapi_instrumentator import Instrumentator
from pythonjsonlogger import jsonlogger
from clinica_en_el_log import ClinicaEnElLog, abrir_pedido, cerrar_pedido, con_el_nivel_real

load_dotenv()

class CustomJsonFormatter(jsonlogger.JsonFormatter):
    def add_fields(self, log_record, record, message_dict):
        super().add_fields(log_record, record, message_dict)
        log_record["timestamp"] = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        log_record["level"] = record.levelname
        log_record["service"] = "scheduling-service"
        log_record["environment"] = os.getenv("APP_ENVIRONMENT", "prod")
        log_record.setdefault("user_id", "")
        log_record.setdefault("clinic_id", "")
        log_record.setdefault("operation", "")
        log_record.setdefault("duration_ms", "")
        log_record.pop("color_message", None)

# Configure JSON logging
_json_formatter = CustomJsonFormatter("%(timestamp)s %(level)s %(name)s %(message)s")

_stream_handler = logging.StreamHandler()
_stream_handler.setFormatter(_json_formatter)
_stream_handler.addFilter(ClinicaEnElLog())

_handlers: list[logging.Handler] = [_stream_handler]

def handler_de_loki(loki_url: str) -> logging.Handler:
    """El handler que empuja a Loki. Sin `level` fijo: lo pone `con_el_nivel_real` con el de cada línea (#631)."""
    import logging_loki
    handler = con_el_nivel_real(logging_loki.LokiHandler(
        url=f"{loki_url}/loki/api/v1/push",
        tags={"service": "scheduling-service"},
        version="1",
    ))
    handler.setFormatter(_json_formatter)
    handler.addFilter(ClinicaEnElLog())
    return handler


# Loki handler — only enabled when LOKI_URL env var is set
_loki_url = os.getenv("LOKI_URL")
if _loki_url:
    try:
        _handlers.append(handler_de_loki(_loki_url))
    except Exception:
        pass  # Loki not available — logs still go to stdout

logging.root.handlers = _handlers
logging.root.setLevel(logging.INFO)

# Propagate gunicorn/uvicorn loggers to root
for _gunicorn_logger in ("gunicorn", "gunicorn.error", "gunicorn.access", "uvicorn"):
    _l = logging.getLogger(_gunicorn_logger)
    _l.handlers = []
    _l.propagate = True

# Load JWT Secret Key for middleware
SECRET_KEY_RAW = os.getenv("JWT_SECRET_KEY")
ALGORITHM = "HS256"

if not SECRET_KEY_RAW:
    raise ValueError("JWT_SECRET_KEY environment variable not set.")

try:
    SECRET_KEY_BYTES = base64.b64decode(SECRET_KEY_RAW)
except Exception as e:
    logging.error(f"Error decoding JWT secret key for middleware: {e}")
    raise ValueError("Invalid JWT_SECRET_KEY format for middleware.")

from csrf_middleware import CSRFMiddleware
from dependencies import get_clinic_id, get_user_id, engine, clinic_engine


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup: warmup de ambos pools — falla rápido si una DB es inalcanzable
    # en lugar de hacer pagar el costo a la primera request del primer usuario.
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        with clinic_engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        logging.info("DB pools warmup OK (scheduling + clinic)")
    except Exception as e:
        logging.error(f"DB pools warmup FAILED: {e}")
        raise
    yield
    # Shutdown: dispose pools para cerrar conexiones MySQL limpiamente al SIGTERM.
    engine.dispose()
    clinic_engine.dispose()
    logging.info("DB pools disposed")


# Setup Rate Limiter
limiter = Limiter(key_func=get_remote_address)
app = FastAPI(
    title="Dental Clinic Scheduling Service",
    description="Microservice for handling multi-tenant dental appointments and Google Calendar sync.",
    version=os.getenv("APP_VERSION", "1.0.0"),
    docs_url="/docs",
    redoc_url="/redoc",
    redirect_slashes=False,
    lifespan=lifespan,
)
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    """
    El 422 de siempre, sin el valor rechazado (`input`) (#418).

    El manejador de FastAPI lo devuelve, y hay valores que el parser de JSON acepta pero que no se
    pueden volver a escribir: `NaN`, `Infinity` o un surrogate suelto (`"\\ud800"`). Armar la
    respuesta fallaba y un pedido mal armado salía como 500. Los fronts sólo leen `msg`.
    """
    errores = [{k: v for k, v in error.items() if k != "input"} for error in exc.errors()]
    return JSONResponse(status_code=422, content={"detail": jsonable_encoder(errores)})


# CORS Configuration — origins from env (CORS_ORIGINS, comma-separated)
#
# ⚠️ El default NO puede incluir localhost en producción. Con `allow_credentials=True`, una
# página servida desde `http://localhost:3000` puede pedirle datos a la API de producción con
# la cookie del visitante y LEER la respuesta: la agenda de su clínica, con nombres y
# teléfonos. El CSRF no lo tapa, porque sólo cubre las mutaciones.
#
# Los orígenes de desarrollo se suman sólo fuera de producción; en prod, o está `CORS_ORIGINS`
# en el `.env` del servidor, o quedan únicamente los dominios propios.
_CORS_PROD = "https://atuconsul.com,https://www.atuconsul.com"
_CORS_DEV = "http://localhost:3000,http://localhost:3001"
_es_produccion = os.getenv("APP_ENVIRONMENT", "prod").lower() in ("prod", "production")
_cors_default = _CORS_PROD if _es_produccion else f"{_CORS_DEV},{_CORS_PROD}"
origins = [o.strip() for o in os.getenv("CORS_ORIGINS", _cors_default).split(",") if o.strip()]

app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE", "PATCH"],
    allow_headers=[
        "Authorization",
        "Content-Type",
        "Accept",
        "X-Requested-With",
        "X-XSRF-TOKEN"
    ],
)

# CSRF Middleware
app.add_middleware(CSRFMiddleware)

@app.middleware("http")
async def log_requests(request: Request, call_next):
    # Skip verbose logging for health probes to avoid log noise
    if request.url.path.startswith(("/health", "/metrics")):
        return await call_next(request)

    user_id = "anonymous"
    clinic_id = "N/A"
    token = None

    # Priority 1: Try httpOnly cookie first
    token_cookie = request.cookies.get("token")
    if token_cookie:
        token = token_cookie
    # Priority 2: Fallback to Authorization header
    else:
        auth_header = request.headers.get("authorization")
        if auth_header:
            try:
                scheme, header_token = auth_header.split()
                if scheme.lower() == "bearer":
                    token = header_token
            except ValueError:
                logging.warning("Middleware: Invalid Authorization header format")

    # Decode token if found
    if token:
        try:
            payload = jwt.decode(token, SECRET_KEY_BYTES, algorithms=[ALGORITHM])
            # user_id numérico, no `sub` (el nombre de usuario, que en pacientes puede
            # coincidir con el mail): alcanza igual para correlacionar en Grafana/Loki, sin
            # identificar a la persona en el log (#307, misma fuga que el #137 en dental-clinic).
            user_id = payload.get("user_id", "unknown")
            clinic_id = payload.get("clinic_id", "N/A")
        except InvalidTokenError as e:
            logging.warning(f"Middleware JWT processing error: {e}")
            user_id = "invalid_token"

    logging.info(f"Incoming request: {request.method} {request.url.path} from user: {user_id} (clinic: {clinic_id})")
    # La caja de la clínica de este pedido (#631): la llena `get_current_user` cuando contrasta la
    # sesión con la base. La línea de arriba sale sin `clinic_id` (todavía no se contrastó nada).
    # También queda en `request.state`, para el manejador de errores, que corre afuera de este contexto.
    token_clinica, caja = abrir_pedido()
    request.state.clinica_del_log = caja
    try:
        return await call_next(request)
    finally:
        cerrar_pedido(token_clinica)

@app.exception_handler(Exception)
async def exception_handler(request: Request, exc: Exception):
    user_id = "anonymous"
    clinic_id = "N/A"
    token = request.cookies.get("token")
    
    if not token:
        auth_header = request.headers.get("authorization")
        if auth_header:
            try:
                scheme, header_token = auth_header.split()
                if scheme.lower() == "bearer":
                    token = header_token
            except ValueError:
                pass

    if token:
        try:
            payload = jwt.decode(token, SECRET_KEY_BYTES, algorithms=[ALGORITHM])
            # Mismo criterio que log_requests: user_id numérico, no `sub` (#307).
            user_id = payload.get("user_id", "unknown")
            clinic_id = payload.get("clinic_id", "N/A")
        except InvalidTokenError:
            user_id = "invalid_token"

    # La clínica contrastada (#631): este manejador corre afuera del contexto del pedido, así que la
    # toma de la caja que dejó `log_requests` en `request.state`.
    caja = getattr(request.state, "clinica_del_log", None) or {}
    logging.exception(
        f"Unhandled exception for request: {request.method} {request.url.path} from user: {user_id} (clinic: {clinic_id})",
        exc_info=exc,
        extra={"clinic_id": caja.get("clinica", "")},
    )
    return JSONResponse(
        status_code=500,
        content={"message": "Internal Server Error"},
    )

@app.get("/")
@limiter.limit("5/minute")
async def root(request: Request):
    return {
        "service": "Scheduling Service",
        "status": "Healthy",
        "version": os.getenv("APP_VERSION", "1.0.0")
    }

# Router inclusion — health must be first (no rate limiter, no auth)
from routers import oauth, appointments, waitlist, dentist_schedule, contactos, health as health_router
app.include_router(health_router.router)
app.include_router(oauth.router, prefix="/clinic-scheduling-api/v1/oauth", tags=["OAuth"])
app.include_router(appointments.router, prefix="/clinic-scheduling-api/v1/appointments", tags=["Appointments"])
app.include_router(waitlist.router, prefix="/clinic-scheduling-api/v1/waitlist", tags=["Waitlist"])
app.include_router(dentist_schedule.router, prefix="/clinic-scheduling-api/v1", tags=["Dentist Schedule"])
# «A quién escribirle hoy» (#556).
app.include_router(contactos.router, prefix="/clinic-scheduling-api/v1/contactos", tags=["Contactos"])

# Observabilidad (issue #75): métricas RED en /metrics para Prometheus.
# En prod, PROMETHEUS_MULTIPROC_DIR (del supervisor) activa el modo multiproceso
# que agrega los workers de gunicorn (ver gunicorn_conf.py); en local/test cae a
# single-process. excluded_handlers evita contar scrapes y /health.
Instrumentator(excluded_handlers=["/metrics", "/health"]).instrument(app).expose(
    app, endpoint="/metrics", include_in_schema=False
)

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8002)
