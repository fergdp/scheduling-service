"""
La clínica de quien pide, en cada línea de log (#631, épica #625). Mismo criterio que el #630 en los
tres Java: el campo JSON `clinic_id` lleva el número de la clínica de la sesión **ya contrastada con
la base**, `none` para el ADMIN y vacío sin sesión. Es un campo del JSON, nunca un label de Loki.

Por qué una caja y no el valor en el `ContextVar`: las dependencias y los endpoints de este servicio
son `def` (#306) y FastAPI los corre en su pool de hilos con una COPIA del contexto. Un `set()` hecho
ahí adentro no lo ve nadie más: ni el endpoint (otra copia) ni el middleware. Por eso el middleware abre
una caja (un dict) por pedido y la deja en el `ContextVar`; todas las copias apuntan a la misma caja, y
`anotar()` la llena desde cualquier hilo. Sin caja (fuera de un pedido) el campo sale vacío.
"""
import logging
from contextvars import ContextVar
from typing import Optional

SIN_CLINICA = "none"

_caja_del_pedido: ContextVar[Optional[dict]] = ContextVar("clinica_del_log", default=None)


def abrir_pedido():
    """Una caja nueva para este pedido. Devuelve el token para `cerrar_pedido` y la caja."""
    caja = {"clinica": ""}
    return _caja_del_pedido.set(caja), caja


def cerrar_pedido(token) -> None:
    _caja_del_pedido.reset(token)


def anotar(valor: str) -> None:
    """La clínica de este pedido. Fuera de un pedido no hace nada."""
    caja = _caja_del_pedido.get()
    if caja is not None:
        caja["clinica"] = valor


def clinica_actual() -> str:
    caja = _caja_del_pedido.get()
    return caja["clinica"] if caja is not None else ""


def _como_numero(valor):
    try:
        return None if valor is None else int(valor)
    except (TypeError, ValueError):
        return _NO_ES_NUMERO


_NO_ES_NUMERO = object()


def valor_para_el_log(es_admin: bool, clinica_del_token, clinica_de_la_base) -> str:
    """
    El mismo orden que `ClinicaDelPedido` de los Java (#630): si la clínica del token no es la de la
    base, vacío (ese pedido no pasa `get_clinic_id`; en los Java ni se autentica); si coinciden, `none`
    para el ADMIN o para quien no tiene clínica, y si no el número.

    ⚠️ El ADMIN sale de los roles del TOKEN (la fila de `users` que lee este servicio no trae roles,
    #384): a quien le sacaron el rol se lo sigue viendo como ADMIN hasta que vence su token.
    """
    token, base = _como_numero(clinica_del_token), _como_numero(clinica_de_la_base)
    if token is _NO_ES_NUMERO or token != base:
        return ""
    if es_admin or base is None:
        return SIN_CLINICA
    return str(base)


class ClinicaEnElLog(logging.Filter):
    """Suma `clinic_id` a cada registro. Respeta uno que ya venga en `extra`."""

    def filter(self, record: logging.LogRecord) -> bool:
        if not isinstance(getattr(record, "clinic_id", None), str):
            record.clinic_id = clinica_actual()
        return True


_NIVEL_COMO_EN_LOGBACK = {"WARNING": "WARN", "CRITICAL": "ERROR"}


def con_el_nivel_real(handler):
    """
    El label `level` de Loki con el nivel de cada línea (#631). Antes iba fijo en `info` y contar los
    errores de scheduling por `level` daba cero. Con los nombres de logback (`level=%level` en los
    Java), para que `{level="WARN"}` o `{level="ERROR"}` traigan a todos los servicios: `WARNING` va
    como `WARN` y `CRITICAL` como `ERROR`. El label `severity` de python-logging-loki sigue igual.
    """
    emisor = handler.emitter
    armar = emisor.build_tags

    def build_tags(record):
        tags = armar(record)
        tags["level"] = _NIVEL_COMO_EN_LOGBACK.get(record.levelname, record.levelname)
        return tags

    emisor.build_tags = build_tags
    return handler
