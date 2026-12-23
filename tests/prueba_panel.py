"""prueba_panel.py - Prueba funcional del panel (Streamlit AppTest) en un entorno AISLADO.

Usa una copia temporal de data/seace.db, carpetas temporales y una contraseña de prueba:
no toca la base real, ni el libro mayor real, ni las carpetas privadas reales.

    python tests/prueba_panel.py
"""
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

PROYECTO = Path(__file__).resolve().parents[1]  # raíz del proyecto (tests/..)
if str(PROYECTO) not in sys.path:  # permite `python tests/prueba_panel.py` desde cualquier carpeta
    sys.path.insert(0, str(PROYECTO))
PANEL = PROYECTO / "frontend" / "panel_admin.py"
SANDBOX = Path(tempfile.mkdtemp(prefix="prueba_panel_"))
CLAVE = "clave-de-prueba-muy-segura-123"

# El entorno debe fijarse ANTES de importar config (lee las variables al importarse).
DB_REAL = PROYECTO / "data" / "seace.db"  # solo se LEE (copia por la API de backup) para tener licitaciones
# DATA_DIR y las variables de alertas vacías también los heredan los workers que el panel lanza en subproceso.
os.environ.update({"ADMIN_PANEL_PASSWORD": CLAVE, "MOCK_IA": "true", "DB_PATH": str(SANDBOX / "prueba.db"),
                   "PROVEEDOR_IA": "", "GEMINI_API_KEY": "",
                   "DATA_DIR": str(SANDBOX), "ALERTAS_HORARIO_SILENCIOSO": "", "TELEGRAM_BOT_TOKEN": "",
                   "ALERTAS_WEBHOOK_URL": "", "ALERTAS_WEBHOOK_SECRETO": ""})
os.environ.pop("ANTHROPIC_API_KEY", None)

from backend import config  # noqa: E402

config.DATA_DIR = SANDBOX
config.DB_PATH = SANDBOX / "prueba.db"
config.CARPETA_BORRADORES = SANDBOX / "borradores_clientes"
config.CARPETA_CVS = SANDBOX / "cvs_privados"
config.CARPETA_LOGS = SANDBOX / "logs"
for carpeta in (config.CARPETA_BORRADORES, config.CARPETA_CVS):
    carpeta.mkdir()
VERSION_ORIGEN = 0
if DB_REAL.exists():  # copia consistente de las licitaciones reales
    with sqlite3.connect(f"file:{DB_REAL.as_posix()}?mode=ro", uri=True) as origen, \
            sqlite3.connect(config.DB_PATH) as destino:
        VERSION_ORIGEN = origen.execute("PRAGMA user_version").fetchone()[0]
        origen.backup(destino)
    destino.close()
    origen.close()

from streamlit.testing.v1 import AppTest  # noqa: E402

from backend import archivos  # noqa: E402
from backend import auth  # noqa: E402
from backend import cerebro_ia  # noqa: E402
from backend import creditos  # noqa: E402
from backend import lector_pdf  # noqa: E402
from backend import database  # noqa: E402
from backend import servicios  # noqa: E402
from backend import utilidades  # noqa: E402

fallos = 0


def verificar(condicion, mensaje):
    global fallos
    print(f"  [{'OK' if condicion else 'FALLA'}] {mensaje}")
    fallos += 0 if condicion else 1


def sin_excepciones(at, paso):
    if at.exception:
        verificar(False, f"{paso}: excepción {[e.value for e in at.exception]}")


def textos(at, tipo):
    return [e.value for e in getattr(at, tipo)]


def widget(lista, inicio_etiqueta):
    return next(w for w in lista if w.label.startswith(inicio_etiqueta))


def login(at, clave):
    at.text_input[0].input(clave)
    at.button[0].click()
    return at.run()


def ir_a(at, modulo):
    at.sidebar.radio[0].set_value(modulo)
    return at.run()


def crear_pdf(paginas: list) -> bytes:
    import pymupdf
    doc = pymupdf.open()
    for texto in paginas:
        doc.new_page().insert_textbox(pymupdf.Rect(50, 50, 550, 800), texto, fontsize=9)
    datos = doc.tobytes()
    doc.close()
    return datos


class ClienteIAFalso:
    """Imita client.messages.stream(**kw) del SDK de Anthropic: no se gasta saldo de API."""

    def __init__(self, licitacion_id):
        self.licitacion_id, self.llamadas = licitacion_id, []
        self.messages = self

    def stream(self, **kw):
        self.llamadas.append(kw)
        con = database.abrir()
        try:
            analisis = servicios._analisis_simulado(con, database.obtener_licitacion(con, self.licitacion_id))
        finally:
            con.close()
        analisis.pop("_metadatos", None)  # la IA real nunca devuelve metadatos internos
        es_analisis = kw["output_config"]["format"]["schema"] is cerebro_ia.ESQUEMA_ANALISIS
        datos = analisis if es_analisis else servicios._borrador_simulado(analisis, 1)
        msg = SimpleNamespace(content=[SimpleNamespace(type="text", text=json.dumps(datos, ensure_ascii=False))],
                              stop_reason="end_turn", usage=SimpleNamespace(input_tokens=10, output_tokens=5))
        return _Flujo(msg)


class _Flujo:
    def __init__(self, msg):
        self.msg = msg

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get_final_message(self):
        return self.msg


def saldo(cid):
    con = database.abrir()
    try:
        return creditos.obtener_saldo(cid, con=con), creditos.verificar_cuadre(cid, con=con)
    finally:
        con.close()


def main():
    print(f"Sandbox: {SANDBOX}")
    at = AppTest.from_file(str(PANEL), default_timeout=120)

    print("\n1) Acceso")
    at.run()
    sin_excepciones(at, "inicio")
    verificar(len(at.sidebar.radio) == 0 and at.text_input[0].label == "Contraseña", "sin login no se ve el panel")
    for _ in range(auth.MAX_INTENTOS):
        login(at, "incorrecta")
    verificar(any("Demasiados intentos" in t for t in textos(at, "error")), "5 fallos => bloqueo temporal")
    at.run()
    verificar(at.button[0].disabled and len(at.sidebar.radio) == 0, "durante el bloqueo el botón Ingresar está deshabilitado")
    nueva = AppTest.from_file(str(PANEL), default_timeout=120).run()
    verificar(nueva.button[0].disabled, "una sesión NUEVA (otra pestaña) también queda bloqueada (contador global)")
    auth._global.update(fallos=0, bloqueado_hasta=0.0)  # simula que pasaron los 60 s
    at.session_state["_auth_bloqueado_hasta"] = 0.0
    at.run()
    login(at, CLAVE)
    sin_excepciones(at, "login")
    verificar(len(at.sidebar.radio) == 1, "clave correcta tras el bloqueo => acceso")

    print("\n2) Dashboard")
    metricas = {m.label: m.value for m in at.metric}
    verificar(metricas.get("Licitaciones en BD") not in (None, "0"), f"métricas: {metricas}")
    widget(at.text_input, "Palabra clave").input("puente")
    at.run()
    sin_excepciones(at, "buscador")
    verificar(len(at.dataframe) >= 1, "buscador por palabra clave devuelve resultados")

    print("\n3) Clientes y recargas")
    ir_a(at, "👥 Clientes y Recargas")
    widget(at.text_input, "RUC").input("123")
    widget(at.text_input, "Razón social").input("Constructora Piloto S.A.C.")
    widget(at.button, "Registrar cliente").click()
    at.run()
    verificar(any("11 dígitos" in t for t in textos(at, "error")), "RUC inválido rechazado")
    widget(at.text_input, "RUC").input("20123456789")
    widget(at.text_area, "Palabras clave").input("puente, supervisión, carretera")
    at.selectbox(key="nuevo_regimen").set_value("RUC10_RHE")  # inválido para un RUC 20
    widget(at.button, "Registrar cliente").click()
    at.run()
    verificar(any("RUC 20" in t and "recibos por honorarios" in t for t in textos(at, "error")),
              "RUC 20 + régimen RHE rechazado (una persona jurídica no emite recibos por honorarios)")
    at.selectbox(key="nuevo_regimen").set_value("RUC20_FACTURA")
    at.multiselect(key="nuevo_capitulos").set_value(["SERVICIOS", "EJECUCION_OBRAS"])
    at.number_input(key="nuevo_experiencia").set_value(250_000)
    widget(at.button, "Registrar cliente").click()
    at.run()
    sin_excepciones(at, "registro")
    verificar(any("registrado con 0 créditos" in t for t in textos(at, "success")), "cliente registrado con 0 créditos")
    con = database.abrir()
    fila = con.execute("SELECT * FROM clientes WHERE ruc = '20123456789'").fetchone()
    cid = fila["id"]
    version = con.execute("PRAGMA user_version").fetchone()[0]
    con.close()
    verificar((fila["regimen_tributario"], fila["capitulos_rnp"], fila["experiencia_acumulada_soles"])
              == ("RUC20_FACTURA", '["SERVICIOS", "EJECUCION_OBRAS"]', 250_000),
              "el formulario guarda el perfil Ley 32069 (régimen, capítulos RNP, experiencia)")
    verificar(version == database.ESQUEMA_VERSION == 3, f"la copia de la base quedó en el esquema v{version}")
    if 1 <= VERSION_ORIGEN < 3:
        verificar(len(list(SANDBOX.glob("prueba.db.bak-*"))) == 1, f"migración v{VERSION_ORIGEN} -> v3 con respaldo previo")

    widget(at.number_input, "Créditos a recargar").set_value(10)
    widget(at.button, "Recargar").click()
    at.run()
    verificar(any("Nota es obligatorio" in t or "nota es obligatorio" in t for t in textos(at, "error")), "recarga sin nota rechazada")
    widget(at.number_input, "Créditos a recargar").set_value(10)
    widget(at.text_input, "Nota").input("Recarga Yape #12345 - Plan Básico")
    widget(at.button, "Recargar").click()
    at.run()
    sin_excepciones(at, "recarga")
    verificar(saldo(cid)[0] == 10, "recarga de 10 aplicada")

    print("\n3b) Alertas automáticas (consentimiento + simulacro)")
    chat = "8642097531"
    at.selectbox(key="alertas_cliente").set_value(cid)
    at.run()
    at.text_input(key=f"alertas_chat_{cid}").input(chat)
    widget(at.button, "Guardar alertas").click()
    at.run()
    verificar(any("consentimiento expreso" in t for t in textos(at, "error")), "sin consentimiento no se guarda el chat")
    at.checkbox(key=f"alertas_ok_{cid}").check()
    widget(at.button, "Guardar alertas").click()
    at.run()
    sin_excepciones(at, "alertas")
    verificar(any("activadas" in t for t in textos(at, "success")), "alertas activadas con consentimiento")
    con = database.abrir()
    fila = database.obtener_cliente(con, cid)
    con.close()
    verificar(fila["telegram_chat_id"] == chat and fila["alertas_consentimiento_en"], "chat y fecha de consentimiento guardados")

    ir_a(at, "📊 Dashboard y Recolector")
    verificar(at.checkbox(key="alertas_simulacro").value, "el simulacro viene marcado por defecto")
    widget(at.button, "📣 Disparar alertas pendientes").click()
    at.run()
    sin_excepciones(at, "alertador")
    salida = "\n".join(c.value for c in at.code)
    verificar("SIMULACRO" in salida and "Clientes con alertas activas" in salida,
              "el botón lanza el alertador en modo --dry-run (proceso aparte)")
    con = database.abrir()
    registradas = con.execute("SELECT COUNT(*) FROM alertas_enviadas").fetchone()[0]
    con.close()
    verificar(registradas == 0, "el simulacro no registra alertas")
    ruta_log = config.CARPETA_LOGS / "panel.log"
    log = ruta_log.read_text(encoding="utf-8") if ruta_log.exists() else ""
    verificar(chat not in log and chat not in salida, "el chat_id no aparece en el log ni en la salida")
    verificar("Alertador lanzado desde el panel (simulacro=True" in log, "el disparo queda registrado en logs/panel.log")
    ir_a(at, "👥 Clientes y Recargas")

    print("\n4) Entrega de valor")
    ir_a(at, "🚀 Entrega de Valor")
    sin_excepciones(at, "entrega")
    widget(at.button, "Buscar cruces").click()
    at.run()
    mensaje = at.code[0].value if at.code else ""
    verificar("Constructora Piloto" in mensaje, f"cruces + mensaje WhatsApp generado ({mensaje.count('*') // 2} marcas)")

    def servicio(tipo, boton):
        widget(at.checkbox, f"Confirmo el cobro de {servicios.COSTOS[tipo]}").check()
        at.run()
        widget(at.button, boton).click()
        return at.run()

    servicio("ANALISIS_BASES", "Analizar Bases")
    sin_excepciones(at, "análisis")
    verificar(any("generado (SIMULADO) — nuevo análisis" in t for t in textos(at, "success")), "análisis simulado generado")
    servicio("ANALISIS_BASES", "Analizar Bases")
    verificar(any("desde caché" in t for t in textos(at, "success")), "2° análisis: usa caché y cobra igual")
    servicio("BORRADOR_WORD", "Generar Borrador")
    sin_excepciones(at, "borrador")
    s, cuadre = saldo(cid)
    verificar(s == 10 - 1 - 1 - 3 and cuadre["cuadra"], f"saldo 5 tras 1+1+3 créditos y cuadra ({cuadre})")
    docx = list((config.CARPETA_BORRADORES / f"cliente_{cid}").glob("*.docx"))
    verificar(len(docx) == 3 and all(p.read_bytes()[:2] == b"PK" for p in docx), "3 .docx válidos en la carpeta del cliente")
    verificar(len(at.get("download_button")) >= 1, "botón de descarga habilitado")

    original = servicios._docx
    servicios._docx = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("falla simulada"))
    try:
        servicio("BORRADOR_WORD", "Generar Borrador")
    finally:
        servicios._docx = original
    s, cuadre = saldo(cid)
    verificar(any("reembolsaron 3" in t for t in textos(at, "error")) and s == 5 and cuadre["reembolsos"] == 3,
              f"falla => reembolso automático (saldo {s}, reembolsos {cuadre['reembolsos']})")
    verificar(not any("falla simulada" in t for t in textos(at, "error")), "el error interno no se muestra crudo")

    print("\n4b) Subida manual de bases ante HTTP 403 + nombres a ocultar (modo real con IA falsa)")
    lic_id = at.selectbox(key="licitacion_servicio").value
    bases = crear_pdf(["Bases integradas subidas por el operador. Requisitos de calificación. " * 5] * 2)
    archivos.guardar_pdf_cliente(cid, "perfil.pdf", crear_pdf([
        "PERFIL PROFESIONAL\nIngeniera Sanitaria con 10 años de experiencia. "
        "Referencias: la ingeniera Rosa Elena Mamani Condori supervisó la planta; la Ing. Mamani lideró el equipo."]))
    ia = ClienteIAFalso(lic_id)
    descargas = []

    def descarga_bloqueada(url, **kw):
        descargas.append(url)
        raise lector_pdf.ErrorDescarga("El servidor respondió HTTP 403.")

    subida = {"datos": bases}

    def uploader_falso(etiqueta, *a, **k):  # AppTest no puede interactuar con st.file_uploader
        if etiqueta.startswith("Bases") and subida["datos"] is not None:
            return SimpleNamespace(name="bases.pdf", getvalue=lambda: subida["datos"])
        return [] if k.get("accept_multiple_files") else None

    import streamlit
    originales = (streamlit.file_uploader, cerebro_ia.crear_cliente, lector_pdf.descargar_pdf)
    streamlit.file_uploader, cerebro_ia.crear_cliente, lector_pdf.descargar_pdf = uploader_falso, (lambda: ia), descarga_bloqueada
    os.environ.update({"MOCK_IA": "false", "ANTHROPIC_API_KEY": "sk-ant-prueba-falsa"})  # nunca se usa: IA falsa
    try:
        at.run()
        sin_excepciones(at, "subida manual")
        verificar(any(t.startswith("PDF válido") and "SHA-256" in t for t in textos(at, "success")),
                  "el PDF subido se valida (%PDF-, tamaño, SHA-256) y se muestra")
        servicio("ANALISIS_BASES", "Analizar Bases")
        sin_excepciones(at, "análisis con PDF subido")
        verificar(any("generado — nuevo análisis" in t for t in textos(at, "success")) and len(ia.llamadas) == 1,
                  "análisis REAL con el PDF subido (IA falsa, sin gastar API)")
        verificar(not descargas, "con PDF subido no se intenta la descarga del SEACE")
        con = database.abrir()
        fila = con.execute("SELECT hash_pdf FROM analisis_bases_cache WHERE licitacion_id = ?", (lic_id,)).fetchone()
        con.close()
        verificar(fila["hash_pdf"] == hashlib.sha256(bases).hexdigest(),
                  "caché indexada por licitación + SHA-256 del PDF subido (reemplaza el MOCK:)")

        at.run()
        verificar(any("ya fueron analizadas" in t for t in textos(at, "info")), "re-subir el mismo PDF avisa que no gastará API")

        subida["datos"] = None  # sin subida: la descarga da 403 y se reutiliza el análisis guardado
        at.run()
        widget(at.text_input, "Nombres completos del personal clave").input("Rosa Elena Mamani Condori, ")
        at.run()
        verificar(any("1 nombre(s) se ocultarán" in c.value for c in at.caption), "el campo de nombres se interpreta")
        servicio("BORRADOR_WORD", "Generar Borrador")
        sin_excepciones(at, "borrador con nombres")
        enviado = ia.llamadas[-1]["messages"][0]["content"] if len(ia.llamadas) == 2 else ""
        verificar(enviado and "Mamani" not in enviado and "Rosa Elena" not in enviado and "Ingeniera Sanitaria" in enviado,
                  "los nombres indicados no salen hacia la API; el resto del CV sí")
        verificar(any("403" in t for t in textos(at, "warning")), "403 sin subida => aviso y se usa el análisis guardado")
        s, cuadre = saldo(cid)
        verificar(s == 5 - 1 - 3 and cuadre["cuadra"], f"cobros correctos tras el flujo híbrido (saldo {s})")

        subida["datos"] = b"<html>Sesion expirada</html>"
        at.run()
        verificar(any("PDF de bases rechazado" in t for t in textos(at, "error")), "un HTML disfrazado de PDF se rechaza")
    finally:
        streamlit.file_uploader, cerebro_ia.crear_cliente, lector_pdf.descargar_pdf = originales
        os.environ.update({"MOCK_IA": "true"})
        os.environ.pop("ANTHROPIC_API_KEY", None)
    log = config.CARPETA_LOGS / "panel.log"
    verificar(not log.exists() or "Mamani" not in log.read_text(encoding="utf-8"), "los nombres no quedan en el log")

    print("\n4c) Motor de reglas Ley 32069: semáforo y entidades excluidas")
    at.run()
    avisos = textos(at, "success") + textos(at, "warning") + textos(at, "error")
    verificar(any("Semáforo de viabilidad" in t for t in avisos), "tras el servicio se muestra el semáforo de viabilidad")
    lic = None
    con = database.abrir()
    try:
        lic = database.obtener_licitacion(con, lic_id)
        movimientos = len(database.movimientos_de_cliente(con, cid))
    finally:
        con.close()
    cruces_previos = (at.session_state[f"_cruces_{cid}"][0]
                      if f"_cruces_{cid}" in at.session_state else [])
    excluir = [lic["entidad"]] + [c["entidad"] for c in cruces_previos[:1]]

    ir_a(at, "👥 Clientes y Recargas")
    at.selectbox(key="perfil_cliente").set_value(cid)
    at.run()
    at.text_area(key=f"perfil_{cid}_entidades").input("\n".join(excluir))
    widget(at.button, "Guardar perfil").click()
    at.run()
    sin_excepciones(at, "perfil")
    verificar(any("Perfil de Constructora Piloto" in t for t in textos(at, "success")), "perfil Ley 32069 editado desde el panel")
    con = database.abrir()
    guardadas = json.loads(database.obtener_cliente(con, cid)["entidades_excluidas"])
    con.close()
    verificar(lic["entidad"] in guardadas, f"entidades excluidas guardadas ({len(guardadas)})")

    ir_a(at, "🚀 Entrega de Valor")
    at.selectbox(key="licitacion_servicio").set_value(lic_id)
    at.run()
    docx_antes = len(list((config.CARPETA_BORRADORES / f"cliente_{cid}").glob("*.docx")))
    servicio("ANALISIS_BASES", "Analizar Bases")
    sin_excepciones(at, "servicio a entidad excluida")
    verificar(any("Entidad excluida por regla de impedimento/jurisdicción" in t and "no se cobró" in t
                  for t in textos(at, "error")), "servicio a una entidad excluida: bloqueado con el motivo")
    con = database.abrir()
    try:
        s, cuadre = creditos.obtener_saldo(cid, con=con), creditos.verificar_cuadre(cid, con=con)
        verificar(len(database.movimientos_de_cliente(con, cid)) == movimientos and s == 1 and cuadre["cuadra"],
                  f"sin cobro ni asientos nuevos en el libro mayor (saldo {s})")
    finally:
        con.close()
    verificar(len(list((config.CARPETA_BORRADORES / f"cliente_{cid}").glob("*.docx"))) == docx_antes,
              "no se generó ningún entregable")
    if cruces_previos:
        widget(at.button, "Buscar cruces").click()
        at.run()
        verificar(any("descartada(s) por el motor de reglas" in c.value for c in at.caption),
                  "los cruces de una entidad excluida se descartan y se informan")
        verificar(cruces_previos[0]["titulo"] not in (at.code[0].value if at.code else ""),
                  "una convocatoria descartada no aparece en el mensaje de WhatsApp")
    else:
        print("  [--] sin cruces recientes en la base copiada: se omite la verificación de cruces descartados")

    print("\n5) Libro mayor y exportación")
    ir_a(at, "👥 Clientes y Recargas")
    at.selectbox(key="libro_cliente").set_value(cid)
    at.run()
    sin_excepciones(at, "libro mayor")
    verificar(any("Cuadra" in t for t in textos(at, "success")), "visor del libro mayor muestra el cuadre")
    import pandas as pd
    csv = utilidades.a_csv(pd.DataFrame([{"Descripción": "=HYPERLINK(\"http://x\")", "Cantidad": -3}]))
    verificar(b"'=HYPERLINK" in csv and b"-3" in csv, "CSV neutraliza fórmulas y conserva números negativos")

    print("\n6) Bóveda y path traversal")
    pdf = b"%PDF-1.4\n%prueba\n"
    ruta = archivos.guardar_pdf_cliente(cid, "../../..\\Windows\\CV José (final).PDF", pdf)
    verificar(ruta.parent == config.CARPETA_CVS / f"cliente_{cid}" and ruta.name.endswith("_CV_Jose_final.pdf"),
              f"nombre saneado y dentro de la carpeta del cliente: {ruta.name}")
    for nombre, datos, desc in [("x.pdf", b"MZ\x90\x00", "un .exe renombrado a .pdf"),
                                ("x.pdf", b"", "un archivo vacío")]:
        try:
            archivos.guardar_pdf_cliente(cid, nombre, datos)
            verificar(False, f"rechaza {desc}")
        except archivos.ArchivoInvalidoError:
            verificar(True, f"rechaza {desc}")
    for intento in ["../cliente_999/x.pdf", "..\\..\\prueba.db", str(config.DB_PATH)]:
        try:
            archivos.leer_archivo_cliente(config.CARPETA_CVS, cid, intento)
            verificar(False, f"bloquea lectura de {intento!r}")
        except (ValueError, FileNotFoundError):
            verificar(True, f"bloquea lectura de {intento!r}")
    try:
        archivos.leer_entregable(cid, "prueba.db")
        verificar(False, "un entregable no puede apuntar a la base de datos")
    except ValueError:
        verificar(True, "un entregable no puede apuntar a la base de datos")
    ir_a(at, "🔐 Bóveda de CVs")
    sin_excepciones(at, "bóveda")
    verificar(any(ruta.name in m.value for m in at.markdown), "la bóveda lista el PDF del cliente")

    print("\n7) Zona horaria y cierre de sesión")
    verificar(utilidades.a_lima("2026-12-14 22:05:33") == "14/12/2026 17:05", "UTC 22:05 => Lima 17:05")
    verificar(utilidades.a_lima("2026-12-07T23:04:00-05:00") == "07/12/2026 23:04", "fecha OCDS con zona se respeta")
    widget(at.sidebar.button, "🚪 Cerrar Sesión").click()
    at.run()
    verificar(len(at.sidebar.radio) == 0 and "_auth_ok" not in at.session_state, "cerrar sesión limpia el estado")

    print(f"\n{'TODO OK' if fallos == 0 else f'{fallos} VERIFICACIÓN(ES) FALLIDA(S)'}")
    return 1 if fallos else 0


if __name__ == "__main__":
    inicio = time.time()
    try:
        codigo = main()
    finally:
        import logging
        logging.shutdown()
        shutil.rmtree(SANDBOX, ignore_errors=True)
    print(f"({time.time() - inicio:.0f}s)")
    sys.exit(codigo)
