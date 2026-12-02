"""
#571: el alta de turno ante un deadlock de MySQL (1213).

SQLite no se traba, así que acá se simula el 1213 y se mira el reintento por la API. El choque
real se mide contra MySQL con `scripts/reproducir_571.py`.
"""
from datetime import datetime, timedelta

import pytest
from sqlalchemy.exc import OperationalError

from conftest import TestingSessionLocal
from models import Appointment
from routers import appointments as ap

URL = "/clinic-scheduling-api/v1/appointments/"


class _ErrorMySQL(Exception):
    pass


def _operational(codigo: int) -> OperationalError:
    return OperationalError("INSERT INTO appointments ...", {}, _ErrorMySQL(codigo, "mensaje"))


def _cuerpo():
    inicio = datetime.now() + timedelta(days=2)
    return {
        "dentist_user_id": 1, "patient_user_id": 5, "patient_name": "Prueba",
        "start_time_utc": inicio.isoformat(), "end_time_utc": (inicio + timedelta(minutes=30)).isoformat(),
    }


@pytest.fixture(autouse=True)
def sin_espera(monkeypatch):
    monkeypatch.setattr(ap.time, "sleep", lambda s: None)


def _falla_las_primeras(monkeypatch, veces: int, codigo: int = 1213):
    """Los primeros `veces` intentos dejan un turno a medio escribir y fallan como un 1213."""
    real = ap._guardar_turno_nuevo
    llamadas = {"n": 0}

    def una_vez(db, apt_data, clinic_id, *args):
        llamadas["n"] += 1
        if llamadas["n"] <= veces:
            db.add(Appointment(
                clinic_id=clinic_id, dentist_user_id=apt_data.dentist_user_id,
                patient_user_id=apt_data.patient_user_id,
                start_time_utc=ap._naive(apt_data.start_time_utc),
                end_time_utc=ap._naive(apt_data.end_time_utc),
            ))
            db.flush()
            raise _operational(codigo)
        return real(db, apt_data, clinic_id, *args)

    monkeypatch.setattr(ap, "_guardar_turno_nuevo", una_vez)
    return llamadas


def _turnos() -> int:
    db = TestingSessionLocal()
    try:
        return db.query(Appointment).count()
    finally:
        db.close()


def test_un_deadlock_se_reintenta_y_queda_un_solo_turno(client, monkeypatch):
    llamadas = _falla_las_primeras(monkeypatch, 2)

    res = client.post(URL, json=_cuerpo())

    assert res.status_code == 200, res.text
    assert llamadas["n"] == 3
    assert _turnos() == 1


def test_seis_deadlocks_seguidos_son_503(client, monkeypatch):
    """No es un error del sistema sino mucho movimiento: 503 con Retry-After, no 500."""
    llamadas = _falla_las_primeras(monkeypatch, ap._INTENTOS_ANTE_DEADLOCK)

    res = client.post(URL, json=_cuerpo())

    assert res.status_code == 503, res.text
    assert res.headers["Retry-After"] == "2"
    assert "Probá guardar el turno de nuevo" in res.json()["detail"]
    assert llamadas["n"] == ap._INTENTOS_ANTE_DEADLOCK
    assert _turnos() == 0


def test_otro_error_de_mysql_no_se_reintenta(client, monkeypatch):
    llamadas = _falla_las_primeras(monkeypatch, 1, codigo=2013)  # «Lost connection»

    with pytest.raises(OperationalError):
        client.post(URL, json=_cuerpo())

    assert llamadas["n"] == 1


def test_un_409_no_se_reintenta(client, monkeypatch):
    """El solapamiento (409) es una respuesta, no un choque: sale en el primer intento."""
    llamadas = {"n": 0}
    real = ap._guardar_turno_nuevo

    def contar(*args):
        llamadas["n"] += 1
        return real(*args)

    monkeypatch.setattr(ap, "_guardar_turno_nuevo", contar)
    cuerpo = _cuerpo()
    assert client.post(URL, json=cuerpo).status_code == 200
    assert client.post(URL, json=cuerpo).status_code == 409
    assert llamadas["n"] == 2


def test_es_deadlock():
    assert ap.es_deadlock(_operational(1213))
    assert not ap.es_deadlock(_operational(1205))  # lock wait timeout: no es un deadlock
    assert not ap.es_deadlock(ValueError("x"))
