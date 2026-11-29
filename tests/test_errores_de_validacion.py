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
    # Un surrogate suelto: tampoco se puede volver a escribir.
    (TURNOS, b'{"dentist_user_id": "\\ud800"}', ["body", "dentist_user_id"]),
    # Acá lo que se rechaza es que faltan campos, pero `input` era el cuerpo entero.
    (TURNOS, b'{"reason": "\\ud800"}', ["body", "dentist_user_id"]),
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
