"""
Reproduce el #571: altas de turno concurrentes que chocan en un deadlock de MySQL (1213).

No pasa por HTTP: corre la transacción del alta (`_guardar_turno_nuevo`, con o sin el reintento)
desde N hilos a la vez contra la base MySQL local (la del `.env`). Así se mide el choque de InnoDB
sin login, CSRF ni rate limit de por medio, y sin la consulta a la base de la clínica.

Uso (desde la raíz de scheduling-service, con el venv):
    python scripts/reproducir_571.py                      # clínicas y odontólogos distintos
    python scripts/reproducir_571.py --sin-reintento      # lo de antes del arreglo
    python scripts/reproducir_571.py --mismo-horario      # un odontólogo, el mismo horario:
                                                          # tiene que entrar uno solo y el resto 409

Sale con código 1 si alguna alta falló de un modo que no corresponde (500, o más de un turno en
el mismo horario). Los turnos de prueba (clínicas 990001..) se borran al terminar.

Medido el 2026-12-02 contra MySQL local:
- Sin reintento, clínicas distintas (10 hilos x 5 rondas): 35 de 50 fallaban con 1213 en el INSERT
  del turno. El `SELECT … FOR UPDATE` del solapamiento entra por `ix_appointments_clinic_id`; dos
  clínicas sin turnos en ese rango caen en el mismo hueco del índice, las dos lo bloquean y
  después cada INSERT espera el bloqueo de la otra.
- 3 intentos con espera fija: seguía fallando ~1 de cada 10 con 10 a 20 hilos.
- 6 intentos con espera exponencial al azar (lo que quedó): 0 de 300.
- `--mismo-horario`: un turno por ronda y el resto 409, con y sin reintento.

⚠️ Sólo contra la base LOCAL: escribe y borra filas.
"""
import argparse
import os
import sys
import threading
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dotenv import load_dotenv  # noqa: E402

load_dotenv()
url = os.getenv("DATABASE_URL", "")
if "localhost" not in url and "127.0.0.1" not in url:
    sys.exit(f"DATABASE_URL no es local, no corro: {url.split('@')[-1]}")

from fastapi import HTTPException  # noqa: E402
from sqlalchemy import text  # noqa: E402

from dependencies import SessionLocal, engine  # noqa: E402
from models import Appointment, AppointmentAuditLog  # noqa: E402
from routers import appointments as ap  # noqa: E402
from schemas import AppointmentCreate  # noqa: E402

BASE = 990001


def _alta(i: int, mismo: bool, sin_reintento: bool, inicio: datetime,
          res: dict, barrera: threading.Barrier) -> None:
    clinica = BASE if mismo else BASE + i
    odontologo = BASE if mismo else BASE + i
    datos = AppointmentCreate(
        dentist_user_id=odontologo, patient_user_id=BASE + i, patient_name="Prueba #571",
        start_time_utc=inicio, end_time_utc=inicio + timedelta(minutes=30),
    )
    start, end = ap._naive(datos.start_time_utc), ap._naive(datos.end_time_utc)
    db = SessionLocal()
    try:
        barrera.wait()
        transaccion = lambda: ap._guardar_turno_nuevo(db, datos, clinica, 1, ["ADMIN"], start, end)  # noqa: E731
        if sin_reintento:
            transaccion()
        else:
            ap._con_reintento_ante_deadlock(db, "prueba", transaccion)
        res["ok"] += 1
    except HTTPException as e:
        res[f"http {e.status_code}"] = res.get(f"http {e.status_code}", 0) + 1
        db.rollback()
    except Exception as e:  # noqa: BLE001
        res["errores"].append(f"{type(e).__name__}: {str(e)[:140]}")
        db.rollback()
    finally:
        db.close()


def _limpiar() -> None:
    db = SessionLocal()
    try:
        # La auditoría primero: desde el #631 cada alta deja su fila, con FK al turno.
        ids = db.query(Appointment.appointment_id).filter(Appointment.clinic_id >= BASE)
        db.query(AppointmentAuditLog).filter(AppointmentAuditLog.appointment_id.in_(ids)).delete(
            synchronize_session=False)
        db.query(Appointment).filter(Appointment.clinic_id >= BASE).delete(synchronize_session=False)
        db.commit()
    finally:
        db.close()


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--hilos", type=int, default=10)
    p.add_argument("--rondas", type=int, default=5)
    p.add_argument("--sin-reintento", action="store_true")
    p.add_argument("--mismo-horario", action="store_true")
    a = p.parse_args()

    res = {"ok": 0, "errores": []}
    malas_rondas = 0
    _limpiar()
    try:
        for r in range(a.rondas):
            # Cada ronda en otro día: en --mismo-horario entra uno por ronda.
            inicio = (datetime.now(timezone.utc) + timedelta(days=30 + r)).replace(
                hour=13, minute=0, second=0, microsecond=0)
            antes = res["ok"]
            barrera = threading.Barrier(a.hilos)
            hilos = [threading.Thread(target=_alta, args=(i, a.mismo_horario, a.sin_reintento,
                                                          inicio, res, barrera))
                     for i in range(a.hilos)]
            for h in hilos:
                h.start()
            for h in hilos:
                h.join()
            if a.mismo_horario and res["ok"] - antes != 1:
                malas_rondas += 1
    finally:
        _limpiar()

    errores = res.pop("errores")
    print(f"altas: {a.hilos * a.rondas}  {res}  errores: {len(errores)}"
          + (f"  rondas con != 1 turno: {malas_rondas}" if a.mismo_horario else ""))
    for e in errores[:8]:
        print("  ", e)
    if errores:
        with engine.connect() as c:
            estado = c.execute(text("SHOW ENGINE INNODB STATUS")).fetchone()[2]
        ini = estado.find("LATEST DETECTED DEADLOCK")
        if ini >= 0:
            fin = estado.find("TRANSACTIONS\n------------", ini)
            print(estado[ini:fin if fin > 0 else ini + 6000])
    return 1 if errores or malas_rondas else 0


if __name__ == "__main__":
    sys.exit(main())
