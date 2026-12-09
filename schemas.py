import re

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from datetime import datetime, time, timedelta, timezone
from typing import Annotated, Optional
from models import AppointmentStatus, FreedSlotReason, GcalSyncStatus, WaitlistStatus

# Forma mínima de un mail: algo, arroba, dominio con punto. No valida que exista.
_FORMA_DE_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _a_utc(v: datetime) -> datetime:
    """
    Lleva la fecha a UTC. Sin huso se asume que ya viene en UTC (los campos se llaman
    `*_time_utc`); con huso se CONVIERTE.

    ⚠️ Antes se le pegaba el huso UTC sin convertir, así que el instante que validaba el
    "tiene que ser futuro" no era el instante que después se guardaba. Con eso, un
    `2026-09-15T14:43-14:00` pasaba el validador (su instante real es futuro) y terminaba
    guardado diez horas en el pasado. Lo fija `tests/test_integridad_turnos.py`.
    """
    try:
        return v.astimezone(timezone.utc) if v.tzinfo is not None else v.replace(tzinfo=timezone.utc)
    except OverflowError:
        # «9999-12-31T23:59:59-14:00» no entra en un datetime al pasarlo a UTC. Sin esto saltaba
        # un OverflowError que Pydantic no convierte: 500 y un traceback en el log por pedido.
        raise ValueError("date is out of range")


_SURROGATE = re.compile(r"[\ud800-\udfff]")


def _hay_surrogate_suelto(valor) -> bool:
    """¿Algún texto del cuerpo (valor o nombre de clave, a cualquier profundidad) trae un
    surrogate suelto? El parser de JSON acepta `"\\ud800"`, pero no se puede codificar en UTF-8.

    Recorre con una pila y no con recursión: un JSON anidado unos 600 niveles (1 KB) pasa el
    parser, y la versión recursiva reventaba con RecursionError, que Pydantic no convierte (500)."""
    pendientes = [valor]
    while pendientes:
        v = pendientes.pop()
        if isinstance(v, str):
            if _SURROGATE.search(v):
                return True
        elif isinstance(v, dict):
            pendientes.extend(v.keys())
            pendientes.extend(v.values())
        elif isinstance(v, (list, tuple)):
            pendientes.extend(v)
    return False


class Entrada(BaseModel):
    """
    Base de TODO modelo que llega como cuerpo de un pedido (#574).

    Un surrogate suelto (`"\\ud800"`) pasa el parser de JSON y la validación de un `str`, pero
    MySQL (utf8mb4) no lo puede guardar: el driver falla al codificarlo (`UnicodeEncodeError`) y
    el pedido salía como 500, después de haber hecho lo que viniera antes del guardado. Acá se
    rechaza con 422 antes de entrar al endpoint, en todos los campos de texto a la vez (motivos,
    notas, nombres, teléfonos…), también en los que se agreguen después.

    Que todo cuerpo herede de acá lo fija `tests/test_errores_de_validacion.py`.
    """

    @model_validator(mode="before")
    @classmethod
    def _texto_que_se_puede_guardar(cls, datos):
        if _hay_surrogate_suelto(datos):
            raise ValueError("el texto tiene un carácter inválido")
        return datos


class OAuthUrlResponse(BaseModel):
    auth_url: str


class GoogleConfigBase(BaseModel):
    sync_enabled: bool = True
    default_timezone: str = "UTC"
    default_appointment_duration_minutes: int = Field(default=30, ge=15, le=480)


class GoogleConfigResponse(GoogleConfigBase):
    config_id: int
    dentist_user_id: int
    clinic_id: int
    google_email: Optional[str] = None
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class GoogleConfigUpdate(BaseModel):
    sync_enabled: Optional[bool] = None
    default_timezone: Optional[str] = None
    default_appointment_duration_minutes: Optional[int] = Field(default=None, ge=15, le=480)


class AppointmentBase(BaseModel):
    dentist_user_id: int
    start_time_utc: datetime
    end_time_utc: datetime
    patient_timezone: str = "UTC"
    reason: Optional[str] = None


class AppointmentCreate(Entrada):
    dentist_user_id: int = Field(gt=0)
    patient_user_id: int = Field(gt=0)
    # Los topes son los de las columnas. Sin ellos, un dato más largo —un teléfono con dos números y
    # una aclaración, que la ficha del paciente acepta— llegaba a MySQL y el alta daba 500 en vez
    # de un 422 que se pueda explicar (salió con «Darle el turno» desde la lista de espera, #298).
    patient_name: Optional[str] = Field(default=None, max_length=255)
    patient_email: Optional[str] = Field(default=None, max_length=255)
    patient_phone: Optional[str] = Field(default=None, max_length=50)
    patient_dni: Optional[str] = Field(default=None, max_length=50)
    patient_address: Optional[str] = Field(default=None, max_length=255)
    start_time_utc: datetime
    end_time_utc: Optional[datetime] = None  # si no se envía, usa la duración default del odontólogo
    patient_timezone: str = Field(default="UTC", max_length=50)
    reason: Optional[str] = None
    # Lista de espera (#298): el turno se le da a ese paciente de la lista, que sale de la lista
    # en el mismo commit. Opcional: sin esto el alta es la de siempre.
    waitlist_entry_id: Optional[int] = Field(default=None, gt=0)

    @field_validator("start_time_utc")
    @classmethod
    def start_must_be_future(cls, v: datetime) -> datetime:
        if _a_utc(v) <= datetime.now(timezone.utc):
            raise ValueError("start_time_utc must be in the future")
        return _a_utc(v)

    @field_validator("reason")
    @classmethod
    def reason_max_length(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and len(v) > 500:
            raise ValueError("reason must be 500 characters or fewer")
        return v

    @field_validator("patient_email")
    @classmethod
    def email_con_forma_de_email(cls, v: Optional[str]) -> Optional[str]:
        """
        El mail viaja como invitado a Google Calendar. Uno mal tipeado hace fallar el alta del
        evento ENTERO: el turno queda guardado pero sin evento en la agenda del odontólogo, y
        el único aviso es un badge de sincronización fallida. Mejor rechazarlo acá.

        Es una comprobación de forma, no de existencia: el validador estricto pediría la
        dependencia `email-validator`, que este servicio no tiene instalada.
        """
        if v is None or v == "":
            return None
        if not _FORMA_DE_EMAIL.match(v):
            raise ValueError("patient_email is not a valid email address")
        return v

    @field_validator("end_time_utc")
    @classmethod
    def normalize_end_time(cls, v: Optional[datetime]) -> Optional[datetime]:
        return _a_utc(v) if v is not None else None


class AppointmentUpdate(Entrada):
    """
    Editar fecha/hora, motivo y/o odontólogo de un turno activo.
    dentist_user_id: cambiar de profesional (sólo staff). El turno se saca del Google
    Calendar del odontólogo anterior y se crea en el del nuevo, si lo tiene conectado.
    """
    start_time_utc: Optional[datetime] = None
    end_time_utc: Optional[datetime] = None
    reason: Optional[str] = None
    dentist_user_id: Optional[int] = Field(default=None, gt=0)
    # Lista de espera (#298): «Adelantar su turno». El paciente del turno sale de la lista en el
    # mismo commit en que su turno se mueve al hueco.
    waitlist_entry_id: Optional[int] = Field(default=None, gt=0)

    @field_validator("start_time_utc")
    @classmethod
    def start_must_be_future(cls, v: Optional[datetime]) -> Optional[datetime]:
        if v is None:
            return None
        if _a_utc(v) <= datetime.now(timezone.utc):
            raise ValueError("start_time_utc must be in the future")
        return _a_utc(v)

    @field_validator("end_time_utc")
    @classmethod
    def normalize_end_time(cls, v: Optional[datetime]) -> Optional[datetime]:
        """El fin no tenia validador: un `+05:00` entraba crudo y corria el turno cinco horas."""
        return _a_utc(v) if v is not None else None

    @field_validator("reason")
    @classmethod
    def reason_max_length(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and len(v) > 500:
            raise ValueError("reason must be 500 characters or fewer")
        return v


class ContactoParaEscribir(BaseModel):
    """
    A quién va el WhatsApp de un turno o de la lista de espera (#417): al paciente o al adulto que
    lo tiene a cargo, con la regla de `contacto.py`. `es_tutor` dice si quien lee el mensaje no es
    el paciente (entonces hay que nombrarlo). `telefono` puede faltar.
    """
    es_tutor: bool
    nombre: Optional[str] = None
    telefono: Optional[str] = None


class AppointmentResponse(BaseModel):
    appointment_id: int
    clinic_id: int
    dentist_user_id: int
    # El nombre del odontólogo, de `users` (#508): el paciente no puede leer la lista del personal,
    # y sin esto veía «Od. #4032». Lo arman las rutas que devuelven el turno; en `None` si no lo
    # encontraron.
    dentist_name: Optional[str] = None
    patient_user_id: int
    patient_name: Optional[str] = None
    # Teléfono para llamar o recordar por WhatsApp desde la ficha del turno. Las rutas de
    # lectura lo reemplazan por el vigente en `users` cuando lo tienen (#313); esto es sólo
    # el guardado al crear el turno, que queda como respaldo si el paciente no tiene uno hoy.
    patient_phone: Optional[str] = None
    # A quién va el WhatsApp (#417). Lo arman las rutas que devuelven el turno; en `None` sólo si
    # una ruta no lo pidió.
    contacto: Optional[ContactoParaEscribir] = None
    start_time_utc: datetime
    end_time_utc: datetime
    patient_timezone: str
    status: AppointmentStatus
    google_event_id: Optional[str] = None
    gcal_sync_status: GcalSyncStatus = GcalSyncStatus.NOT_CONFIGURED
    reason: Optional[str] = None
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class AppointmentStatusUpdate(Entrada):
    """
    Cambio de estado. El staff (ADMIN, RECEPTIONIST, odontólogo asignado) puede pasar a
    cualquier estado distinto del actual; el paciente sólo puede cancelar un turno
    programado o confirmado. Las reglas viven en el endpoint.
    """
    status: AppointmentStatus
    change_reason: Optional[str] = None


class AppointmentListResponse(BaseModel):
    appointments: list[AppointmentResponse]
    total: int


# ---------------------------------------------------------------------------
# Próximos turnos de varios pacientes (#355)
# ---------------------------------------------------------------------------

# Cuántos pacientes se pueden preguntar de una vez. La pantalla que tenga más los pide en tandas.
PROXIMOS_MAXIMO_DE_PACIENTES = 200

# Lo más grande que entra en una columna BIGINT. Un id más grande no existe, y sin este tope el
# número llega hasta la base (en SQLite, la de los tests, eso es un 500).
_ID_MAXIMO = 2**63 - 1

# Un id de paciente tal como viaja en este pedido: un entero de verdad. `strict` deja afuera a
# `true` (que si no se toma por el paciente 1), a "5" y a 5.0: quien arma el pedido tiene los ids
# como números, y cualquier otra cosa es un pedido mal armado.
IdDePaciente = Annotated[int, Field(strict=True, gt=0, le=_ID_MAXIMO)]


class UpcomingByPatientRequest(Entrada):
    """
    De qué pacientes se quiere saber si ya tienen turno. Los repetidos cuentan una sola vez; una
    lista vacía es válida y devuelve una respuesta vacía.

    ⚠️ Rechaza las claves que no conoce, a diferencia del resto de este servicio. Con esta respuesta
    una pantalla decide a quién NO llamar: un filtro mal escrito (o uno que todavía no existe)
    ignorado en silencio devolvería todo, y la pantalla lo tomaría por filtrado.
    """
    model_config = ConfigDict(extra="forbid")

    patient_ids: list[IdDePaciente] = Field(..., max_length=PROXIMOS_MAXIMO_DE_PACIENTES)


class UpcomingAppointment(BaseModel):
    """
    Lo mínimo de un turno para decir «ya tiene turno, tal día, con tal profesional». A propósito no
    trae el motivo ni las observaciones: esta respuesta la ve también quien no es el odontólogo del
    turno.
    """
    appointment_id: int
    dentist_user_id: int
    # UTC, sin huso, como en el resto del servicio. Puede estar en el pasado: el turno en curso cuenta.
    start_time_utc: datetime

    model_config = ConfigDict(from_attributes=True)


class PatientUpcomingAppointments(BaseModel):
    patient_user_id: int
    # El próximo turno del paciente con cada odontólogo, del más cercano al más lejano. Vacía si no
    # tiene ninguno. No es «todos sus turnos»: con un mismo odontólogo viene sólo el primero.
    next_by_dentist: list[UpcomingAppointment]


class UpcomingByPatientResponse(BaseModel):
    """
    Un objeto y no una lista suelta, para poder sumarle datos sin romper a quien ya la usa.
    Trae una entrada por cada paciente pedido, en el orden en que se pidieron.
    """
    patients: list[PatientUpcomingAppointments]


# ---------------------------------------------------------------------------
# Lista de espera (#298)
# ---------------------------------------------------------------------------

_NOTA_MAXIMA = 300


# «Desde cuándo le sirve»: nada anterior al 2000 ni más allá de dos años. Sin cota entraban el
# año 1 y el 9999, que no son una fecha que alguien quiera cargar sino un error o una prueba.
_DESDE_MINIMO = datetime(2000, 1, 1, tzinfo=timezone.utc)
_DESDE_MAXIMO = timedelta(days=2 * 366)


def _desde_razonable(v: datetime) -> datetime:
    v = _a_utc(v)
    if v < _DESDE_MINIMO or v > datetime.now(timezone.utc) + _DESDE_MAXIMO:
        raise ValueError("available_from_utc is out of range")
    return v


def _normalizar_nota(v: Optional[str]) -> Optional[str]:
    """Una nota en blanco no es una nota: se guarda NULL, no una cadena de espacios."""
    if v is None:
        return None
    v = v.strip()
    return v or None


class WaitlistEntryCreate(Entrada):
    patient_user_id: int = Field(gt=0)
    patient_name: Optional[str] = Field(default=None, max_length=255)
    patient_phone: Optional[str] = Field(default=None, max_length=50)
    # None = cualquier odontólogo.
    dentist_user_id: Optional[int] = Field(default=None, gt=0)
    # Desde cuándo le sirve: el comienzo del día elegido, en el huso de quien anota.
    available_from_utc: datetime
    note: Optional[str] = Field(default=None, max_length=_NOTA_MAXIMA)

    @field_validator("available_from_utc")
    @classmethod
    def a_utc(cls, v: datetime) -> datetime:
        return _desde_razonable(v)

    @field_validator("note")
    @classmethod
    def nota(cls, v: Optional[str]) -> Optional[str]:
        return _normalizar_nota(v)


class WaitlistEntryUpdate(Entrada):
    """
    Editar una entrada. Sólo se tocan los campos que vienen en el pedido: para pasar a
    «cualquier odontólogo» se manda `dentist_user_id: null` explícito, y para borrar la nota,
    `note: null`. Un campo que no viene queda como estaba.
    """
    dentist_user_id: Optional[int] = Field(default=None, gt=0)
    available_from_utc: Optional[datetime] = None
    note: Optional[str] = Field(default=None, max_length=_NOTA_MAXIMA)

    @field_validator("available_from_utc")
    @classmethod
    def a_utc(cls, v: Optional[datetime]) -> Optional[datetime]:
        return _desde_razonable(v) if v is not None else None

    @field_validator("note")
    @classmethod
    def nota(cls, v: Optional[str]) -> Optional[str]:
        return _normalizar_nota(v)

    @model_validator(mode="after")
    def desde_no_nulo(self):
        # `available_from_utc` es obligatorio en la tabla: mandarlo en null explícito no puede
        # significar «sin fecha».
        if "available_from_utc" in self.model_fields_set and self.available_from_utc is None:
            raise ValueError("available_from_utc cannot be null")
        return self


class AppointmentBrief(BaseModel):
    """El turno que ya tiene un paciente de la lista: el que se le puede adelantar."""
    appointment_id: int
    dentist_user_id: int
    start_time_utc: datetime
    end_time_utc: datetime

    model_config = ConfigDict(from_attributes=True)


class WaitlistEntryResponse(BaseModel):
    entry_id: int
    patient_user_id: int
    patient_name: Optional[str] = None
    # Teléfono para Llamar o el recordatorio por WhatsApp. Las rutas de lectura lo reemplazan por
    # el vigente en `users` cuando lo tienen (#314, mismo mecanismo que AppointmentResponse en
    # #313); esto es sólo el guardado al anotar, que queda como respaldo si no hay uno hoy.
    patient_phone: Optional[str] = None
    # A quién va el WhatsApp del hueco liberado (#417), igual que en `AppointmentResponse`.
    contacto: Optional[ContactoParaEscribir] = None
    dentist_user_id: Optional[int] = None
    available_from_utc: datetime
    note: Optional[str] = None
    status: WaitlistStatus
    appointment_id: Optional[int] = None
    created_at: datetime
    # En la lista: su próximo turno activo (con ese odontólogo, o con cualquiera si espera a
    # cualquiera). Como candidato de un hueco: ese mismo turno, que por regla es POSTERIOR al
    # hueco, o sea el que se adelanta. None si no tiene.
    next_appointment: Optional[AppointmentBrief] = None


class WaitlistListResponse(BaseModel):
    entries: list[WaitlistEntryResponse]
    total: int


class FreedSlotResponse(BaseModel):
    slot_id: int
    dentist_user_id: int
    start_time_utc: datetime
    end_time_utc: datetime
    reason: FreedSlotReason
    created_at: datetime
    # Si quien pide lo puede descartar. Un odontólogo no descarta un aviso que también tiene
    # candidatos de la recepción (se lo cerraría a ella): el front esconde el botón.
    can_dismiss: bool = True
    candidates: list[WaitlistEntryResponse]


class FreedSlotListResponse(BaseModel):
    slots: list[FreedSlotResponse]
    # Cuántos esperan (lo que ve quien pide), para el contador del botón: así la pantalla hace
    # UN pedido por recarga y no dos.
    waiting_count: int


# ---------------------------------------------------------------------------
# Horario de atención y bloqueos de agenda (#296)
# ---------------------------------------------------------------------------

class ScheduleSlotIn(BaseModel):
    weekday: int = Field(ge=0, le=6)
    start_time: time
    end_time: time

    @model_validator(mode="after")
    def rango_valido(self):
        if self.end_time <= self.start_time:
            raise ValueError("end_time must be after start_time")
        return self


class ScheduleSlotResponse(BaseModel):
    slot_id: int
    weekday: int
    start_time: time
    end_time: time

    model_config = ConfigDict(from_attributes=True)


class ScheduleReplaceRequest(Entrada):
    """Reemplaza el horario semanal completo del odontólogo de una vez — no altas/bajas
    sueltas: la UI natural es «esto es mi semana», no editar fila por fila."""
    slots: list[ScheduleSlotIn]

    @model_validator(mode="after")
    def sin_superposicion(self):
        por_dia: dict[int, list] = {}
        for franja in self.slots:
            por_dia.setdefault(franja.weekday, []).append(franja)
        for dia, franjas in por_dia.items():
            ordenadas = sorted(franjas, key=lambda f: f.start_time)
            for anterior, actual in zip(ordenadas, ordenadas[1:]):
                if actual.start_time < anterior.end_time:
                    raise ValueError(f"overlapping ranges on weekday {dia}")
        return self


class ScheduleResponse(BaseModel):
    slots: list[ScheduleSlotResponse]


class ScheduleBlockCreate(Entrada):
    start_time_utc: datetime
    end_time_utc: datetime
    reason: str = Field(min_length=1, max_length=500)

    @field_validator("start_time_utc")
    @classmethod
    def inicio_razonable(cls, v: datetime) -> datetime:
        # Misma cota que `available_from_utc` de la lista de espera: sin esto entraban fechas
        # como el año 1 o el 9999, que no son un bloqueo real sino un error de tipeo o de test.
        return _desde_razonable(v)

    @field_validator("end_time_utc")
    @classmethod
    def a_utc(cls, v: datetime) -> datetime:
        return _a_utc(v)

    @field_validator("reason")
    @classmethod
    def reason_no_vacio(cls, v: str) -> str:
        # A diferencia de la nota de la lista de espera (opcional, ver _normalizar_nota), acá
        # el motivo es obligatorio: "   " pasa min_length=1 pero no dice nada de por qué está
        # bloqueada la franja.
        v = v.strip()
        if not v:
            raise ValueError("reason cannot be blank")
        return v

    @model_validator(mode="after")
    def rango_valido(self):
        if self.end_time_utc <= self.start_time_utc:
            raise ValueError("end_time_utc must be after start_time_utc")
        return self


class ScheduleBlockResponse(BaseModel):
    block_id: int
    dentist_user_id: int
    start_time_utc: datetime
    end_time_utc: datetime
    reason: str
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class ScheduleBlockListResponse(BaseModel):
    blocks: list[ScheduleBlockResponse]
