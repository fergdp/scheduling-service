"""
#631 (épica #625): quién creó cada turno, la clínica de quien pide en cada línea de log y el nivel real
en el label `level` de Loki.

Los tests de logs usan la app de verdad (`main.app`, con su middleware y su manejador de errores) y
los guards de verdad (`get_current_user` sin override), y leen lo que escribe el handler real de la
consola (`main._stream_handler`, con su filtro y su formatter). La base de dental-clinic se simula como
en `test_cuenta_activa.py`.
"""
import io
import json
import logging
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import jwt
import pytest
from fastapi import Depends
from fastapi.testclient import TestClient

import clinica_en_el_log
import dependencies
import main
from dependencies import get_clinic_id, get_current_user
from models import AppointmentAuditLog

from conftest import TestingSessionLocal

HABILITADA = b"\x01"
HASH = "$2a$10$" + "h" * 53
RUTA = "/prueba-631"


# --- Quién creó el turno ------------------------------------------------------------------------

def _slot(dias=2, hora=10):
    inicio = (datetime.now() + timedelta(days=dias)).replace(hour=hora, minute=0, second=0, microsecond=0)
    return inicio.isoformat(), (inicio + timedelta(minutes=30)).isoformat()


def _auditoria(apt_id):
    db = TestingSessionLocal()
    try:
        return [
            (a.changed_by_user_id, a.previous_status, a.new_status, a.change_reason)
            for a in db.query(AppointmentAuditLog)
                       .filter(AppointmentAuditLog.appointment_id == apt_id)
                       .order_by(AppointmentAuditLog.log_id).all()
        ]
    finally:
        db.close()


def _crear(c, **cambios):
    inicio, fin = _slot()
    cuerpo = {"dentist_user_id": 1, "patient_user_id": 5, "start_time_utc": inicio, "end_time_utc": fin}
    cuerpo.update(cambios)
    return c.post("/clinic-scheduling-api/v1/appointments/", json=cuerpo)


def test_crear_un_turno_deja_una_fila_con_su_autor(client):
    """El usuario 1 (mostrador) agenda para el odontólogo 3: el autor es quien lo cargó."""
    res = _crear(client, dentist_user_id=3)
    assert res.status_code == 200, res.json()
    assert _auditoria(res.json()["appointment_id"]) == [(1, None, "SCHEDULED", "Turno creado")]


def test_el_autor_es_quien_lo_crea_no_el_odontologo(other_dentist_client):
    """Lo crea el odontólogo 99 en su propia agenda: el autor es él, no el usuario 1 de las fixtures."""
    res = _crear(other_dentist_client, dentist_user_id=99)
    assert res.status_code == 200, res.json()
    assert [fila[0] for fila in _auditoria(res.json()["appointment_id"])] == [99]


def test_un_alta_rechazada_no_deja_auditoria(client):
    """El 409 por solapamiento deshace la transacción entera: ni turno ni fila de auditoría."""
    assert _crear(client).status_code == 200
    assert _crear(client).status_code == 409
    db = TestingSessionLocal()
    try:
        assert db.query(AppointmentAuditLog).count() == 1
    finally:
        db.close()


# --- La clínica en el log -----------------------------------------------------------------------

@pytest.fixture
def lineas():
    """Lo que escribe la consola de verdad durante el test, ya parseado."""
    salida = io.StringIO()
    anterior = main._stream_handler.setStream(salida)
    leidas = []

    def leer():
        leidas[:] = [json.loads(l) for l in salida.getvalue().splitlines() if l.startswith("{")]
        return leidas

    try:
        yield leer
    finally:
        main._stream_handler.setStream(anterior)


@pytest.fixture
def app_real():
    """`main.app` sin overrides de sesión y con tres rutas de prueba, que se sacan al terminar."""
    log = logging.getLogger("prueba631")

    def con_clinica(clinic_id: int = Depends(get_clinic_id)):
        log.info("adentro con clinica")
        return {"clinic_id": clinic_id}

    def con_token(payload=Depends(get_current_user)):
        log.info("adentro con token")
        return {"hay_sesion": payload is not None}

    def falla(payload=Depends(get_current_user)):
        raise RuntimeError("falla de prueba 631")

    rutas_antes = list(main.app.router.routes)
    main.app.add_api_route(f"{RUTA}/con-clinica", con_clinica)
    main.app.add_api_route(f"{RUTA}/con-token", con_token)
    main.app.add_api_route(f"{RUTA}/falla", falla)
    overrides = main.app.dependency_overrides.copy()
    main.app.dependency_overrides.clear()
    dependencies._user_clinic_cache.clear()
    try:
        with TestClient(main.app, raise_server_exceptions=False) as c:
            yield c
    finally:
        main.app.router.routes[:] = rutas_antes
        main.app.dependency_overrides.update(overrides)
        dependencies._user_clinic_cache.clear()


def _token(user_id=7, clinic_id=1, roles=("ROLE_RECEPTIONIST",)):
    return jwt.encode(
        {"user_id": user_id, "clinic_id": clinic_id, "roles": list(roles),
         "exp": datetime.now(timezone.utc) + timedelta(hours=1),
         "pwd": dependencies.huella_de_contrasena(HASH)},
        dependencies.SECRET_KEY_BYTES, algorithm=dependencies.ALGORITHM,
    )


def _pedir(c, ruta, token=None, clinica_de_la_base=1):
    sesion = MagicMock()
    sesion.execute.return_value.first.return_value = (clinica_de_la_base, HABILITADA, None, HASH)
    with patch.object(dependencies, "ClinicSessionLocal", return_value=sesion):
        return c.get(f"{RUTA}/{ruta}", cookies={"token": token} if token else None)


def _la(leidas, mensaje):
    encontradas = [l for l in leidas if mensaje in l.get("message", "")]
    assert len(encontradas) == 1, (mensaje, [l.get("message") for l in leidas])
    return encontradas[0]


def test_con_sesion_la_linea_lleva_la_clinica_contrastada(app_real, lineas):
    assert _pedir(app_real, "con-clinica", _token()).status_code == 200
    assert _la(lineas(), "adentro con clinica")["clinic_id"] == "1"


def test_el_admin_va_como_none(app_real, lineas):
    assert _pedir(app_real, "con-clinica", _token(roles=("ROLE_ADMIN",))).status_code == 200
    assert _la(lineas(), "adentro con clinica")["clinic_id"] == "none"


def test_sin_sesion_va_vacia(app_real, lineas):
    assert _pedir(app_real, "con-token").json() == {"hay_sesion": False}
    assert _la(lineas(), "adentro con token")["clinic_id"] == ""


def test_una_clinica_que_no_es_la_de_la_base_no_se_anota(app_real, lineas):
    """El token dice 2 y la base 1: `get_clinic_id` lo corta; acá no se anota ninguna de las dos."""
    assert _pedir(app_real, "con-token", _token(clinic_id=2), clinica_de_la_base=1).json() == {"hay_sesion": True}
    assert _la(lineas(), "adentro con token")["clinic_id"] == ""


def test_cada_pedido_tiene_su_propia_caja(app_real, lineas):
    """
    Un pedido sin sesión después de uno con clínica sale vacío, y una línea fuera de un pedido también.
    (No prueba el `cerrar_pedido` del middleware: cada pedido es su propia task y no lo necesita; está
    por si eso cambia.)
    """
    assert _pedir(app_real, "con-clinica", _token()).status_code == 200
    assert _pedir(app_real, "con-token").json() == {"hay_sesion": False}
    logging.getLogger("prueba631").info("afuera de un pedido")
    leidas = lineas()
    assert _la(leidas, "adentro con clinica")["clinic_id"] == "1"
    assert _la(leidas, "adentro con token")["clinic_id"] == ""
    assert _la(leidas, "afuera de un pedido")["clinic_id"] == ""


def test_un_error_sin_manejar_sale_con_la_clinica_y_su_nivel(app_real, lineas):
    """El manejador de errores corre afuera del contexto del pedido: la toma de `request.state`."""
    assert _pedir(app_real, "falla", _token()).status_code == 500
    error = _la(lineas(), "Unhandled exception")
    assert error["clinic_id"] == "1"
    assert error["level"] == "ERROR"


def test_la_linea_de_entrada_no_tiene_clinica(app_real, lineas):
    """«Incoming request» sale antes de contrastar la sesión: va sin clínica (la del token, sólo en el texto)."""
    assert _pedir(app_real, "con-clinica", _token()).status_code == 200
    assert _la(lineas(), "Incoming request: GET /prueba-631/con-clinica")["clinic_id"] == ""


@pytest.mark.parametrize("admin,token,base,esperado", [
    (False, 4, 4, "4"),
    (True, 4, 4, "none"),
    (False, None, None, "none"),   # sin clínica en ningún lado: como en los Java
    (False, 2, 1, ""),             # no coinciden: no se anota ninguna
    (True, 2, 1, ""),              # tampoco para el ADMIN (en los Java ni se autentica)
    (False, None, 1, ""),
    (False, "x", 1, ""),
    (False, "4", 4, "4"),          # el JWT puede traerla como texto
    (False, 4, "x", ""),
    (True, None, None, "none"),
])
def test_el_criterio_es_el_de_los_java(admin, token, base, esperado):
    assert clinica_en_el_log.valor_para_el_log(admin, token, base) == esperado


def test_un_clinic_id_explicito_en_extra_se_respeta():
    registro = logging.LogRecord("x", logging.ERROR, __file__, 1, "m", None, None)
    registro.clinic_id = "9"
    clinica_en_el_log.ClinicaEnElLog().filter(registro)
    assert registro.clinic_id == "9"


# --- El nivel real en el label de Loki ----------------------------------------------------------

@pytest.mark.parametrize("nivel,esperado", [(logging.INFO, "INFO"), (logging.WARNING, "WARN"),
                                           (logging.ERROR, "ERROR"), (logging.CRITICAL, "ERROR")])
def test_el_label_level_de_loki_es_el_de_la_linea(nivel, esperado):
    handler = main.handler_de_loki("http://127.0.0.1:1")
    registro = logging.LogRecord("x", nivel, __file__, 1, "m", None, None)
    etiquetas = handler.emitter.build_tags(registro)
    assert etiquetas["level"] == esperado
    assert etiquetas["service"] == "scheduling-service"
