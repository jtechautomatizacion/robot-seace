"""auth.py - Control de acceso del panel administrativo (Streamlit).

- Contraseña desde config.secreto("ADMIN_PANEL_PASSWORD"), nunca en el código.
- Comparación en tiempo constante (hmac.compare_digest sobre hashes de longitud fija).
- Bloqueo por fuerza bruta: 5 intentos fallidos => 60 s sin poder iniciar sesión.
  Se aplica en st.session_state (por sesión) Y en un contador global del proceso, porque
  session_state se reinicia con solo abrir otra pestaña o borrar cookies.
- Cierre de sesión por inactividad (30 min) y botón "Cerrar sesión" que limpia st.session_state.
"""
import hashlib
import hmac
import threading
import time

import streamlit as st

from backend import config
from backend.utilidades import logger

MAX_INTENTOS = 5
BLOQUEO_SEGUNDOS = 60
INACTIVIDAD_SEGUNDOS = 30 * 60
LONGITUD_MINIMA = 12

# Estado global del proceso (este módulo se importa una vez y persiste entre sesiones y reruns).
_lock = threading.Lock()
_global = {"fallos": 0, "bloqueado_hasta": 0.0}


def _password_configurada() -> str:
    try:
        clave = config.secreto("ADMIN_PANEL_PASSWORD")
    except config.ConfiguracionError:
        st.error("Falta ADMIN_PANEL_PASSWORD. Copia .env.example como .env, define una contraseña y reinicia el panel.")
        st.stop()
    if len(clave) < LONGITUD_MINIMA:
        st.error(f"ADMIN_PANEL_PASSWORD es demasiado corta: usa al menos {LONGITUD_MINIMA} caracteres.")
        st.stop()
    return clave


def _coincide(ingresada: str, esperada: str) -> bool:
    # Se comparan hashes SHA-256 (longitud fija) para no filtrar ni el contenido ni la longitud.
    a = hashlib.sha256(ingresada.encode("utf-8")).digest()
    b = hashlib.sha256(esperada.encode("utf-8")).digest()
    return hmac.compare_digest(a, b)


def segundos_de_bloqueo() -> int:
    ahora = time.time()
    with _lock:
        hasta = max(_global["bloqueado_hasta"], st.session_state.get("_auth_bloqueado_hasta", 0.0))
    return max(0, int(hasta - ahora + 0.999))


def _registrar_fallo() -> int:
    """Registra un intento fallido. Devuelve los intentos que quedan antes del bloqueo."""
    ahora = time.time()
    st.session_state["_auth_fallos"] = st.session_state.get("_auth_fallos", 0) + 1
    if st.session_state["_auth_fallos"] >= MAX_INTENTOS:
        st.session_state["_auth_bloqueado_hasta"] = ahora + BLOQUEO_SEGUNDOS
        st.session_state["_auth_fallos"] = 0
    with _lock:
        _global["fallos"] += 1
        if _global["fallos"] >= MAX_INTENTOS:
            _global["bloqueado_hasta"] = ahora + BLOQUEO_SEGUNDOS
            _global["fallos"] = 0
            logger().warning("Login bloqueado %ss por %s intentos fallidos", BLOQUEO_SEGUNDOS, MAX_INTENTOS)
    logger().warning("Intento de inicio de sesión fallido")
    with _lock:
        return MAX_INTENTOS - max(st.session_state.get("_auth_fallos", 0), _global["fallos"])


def _registrar_exito() -> None:
    with _lock:
        _global["fallos"] = 0
    st.session_state.clear()  # sesión nueva y limpia tras autenticarse
    st.session_state["_auth_ok"] = True
    st.session_state["_auth_ultima_actividad"] = time.time()
    logger().info("Inicio de sesión correcto")


def cerrar_sesion() -> None:
    st.session_state.clear()
    logger().info("Sesión cerrada")


def _sesion_vigente() -> bool:
    if not st.session_state.get("_auth_ok"):
        return False
    if time.time() - st.session_state.get("_auth_ultima_actividad", 0) > INACTIVIDAD_SEGUNDOS:
        cerrar_sesion()
        st.session_state["_auth_aviso"] = "Sesión cerrada por inactividad."
        return False
    st.session_state["_auth_ultima_actividad"] = time.time()
    return True


def requerir_login() -> None:
    """Muestra el formulario de acceso y detiene la página hasta que el usuario se autentique."""
    if _sesion_vigente():
        return
    esperada = _password_configurada()

    _, centro, _ = st.columns([1, 1.2, 1])
    with centro:
        st.title("🔒 Panel SEACE")
        st.caption("Acceso exclusivo del administrador")
        if aviso := st.session_state.pop("_auth_aviso", None):
            st.info(aviso)
        restante = segundos_de_bloqueo()
        if restante:
            st.error(f"Demasiados intentos fallidos. Intenta de nuevo en {restante} s.")
        with st.form("login", clear_on_submit=True):
            ingresada = st.text_input("Contraseña", type="password")
            enviar = st.form_submit_button("Ingresar", disabled=bool(restante), width="stretch")
        if enviar:
            if segundos_de_bloqueo():  # revalidar: el bloqueo pudo activarse desde otra sesión
                st.error("Inicio de sesión bloqueado temporalmente.")
            elif ingresada and _coincide(ingresada, esperada):
                _registrar_exito()
                st.rerun()
            else:
                quedan = _registrar_fallo()
                time.sleep(1)  # frena ataques automatizados
                if segundos_de_bloqueo():
                    st.error(f"Demasiados intentos fallidos. Inicio de sesión bloqueado por {BLOQUEO_SEGUNDOS} s.")
                else:
                    st.error(f"Contraseña incorrecta. Intentos restantes antes del bloqueo: {quedan}.")
    st.stop()
