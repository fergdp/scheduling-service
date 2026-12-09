"""
Un cuerpo mal armado es un 422, nunca un 500 (#418).

El parser de JSON acepta `NaN`, `Infinity` y surrogates sueltos; Pydantic los rechaza, pero el
manejador de FastAPI devolvía el valor rechazado y no lo podía escribir en la respuesta.

⚠️ Se usa `client_sin_reraise`: con el cliente común el test ve la excepción y no el 500.
"""
import re

import pytest
from fastapi.routing import APIRoute

from conftest import _sembrar_csrf
from main import app

TURNOS = "/clinic-scheduling-api/v1/appointments/"
PROXIMOS = TURNOS + "upcoming-by-patient"


@pytest.fixture
def cliente(client_sin_reraise):
    _sembrar_csrf(client_sin_reraise)
    return client_sin_reraise


def _mandar(cliente, metodo, url, cuerpo, tipo="application/json"):
    # El cuerpo va crudo: `json=` de httpx no deja escribir NaN ni Infinity.
    return cliente.request(metodo, url, content=cuerpo, headers={"Content-Type": tipo})


def _errores(respuesta):
    assert respuesta.status_code == 422, respuesta.text
    errores = respuesta.json()["detail"]
    assert errores
    for error in errores:
        assert "input" not in error
        assert error["type"] and error["msg"] and error["loc"]
    return errores


@pytest.mark.parametrize("url, cuerpo, campo", [
    # Los cuatro de la tabla del issue.
    (PROXIMOS, b'{"patient_ids": [NaN]}', ["body", "patient_ids", 0]),
    (PROXIMOS, b'{"patient_ids": [Infinity]}', ["body", "patient_ids", 0]),
    (TURNOS, b'{"dentist_user_id": NaN}', ["body", "dentist_user_id"]),
    (TURNOS, b'{"end_time_utc": Infinity}', ["body", "end_time_utc"]),
    # Las otras formas de llegar a un número no finito.
    (PROXIMOS, b'{"patient_ids": [-Infinity]}', ["body", "patient_ids", 0]),
    (PROXIMOS, b'{"patient_ids": [1e400]}', ["body", "patient_ids", 0]),
    # Un surrogate suelto: tampoco se puede volver a escribir. Desde el #574 lo rechaza
    # `schemas.Entrada` antes que los campos, así que el error es del cuerpo entero.
    (TURNOS, b'{"dentist_user_id": "\\ud800"}', ["body"]),
    (TURNOS, b'{"reason": "\\ud800"}', ["body"]),
    # Como nombre de una clave: Pydantic no la pone en `loc`.
    (PROXIMOS, b'{"patient_ids": [], "\\ud800": 1}', ["body"]),
])
def test_un_valor_que_no_se_puede_devolver_es_422(cliente, url, cuerpo, campo):
    errores = _errores(_mandar(cliente, "POST", url, cuerpo))
    assert campo in [error["loc"] for error in errores]


def _rutas_con_cuerpo():
    return [
        (metodo, re.sub(r"\{\w+\}", "1", ruta.path))
        for ruta in app.routes
        if isinstance(ruta, APIRoute) and ruta.body_field
        for metodo in sorted(ruta.methods)
    ]


@pytest.mark.parametrize("metodo, url", _rutas_con_cuerpo())
def test_toda_ruta_con_cuerpo_responde_422_a_un_nan(cliente, metodo, url):
    _errores(_mandar(cliente, metodo, url, b"NaN"))


def test_un_cuerpo_que_no_es_json_ni_utf8_es_422(cliente):
    # Sin `application/json` el cuerpo llega como bytes, y devolverlo fallaba al decodificarlo.
    _errores(_mandar(cliente, "POST", TURNOS, b"\xff\xfe", tipo="text/plain"))


def test_el_422_comun_conserva_lo_que_leen_los_fronts(cliente):
    errores = _errores(_mandar(cliente, "POST", PROXIMOS, b'{"patient_ids": [0]}'))
    assert errores == [{
        "type": "greater_than",
        "loc": ["body", "patient_ids", 0],
        "msg": "Input should be greater than 0",
        "ctx": {"gt": 0},
    }]


# -------- #574: un surrogate suelto en un texto es 422, no un 500 al guardar ------------------

def _modelos_de_cuerpo():
    """El modelo de Pydantic de cada ruta con cuerpo (también si el cuerpo es una lista de ellos)."""
    from typing import get_args, get_origin
    from pydantic import BaseModel
    modelos = set()
    for ruta in app.routes:
        if not (isinstance(ruta, APIRoute) and ruta.body_field):
            continue
        tipo = ruta.body_field.field_info.annotation
        pendientes = [tipo]
        while pendientes:
            t = pendientes.pop()
            if isinstance(t, type) and issubclass(t, BaseModel):
                modelos.add((ruta.path, t))
            elif get_origin(t) is not None:
                pendientes.extend(get_args(t))
    return sorted(modelos, key=lambda par: (par[0], par[1].__name__))


def test_todo_cuerpo_hereda_de_entrada():
    """Si un modelo de pedido no hereda de `schemas.Entrada`, un surrogate en uno de sus textos
    llega a MySQL y es un 500. Este guard falla con cualquier cuerpo nuevo que se olvide."""
    from schemas import Entrada
    modelos = _modelos_de_cuerpo()
    assert modelos, "el guard no encontró ningún cuerpo: está mirando mal"
    sueltos = [f"{ruta}: {modelo.__name__}" for ruta, modelo in modelos if not issubclass(modelo, Entrada)]
    assert sueltos == []


@pytest.mark.parametrize("metodo, url", _rutas_con_cuerpo())
def test_toda_ruta_con_cuerpo_responde_422_a_un_surrogate(cliente, metodo, url):
    # En una clave que el modelo no conoce: Pydantic la ignoraría, pero tampoco se puede guardar
    # ni loguear. Así la prueba vale para toda ruta sin conocer sus campos.
    errores = _errores(_mandar(cliente, metodo, url, b'{"x": "hola \\ud800"}'))
    assert any("carácter inválido" in e["msg"] for e in errores), errores


@pytest.fixture
def turno_guardado(cliente):
    from datetime import datetime, timedelta, timezone
    from conftest import TestingSessionLocal
    from models import Appointment, AppointmentStatus
    db = TestingSessionLocal()
    try:
        inicio = datetime.now(timezone.utc) + timedelta(days=3)
        turno = Appointment(clinic_id=1, dentist_user_id=1, patient_user_id=2, start_time_utc=inicio,
                            end_time_utc=inicio + timedelta(minutes=30), status=AppointmentStatus.SCHEDULED)
        db.add(turno)
        db.commit()
        return turno.appointment_id
    finally:
        db.close()


def test_change_reason_con_un_surrogate_es_422_y_no_toca_el_turno(cliente, turno_guardado):
    """El caso del ticket: el motivo de un cambio de estado. Antes llegaba al INSERT del historial y
    el driver fallaba al codificarlo: 500."""
    r = _mandar(cliente, "PATCH", f"{TURNOS}{turno_guardado}/status",
                b'{"status": "CANCELLED", "change_reason": "se enferm\\ud800"}')
    errores = _errores(r)
    assert any("carácter inválido" in e["msg"] for e in errores)
    from conftest import TestingSessionLocal
    from models import Appointment, AppointmentStatus
    db = TestingSessionLocal()
    try:
        assert db.get(Appointment, turno_guardado).status == AppointmentStatus.SCHEDULED
    finally:
        db.close()


@pytest.mark.parametrize("profundidad", [10, 900])
def test_un_cuerpo_muy_anidado_es_422_y_no_500(cliente, turno_guardado, profundidad):
    """Unos 900 niveles de listas (2 KB) pasan el parser de JSON. Con un validador recursivo
    reventaba con RecursionError, que Pydantic no convierte: 500."""
    cuerpo = b'{"status": "CANCELLED", "x": ' + b"[" * profundidad + b'"\ud800"' + b"]" * profundidad + b"}"
    errores = _errores(_mandar(cliente, "PATCH", f"{TURNOS}{turno_guardado}/status", cuerpo))
    assert any("carácter inválido" in e["msg"] for e in errores), errores


def test_un_emoji_bien_formado_sigue_pasando():
    # Un par de surrogates bien armado en el JSON es un solo carácter (😀): no es lo que se rechaza.
    from schemas import AppointmentStatusUpdate
    import json
    datos = json.loads(r'{"status": "CANCELLED", "change_reason": "listo \ud83d\ude00"}')
    assert AppointmentStatusUpdate(**datos).change_reason == "listo 😀"
