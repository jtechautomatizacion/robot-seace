"""alertador.py - Worker de alertas automáticas: avisa a cada cliente de las convocatorias nuevas de su rubro.

Flujo por cliente (activo y con consentimiento registrado, Ley N° 29733) y por canal:
    1. Cruces compatibles con servicios.cruces_y_descartes: rubro, monto mínimo, motor de reglas Ley 32069 y
       cronograma. Las entidades excluidas, los demás descartes y las convocatorias VENCIDAS (registro cerrado)
       nunca llegan al mensaje; las URGENTES (cierre en < 48 h) van primero y con su etiqueta.
    2. Se quitan las licitaciones que ya están en alertas_enviadas para ese cliente y canal (salvo ERROR,
       que se reintenta).
    3. Un solo mensaje por cliente y canal con hasta MAX_POR_MENSAJE convocatorias, armado SOLO con
       servicios.texto_mensaje. Lo que no entra sale en la próxima ejecución.
    4. Reserva (ENVIANDO) -> envío -> ENVIADA / ERROR / FALLIDA. Si el proceso muere tras reservar, o si la
       red corta sin saber si el mensaje llegó, la alerta queda en ENVIANDO y no se reintenta: se prefiere
       perder un aviso a duplicarlo.

Canales:
    TELEGRAM  Bot API: TELEGRAM_BOT_TOKEN + chat_id guardado en el perfil del cliente.
    WEBHOOK   ALERTAS_WEBHOOK_URL (n8n, WhatsApp...). Recibe cliente_id y resuelve el destinatario de su
              lado: esta base no guarda teléfonos. Firma opcional con ALERTAS_WEBHOOK_SECRETO.
Los secretos se leen con config.secreto() y nunca van al log ni a la consola; el chat_id tampoco.

Uso (desde la raíz del proyecto; Programador de tareas cada 30 min, después del recolector):
    python -m workers.alertador --dry-run          # simulacro: muestra los mensajes, no envía ni registra
    python -m workers.alertador                    # envía por todos los canales configurados
    python -m workers.alertador --canal telegram --dias 2 --cliente 3 --ignorar-horario
Código de salida: 0 sin fallos, 1 algún envío falló, 2 error de configuración.
"""
import argparse
import hashlib
import hmac
import html
import json
import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

_RAIZ = str(Path(__file__).resolve().parents[1])
if _RAIZ not in sys.path:  # permite `python workers/alertador.py` además de `python -m workers.alertador`
    sys.path.insert(0, _RAIZ)

import requests  # noqa: E402

from backend import config  # noqa: E402
from backend import database  # noqa: E402
from backend import reglas_negocio  # noqa: E402
from backend import servicios  # noqa: E402
from backend.utilidades import ahora_lima, logger, registrar_error  # noqa: E402

TELEGRAM_API = "https://api.telegram.org"
TIMEOUT = 15                # segundos por petición
LIMITE_TELEGRAM = 4096      # caracteres por mensaje (límite de la Bot API)
MAX_POR_MENSAJE = 5         # convocatorias por mensaje (y por cliente y canal en cada ejecución)
DIAS_POR_DEFECTO = 3
LIMITE_BUSQUEDA = 500       # cruces evaluados por cliente (las ya alertadas se filtran después)
REINTENTOS_HTTP = 3         # dentro de una ejecución, solo ante 429, 5xx o fallos de conexión
ESPERA_MAXIMA = 60          # tope de espera entre reintentos (s)
PAUSA_ENTRE_ENVIOS = 1.0    # Telegram admite ~1 mensaje/s por chat
CABECERA_FIRMA = "X-Robot-Seace-Firma"
HOSTS_LOCALES = ("localhost", "127.0.0.1", "::1")

OK, ERROR, INCIERTO = "OK", "ERROR", "INCIERTO"


class AlertadorError(RuntimeError):
    """Error de configuración u operación con mensaje apto para el operador."""


@dataclass
class Resumen:
    enviadas: int = 0      # licitaciones alertadas con éxito
    fallidas: int = 0      # licitaciones cuyo envío falló (ERROR o FALLIDA)
    inciertas: int = 0     # resultado desconocido: quedan en ENVIANDO y no se reintentan
    simuladas: int = 0     # --dry-run
    vencidas: int = 0      # convocatorias del rubro omitidas por registro cerrado (no gastan mensajes)
    silencioso: bool = False
    mensajes: list = field(default_factory=list)  # [(cliente_id, canal, ocids, texto)] solo en simulacro


# =========================================================================== utilidades
def _dormir(segundos: float) -> None:  # las pruebas lo sustituyen para no esperar
    time.sleep(segundos)


def _http_post(url: str, *, json_body=None, datos: bytes = None, cabeceras: dict = None):
    """Única salida de red del worker. Sin redirecciones: un 3xx cuenta como fallo."""
    return requests.post(url, json=json_body, data=datos, headers=cabeceras, timeout=TIMEOUT, allow_redirects=False)


def en_horario_silencioso(ahora=None) -> bool:
    rango = config.alertas_horario_silencioso()
    if rango is None:
        return False
    hora, (inicio, fin) = (ahora or ahora_lima()).hour, rango
    return inicio <= hora < fin if inicio < fin else (hora >= inicio or hora < fin)


def validar_url_webhook(url: str) -> str:
    partes = urlsplit(url)
    host = (partes.hostname or "").lower()
    if (partes.scheme == "https" and host) or (partes.scheme == "http" and host in HOSTS_LOCALES):
        return url
    raise AlertadorError("ALERTAS_WEBHOOK_URL debe usar https (http solo se admite para localhost).")


def _sin_secretos(texto, *secretos) -> str:
    """Quita de un detalle de error cualquier secreto o dato de contacto antes de mostrarlo o registrarlo."""
    texto = str(texto)
    for s in secretos:
        if s:
            texto = texto.replace(str(s), "***")
    return re.sub(r"bot\d+:[A-Za-z0-9_-]+", "bot***", texto)[:300]


def _secreto_opcional(nombre: str):
    try:
        return config.secreto(nombre)
    except config.ConfiguracionError:
        return None


def a_html_telegram(texto: str) -> str:
    """*negrita* de servicios.texto_mensaje -> HTML de Telegram, escapando todo lo demás: los títulos del SEACE
    pueden traer *, _, < o &, que en modo Markdown harían que Telegram rechace el mensaje."""
    return re.sub(r"\*([^*\n]+)\*", r"<b>\1</b>", html.escape(texto, quote=False))


def armar_mensaje(con, cliente, pendientes: list, canal: str) -> tuple:
    """(lote, texto) con servicios.texto_mensaje: hasta MAX_POR_MENSAJE convocatorias, menos si no cabe en Telegram."""
    for n in range(min(MAX_POR_MENSAJE, len(pendientes)), 0, -1):
        lote = pendientes[:n]
        texto = servicios.texto_mensaje(con, cliente, lote)
        if canal != "TELEGRAM" or len(a_html_telegram(texto)) <= LIMITE_TELEGRAM:
            return lote, texto
    return pendientes[:1], texto[: LIMITE_TELEGRAM - 300] + "…"  # una sola convocatoria enorme: se recorta


# =========================================================================== envío
def _espera_sugerida(respuesta) -> float:
    try:
        return float(respuesta.json()["parameters"]["retry_after"])  # Telegram
    except Exception:
        pass
    try:
        return float(respuesta.headers.get("Retry-After", 0) or 0)
    except (TypeError, ValueError):
        return 0.0


def _descripcion(respuesta) -> str:
    try:
        return str(respuesta.json().get("description") or "")[:200]  # Telegram: "Bad Request: chat not found"
    except Exception:
        return ""


def _enviar_con_reintentos(url: str, secretos: tuple, **kw) -> tuple:
    """(OK | ERROR | INCIERTO, detalle sin secretos). Reintenta con espera exponencial ante 429, 5xx o fallos de
    conexión; un tiempo de espera agotado al leer la respuesta es INCIERTO (pudo llegar) y no se reintenta."""
    detalle = ""
    for intento in range(1, REINTENTOS_HTTP + 1):
        espera = 2.0 ** intento
        try:
            r = _http_post(url, **kw)
        except requests.exceptions.ReadTimeout:
            return INCIERTO, "sin respuesta a tiempo (el mensaje pudo llegar: no se reintenta)"
        except requests.exceptions.RequestException as e:
            detalle, reintentable = f"error de red ({type(e).__name__})", True  # sin str(e): incluye la URL
        else:
            if 200 <= r.status_code < 300:
                return OK, f"HTTP {r.status_code}"
            detalle = f"HTTP {r.status_code}" + (f": {d}" if (d := _descripcion(r)) else "")
            reintentable = r.status_code == 429 or r.status_code >= 500
            if r.status_code == 429:
                espera = _espera_sugerida(r) or espera
        if not reintentable or intento == REINTENTOS_HTTP:
            break
        _dormir(min(espera, ESPERA_MAXIMA))
    return ERROR, _sin_secretos(detalle, *secretos)


def enviar_telegram(cliente, texto: str) -> tuple:
    token = config.secreto("TELEGRAM_BOT_TOKEN")
    chat = cliente["telegram_chat_id"]
    return _enviar_con_reintentos(
        f"{TELEGRAM_API}/bot{token}/sendMessage", (token, chat),
        json_body={"chat_id": chat, "text": a_html_telegram(texto), "parse_mode": "HTML",
                   "disable_web_page_preview": True})


def cuerpo_webhook(cliente, lote: list, texto: str) -> bytes:
    """Contenido mínimo: id del cliente, procesos y el mensaje. Sin RUC, perfil, entidades excluidas ni contacto."""
    return json.dumps({"evento": "alertas_seace", "cliente_id": int(cliente["id"]), "ocids": [c["id"] for c in lote],
                       "mensaje": texto, "generado_en": ahora_lima().isoformat(timespec="seconds")},
                      ensure_ascii=False).encode("utf-8")


def enviar_webhook(cliente, lote: list, texto: str) -> tuple:
    url = validar_url_webhook(config.secreto("ALERTAS_WEBHOOK_URL"))
    cuerpo = cuerpo_webhook(cliente, lote, texto)
    cabeceras = {"Content-Type": "application/json; charset=utf-8"}
    secreto = _secreto_opcional("ALERTAS_WEBHOOK_SECRETO")
    if secreto:
        cabeceras[CABECERA_FIRMA] = "sha256=" + hmac.new(secreto.encode("utf-8"), cuerpo, hashlib.sha256).hexdigest()
    return _enviar_con_reintentos(url, (url, secreto), datos=cuerpo, cabeceras=cabeceras)


# =========================================================================== proceso
def ejecutar(con, *, dry_run: bool = False, canales=None, dias: int = DIAS_POR_DEFECTO, cliente_id: int = None,
             ignorar_horario: bool = False, salida=print) -> Resumen:
    """Envía (o simula) las alertas pendientes. Lanza AlertadorError / ConfiguracionError si falta configuración."""
    resumen = Resumen()
    configurados = config.alertas_canales_configurados()
    canales = list(canales or database.CANALES_ALERTA)
    if dry_run:
        salida("SIMULACRO (--dry-run): no se envía nada ni se registra en alertas_enviadas.")
    else:
        canales = [c for c in canales if configurados[c]]
        if not canales:
            raise AlertadorError("No hay canales de alertas configurados: define TELEGRAM_BOT_TOKEN o "
                                 "ALERTAS_WEBHOOK_URL en .env (o usa --dry-run).")
        if "WEBHOOK" in canales:
            validar_url_webhook(config.secreto("ALERTAS_WEBHOOK_URL"))
        if not ignorar_horario and en_horario_silencioso():
            salida("Horario silencioso (hora de Lima): no se envían alertas. Usa --ignorar-horario para forzar.")
            logger().info("Alertador: horario silencioso, sin envíos")
            resumen.silencioso = True
            return resumen

    clientes = database.clientes_con_alertas(con, cliente_id)
    salida(f"Clientes con alertas activas: {len(clientes)} · canales: {', '.join(canales)} · últimos {dias} día(s)")
    primer_envio = True
    for cliente in clientes:
        cid = int(cliente["id"])
        if not servicios.palabras_clave(cliente["rubro_palabras_clave"]):
            continue
        cruces, descartadas = servicios.cruces_y_descartes(con, cliente, dias=dias, limite=LIMITE_BUSQUEDA)
        vencidas = sum(d["motivo_descarte"].startswith(reglas_negocio.MOTIVO_VENCIDA) for d in descartadas)
        if vencidas:
            resumen.vencidas += vencidas
            logger().info("Alertador: cliente=%s vencidas_omitidas=%s", cid, vencidas)
        # Defensa en profundidad: el cronograma se vuelve a evaluar justo antes de enviar.
        estados = {c["id"]: reglas_negocio.evaluar_cronograma(c)["estado"] for c in cruces}
        cruces = [c for c in cruces if estados[c["id"]] != reglas_negocio.VENCIDA]
        cruces.sort(key=lambda c: estados[c["id"]] != reglas_negocio.URGENTE)  # urgentes primero (orden estable)
        for canal in canales:
            if canal == "TELEGRAM" and not cliente["telegram_chat_id"]:
                continue
            ya_alertadas = database.ocids_con_alerta(con, cid, canal)
            pendientes = [c for c in cruces if c["id"] not in ya_alertadas]
            if not pendientes:
                continue
            lote, texto = armar_mensaje(con, cliente, pendientes, canal)
            ocids = [c["id"] for c in lote]

            if dry_run:
                nota = "" if configurados[canal] else " (canal no configurado)"
                resto = len(pendientes) - len(ocids)
                salida(f"\n[SIMULACRO] Cliente #{cid} · {canal}{nota} · {len(ocids)} convocatoria(s)"
                       + (f" · {resto} para la próxima ejecución" if resto else ""))
                salida(texto)
                logger().info("Alerta SIMULACRO canal=%s cliente=%s licitaciones=%s (no enviada)", canal, cid, len(ocids))
                resumen.simuladas += len(ocids)
                resumen.mensajes.append((cid, canal, ocids, texto))
                continue

            reservados = database.reservar_alertas(con, cid, canal, ocids)
            if not reservados:
                continue  # otro proceso las tomó mientras tanto
            if len(reservados) < len(ocids):
                lote = [c for c in lote if c["id"] in reservados]
                texto = servicios.texto_mensaje(con, cliente, lote)
            if not primer_envio:
                _dormir(PAUSA_ENTRE_ENVIOS)
            primer_envio = False
            try:
                estado, detalle = enviar_telegram(cliente, texto) if canal == "TELEGRAM" else enviar_webhook(cliente, lote, texto)
            except Exception as e:  # nunca dejar la reserva sin cerrar por un error inesperado
                estado, detalle = ERROR, f"error inesperado ({type(e).__name__})"
            if estado == INCIERTO:
                resumen.inciertas += len(reservados)  # quedan en ENVIANDO: no se reintentan
            else:
                database.cerrar_alertas(con, cid, canal, reservados, estado == OK)
                if estado == OK:
                    resumen.enviadas += len(reservados)
                else:
                    resumen.fallidas += len(reservados)
            logger().info("Alerta %s canal=%s cliente=%s licitaciones=%s detalle=%s",
                          {OK: "ENVIADA", ERROR: "FALLÓ", INCIERTO: "INCIERTA"}[estado], canal, cid, len(reservados), detalle)
            salida(f"Cliente #{cid} · {canal}: {len(reservados)} convocatoria(s) "
                   + {OK: "enviada(s)", ERROR: f"NO enviada(s) ({detalle})", INCIERTO: f"en estado incierto ({detalle})"}[estado])

    salida(f"\nResumen: enviadas {resumen.enviadas} · fallidas {resumen.fallidas} · inciertas {resumen.inciertas}"
           f" · simuladas {resumen.simuladas} · vencidas omitidas {resumen.vencidas}")
    return resumen


def main(argv=None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true", help="muestra los mensajes sin enviarlos ni registrarlos")
    ap.add_argument("--canal", choices=["todos", "telegram", "webhook"], default="todos")
    ap.add_argument("--dias", type=int, default=DIAS_POR_DEFECTO,
                    help=f"antigüedad máxima de las convocatorias, 1 a 90 (por defecto {DIAS_POR_DEFECTO})")
    ap.add_argument("--cliente", type=int, help="solo este cliente (id)")
    ap.add_argument("--ignorar-horario", action="store_true", help="envía aunque sea horario silencioso")
    args = ap.parse_args(argv)
    if not 1 <= args.dias <= 90:
        ap.error("--dias debe estar entre 1 y 90")

    try:
        con = database.abrir()
    except Exception:
        print(f"ERROR: no se pudo abrir la base de datos (ref {registrar_error('Alertador: abrir la base')}).")
        return 2
    try:
        resumen = ejecutar(con, dry_run=args.dry_run, canales=None if args.canal == "todos" else [args.canal.upper()],
                           dias=args.dias, cliente_id=args.cliente, ignorar_horario=args.ignorar_horario)
    except (AlertadorError, config.ConfiguracionError) as e:
        logger().warning("Alertador: %s", e)
        print(f"ERROR: {e}")
        return 2
    except Exception:
        print(f"ERROR inesperado (ref {registrar_error('Alertador: error inesperado')}). Detalle en logs/panel.log.")
        return 1
    finally:
        con.close()
    return 1 if resumen.fallidas else 0


if __name__ == "__main__":
    sys.exit(main())
