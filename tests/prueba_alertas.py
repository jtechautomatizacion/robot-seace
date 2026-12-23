"""prueba_alertas.py - Tests del worker de alertas (workers/alertador.py) SIN enviar mensajes reales.

Cubre: migración v3 (tabla alertas_enviadas, consentimiento y chat en clientes, triggers de auditoría), alta y
baja de alertas (Ley N° 29733), modo --dry-run (en proceso y por consola), envío por Telegram y webhook con una
capa HTTP falsa, bloqueo de duplicados (idempotencia), exclusión de entidades impedidas y de bienes/obras para
RUC 10 RHE, reintentos (429, 5xx, red), estado incierto, horario silencioso, que ningún secreto llegue al log y
el cronograma (VENCIDA nunca se alerta; URGENTE con < 48 h lleva su etiqueta y va primero).

    python tests/prueba_alertas.py
Usa una base y carpetas temporales: no toca data/seace.db ni envía nada a Telegram ni a ningún webhook.
"""
import hashlib
import hmac
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

_RAIZ = str(Path(__file__).resolve().parents[1])
if _RAIZ not in sys.path:  # permite `python tests/prueba_alertas.py` desde cualquier carpeta
    sys.path.insert(0, _RAIZ)

SANDBOX = Path(tempfile.mkdtemp(prefix="prueba_alertas_"))
VARIABLES_ALERTAS = ("TELEGRAM_BOT_TOKEN", "ALERTAS_WEBHOOK_URL", "ALERTAS_WEBHOOK_SECRETO")
# Antes de importar config: las variables vacías impiden que un .env real (con un token de verdad) se cuele.
os.environ.update({"MOCK_IA": "true", "DB_PATH": str(SANDBOX / "prueba.db"), "DATA_DIR": str(SANDBOX),
                   "PROVEEDOR_IA": "", "GEMINI_API_KEY": "",
                   "ALERTAS_HORARIO_SILENCIOSO": "", **{v: "" for v in VARIABLES_ALERTAS}})
os.environ.pop("ANTHROPIC_API_KEY", None)

from backend import config  # noqa: E402

config.DATA_DIR = SANDBOX
config.DB_PATH = SANDBOX / "prueba.db"
config.CARPETA_BORRADORES = SANDBOX / "borradores_clientes"
config.CARPETA_CVS = SANDBOX / "cvs_privados"
config.CARPETA_LOGS = SANDBOX / "logs"

import requests  # noqa: E402

from backend import creditos  # noqa: E402
from backend import database  # noqa: E402
from backend import reglas_negocio  # noqa: E402
from backend import servicios  # noqa: E402
from backend.utilidades import ahora_lima  # noqa: E402
from workers import alertador  # noqa: E402
from workers import ocds  # noqa: E402

TOKEN = "123456789:AAH-token-de-prueba_NO-REAL"
CHAT = "987654321"
WEBHOOK = "https://n8n.ejemplo.pe/webhook/ruta-secreta-abc123"
SECRETO_WEBHOOK = "firma-de-prueba-xyz"
ENTIDAD_IMPEDIDA = "MUNICIPALIDAD PROVINCIAL DE HUANCAYO"
RUTA_LOG = config.CARPETA_LOGS / "panel.log"


def iso(horas_desde_ahora: float) -> str:
    return (ahora_lima() + timedelta(hours=horas_desde_ahora)).isoformat(timespec="seconds")


def release(ocid, titulo, entidad, entidad_id, descripcion, categoria="services", dias_atras=1,
            registro=None, consultas_fin=None):
    """registro=(inicio, fin) -> tender.tenderPeriod; consultas_fin -> tender.enquiryPeriod.endDate (ISO)."""
    fecha = (ahora_lima() - timedelta(days=dias_atras)).isoformat(timespec="seconds")
    tender = {"title": titulo, "description": descripcion, "datePublished": fecha,
              "mainProcurementCategory": categoria, "value": {"amount": 250_000, "currency": "PEN"},
              "documents": [{"id": "d1", "url": f"https://prod1.seace.gob.pe/bases/{ocid}.pdf", "format": "pdf",
                             "documentType": "biddingDocuments", "title": "Bases Administrativas"}]}
    if registro:
        tender["tenderPeriod"] = {"startDate": registro[0], "endDate": registro[1]}
    if consultas_fin:
        tender["enquiryPeriod"] = {"startDate": fecha, "endDate": consultas_fin}
    return ocds.parsear_release({"ocid": ocid, "date": fecha, "buyer": {"id": entidad_id, "name": entidad},
                                 "tender": tender})


class HTTPFalso:
    """Sustituye alertador._http_post: guarda cada llamada y responde según una cola (por defecto 200 OK)."""

    def __init__(self, *respuestas):
        self.respuestas, self.llamadas = list(respuestas), []

    def __call__(self, url, **kw):
        self.llamadas.append(SimpleNamespace(url=url, **kw))
        r = self.respuestas.pop(0) if self.respuestas else 200
        if isinstance(r, Exception):
            raise r
        if isinstance(r, tuple):
            codigo, cuerpo = r
        else:
            codigo, cuerpo = r, {"ok": 200 <= r < 300}
        return SimpleNamespace(status_code=codigo, json=lambda: cuerpo, headers={})


def leer_log() -> str:
    return RUTA_LOG.read_text(encoding="utf-8") if RUTA_LOG.exists() else ""


class BaseAlertas(unittest.TestCase):
    rucs = iter(range(20500000001, 20500099999))

    @classmethod
    def setUpClass(cls):
        cls.con = database.abrir()
        with database.transaccion(cls.con):
            for datos in (
                release("ocds-al-1", "CP-SER-1-2026-MDCH", "MUNICIPALIDAD DISTRITAL DE CHILCA", "E1",
                        "Servicio de supervisión de mantenimiento vial"),
                release("ocds-al-2", "CP-SER-2-2026 *urgente* <A&B>", "GOBIERNO REGIONAL DE JUNÍN", "E2",
                        "Supervisión de obra de saneamiento"),
                release("ocds-al-3", "CP-SER-3-2026-MPH", ENTIDAD_IMPEDIDA, "E3", "Supervisión del mercado central"),
                release("ocds-al-4", "LP-OBR-4-2026", "PROVIAS DESCENTRALIZADO", "E4",
                        "Ejecución y supervisión de obra de puente", categoria="works"),
                release("ocds-al-viejo", "CP-SER-9-2025", "MUNICIPALIDAD DISTRITAL DE CHILCA", "E1",
                        "Supervisión antigua", dias_atras=20),
                *(release(f"ocds-lote-{n}", f"CP-LOTE-{n}-2026", "MUNICIPALIDAD DISTRITAL DE CHILCA", "E1",
                          "Limpieza de canales de regadío") for n in range(1, 8)),
                # cronograma (rubro «topografía», que no usa ninguna otra prueba)
                release("ocds-cr-vencida", "CP-TOPO-VENCIDA", "MUNICIPALIDAD DISTRITAL DE CHILCA", "E1",
                        "Levantamiento de topografía", registro=(iso(-72), iso(-2)), consultas_fin=iso(-30)),
                release("ocds-cr-normal", "CP-TOPO-NORMAL", "MUNICIPALIDAD DISTRITAL DE CHILCA", "E1",
                        "Servicio de topografía catastral", consultas_fin=iso(24 * 5)),
                release("ocds-cr-urgente", "CP-TOPO-URGENTE", "GOBIERNO REGIONAL DE JUNÍN", "E2",
                        "Estudio de topografía", consultas_fin=iso(20)),
                # marcador del OECE: tenderPeriod con inicio = fin a las 00:00 del día de la convocatoria
                release("ocds-cr-marcador", "CP-TOPO-MARCADOR", "GOBIERNO REGIONAL DE JUNÍN", "E2",
                        "Topografía de canales", registro=(iso(-30), iso(-30)), consultas_fin=iso(24 * 4)),
            ):
                database.upsert_licitacion(cls.con, datos)

    @classmethod
    def tearDownClass(cls):
        cls.con.close()

    def setUp(self):
        for v in VARIABLES_ALERTAS:
            os.environ[v] = ""
        self.http = HTTPFalso()
        self.esperas = []
        self._originales = (alertador._http_post, alertador._dormir)
        alertador._http_post = self.http
        alertador._dormir = self.esperas.append
        self.salida = []

    def tearDown(self):
        alertador._http_post, alertador._dormir = self._originales
        for v in VARIABLES_ALERTAS:
            os.environ[v] = ""

    def nuevo_cliente(self, rubro="supervisión", chat=CHAT, consentimiento=True, ruc=None, **perfil):
        cid = database.crear_cliente(self.con, "Consultora Andina S.A.C.", ruc or str(next(self.rucs)), rubro, **perfil)
        database.actualizar_alertas_cliente(self.con, cid, telegram_chat_id=chat if consentimiento else None,
                                            consentimiento=consentimiento)
        return cid

    def ejecutar(self, cid, **kw):
        return alertador.ejecutar(self.con, cliente_id=cid, salida=self.salida.append, **kw)

    def filas(self, cid):
        return {(f["ocid"], f["canal"]): f for f in self.con.execute(
            "SELECT * FROM alertas_enviadas WHERE cliente_id = ?", (cid,))}


# =========================================================================== esquema v3
class TestMigracionV3(unittest.TestCase):
    def test_migra_v2_con_respaldo_y_auditoria_protegida(self):
        ruta = SANDBOX / "migracion_v2.db"
        con = database.conectar(ruta)
        with database.transaccion(con):  # base v2 tal como estaba antes de este cambio
            for sql in database.ESQUEMA + database.MIGRACIONES[2]:
                con.execute(sql)
            con.execute("PRAGMA user_version = 2")
            con.execute("INSERT INTO clientes (nombre_empresa, ruc) VALUES ('Empresa S.A.C.', '20123456780')")
            database.upsert_licitacion(con, release("ocds-mig-1", "CP-1", "ENTIDAD", "E9", "Supervisión"))
        creditos.recargar_creditos(1, 4, "Recarga en v2", con=con)
        con.close()

        with redirect_stdout(io.StringIO()):
            con = database.abrir(ruta)
        try:
            self.assertEqual(con.execute("PRAGMA user_version").fetchone()[0], 3)
            fila = database.obtener_cliente(con, 1)
            self.assertEqual((fila["telegram_chat_id"], fila["alertas_consentimiento_en"]), (None, None),
                             "nadie queda suscrito por migrar: hace falta consentimiento")
            self.assertEqual(creditos.obtener_saldo(1, con=con), 4)
            self.assertTrue(creditos.verificar_cuadre(1, con=con)["cuadra"])
            respaldos = list(SANDBOX.glob("migracion_v2.db.bak-*"))
            self.assertEqual(len(respaldos), 1, "respaldo antes de migrar")
            with sqlite3.connect(respaldos[0]) as copia:
                self.assertEqual(copia.execute("PRAGMA user_version").fetchone()[0], 2)
            copia.close()

            for sql in ("UPDATE clientes SET telegram_chat_id = '123'",  # chat sin consentimiento
                        "UPDATE clientes SET alertas_consentimiento_en = CURRENT_TIMESTAMP, telegram_chat_id = '12a'"):
                with self.subTest(sql=sql), self.assertRaises(sqlite3.IntegrityError):
                    con.execute(sql)
            con.execute("INSERT INTO alertas_enviadas (cliente_id, ocid, canal, estado) VALUES (1, 'ocds-mig-1', 'TELEGRAM', 'ENVIADA')")
            for sql in ("INSERT INTO alertas_enviadas (cliente_id, ocid, canal, estado) VALUES (1, 'ocds-mig-1', 'TELEGRAM', 'ERROR')",
                        "INSERT INTO alertas_enviadas (cliente_id, ocid, canal, estado) VALUES (1, 'ocds-mig-1', 'SMS', 'ERROR')",
                        "UPDATE alertas_enviadas SET estado = 'ERROR'",
                        "DELETE FROM alertas_enviadas"):
                with self.subTest(sql=sql), self.assertRaises(sqlite3.DatabaseError):
                    con.execute(sql)
            con.execute("INSERT INTO alertas_enviadas (cliente_id, ocid, canal, estado) VALUES (1, 'ocds-mig-1', 'WEBHOOK', 'ERROR')")
            con.execute("UPDATE alertas_enviadas SET estado = 'ENVIANDO' WHERE canal = 'WEBHOOK'")  # ERROR sí se reintenta
            with self.assertRaises(sqlite3.DatabaseError):
                con.execute("UPDATE alertas_enviadas SET ocid = 'otro' WHERE canal = 'WEBHOOK'")
        finally:
            con.close()
        database.abrir(ruta).close()  # idempotente
        self.assertEqual(len(list(SANDBOX.glob("migracion_v2.db.bak-*"))), 1)

    def test_base_nueva_nace_en_v3(self):
        con = database.abrir(SANDBOX / "nueva_v3.db")
        try:
            self.assertEqual(con.execute("PRAGMA user_version").fetchone()[0], database.ESQUEMA_VERSION)
            self.assertEqual(database.ESQUEMA_VERSION, 3)
            self.assertIn("alertas_enviadas", {r[0] for r in con.execute("SELECT name FROM sqlite_master")})
        finally:
            con.close()


# =========================================================================== consentimiento
class TestConsentimiento(BaseAlertas):
    def test_alta_baja_y_validaciones(self):
        cid = self.nuevo_cliente(consentimiento=False)
        with self.assertRaises(ValueError):
            database.actualizar_alertas_cliente(self.con, cid, telegram_chat_id=CHAT, consentimiento=False)
        for invalido in ("abc", "12 34", "-", "1" * 25, "@canal"):
            with self.subTest(chat=invalido), self.assertRaises(ValueError):
                database.actualizar_alertas_cliente(self.con, cid, telegram_chat_id=invalido, consentimiento=True)

        database.actualizar_alertas_cliente(self.con, cid, telegram_chat_id="-1001234567890", consentimiento=True)
        primera = database.obtener_cliente(self.con, cid)["alertas_consentimiento_en"]
        self.assertIsNotNone(primera)
        database.actualizar_alertas_cliente(self.con, cid, telegram_chat_id=CHAT, consentimiento=True)
        fila = database.obtener_cliente(self.con, cid)
        self.assertEqual((fila["telegram_chat_id"], fila["alertas_consentimiento_en"]), (CHAT, primera),
                         "se conserva la fecha del primer consentimiento")
        self.assertIn(cid, [c["id"] for c in database.clientes_con_alertas(self.con)])

        database.cambiar_estado_cliente(self.con, cid, False)
        self.assertNotIn(cid, [c["id"] for c in database.clientes_con_alertas(self.con)], "inactivo: sin alertas")
        database.cambiar_estado_cliente(self.con, cid, True)

        database.actualizar_alertas_cliente(self.con, cid, telegram_chat_id=None, consentimiento=False)
        fila = database.obtener_cliente(self.con, cid)
        self.assertEqual((fila["telegram_chat_id"], fila["alertas_consentimiento_en"]), (None, None),
                         "la baja borra el chat y el consentimiento de inmediato")
        self.assertNotIn(cid, [c["id"] for c in database.clientes_con_alertas(self.con)])


# =========================================================================== alertador
class TestAlertador(BaseAlertas):
    def test_dry_run_no_envia_ni_registra(self):
        cid = self.nuevo_cliente()
        r = self.ejecutar(cid, dry_run=True)
        self.assertEqual(self.http.llamadas, [], "el simulacro no hace ninguna petición")
        self.assertEqual(self.filas(cid), {}, "el simulacro no registra nada en alertas_enviadas")
        self.assertEqual({ocid for _, canal, ocids, _ in r.mensajes for ocid in ocids if canal == "TELEGRAM"},
                         {"ocds-al-1", "ocds-al-2", "ocds-al-3", "ocds-al-4"}, "solo las recientes (no la de hace 20 días)")
        consola = "\n".join(self.salida)
        self.assertIn("SIMULACRO", consola)
        self.assertIn("(canal no configurado)", consola)
        self.assertIn("CP-SER-1-2026-MDCH", consola)
        self.assertNotIn(CHAT, consola, "el chat_id nunca se muestra")
        self.assertIn(f"Alerta SIMULACRO canal=TELEGRAM cliente={cid}", leer_log())
        self.assertNotIn(CHAT, leer_log())

    def test_dry_run_por_consola(self):
        cid = self.nuevo_cliente()
        env = {**os.environ, "PYTHONIOENCODING": "utf-8", **{v: "" for v in VARIABLES_ALERTAS}}
        proc = subprocess.run([sys.executable, "-m", "workers.alertador", "--dry-run", "--cliente", str(cid)],
                              cwd=_RAIZ, env=env, capture_output=True, text=True, encoding="utf-8", timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("SIMULACRO", proc.stdout)
        self.assertIn("CP-SER-1-2026-MDCH", proc.stdout)
        self.assertEqual(self.filas(cid), {})

    def test_envio_telegram_y_bloqueo_de_duplicados(self):
        os.environ["TELEGRAM_BOT_TOKEN"] = TOKEN
        cid = self.nuevo_cliente()
        r = self.ejecutar(cid, canales=["TELEGRAM"])
        self.assertEqual((r.enviadas, r.fallidas, len(self.http.llamadas)), (4, 0, 1), "un solo mensaje con las 4")
        llamada = self.http.llamadas[0]
        self.assertEqual(llamada.url, f"https://api.telegram.org/bot{TOKEN}/sendMessage")
        self.assertEqual((llamada.json_body["chat_id"], llamada.json_body["parse_mode"]), (CHAT, "HTML"))
        texto = llamada.json_body["text"]
        self.assertIn("<b>Consultora Andina S.A.C.</b>", texto)
        self.assertIn("&lt;A&amp;B&gt;", texto, "los títulos externos se escapan (HTML de Telegram)")
        self.assertEqual({k: f["estado"] for k, f in self.filas(cid).items()},
                         {(f"ocds-al-{n}", "TELEGRAM"): "ENVIADA" for n in range(1, 5)})

        r2 = self.ejecutar(cid, canales=["TELEGRAM"])
        self.assertEqual((r2.enviadas, len(self.http.llamadas)), (0, 1), "la segunda ejecución no duplica nada")
        self.assertEqual(database.reservar_alertas(self.con, cid, "TELEGRAM", ["ocds-al-1"]), [],
                         "otro proceso tampoco puede reservar una alerta ya enviada")
        log = leer_log()
        self.assertIn(f"Alerta ENVIADA canal=TELEGRAM cliente={cid} licitaciones=4", log)
        for secreto in (TOKEN, CHAT, "AAH-token"):
            self.assertNotIn(secreto, log)
            self.assertNotIn(secreto, "\n".join(self.salida))

    def test_entidades_excluidas_y_rhe_nunca_se_alertan(self):
        os.environ.update({"ALERTAS_WEBHOOK_URL": WEBHOOK, "ALERTAS_WEBHOOK_SECRETO": SECRETO_WEBHOOK})
        impedido = self.nuevo_cliente(chat=None, entidades_excluidas=[ENTIDAD_IMPEDIDA.title()])
        r = self.ejecutar(impedido, canales=["WEBHOOK"])
        self.assertEqual((r.enviadas, len(self.http.llamadas)), (3, 1))
        llamada = self.http.llamadas[0]
        self.assertEqual(llamada.url, WEBHOOK)
        cuerpo = json.loads(llamada.datos)
        self.assertEqual(set(cuerpo), {"evento", "cliente_id", "ocids", "mensaje", "generado_en"}, "contenido mínimo")
        self.assertEqual(cuerpo["cliente_id"], impedido)
        self.assertNotIn("ocds-al-3", cuerpo["ocids"])
        for prohibido in ("HUANCAYO", "Huancayo", "CP-SER-3-2026-MPH", "entidades_excluidas", '"ruc"'):
            self.assertNotIn(prohibido, llamada.datos.decode("utf-8"))
        firma = hmac.new(SECRETO_WEBHOOK.encode(), llamada.datos, hashlib.sha256).hexdigest()
        self.assertEqual(llamada.cabeceras[alertador.CABECERA_FIRMA], f"sha256={firma}")
        self.assertNotIn(("ocds-al-3", "WEBHOOK"), self.filas(impedido), "la entidad impedida ni se registra")
        self.assertNotIn("HUANCAYO", leer_log().upper(), "ni la entidad impedida ni su nombre van al log")

        rhe = self.nuevo_cliente(chat=None, ruc="10456789123", regimen_tributario="RUC10_RHE")
        self.ejecutar(rhe, canales=["WEBHOOK"])
        self.assertNotIn("ocds-al-4", json.loads(self.http.llamadas[-1].datos)["ocids"],
                         "RUC 10 RHE: la obra se descarta antes de alertar")
        libre = self.nuevo_cliente(chat=None)
        self.ejecutar(libre, canales=["WEBHOOK"])
        self.assertIn("ocds-al-3", json.loads(self.http.llamadas[-1].datos)["ocids"], "otro cliente sí la recibe")

    def test_error_reintenta_y_luego_fallida(self):
        os.environ["TELEGRAM_BOT_TOKEN"] = TOKEN
        cid = self.nuevo_cliente(rubro="saneamiento")  # solo ocds-al-2
        self.http.respuestas = [500] * 3
        r = self.ejecutar(cid)
        self.assertEqual((r.fallidas, len(self.http.llamadas), self.esperas), (1, 3, [2.0, 4.0]),
                         "3 intentos con espera exponencial dentro de la ejecución")
        fila = self.filas(cid)[("ocds-al-2", "TELEGRAM")]
        self.assertEqual((fila["estado"], fila["intentos"]), ("ERROR", 1))
        self.http.respuestas = [(400, {"ok": False, "description": "Bad Request: chat not found"})] * 4
        for _ in range(4):
            self.ejecutar(cid)
        fila = self.filas(cid)[("ocds-al-2", "TELEGRAM")]
        self.assertEqual((fila["estado"], fila["intentos"]), ("FALLIDA", database.MAX_INTENTOS_ALERTA))
        self.assertIn("chat not found", "\n".join(self.salida))
        antes = len(self.http.llamadas)
        self.ejecutar(cid)
        self.assertEqual(len(self.http.llamadas), antes, "una alerta FALLIDA no se vuelve a intentar")

    def test_429_respeta_retry_after(self):
        os.environ["TELEGRAM_BOT_TOKEN"] = TOKEN
        cid = self.nuevo_cliente(rubro="saneamiento")
        self.http.respuestas = [(429, {"ok": False, "parameters": {"retry_after": 7}}), 200]
        r = self.ejecutar(cid)
        self.assertEqual((r.enviadas, self.esperas), (1, [7.0]))
        self.assertEqual(self.filas(cid)[("ocds-al-2", "TELEGRAM")]["estado"], "ENVIADA")

    def test_sin_respuesta_queda_incierta_y_no_se_reintenta(self):
        os.environ["TELEGRAM_BOT_TOKEN"] = TOKEN
        cid = self.nuevo_cliente(rubro="saneamiento")
        self.http.respuestas = [requests.exceptions.ReadTimeout("lectura agotada")]
        r = self.ejecutar(cid)
        self.assertEqual((r.inciertas, len(self.http.llamadas)), (1, 1), "no se reintenta: el mensaje pudo llegar")
        self.assertEqual(self.filas(cid)[("ocds-al-2", "TELEGRAM")]["estado"], "ENVIANDO")
        self.ejecutar(cid)
        self.assertEqual(len(self.http.llamadas), 1, "ni en la siguiente ejecución: nunca duplicar")

    def test_error_de_red_no_filtra_el_token(self):
        os.environ["TELEGRAM_BOT_TOKEN"] = TOKEN
        cid = self.nuevo_cliente(rubro="saneamiento")
        error = requests.exceptions.ConnectionError(f"Max retries exceeded with url: /bot{TOKEN}/sendMessage")
        self.http.respuestas = [error] * 3
        r = self.ejecutar(cid)
        self.assertEqual(r.fallidas, 1)
        self.assertEqual(self.filas(cid)[("ocds-al-2", "TELEGRAM")]["estado"], "ERROR")
        for texto in (leer_log(), "\n".join(self.salida)):
            self.assertNotIn(TOKEN, texto)
            self.assertNotIn("AAH-token", texto)
        self.assertEqual(alertador._sin_secretos(f"x /bot{TOKEN}/y {CHAT}", CHAT), "x /bot***/y ***")

    def test_mensaje_de_hasta_5_y_el_resto_en_la_siguiente(self):
        os.environ["TELEGRAM_BOT_TOKEN"] = TOKEN
        cid = self.nuevo_cliente(rubro="limpieza de canales")
        self.ejecutar(cid)
        self.ejecutar(cid)
        self.ejecutar(cid)
        tamanos = [l.json_body["text"].count("CP-LOTE-") for l in self.http.llamadas]
        self.assertEqual(tamanos, [5, 2], "5 por mensaje; las 2 restantes en la siguiente ejecución y luego nada")
        self.assertEqual(self.esperas, [], "un envío por ejecución: sin pausas")
        self.assertTrue(all(len(l.json_body["text"]) <= alertador.LIMITE_TELEGRAM for l in self.http.llamadas))

    def test_sin_consentimiento_o_sin_chat_no_recibe(self):
        os.environ["TELEGRAM_BOT_TOKEN"] = TOKEN
        sin_consentimiento = self.nuevo_cliente(consentimiento=False)
        sin_chat = self.nuevo_cliente(chat=None)
        self.assertEqual(self.ejecutar(sin_consentimiento).enviadas + self.ejecutar(sin_chat).enviadas, 0)
        self.assertEqual(self.http.llamadas, [])

    def test_horario_silencioso(self):
        os.environ["TELEGRAM_BOT_TOKEN"] = TOKEN
        cid = self.nuevo_cliente(rubro="saneamiento")
        original = alertador.en_horario_silencioso
        alertador.en_horario_silencioso = lambda ahora=None: True
        try:
            r = self.ejecutar(cid)
            self.assertTrue(r.silencioso)
            self.assertEqual(self.http.llamadas, [])
            self.assertEqual(self.ejecutar(cid, ignorar_horario=True).enviadas, 1, "el operador puede forzarlo")
        finally:
            alertador.en_horario_silencioso = original
        os.environ["ALERTAS_HORARIO_SILENCIOSO"] = "21-7"
        try:
            hoy = ahora_lima()
            for hora, esperado in ((22, True), (3, True), (7, False), (12, False), (20, False)):
                with self.subTest(hora=hora):
                    self.assertEqual(alertador.en_horario_silencioso(hoy.replace(hour=hora)), esperado)
            for invalido in ("25-3", "9", "8-8", "a-b"):
                os.environ["ALERTAS_HORARIO_SILENCIOSO"] = invalido
                with self.subTest(valor=invalido), self.assertRaises(config.ConfiguracionError):
                    config.alertas_horario_silencioso()
        finally:
            os.environ["ALERTAS_HORARIO_SILENCIOSO"] = ""

    def test_configuracion_insegura_o_ausente(self):
        cid = self.nuevo_cliente()
        with self.assertRaises(alertador.AlertadorError):
            self.ejecutar(cid)  # sin canales configurados y sin --dry-run
        os.environ["ALERTAS_WEBHOOK_URL"] = "http://n8n.ejemplo.pe/webhook/x"
        with self.assertRaises(alertador.AlertadorError):
            self.ejecutar(cid)  # http fuera de localhost
        with redirect_stdout(io.StringIO()) as consola:
            self.assertEqual(alertador.main(["--cliente", str(cid)]), 2)
        self.assertIn("https", consola.getvalue())
        self.assertNotIn("n8n.ejemplo.pe/webhook/x", consola.getvalue(), "la URL del webhook no se muestra")
        os.environ["ALERTAS_WEBHOOK_URL"] = "http://localhost:5678/webhook/alertas"
        self.assertEqual(self.ejecutar(cid).enviadas, 4, "http se admite solo para un n8n local")
        self.assertEqual(self.http.llamadas[0].url, "http://localhost:5678/webhook/alertas")

    def test_html_de_telegram(self):
        self.assertEqual(alertador.a_html_telegram("*Hola* <b>x</b> & *A*B*"),
                         "<b>Hola</b> &lt;b&gt;x&lt;/b&gt; &amp; <b>A</b>B*")



# =========================================================================== cronograma
class TestCronograma(BaseAlertas):
    AHORA = datetime(2026, 12, 23, 12, 0, tzinfo=timezone(timedelta(hours=-5)))

    def lic(self, registro_inicio=None, registro_fin=None, consultas_fin=None):
        return {"registro_inicio": registro_inicio, "registro_fin": registro_fin, "consultas_fin": consultas_fin}

    def estado(self, **kw):
        return reglas_negocio.evaluar_cronograma(self.lic(**kw), self.AHORA)

    def test_reglas_de_vigencia_y_urgencia(self):
        casos = [  # (descripción, campos, estado esperado, hito)
            ("registro real ya cerrado", dict(registro_inicio="2026-12-15T00:00:00-05:00",
                                              registro_fin="2026-12-23T11:59:00-05:00"), "VENCIDA", "registro"),
            ("cierra justo ahora", dict(registro_fin="2026-12-23T12:00:00-05:00"), "VENCIDA", "registro"),
            ("registro en 10 h", dict(registro_inicio="2026-12-15T00:00:00-05:00",
                                      registro_fin="2026-12-23T22:00:00-05:00"), "URGENTE", "registro"),
            ("consultas en 47 h", dict(consultas_fin="2026-12-25T11:00:00-05:00"), "URGENTE", "consultas"),
            ("consultas en 49 h", dict(consultas_fin="2026-12-25T13:00:00-05:00"), "VIGENTE", None),
            ("consultas ya cerradas, registro desconocido", dict(consultas_fin="2026-12-20T23:59:00-05:00"), "VIGENTE", None),
            ("marcador del OECE (inicio = fin, pasado)", dict(registro_inicio="2026-12-07T00:00:00-05:00",
                                                             registro_fin="2026-12-07T00:00:00-05:00"), "VIGENTE", None),
            ("sin fechas", {}, "VIGENTE", None),
            ("fecha ilegible", dict(registro_fin="no-es-fecha", consultas_fin="31/12/2026"), "VIGENTE", None),
            ("sin zona = hora de Lima", dict(consultas_fin="2026-12-24T10:00:00"), "URGENTE", "consultas"),
            ("en UTC: 17:00Z = 12:00 Lima, ya cerró", dict(registro_fin="2026-12-23T17:00:00Z"), "VENCIDA", "registro"),
        ]
        for descripcion, campos, esperado, hito in casos:
            with self.subTest(descripcion):
                r = self.estado(**campos)
                self.assertEqual((r["estado"], r["hito"]), (esperado, hito))
        urgente = self.estado(registro_fin="2026-12-23T22:00:00-05:00", consultas_fin="2026-12-24T09:00:00-05:00")
        self.assertEqual((urgente["hito"], urgente["horas_restantes"]), ("registro", 10.0), "manda el cierre más próximo")
        self.assertIn("registro de participantes", urgente["motivo"])
        vencida = self.estado(registro_fin="2026-12-23T11:59:00-05:00")
        self.assertTrue(vencida["motivo"].startswith(reglas_negocio.MOTIVO_VENCIDA))
        self.assertIn("23/12/2026 11:59", vencida["motivo"], "la fecha se muestra en hora de Lima")

    def test_cruces_descartan_vencidas_y_mensaje_marca_urgentes(self):
        cliente = database.obtener_cliente(self.con, self.nuevo_cliente(rubro="topografía"))
        cruces, descartadas = servicios.cruces_y_descartes(self.con, cliente, dias=3)
        self.assertEqual({c["id"] for c in cruces}, {"ocds-cr-normal", "ocds-cr-urgente", "ocds-cr-marcador"},
                         "el marcador del OECE no cuenta como registro cerrado")
        self.assertEqual([(d["id"], d["motivo_descarte"][:len(reglas_negocio.MOTIVO_VENCIDA)]) for d in descartadas],
                         [("ocds-cr-vencida", reglas_negocio.MOTIVO_VENCIDA)])
        texto = servicios.texto_mensaje(self.con, cliente, cruces)
        self.assertIn(f"{reglas_negocio.ETIQUETA_URGENTE} CP-TOPO-URGENTE", texto)
        self.assertEqual(texto.count(reglas_negocio.ETIQUETA_URGENTE), 1, "solo la que cierra en < 48 h")
        self.assertIn("❓ Consultas y observaciones hasta:", texto)
        # aunque la vencida llegue al mensaje desde un resultado viejo, nunca se incluye
        vieja = [dict(d) for d in descartadas]
        self.assertNotIn("CP-TOPO-VENCIDA", servicios.texto_mensaje(self.con, cliente, vieja + cruces))
        self.assertIn("no encontramos convocatorias", servicios.texto_mensaje(self.con, cliente, vieja))

    def test_alertador_nunca_envia_vencidas_y_prioriza_urgentes(self):
        os.environ["TELEGRAM_BOT_TOKEN"] = TOKEN
        cid = self.nuevo_cliente(rubro="topografía")
        simulacro = self.ejecutar(cid, dry_run=True)
        self.assertEqual(simulacro.vencidas, 1)
        self.assertNotIn("ocds-cr-vencida", [o for _, _, ocids, _ in simulacro.mensajes for o in ocids])
        r = self.ejecutar(cid)
        self.assertEqual((r.enviadas, r.vencidas, len(self.http.llamadas)), (3, 1, 1))
        texto = self.http.llamadas[0].json_body["text"]
        self.assertNotIn("CP-TOPO-VENCIDA", texto)
        self.assertIn("<b>1. [⚠️ URGENTE - Cierra pronto] CP-TOPO-URGENTE</b>", texto, "la urgente va primera")
        self.assertNotIn(("ocds-cr-vencida", "TELEGRAM"), self.filas(cid), "la vencida ni se registra")
        self.assertEqual(self.ejecutar(cid).enviadas, 0, "nada más que enviar: la vencida no gasta mensajes")
        self.assertIn(f"Alertador: cliente={cid} vencidas_omitidas=1", leer_log())

    def test_defensa_en_profundidad_si_vence_antes_de_enviar(self):
        """Si una convocatoria vence entre la búsqueda de cruces y el envío, el alertador la vuelve a filtrar."""
        os.environ["TELEGRAM_BOT_TOKEN"] = TOKEN
        cid = self.nuevo_cliente(rubro="topografía")
        original = servicios.cruces_y_descartes

        def sin_filtro(con, cliente, dias=15, limite=30):  # simula cruces calculados antes del vencimiento
            cruces, descartadas = original(con, cliente, dias, limite)
            return cruces + [d for d in descartadas if d["id"] == "ocds-cr-vencida"], []
        servicios.cruces_y_descartes = sin_filtro
        try:
            self.ejecutar(cid)
        finally:
            servicios.cruces_y_descartes = original
        self.assertNotIn("CP-TOPO-VENCIDA", self.http.llamadas[0].json_body["text"])
        self.assertNotIn(("ocds-cr-vencida", "TELEGRAM"), self.filas(cid))


if __name__ == "__main__":
    unittest.main(verbosity=2)
