"""panel_admin.py - Panel administrativo interno (modelo Concierge SaaS).

Ejecutar (desde la raíz del proyecto, para que se aplique .streamlit/config.toml):
    streamlit run frontend/panel_admin.py

Seguridad: login con ADMIN_PANEL_PASSWORD (backend/auth.py), sin claves en el código, rutas de archivos
validadas (backend/archivos.py), errores internos solo en data/logs/panel.log y fechas en hora de Lima.
"""
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

_RAIZ = str(Path(__file__).resolve().parents[1])
if _RAIZ not in sys.path:  # `streamlit run frontend/panel_admin.py` solo agrega frontend/ al path
    sys.path.insert(0, _RAIZ)

import pandas as pd
import streamlit as st

st.set_page_config(page_title="Panel SEACE - Administración", page_icon="📋", layout="wide")

from backend import archivos  # noqa: E402  (set_page_config debe ir primero)
from backend import auth  # noqa: E402
from backend import config  # noqa: E402
from backend import creditos  # noqa: E402
from backend import database  # noqa: E402
from backend import lector_pdf  # noqa: E402
from backend import privacidad_pii  # noqa: E402
from backend import reglas_negocio  # noqa: E402
from backend import servicios  # noqa: E402
from backend.utilidades import TZ_LIMA, a_csv, a_excel, a_lima, ahora_lima, logger, registrar_error  # noqa: E402

MIME_DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


# =========================================================================== utilidades de UI
def flash(mensaje: str, tipo: str = "success") -> None:
    """Mensaje que sobrevive a un st.rerun()."""
    st.session_state["_flash"] = (tipo, mensaje)


def mostrar_flash() -> None:
    if dato := st.session_state.pop("_flash", None):
        getattr(st, dato[0])(dato[1])


def nonce(nombre: str) -> int:
    """Contador para regenerar widgets (p.ej. desmarcar una confirmación tras usarla)."""
    return st.session_state.get(f"_nonce_{nombre}", 0)


def avanzar_nonce(nombre: str) -> None:
    st.session_state[f"_nonce_{nombre}"] = nonce(nombre) + 1


def fmt_monto(monto, moneda) -> str:
    return f"{moneda or 'PEN'} {monto:,.2f}" if monto else "No informado"


def etiqueta_cliente(c) -> str:
    estado = "" if c["activo"] else " · INACTIVO"
    return f"{c['nombre_empresa']} (#{c['id']}) · {c['creditos_disponibles']} créditos{estado}"


def selector_cliente(con, clave: str, solo_activos: bool = False):
    clientes = database.listar_clientes(con, solo_activos=solo_activos)
    if not clientes:
        st.info("No hay clientes" + (" activos" if solo_activos else "") + ". Regístralos en «Clientes y Recargas».")
        return None
    mapa = {c["id"]: c for c in clientes}
    cid = st.selectbox("Cliente", list(mapa), format_func=lambda i: etiqueta_cliente(mapa[i]), key=clave)
    return mapa[cid]


def tabla_licitaciones(filas) -> pd.DataFrame:
    return pd.DataFrame([{
        "Publicada (Lima)": a_lima(f["fecha_publicacion"]),
        "Nomenclatura": f["titulo"],
        "Entidad": f["entidad"],
        "Departamento": f["departamento"],
        "Provincia": f["provincia"],
        "Monto": fmt_monto(f["monto"], f["moneda"]),
        "Bases": "✓" if f["tiene_bases"] else "",
        "Descripción": (f["descripcion"] or "")[:140],
    } for f in filas])


# =========================================================================== Módulo 1
def modulo_dashboard(con) -> None:
    st.header("📊 Dashboard y Recolector SEACE")
    m = database.metricas(con)
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Licitaciones en BD", f"{m['licitaciones']:,}")
    c2.metric("Con bases disponibles", f"{m['con_bases']:,}")
    c3.metric("Clientes activos", m["clientes_activos"])
    c4.metric("Créditos en circulación", f"{m['creditos_circulacion']:,}")
    st.caption(f"Última actualización de licitaciones: {a_lima(m['ultima_actualizacion']) or '—'} (hora de Lima)")

    with st.container(border=True):
        st.subheader("Recolector")
        col_a, col_b = st.columns([1, 3])
        paginas = col_a.number_input("Páginas (20 por página)", min_value=1, max_value=50, value=5, step=1)
        ocupado = servicios.recolector_en_ejecucion()
        col_b.write("")
        if col_b.button("▶️ Ejecutar Recolector Ahora", type="primary", disabled=ocupado):
            ejecutar_recolector(int(paginas))
        if ocupado:
            st.info("El recolector ya se está ejecutando en otra sesión.")

    seccion_alertas(con)

    st.subheader("🔎 Buscador de licitaciones")
    f1, f2, f3 = st.columns([2, 1, 1])
    texto = f1.text_input("Palabra clave (título o descripción)", placeholder="p.ej. puente supervisión")
    depto = f2.selectbox("Departamento", ["(Todos)"] + database.valores_distintos(con, "departamento"))
    depto = None if depto == "(Todos)" else depto
    prov = f3.selectbox("Provincia", ["(Todas)"] + database.valores_distintos(con, "provincia", depto))
    prov = None if prov == "(Todas)" else prov
    f4, f5, f6, f7 = st.columns(4)
    monto_min = f4.number_input("Monto mínimo (S/)", min_value=0.0, value=None, step=10_000.0, placeholder="Sin límite")
    monto_max = f5.number_input("Monto máximo (S/)", min_value=0.0, value=None, step=10_000.0, placeholder="Sin límite")
    incluir_sin_monto = f6.checkbox("Incluir sin monto informado", value=True)
    solo_bases = f7.checkbox("Solo con documentos/bases adjuntas")

    filas = database.buscar_licitaciones(con, texto, depto, prov, monto_min, monto_max, incluir_sin_monto, solo_bases)
    st.caption(f"{len(filas)} resultado(s){' (máximo 500)' if len(filas) == 500 else ''}. Selecciona una fila para ver el detalle.")
    if not filas:
        return
    evento = st.dataframe(tabla_licitaciones(filas), on_select="rerun", selection_mode="single-row",
                          hide_index=True, width="stretch", key="tabla_licitaciones")
    if evento.selection.rows:
        detalle_licitacion(con, filas[evento.selection.rows[0]]["id"])


def ejecutar_recolector(paginas: int) -> None:
    with st.status("Ejecutando recolector…", expanded=True) as estado:
        generador = servicios.ejecutar_recolector(paginas)
        try:
            while True:
                st.write(next(generador))
        except StopIteration as fin:
            ok = bool(fin.value)
            estado.update(label="Recolección completada" if ok else "El recolector terminó con errores (detalle en logs/panel.log)",
                          state="complete" if ok else "error")
        except servicios.ServicioError as e:
            estado.update(label=str(e), state="error")
        except Exception:
            ref = registrar_error("Ejecución del recolector")
            estado.update(label=f"Error inesperado al ejecutar el recolector (ref {ref}).", state="error")


ESTADOS_ALERTA = {"ENVIADA": "Enviadas", "ERROR": "Con error (se reintentan)", "FALLIDA": "Fallidas",
                  "ENVIANDO": "Inciertas (no se reintentan)"}


def seccion_alertas(con) -> None:
    with st.container(border=True):
        st.subheader("📣 Alertas automáticas")
        canales = config.alertas_canales_configurados()
        try:
            silencio = config.alertas_horario_silencioso()
            horario = f"{silencio[0]:02d}:00–{silencio[1]:02d}:00 (Lima)" if silencio else "desactivado"
        except config.ConfiguracionError as e:
            horario = "inválido"
            st.warning(str(e))
        con_alertas = database.clientes_con_alertas(con)
        st.caption(f"Telegram: {'✓ configurado' if canales['TELEGRAM'] else '✗ falta TELEGRAM_BOT_TOKEN'} · "
                   f"Webhook: {'✓ configurado' if canales['WEBHOOK'] else '✗ falta ALERTAS_WEBHOOK_URL'} · "
                   f"Horario silencioso: {horario} · {len(con_alertas)} cliente(s) con consentimiento. "
                   "Cada convocatoria se avisa una sola vez por cliente y canal; las descartadas por el motor de "
                   "reglas nunca se envían. Programa `python -m workers.alertador` cada 30 min, después del recolector.")
        resumen = database.resumen_alertas(con)
        for col, (estado, etiqueta) in zip(st.columns(len(ESTADOS_ALERTA)), ESTADOS_ALERTA.items()):
            col.metric(etiqueta, resumen.get(estado, 0))
        c1, c2, c3 = st.columns([2, 2, 2])
        simulacro = c1.checkbox("Simulacro (--dry-run): mostrar sin enviar", value=True, key="alertas_simulacro")
        forzar = c2.checkbox("Ignorar horario silencioso", key="alertas_forzar", disabled=simulacro)
        ocupado = servicios.alertador_en_ejecucion()
        if c3.button("📣 Disparar alertas pendientes", type="primary", disabled=ocupado):
            ejecutar_alertador(simulacro, forzar and not simulacro)
        if ocupado:
            st.info("El alertador ya se está ejecutando en otra sesión.")
        recientes = database.alertas_recientes(con, 50)
        if recientes:
            with st.expander(f"Últimas alertas ({len(recientes)})"):
                st.dataframe(pd.DataFrame([{
                    "Último intento (Lima)": a_lima(a["fecha_envio"]), "Cliente": a["nombre_empresa"],
                    "Proceso": a["titulo"], "Canal": a["canal"], "Estado": a["estado"], "Intentos": a["intentos"],
                } for a in recientes]), hide_index=True, width="stretch")


def ejecutar_alertador(simulacro: bool, forzar: bool) -> None:
    logger().info("Alertador lanzado desde el panel (simulacro=%s, ignorar_horario=%s)", simulacro, forzar)
    lineas = []
    with st.status("Simulacro de alertas…" if simulacro else "Enviando alertas…", expanded=True) as estado:
        generador = servicios.ejecutar_alertador(dry_run=simulacro, ignorar_horario=forzar)
        try:
            while True:
                lineas.append(next(generador))
        except StopIteration as fin:
            etiquetas = {0: ("Simulacro completado: no se envió nada" if simulacro else "Alertas procesadas", "complete"),
                         1: ("Algunas alertas no se pudieron enviar (se reintentarán; detalle en logs/panel.log)", "error"),
                         2: ("Falta configuración de alertas (ver detalle)", "error")}
            etiqueta, tipo = etiquetas.get(fin.value, ("El alertador terminó con errores (detalle en logs/panel.log)", "error"))
            estado.update(label=etiqueta, state=tipo)
        except servicios.ServicioError as e:
            estado.update(label=str(e), state="error")
        except Exception:
            ref = registrar_error("Ejecución del alertador")
            estado.update(label=f"Error inesperado al ejecutar el alertador (ref {ref}).", state="error")
        if lineas:  # st.code: los títulos y descripciones del SEACE nunca se interpretan como Markdown
            st.code("\n".join(lineas), language=None, wrap_lines=True)


def detalle_licitacion(con, licitacion_id: str) -> None:
    lic = database.obtener_licitacion(con, licitacion_id)
    if lic is None:
        return
    with st.container(border=True):
        st.subheader(lic["titulo"])
        st.write(f"**Entidad:** {lic['entidad']} · **Ubicación:** {lic['departamento'] or '—'} / {lic['provincia'] or '—'}")
        st.write(f"**Monto:** {fmt_monto(lic['monto'], lic['moneda'])} · **Método:** {lic['metodo'] or '—'} · "
                 f"**Publicada:** {a_lima(lic['fecha_publicacion'])}")
        st.text(lic["descripcion"] or "")  # st.text: el contenido externo nunca se interpreta como Markdown/HTML

        items = database.items_de_licitacion(con, licitacion_id)
        st.markdown("**Ítems**")
        if items:
            st.dataframe(pd.DataFrame([{"Código": i["producto_id"], "Producto": i["producto_desc"],
                                        "Esquema": i["esquema"], "UNSPSC": i["unspsc_id"],
                                        "Descripción UNSPSC": i["unspsc_desc"]} for i in items]),
                         hide_index=True, width="stretch")
        else:
            st.caption("Sin ítems registrados.")

        st.markdown("**Documentos**")
        docs = database.documentos_de_licitacion(con, licitacion_id)
        if not docs:
            st.caption("Sin documentos adjuntos.")
        for n, d in enumerate(docs):
            etiqueta = f"📄 {d['titulo'] or 'Documento'} ({(d['formato'] or '').upper()} · {a_lima(d['fecha_publicacion'], '%d/%m/%Y')})"
            if servicios.url_segura(d["url"]):
                st.link_button(etiqueta, d["url"], key=f"doc_{licitacion_id}_{n}")
            else:
                st.caption(f"{etiqueta} — enlace no disponible")
        if servicios.url_segura(lic["url_ocds"]):
            st.link_button("Ver registro OCDS (JSON)", lic["url_ocds"], type="tertiary")


# =========================================================================== Módulo 2
def modulo_clientes(con) -> None:
    st.header("👥 Gestión de Clientes y Recargas")
    clientes = database.listar_clientes(con)
    if clientes:
        st.dataframe(pd.DataFrame([{
            "id": c["id"], "nombre_empresa": c["nombre_empresa"], "ruc": c["ruc"],
            "régimen": c["regimen_tributario"],
            "capítulos RNP": ", ".join(reglas_negocio.CAPITULOS_RNP.get(k, k)
                                       for k in reglas_negocio.lista_json(c["capitulos_rnp"])) or "—",
            "experiencia (S/)": c["experiencia_acumulada_soles"],
            # solo el número: los nombres pueden revelar vínculos de parentesco (dato sensible)
            "entidades excluidas": len(reglas_negocio.lista_json(c["entidades_excluidas"])),
            "alertas": ("Sí · Telegram" if c["telegram_chat_id"] else "Sí") if c["alertas_consentimiento_en"] else "No",
            "rubro_palabras_clave": c["rubro_palabras_clave"], "monto_minimo": c["monto_minimo"],
            "creditos_disponibles": c["creditos_disponibles"], "activo": bool(c["activo"]),
            "creado (Lima)": a_lima(c["creado_en"]),
        } for c in clientes]), hide_index=True, width="stretch")
    else:
        st.info("Aún no hay clientes registrados.")

    t_nuevo, t_perfil, t_alertas, t_recarga, t_estado, t_libro = st.tabs(
        ["➕ Registrar cliente", "🧭 Perfil Ley 32069", "📣 Alertas", "💳 Recargar créditos", "⏸️ Activar / desactivar",
         "📒 Libro mayor"])
    with t_nuevo:
        form_nuevo_cliente(con)
    with t_perfil:
        form_perfil_cliente(con, clientes)
    with t_alertas:
        form_alertas_cliente(con, clientes)
    with t_recarga:
        form_recarga(con)
    with t_estado:
        form_estado_cliente(con, clientes)
    with t_libro:
        libro_mayor(con, clientes)


def form_nuevo_cliente(con) -> None:
    with st.form("nuevo_cliente", clear_on_submit=False):
        nombre = st.text_input("Razón social / nombre de la empresa *", max_chars=200)
        ruc = st.text_input("RUC (11 dígitos, opcional)", max_chars=11)
        rubro = st.text_area("Palabras clave del rubro (separadas por coma)",
                             placeholder="obra, supervisión, puente, carretera", max_chars=1000)
        monto_minimo = st.number_input("Monto mínimo de interés (S/)", min_value=0.0, value=0.0, step=10_000.0)
        st.markdown("**Perfil Ley N° 32069** (motor de reglas: descarta convocatorias antes de cobrar o usar la IA)")
        perfil = campos_perfil("nuevo")
        enviar = st.form_submit_button("Registrar cliente", type="primary")
    if not enviar:
        return
    ruc = ruc.strip()
    if not nombre.strip():
        st.error("El nombre de la empresa es obligatorio.")
    elif ruc and not (len(ruc) == 11 and ruc.isdigit()):
        st.error("El RUC debe tener exactamente 11 dígitos numéricos.")
    else:
        try:
            cid = database.crear_cliente(con, nombre, ruc or None, rubro.strip() or None, monto_minimo, **perfil)
        except sqlite3.IntegrityError:
            st.error("Ya existe un cliente con ese RUC.")
        except ValueError as e:
            st.error(str(e))
        else:
            logger().info("Cliente creado id=%s", cid)
            flash(f"Cliente #{cid} registrado con 0 créditos. Usa «Recargar créditos» para activar su saldo.")
            st.rerun()


def campos_perfil(prefijo: str, actual=None) -> dict:
    """Campos del perfil Ley 32069 (dentro de un st.form). Devuelve kwargs para crear/actualizar el cliente."""
    regimenes = list(reglas_negocio.REGIMENES)
    regimen = st.selectbox("Régimen tributario", regimenes, key=f"{prefijo}_regimen",
                           index=regimenes.index(actual["regimen_tributario"]) if actual else 0,
                           format_func=lambda r: f"{r} · {reglas_negocio.REGIMENES[r]}",
                           help="RUC10_RHE: persona natural con recibos por honorarios. No puede contratar bienes "
                                "ni obras (exigen factura): esas convocatorias se descartan sin cobrar.")
    capitulos = st.multiselect("Capítulos RNP vigentes", list(reglas_negocio.CAPITULOS_RNP), key=f"{prefijo}_capitulos",
                               default=reglas_negocio.lista_json(actual["capitulos_rnp"]) if actual else [],
                               format_func=reglas_negocio.CAPITULOS_RNP.get)
    experiencia = st.number_input("Experiencia acumulada en la especialidad (S/)", min_value=0,
                                  max_value=reglas_negocio.MAX_EXPERIENCIA, step=10_000, key=f"{prefijo}_experiencia",
                                  value=int(actual["experiencia_acumulada_soles"]) if actual else 0,
                                  help="Monto facturado acreditable. Si es menor al exigido en las bases, el "
                                       "semáforo pasa a AMARILLO (consorcio) o ROJO (si no se permite consorcio).")
    entidades = st.text_area("Entidades excluidas (impedimentos por parentesco/cargo o jurisdicción)",
                             key=f"{prefijo}_entidades", max_chars=10_000,
                             value="\n".join(reglas_negocio.lista_json(actual["entidades_excluidas"])) if actual else "",
                             placeholder="Una por línea o separadas por coma. Ej.: Municipalidad Provincial de Huancayo",
                             help="Se compara sin tildes ni mayúsculas contra el nombre o el ID de la entidad. Solo se "
                                  "usa en local para descartar convocatorias: no se envía a la IA ni va a los logs.")
    return {"regimen_tributario": regimen, "capitulos_rnp": capitulos,
            "experiencia_acumulada_soles": experiencia, "entidades_excluidas": entidades}


def form_perfil_cliente(con, clientes) -> None:
    if not clientes:
        st.info("No hay clientes.")
        return
    mapa = {c["id"]: c for c in clientes}
    cliente = mapa[st.selectbox("Cliente", list(mapa), format_func=lambda i: etiqueta_cliente(mapa[i]),
                                key="perfil_cliente")]
    with st.form(f"perfil_{cliente['id']}"):
        perfil = campos_perfil(f"perfil_{cliente['id']}", cliente)
        enviar = st.form_submit_button("Guardar perfil", type="primary")
    if not enviar:
        return
    try:
        database.actualizar_perfil_cliente(con, int(cliente["id"]), **perfil)
    except ValueError as e:
        st.error(str(e))
    else:
        logger().info("Perfil Ley 32069 actualizado: cliente=%s", cliente["id"])  # sin los valores (datos sensibles)
        flash(f"Perfil de {cliente['nombre_empresa']} actualizado.")
        st.rerun()


def form_alertas_cliente(con, clientes) -> None:
    if not clientes:
        st.info("No hay clientes.")
        return
    st.info("**Ley N° 29733.** El chat de Telegram es un dato personal: regístralo solo con el consentimiento expreso "
            "del cliente y para enviarle alertas de convocatorias. Si retira el consentimiento, desmarca la casilla: "
            "el chat se borra de inmediato. El chat nunca se escribe en los logs.")
    mapa = {c["id"]: c for c in clientes}
    cliente = mapa[st.selectbox("Cliente", list(mapa), format_func=lambda i: etiqueta_cliente(mapa[i]),
                                key="alertas_cliente")]
    if cliente["alertas_consentimiento_en"]:
        st.caption(f"Consentimiento registrado el {a_lima(cliente['alertas_consentimiento_en'])} (Lima).")
    with st.form(f"alertas_{cliente['id']}"):
        consentimiento = st.checkbox("El cliente dio su consentimiento expreso para recibir alertas automáticas",
                                     value=bool(cliente["alertas_consentimiento_en"]), key=f"alertas_ok_{cliente['id']}")
        chat = st.text_input("Chat ID de Telegram (opcional si solo usas el webhook)", max_chars=20,
                             value=cliente["telegram_chat_id"] or "", key=f"alertas_chat_{cliente['id']}",
                             help="Numérico (p. ej. 123456789, o -100… para un grupo). El cliente escribe /start al bot "
                                  "y el chat_id aparece en getUpdates. El webhook recibe solo el id del cliente.")
        enviar = st.form_submit_button("Guardar alertas", type="primary")
    if not enviar:
        return
    try:
        database.actualizar_alertas_cliente(con, int(cliente["id"]), telegram_chat_id=chat, consentimiento=consentimiento)
    except ValueError as e:
        st.error(str(e))
    else:
        logger().info("Alertas actualizadas: cliente=%s consentimiento=%s", cliente["id"], consentimiento)  # sin chat_id
        flash(f"Alertas de {cliente['nombre_empresa']} " + ("activadas." if consentimiento else
                                                            "desactivadas: se borró el chat y el consentimiento."))
        st.rerun()


def form_recarga(con) -> None:
    activos = database.listar_clientes(con, solo_activos=True)
    if not activos:
        st.info("No hay clientes activos.")
        return
    with st.form(f"recarga_{nonce('recarga')}"):
        mapa = {c["id"]: c for c in activos}
        cliente = mapa[st.selectbox("Cliente activo", list(mapa), format_func=lambda i: etiqueta_cliente(mapa[i]))]
        cantidad = st.number_input("Créditos a recargar", min_value=1, max_value=creditos.MAX_POR_OPERACION,
                                   value=1, step=1)
        nota = st.text_input("Nota (obligatoria)", placeholder="Recarga Yape #12345 - Plan Básico", max_chars=creditos.MAX_TEXTO)
        enviar = st.form_submit_button("Recargar", type="primary")
    if not enviar:
        return
    try:
        saldo = creditos.recargar_creditos(int(cliente["id"]), int(cantidad), nota, con=con)
    except creditos.CreditosError as e:
        st.error(str(e))
    else:
        logger().info("Recarga cliente=%s cantidad=%s", cliente["id"], cantidad)
        avanzar_nonce("recarga")  # formulario limpio: evita repetir la recarga por error
        flash(f"Recarga aplicada a {cliente['nombre_empresa']}: +{int(cantidad)}. Nuevo saldo: {saldo}.")
        st.rerun()


def form_estado_cliente(con, clientes) -> None:
    if not clientes:
        st.info("No hay clientes.")
        return
    mapa = {c["id"]: c for c in clientes}
    cliente = mapa[st.selectbox("Cliente", list(mapa), format_func=lambda i: etiqueta_cliente(mapa[i]), key="estado_cliente")]
    nuevo = not bool(cliente["activo"])
    if st.button("Activar cliente" if nuevo else "Desactivar cliente"):
        database.cambiar_estado_cliente(con, cliente["id"], nuevo)
        logger().info("Cliente %s activo=%s", cliente["id"], nuevo)
        flash(f"{cliente['nombre_empresa']} ahora está {'activo' if nuevo else 'inactivo'}.")
        st.rerun()
    st.caption("Un cliente inactivo no puede consumir créditos; su saldo y su historial se conservan.")


def libro_mayor(con, clientes) -> None:
    mapa = {c["id"]: c for c in clientes}
    elegido = st.selectbox("Filtrar por cliente", [0] + list(mapa), key="libro_cliente",
                           format_func=lambda i: "Todos los clientes" if i == 0 else etiqueta_cliente(mapa[i]))
    cliente = mapa.get(elegido)
    movs = database.movimientos(con, cliente["id"] if cliente else None)
    if not movs:
        st.info("Sin movimientos.")
        return
    signo = {"RECARGA": 1, "REEMBOLSO": 1, "CONSUMO": -1}
    df = pd.DataFrame([{
        "N°": m["id"], "Fecha (Lima)": a_lima(m["fecha"]), "Cliente": m["nombre_empresa"], "Tipo": m["tipo"],
        "Cantidad": signo[m["tipo"]] * m["cantidad"], "Saldo resultante": m["saldo_resultante"],
        "Descripción": m["descripcion"], "Licitación": m["licitacion_id"] or "",
    } for m in movs])
    st.dataframe(df, hide_index=True, width="stretch")
    if cliente is None:
        st.caption("Selecciona un cliente para verificar su cuadre y exportar su estado de cuenta.")
        return
    cuadre = creditos.verificar_cuadre(cliente["id"], con=con)
    if cuadre["cuadra"]:
        st.success(f"✓ Cuadra: +{cuadre['recargas']} recargas − {cuadre['consumos']} consumos "
                   f"+ {cuadre['reembolsos']} reembolsos = {cuadre['saldo_cliente']} créditos")
    else:
        st.error(f"⚠️ NO cuadra: {cuadre}")
        logger().critical("Descuadre de créditos: %s", cuadre)
    base = f"estado_cuenta_cliente_{cliente['id']}_{ahora_lima():%Y%m%d}"
    exportar = df.drop(columns=["Cliente"])
    c1, c2 = st.columns(2)
    c1.download_button("⬇️ Exportar CSV", a_csv(exportar), f"{base}.csv", "text/csv", on_click="ignore")
    c2.download_button("⬇️ Exportar Excel", a_excel(exportar), f"{base}.xlsx",
                       "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", on_click="ignore")


# =========================================================================== Módulo 3
def modulo_entrega(con) -> None:
    st.header("🚀 Centro de Entrega de Valor")
    try:
        proveedor = config.proveedor_ia()
    except config.ConfiguracionError as e:
        proveedor = "mock"
        st.error(f"{e} Mientras tanto la IA queda en modo simulado.")
    if config.ia_simulada():
        st.warning("Modo IA **simulado**: se generan documentos de prueba sin llamar a ninguna API (PROVEEDOR_IA=mock, "
                   "o MOCK_IA / sin ANTHROPIC_API_KEY si PROVEEDOR_IA está vacío).")
    else:
        if proveedor == "gemini":
            st.warning("**Gemini (nivel gratuito):** solo análisis de bases públicas. Google puede usar y revisar lo "
                       "enviado, así que los borradores con CVs y datos del cliente están deshabilitados (Ley N° 29733).")
        st.info(f"Modo IA **real** con {config.NOMBRES_PROVEEDOR[proveedor]} `{config.modelo_ia()}`: se usan las bases "
                "que subas (o, si no subes ninguna, "
                "se intenta descargarlas del SEACE) y los CVs se anonimizan localmente antes de enviarse a la API.")
    cliente = selector_cliente(con, "entrega_cliente", solo_activos=True)
    if cliente is None:
        return
    cliente = database.obtener_cliente(con, cliente["id"])  # saldo siempre fresco
    c1, c2, c3 = st.columns(3)
    c1.metric("Saldo disponible", f"{cliente['creditos_disponibles']} créditos")
    c2.metric("Monto mínimo", fmt_monto(cliente["monto_minimo"], "PEN") if cliente["monto_minimo"] else "Sin mínimo")
    c3.write(f"**Rubro:** {cliente['rubro_palabras_clave'] or '— (define palabras clave para los cruces)'}")
    capitulos = ", ".join(reglas_negocio.CAPITULOS_RNP[k] for k in reglas_negocio.lista_json(cliente["capitulos_rnp"])
                          if k in reglas_negocio.CAPITULOS_RNP)
    st.caption(f"Perfil Ley 32069: {cliente['regimen_tributario']} · RNP: {capitulos or 'sin capítulos registrados'} · "
               f"experiencia S/ {cliente['experiencia_acumulada_soles']:,} · "
               f"{len(reglas_negocio.lista_json(cliente['entidades_excluidas']))} entidad(es) excluida(s).")

    t_cruces, t_servicios, t_historial = st.tabs(["🎯 Cruces (0 créditos)", "🧠 Servicios con crédito", "📁 Entregables"])
    with t_cruces:
        seccion_cruces(con, cliente)
    with t_servicios:
        seccion_servicios(con, cliente)
    with t_historial:
        seccion_entregables(con, cliente)


def texto_cronograma(cronograma: dict) -> str:
    if cronograma["estado"] == reglas_negocio.URGENTE:
        return f"⚠️ URGENTE · {cronograma['motivo']}"
    if cronograma["consultas"]:
        return f"Consultas hasta {a_lima(cronograma['consultas'])}"
    return "Sin fechas en el OCDS"


def seccion_cruces(con, cliente) -> None:
    dias = st.slider("Publicadas en los últimos (días)", 1, 90, 15)
    clave = f"_cruces_{cliente['id']}"
    if st.button("Buscar cruces", type="primary"):
        if not servicios.palabras_clave(cliente["rubro_palabras_clave"]):
            st.warning("El cliente no tiene palabras clave de rubro.")
            return
        st.session_state[clave] = servicios.cruces_y_descartes(con, cliente, dias=dias)
    if clave not in st.session_state:
        return
    cruces, descartadas = st.session_state[clave]
    st.caption(f"{len(cruces)} coincidencia(s)."
               + (f" {len(descartadas)} descartada(s) por el motor de reglas (no van al mensaje)." if descartadas else ""))
    if cruces:
        df = tabla_licitaciones(cruces)
        df.insert(1, "Coincide con", [", ".join(c["coincidencias"]) for c in cruces])
        df.insert(2, "Cronograma", [texto_cronograma(reglas_negocio.evaluar_cronograma(c)) for c in cruces])
        st.dataframe(df, hide_index=True, width="stretch")
    if descartadas:
        with st.expander(f"🚫 Descartadas por reglas de negocio ({len(descartadas)})"):
            st.dataframe(pd.DataFrame([{"Proceso": d["titulo"], "Entidad": d["entidad"], "Motivo": d["motivo_descarte"]}
                                       for d in descartadas]), hide_index=True, width="stretch")
    st.markdown("**Mensaje listo para WhatsApp / Telegram** (usa el botón de copiar):")
    st.code(servicios.texto_mensaje(con, cliente, cruces), language=None, wrap_lines=True)


def seccion_servicios(con, cliente) -> None:
    c1, c2 = st.columns([3, 2])
    filtro = c1.text_input("Filtrar licitaciones", placeholder="nomenclatura, entidad o palabra clave",
                           key="filtro_servicio")
    todas = c2.checkbox("Incluir licitaciones sin enlace a bases (requiere subida manual)", key="servicio_todas")
    opciones = database.buscar_licitaciones(con, filtro, solo_con_bases=not todas, limite=200)
    if not opciones:
        st.info("No hay licitaciones que coincidan.")
        return
    mapa = {f["id"]: f for f in opciones}
    lic = mapa[st.selectbox("Licitación", list(mapa), key="licitacion_servicio",
                            format_func=lambda i: f"{mapa[i]['titulo']} · {mapa[i]['entidad']} · "
                                                  f"{fmt_monto(mapa[i]['monto'], mapa[i]['moneda'])}")]
    if con.execute("SELECT 1 FROM analisis_bases_cache WHERE licitacion_id = ?", (lic["id"],)).fetchone():
        st.info("Esta licitación ya tiene un análisis en caché: se cobra el servicio, pero no se vuelve a gastar API.")
    pdf_bases = seccion_bases_manual(con, lic)

    saldo = cliente["creditos_disponibles"]
    columnas = st.columns(2)
    for col, tipo in zip(columnas, ("ANALISIS_BASES", "BORRADOR_WORD")):
        costo = servicios.COSTOS[tipo]
        with col.container(border=True):
            st.markdown(f"**{servicios.NOMBRES[tipo]}** · costo: {costo} crédito(s)")
            nombres = None
            if tipo == "BORRADOR_WORD":
                nombres = campo_nombres_pii(cliente)
            confirmado = st.checkbox(f"Confirmo el cobro de {costo} crédito(s) a {cliente['nombre_empresa']}",
                                     key=f"confirmar_{tipo}_{nonce('servicio')}")
            etiqueta = "Analizar Bases PDF (-1 crédito)" if tipo == "ANALISIS_BASES" else "Generar Borrador Propuesta Word (-3 créditos)"
            if st.button(etiqueta, type="primary", disabled=not confirmado or saldo < costo, key=f"btn_{tipo}"):
                ejecutar_servicio(con, cliente, lic, tipo, pdf_bases, nombres)
            if saldo < costo:
                st.caption("Saldo insuficiente.")

    if resultado := st.session_state.get("_ultimo_entregable"):
        if resultado["cliente_id"] == cliente["id"]:
            if semaforo := resultado.get("semaforo"):
                mostrar_semaforo(semaforo)
            for aviso in resultado.get("avisos", []):
                st.warning(aviso)
            if resultado.get("alertas"):
                st.error("⚠️ La IA detectó posibles instrucciones ocultas (prompt injection) en los documentos. "
                         "Fueron ignoradas, pero revisa el entregable con cuidado:\n\n- "
                         + "\n- ".join(str(a)[:300] for a in resultado["alertas"]))
            st.download_button(f"⬇️ Descargar {resultado['nombre']}", resultado["contenido"], resultado["nombre"],
                               MIME_DOCX, type="primary", on_click="ignore")


def mostrar_semaforo(semaforo: dict) -> None:
    """Semáforo de viabilidad por cliente (reglas_negocio.evaluar_semaforo)."""
    mostrar = {"VERDE": st.success, "AMARILLO": st.warning, "ROJO": st.error}[semaforo["semaforo"]]
    icono = {"VERDE": "🟢", "AMARILLO": "🟡", "ROJO": "🔴"}[semaforo["semaforo"]]
    candados = len(semaforo.get("candados") or [])
    mostrar(f"{icono} **Semáforo de viabilidad: {semaforo['semaforo']}**\n\n- " + "\n- ".join(semaforo["motivos"])
            + (f"\n\n🔒 {candados} candado(s) para observar en la etapa de consultas y observaciones (ver el Word)."
               if candados else ""))


def seccion_bases_manual(con, lic):
    """Subida manual de las bases (flujo principal o respaldo ante el HTTP 403 del SEACE).
    Devuelve los bytes del PDF si es válido; None si no se subió nada o fue rechazado."""
    with st.expander("📎 Bases PDF (subida manual)", expanded=True):
        st.caption("El SEACE suele bloquear la descarga automática (HTTP 403). Descarga las bases desde el SEACE "
                   "con tu navegador y súbelas aquí: se verifican (firma %PDF-, máx. 50 MB, SHA-256) y se analizan "
                   "con el mismo flujo seguro y caché. Si no subes nada, se intentará la descarga automática. "
                   "Debe ser el PDF digital (con texto): un escaneo en imagen se rechaza sin cobrar.")
        doc = servicios.documento_bases(con, lic["id"])
        if doc and servicios.url_segura(doc["url"]):
            st.link_button(f"Abrir en el SEACE: {doc['titulo'][:60]}", doc["url"])
        subido = st.file_uploader("Bases de la licitación (PDF, máx. 50 MB)", type=["pdf"], key=f"bases_{lic['id']}")
        if subido is None:
            return None
        try:
            pdf = lector_pdf.cargar_pdf_manual(subido.getvalue())
        except lector_pdf.ErrorPDF as e:
            st.error(f"PDF de bases rechazado: {e}")
            return None
        st.success(f"PDF válido · {len(pdf.datos) / (1024 * 1024):.1f} MB · SHA-256 {pdf.sha256[:16]}…")
        if database.obtener_analisis_por_hash(con, pdf.sha256):
            st.info("Estas bases ya fueron analizadas antes: se reutilizará ese análisis (no se gastará API).")
        return pdf.datos


def campo_nombres_pii(cliente) -> list:
    """Nombres del personal clave que deben ocultarse antes de enviar los CVs a la API (Ley N° 29733)."""
    texto = st.text_input("Nombres completos del personal clave a anonimizar (separados por coma)",
                          key=f"nombres_pii_{cliente['id']}_{nonce('servicio')}",
                          help="Opcional. Se ocultan en local el nombre completo y sus combinaciones (p. ej. «Juan "
                               "Pérez», «Ing. Pérez»), sin distinguir tildes. No se guardan ni se registran en logs. "
                               "Si alguno sigue apareciendo tras anonimizar, no se envía nada a la IA.")
    nombres = privacidad_pii.separar_nombres(texto)
    if nombres:
        st.caption(f"🔒 {len(nombres)} nombre(s) se ocultarán antes de enviar los CVs.")
    return nombres


def ejecutar_servicio(con, cliente, lic, tipo: str, pdf_bases=None, nombres=None) -> None:
    try:
        with st.spinner("Generando entregable…"):
            r = servicios.ejecutar_servicio(con, int(cliente["id"]), lic["id"], tipo, pdf_bases=pdf_bases,
                                            nombres_a_ocultar=nombres)
    except creditos.SaldoInsuficienteError as e:
        st.error(str(e))
    except (servicios.ServicioError, creditos.CreditosError) as e:
        st.error(str(e))
    except Exception:
        ref = registrar_error(f"Servicio {tipo} cliente={cliente['id']} licitacion={lic['id']}")
        st.error(f"Error interno inesperado (ref {ref}). Revisa logs/panel.log y el libro mayor del cliente.")
    else:
        st.session_state["_ultimo_entregable"] = {"cliente_id": cliente["id"], "nombre": r.nombre_archivo,
                                                  "contenido": r.contenido, "alertas": r.alertas,
                                                  "avisos": r.avisos, "semaforo": r.semaforo}
        origen = "desde caché" if r.desde_cache else "nuevo análisis"
        modo = " (SIMULADO)" if r.simulado else ""
        avanzar_nonce("servicio")
        flash(f"{servicios.NOMBRES[tipo]} generado{modo} — {origen}. Se cobraron {servicios.COSTOS[tipo]} crédito(s); "
              f"saldo actual: {r.saldo}.")
        st.rerun()


def seccion_entregables(con, cliente) -> None:
    entregables = database.entregables_de_cliente(con, cliente["id"])
    if not entregables:
        st.info("Este cliente aún no tiene entregables.")
        return
    for e in reversed(entregables):
        c1, c2 = st.columns([4, 1])
        c1.write(f"**{servicios.NOMBRES.get(e['tipo_entregable'], e['tipo_entregable'])}** · {e['licitacion_id']} · "
                 f"{a_lima(e['fecha'])}")
        try:
            datos = archivos.leer_entregable(cliente["id"], e["ruta_archivo"])
        except (FileNotFoundError, ValueError):
            c2.caption("Archivo no disponible")
            continue
        c2.download_button("Descargar", datos, file_name=e["ruta_archivo"].replace("\\", "/").rsplit("/", 1)[-1],
                           mime=MIME_DOCX, key=f"entregable_{e['id']}", on_click="ignore")


# =========================================================================== Módulo 4
def modulo_boveda(con) -> None:
    st.header("🔐 Bóveda de Perfil / CVs del Cliente")
    st.info("**Ley N° 29733 – Protección de Datos Personales.** Sube solo documentos de personal clave con el "
            "consentimiento de su titular y para la finalidad de preparar propuestas del cliente. Los archivos se "
            "guardan fuera de la base de datos, en una carpeta exclusiva del cliente, y pueden eliminarse a pedido "
            "del titular (derecho de cancelación).")
    cliente = selector_cliente(con, "boveda_cliente")
    if cliente is None:
        return
    cid = int(cliente["id"])

    with st.container(border=True):
        consentimiento = st.checkbox("Declaro que cuento con el consentimiento de los titulares de los datos personales.",
                                     key=f"consent_{cid}_{nonce('boveda')}")
        subidos = st.file_uploader("CVs o constancias (PDF, máx. 10 MB c/u)", type=["pdf"],
                                   accept_multiple_files=True, key=f"subida_{cid}_{nonce('boveda')}")
        if st.button("Guardar en la bóveda", type="primary", disabled=not (consentimiento and subidos)):
            guardados, errores = 0, []
            for archivo in subidos:
                try:
                    ruta = archivos.guardar_pdf_cliente(cid, archivo.name, archivo.getvalue())
                    logger().info("CV guardado cliente=%s archivo=%s", cid, ruta.name)
                    guardados += 1
                except archivos.ArchivoInvalidoError as e:
                    errores.append(f"{archivo.name}: {e}")
            avanzar_nonce("boveda")
            flash(f"{guardados} archivo(s) guardado(s)." + (" Rechazados: " + "; ".join(errores) if errores else ""),
                  "success" if not errores else "warning")
            st.rerun()

    st.caption("Al generar el borrador (Entrega de Valor → Servicios con crédito) puedes indicar los nombres "
               "completos del personal clave para que también se oculten antes de enviar los CVs a la IA.")
    st.subheader("Archivos del cliente")
    lista = archivos.listar_archivos_cliente(config.CARPETA_CVS, cid, ".pdf")
    if not lista:
        st.caption("Sin documentos.")
    por_borrar = st.session_state.get("_borrar_cv")
    for ruta in lista:
        info = ruta.stat()
        c1, c2, c3 = st.columns([4, 1, 1])
        fecha = datetime.fromtimestamp(info.st_mtime, TZ_LIMA).strftime("%d/%m/%Y %H:%M")
        c1.write(f"📄 {ruta.name} · {info.st_size / 1024:,.0f} KB · {fecha}")
        c2.download_button("Descargar", archivos.leer_archivo_cliente(config.CARPETA_CVS, cid, ruta.name),
                           file_name=ruta.name, mime="application/pdf", key=f"cv_dl_{ruta.name}",
                           on_click="ignore")
        if por_borrar == (cid, ruta.name):
            if c3.button("Confirmar", type="primary", key=f"cv_ok_{ruta.name}"):
                archivos.eliminar_archivo_cliente(config.CARPETA_CVS, cid, ruta.name)
                logger().info("CV eliminado cliente=%s archivo=%s", cid, ruta.name)
                st.session_state.pop("_borrar_cv", None)
                flash(f"Se eliminó {ruta.name}.")
                st.rerun()
        elif c3.button("Eliminar", key=f"cv_del_{ruta.name}"):
            st.session_state["_borrar_cv"] = (cid, ruta.name)
            st.rerun()


# =========================================================================== principal
MODULOS = {
    "📊 Dashboard y Recolector": modulo_dashboard,
    "👥 Clientes y Recargas": modulo_clientes,
    "🚀 Entrega de Valor": modulo_entrega,
    "🔐 Bóveda de CVs": modulo_boveda,
}


def main() -> None:
    auth.requerir_login()
    with st.sidebar:
        st.title("📋 Panel SEACE")
        modulo = st.radio("Módulo", list(MODULOS), label_visibility="collapsed")
        st.divider()
        st.caption(f"🕒 {ahora_lima():%d/%m/%Y %H:%M} (Lima)")
        st.caption("🧠 IA: " + ("simulada" if config.ia_simulada()
                               else f"{config.NOMBRES_PROVEEDOR[config.proveedor_ia()]} ({config.modelo_ia()})"))
        if st.button("🚪 Cerrar Sesión", width="stretch"):
            auth.cerrar_sesion()
            st.rerun()

    mostrar_flash()
    try:
        con = database.abrir()
    except Exception:
        ref = registrar_error("No se pudo abrir la base de datos")
        st.error(f"No se pudo abrir la base de datos (ref {ref}).")
        st.stop()
    try:
        MODULOS[modulo](con)
    except Exception:
        ref = registrar_error(f"Error en el módulo {modulo}")
        st.error(f"Ocurrió un error interno (ref {ref}). El detalle quedó en logs/panel.log.")
    finally:
        con.close()


main()
