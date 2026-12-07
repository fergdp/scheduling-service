"""
La huella de la contraseña en el JWT (#330).

La emite dental-clinic (#328) en el claim `pwd` y acá sólo se compara contra el `password_hash`
que está HOY en `users`. Si las dos fórmulas se separan, NINGÚN token vale en este servicio. Por
eso el vector común: la misma clave, el mismo hash y la misma huella esperada están repetidos en
los ocho servicios (dental-clinic, clinical-history, onboarding y los cinco FastAPI). Si uno
cambia, cambian todos.
"""
import base64
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import jwt
import pytest

import dependencies

# --- Vector común del #330: no cambiar sin cambiarlo en los ocho servicios. ---
CLAVE = base64.b64decode("AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8=")
HASH = "$2a$10$N9qo8uLOickgx2ZMRZoMyeIjZAgcfl7p92ldGxad68LJZdL17lhWy"
HUELLA = "q2z2ovU4OokLq9kDAWh6A0"

HASH_VIEJO = "$2a$10$" + "a" * 53
HASH_NUEVO = "$2a$10$" + "b" * 53
HABILITADA = b"\x01"

# La base de `users`: en health-insurance es la misma del servicio; en los otros, la de dental-clinic.
SESION_DE_USERS = "ClinicSessionLocal" if hasattr(dependencies, "ClinicSessionLocal") else "SessionLocal"
# El guard del que cuelgan los endpoints con sesión (health-insurance no tiene `get_user_id`).
GUARD = getattr(dependencies, "get_user_id", None) or dependencies.require_clinic_staff


@pytest.fixture(autouse=True)
def cache_vacio():
    dependencies._user_clinic_cache.clear()
    yield
    dependencies._user_clinic_cache.clear()


def test_vector_comun_la_misma_huella_que_calcula_dental_clinic():
    assert dependencies.huella_de_contrasena(HASH, clave=CLAVE) == HUELLA


def test_el_claim_se_llama_como_en_dental_clinic():
    assert dependencies.CLAIM_HUELLA_CONTRASENA == "pwd"


def test_sin_clave_usa_la_del_jwt():
    assert dependencies.huella_de_contrasena(HASH) == dependencies.huella_de_contrasena(
        HASH, clave=dependencies.SECRET_KEY_BYTES)


# --- La comparación ----------------------------------------------------------------------------

def _huella(h):
    return dependencies.huella_de_contrasena(h)


def test_con_la_huella_del_hash_vigente_vale():
    assert dependencies.contrasena_vigente({"pwd": _huella(HASH_VIEJO)}, HASH_VIEJO) is True


def test_si_la_contrasena_cambio_no_vale():
    assert dependencies.contrasena_vigente({"pwd": _huella(HASH_VIEJO)}, HASH_NUEVO) is False


def test_un_token_sin_huella_no_vale():
    """#329: hoy sólo lo arma quien firma con la clave compartida por fuera de dental-clinic."""
    assert dependencies.contrasena_vigente({}, HASH_VIEJO) is False


@pytest.mark.parametrize("huella", [123, None, ["x"], {"a": 1}])
def test_una_huella_que_no_es_texto_no_vale_y_no_tira(huella):
    assert dependencies.contrasena_vigente({"pwd": huella}, HASH_VIEJO) is False


def test_un_usuario_sin_hash_no_entra():
    assert dependencies.contrasena_vigente({"pwd": _huella(HASH_VIEJO)}, None) is False


def test_el_hash_puede_venir_como_bytes():
    """Si la columna llegara con cotejamiento binario, pymysql la da como bytes."""
    assert dependencies.contrasena_vigente(
        {"pwd": _huella(HASH_VIEJO)}, HASH_VIEJO.encode("utf-8")) is True


def test_compara_en_tiempo_constante():
    with patch.object(dependencies.hmac, "compare_digest", wraps=dependencies.hmac.compare_digest) as cd:
        dependencies.contrasena_vigente({"pwd": _huella(HASH_VIEJO)}, HASH_VIEJO)
    assert cd.call_count == 1


# --- Con la fila de la base, como en un pedido ----------------------------------------------

def _payload(huella):
    cuerpo = {"user_id": 7, "clinic_id": 1, "roles": ["ROLE_DENTIST"]}
    if huella is not None:
        cuerpo["pwd"] = huella
    return cuerpo


def _base_con(fila):
    sesion = MagicMock()
    sesion.execute.return_value.first.return_value = fila
    return patch.object(dependencies, SESION_DE_USERS, return_value=sesion)


def test_la_sesion_vale_con_la_contrasena_de_siempre():
    with _base_con((1, HABILITADA, None, HASH_VIEJO)):
        assert dependencies._la_sesion_sigue_valida(_payload(_huella(HASH_VIEJO))) is True


def test_cambiada_la_contrasena_la_sesion_se_corta_al_vencer_el_cache():
    with _base_con((1, HABILITADA, None, HASH_VIEJO)):
        assert dependencies._la_sesion_sigue_valida(_payload(_huella(HASH_VIEJO))) is True
    dependencies._user_clinic_cache.clear()  # = pasó el TTL de 60 s
    with _base_con((1, HABILITADA, None, HASH_NUEVO)):
        assert dependencies._la_sesion_sigue_valida(_payload(_huella(HASH_VIEJO))) is False
        # Y el token nuevo, emitido con la contraseña nueva, entra.
        assert dependencies._la_sesion_sigue_valida(_payload(_huella(HASH_NUEVO))) is True


def test_quien_vuelve_a_entrar_antes_de_que_venza_el_cache_no_queda_afuera():
    """Hallazgo de la revisión del #330: la fila del caché tiene el hash VIEJO y el token es
    NUEVO (cambió la contraseña y volvió a entrar en menos de 60 s). Sin releer, daba 401 hasta
    que vencía la entrada, y el front lo manda al login con «sesión expirada»."""
    with _base_con((1, HABILITADA, None, HASH_VIEJO)):
        assert dependencies._la_sesion_sigue_valida(_payload(_huella(HASH_VIEJO))) is True
    # Sin vaciar el caché: la contraseña cambió en la base y llega el token nuevo.
    with _base_con((1, HABILITADA, None, HASH_NUEVO)) as sesion:
        assert dependencies._la_sesion_sigue_valida(_payload(_huella(HASH_NUEVO))) is True
        assert sesion.call_count == 1, "relee la fila una sola vez"
        # Releída la fila, el token viejo ya no entra, y el nuevo sigue sin consultar.
        assert dependencies._la_sesion_sigue_valida(_payload(_huella(HASH_VIEJO))) is False
        assert dependencies._la_sesion_sigue_valida(_payload(_huella(HASH_NUEVO))) is True
        assert sesion.call_count == 2, "el token viejo relee una vez; el nuevo usa el caché"


def test_releer_no_deja_entrar_a_una_cuenta_dada_de_baja():
    """La relectura vuelve a mirar la cuenta: dada de baja en el medio, no entra."""
    with _base_con((1, HABILITADA, None, HASH_VIEJO)):
        assert dependencies._la_sesion_sigue_valida(_payload(_huella(HASH_VIEJO))) is True
    with _base_con((1, HABILITADA, datetime(2026, 12, 1), HASH_NUEVO)):
        assert dependencies._la_sesion_sigue_valida(_payload(_huella(HASH_NUEVO))) is False


def test_un_token_sin_huella_no_relee_la_fila():
    """Sin una huella de texto no puede coincidir nunca: no vale la consulta de la relectura."""
    with _base_con((1, HABILITADA, None, HASH_VIEJO)) as sesion:
        assert dependencies._la_sesion_sigue_valida(_payload(_huella(HASH_VIEJO))) is True
        assert dependencies._la_sesion_sigue_valida(_payload(None)) is False
        assert dependencies._la_sesion_sigue_valida(_payload(123)) is False
        assert sesion.call_count == 1


def test_sin_huella_no_hay_sesion_aunque_la_cuenta_este_habilitada():
    with _base_con((1, HABILITADA, None, HASH_VIEJO)):
        assert dependencies._la_sesion_sigue_valida(_payload(None)) is False


def test_el_rechazo_va_al_log_sin_la_huella():
    with _base_con((1, HABILITADA, None, HASH_NUEVO)), \
            patch.object(dependencies.logger, "warning") as warn:
        dependencies._la_sesion_sigue_valida(_payload(_huella(HASH_VIEJO)))
    mensaje = " ".join(str(a) for c in warn.call_args_list for a in c.args)
    assert "#330" in mensaje
    assert _huella(HASH_VIEJO) not in mensaje and HASH_NUEVO not in mensaje


def test_la_consulta_lee_password_hash_en_la_misma_fila():
    """Una sola consulta por usuario: la huella no suma otra. ⚠️ La columna necesita su GRANT
    (`COLUMNAS_USERS` de usuarios_384.py) en el VPS antes del deploy, o nadie entra."""
    with _base_con((1, HABILITADA, None, HASH_VIEJO)) as fabrica:
        dependencies._la_sesion_sigue_valida(_payload(_huella(HASH_VIEJO)))
    assert fabrica.call_count == 1
    sql = str(fabrica.return_value.execute.call_args.args[0])
    assert "password_hash" in sql


def test_de_punta_a_punta_con_el_jwt_firmado():
    """El token como lo emite dental-clinic: firmado, con `pwd`, por la cookie."""
    from fastapi import Depends, FastAPI
    from fastapi.testclient import TestClient

    app = FastAPI()

    @app.get("/con-usuario")
    def _con_usuario(valor: int = Depends(GUARD)):
        return {"valor": valor}

    token = jwt.encode(
        {**_payload(_huella(HASH_VIEJO)), "exp": datetime.now(timezone.utc) + timedelta(hours=1)},
        dependencies.SECRET_KEY_BYTES, algorithm=dependencies.ALGORITHM)
    cliente = TestClient(app)
    with _base_con((1, HABILITADA, None, HASH_VIEJO)):
        assert cliente.get("/con-usuario", cookies={"token": token}).status_code == 200
    dependencies._user_clinic_cache.clear()
    with _base_con((1, HABILITADA, None, HASH_NUEVO)):
        assert cliente.get("/con-usuario", cookies={"token": token}).status_code == 401
