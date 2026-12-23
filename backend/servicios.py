"""servicios.py - Lógica de negocio del panel (sin Streamlit): cruces, recolector y servicios con crédito.

Flujo de un servicio con costo (ejecutar_servicio):
    1. Validaciones previas ANTES de cobrar: licitación, motor de reglas (reglas_negocio.motivo_descarte:
       entidad excluida, RUC 10 RHE frente a bienes u obras), bases, IA disponible, PDF (subido o
       descargado) y aduana de texto (_aduana_texto). Ningún descarte deja asiento en el libro mayor.
    2. consumir_creditos()  -> si no alcanza, SaldoInsuficienteError y no se hace nada.
    3. Obtener análisis + generar .docx + registrar entregable:
       - MOCK_IA=true: análisis simulado con prefijo MOCK: (nunca pisa un análisis real).
       - IA real: SHA-256 del PDF -> si ese hash ya fue analizado se reutiliza sin gastar API -> si no,
         el texto ya validado en el paso 1 va a Claude (cerebro_ia). Los CVs del cliente se
         anonimizan en local (privacidad_pii) antes de salir hacia la API.
    4. Si el paso 3 falla por cualquier motivo: se borra el archivo parcial y se ejecuta
       reembolsar_creditos() automáticamente.
"""
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import threading
import time
import unicodedata
import uuid
from dataclasses import dataclass, field
from datetime import timedelta

from backend import archivos
from backend import cerebro_ia
from backend import config
from backend import creditos
from backend import database
from backend import lector_pdf
from backend import privacidad_pii
from backend import reglas_negocio
from backend.archivos import escribir_nuevo, nombre_seguro, ruta_en_carpeta_cliente
from backend.utilidades import a_datetime, a_lima, ahora_lima, logger

COSTOS = {"ANALISIS_BASES": 1, "BORRADOR_WORD": 3}
NOMBRES = {"ANALISIS_BASES": "Análisis de bases", "BORRADOR_WORD": "Borrador de propuesta (Word)"}
PREFIJO_MOCK = "MOCK:"


class ServicioError(Exception):
    """Error de negocio con mensaje apto para mostrar al operador."""


# =========================================================================== cruces (matching)
def normalizar(texto: str) -> str:
    texto = unicodedata.normalize("NFKD", texto or "").encode("ascii", "ignore").decode("ascii")
    return re.sub(r"\s+", " ", texto.lower()).strip()


def palabras_clave(rubro: str) -> list:
    """'Obras, supervisión; Puentes' -> ['obras', 'supervision', 'puentes'] (descarta < 3 letras)."""
    vistas = []
    for p in re.split(r"[,;\n]+", rubro or ""):
        p = normalizar(p)
        if len(p) >= 3 and p not in vistas:
            vistas.append(p)
    return vistas


def cruces_para_cliente(con, cliente, dias: int = 15, limite: int = 30) -> list:
    """Licitaciones recientes que coinciden con el rubro del cliente y pasan las reglas duras."""
    return cruces_y_descartes(con, cliente, dias, limite)[0]


def cruces_y_descartes(con, cliente, dias: int = 15, limite: int = 30) -> tuple:
    """(cruces, descartadas). Cruce = licitación reciente que menciona alguna palabra clave del cliente y
    cumple su monto mínimo (las de monto no informado se incluyen: el monto real suele estar en las bases).
    Las que coinciden pero caen en una regla dura de reglas_negocio (entidad excluida, RUC 10 RHE frente a
    bienes u obras) o ya están VENCIDAS por cronograma van a `descartadas` con su motivo: nunca llegan al
    mensaje ni a las alertas. Cada cruce lleva su `cronograma` (reglas_negocio.evaluar_cronograma)."""
    claves = palabras_clave(cliente["rubro_palabras_clave"])
    if not claves:
        return [], []
    patrones = [(k, re.compile(r"\b" + re.escape(k))) for k in claves]
    desde = ahora_lima() - timedelta(days=dias)
    minimo = cliente["monto_minimo"] or 0
    resultado, descartadas = [], []
    for lic in database.licitaciones_recientes(con):
        fecha = a_datetime(lic["fecha_publicacion"])
        if fecha is None or fecha < desde:
            continue
        if lic["monto"] is not None and lic["monto"] < minimo:
            continue
        texto = normalizar(f"{lic['titulo']} {lic['descripcion']}")
        coinciden = [k for k, patron in patrones if patron.search(texto)]
        if coinciden:
            cronograma = reglas_negocio.evaluar_cronograma(lic)
            motivo = reglas_negocio.motivo_descarte(cliente, lic)
            if motivo is None and cronograma["estado"] == reglas_negocio.VENCIDA:
                motivo = cronograma["motivo"]
            if motivo:
                descartadas.append({**dict(lic), "coincidencias": coinciden, "motivo_descarte": motivo})
            else:
                resultado.append({**dict(lic), "coincidencias": coinciden, "cronograma": cronograma})
        if len(resultado) >= limite:
            break
    return resultado, descartadas


def _url_bases(con, licitacion_id: str):
    doc = documento_bases(con, licitacion_id)
    return doc["url"] if doc else None


def url_segura(url) -> bool:
    """Solo enlaces http(s): evita 'javascript:' u otros esquemas en datos externos."""
    return isinstance(url, str) and url.lower().startswith(("https://", "http://"))


def texto_mensaje(con, cliente, cruces: list) -> str:
    """Mensaje listo para WhatsApp/Telegram (*negrita* funciona en ambos).
    El cronograma se evalúa en el momento: una convocatoria VENCIDA nunca entra y la que cierra el registro o las
    consultas en menos de 48 h lleva reglas_negocio.ETIQUETA_URGENTE delante del título."""
    cronogramas = [(c, reglas_negocio.evaluar_cronograma(c)) for c in cruces]
    cronogramas = [(c, cr) for c, cr in cronogramas if cr["estado"] != reglas_negocio.VENCIDA]
    cruces = [c for c, _ in cronogramas]
    if not cruces:
        return f"Hola {cliente['nombre_empresa']}, por ahora no encontramos convocatorias nuevas para tu rubro. Seguimos monitoreando."
    lineas = [f"Hola *{cliente['nombre_empresa']}* 👋", "",
              f"Encontramos *{len(cruces)}* convocatoria(s) en el SEACE que coinciden con tu rubro:", ""]
    for n, (c, cronograma) in enumerate(cronogramas, 1):
        monto = f"{c['moneda'] or 'PEN'} {c['monto']:,.2f}" if c["monto"] else "Monto no informado"
        desc = (c["descripcion"] or "").strip()
        desc = desc[:220] + "…" if len(desc) > 220 else desc
        urgente = f"{reglas_negocio.ETIQUETA_URGENTE} " if cronograma["estado"] == reglas_negocio.URGENTE else ""
        lineas += [f"*{n}. {urgente}{c['titulo']}*",
                   f"🏛️ {c['entidad']} ({c['departamento'] or 's/d'})",
                   f"💰 {monto}",
                   f"📅 Publicada: {a_lima(c['fecha_publicacion'], '%d/%m/%Y')}"]
        if cronograma["registro"]:
            lineas.append(f"🖊️ Registro de participantes hasta: {a_lima(cronograma['registro'])}")
        if cronograma["consultas"]:
            lineas.append(f"❓ Consultas y observaciones hasta: {a_lima(cronograma['consultas'])}")
        lineas.append(f"📝 {desc}")
        if url := _url_bases(con, c["id"]):
            lineas.append(f"📄 Bases: {url}")
        lineas.append("")
    lineas.append("¿Quieres que analicemos las bases o preparemos tu propuesta? Responde con el número.")
    return "\n".join(lineas)


# =========================================================================== workers (recolector y alertador)
_recolector_lock = threading.Lock()
_alertador_lock = threading.Lock()
_LINEAS_VISIBLES = re.compile(r"^(Página|Nuevas|Total|Migrando|Migración|\s+página)")


def recolector_en_ejecucion() -> bool:
    return _recolector_lock.locked()


def alertador_en_ejecucion() -> bool:
    return _alertador_lock.locked()


def _ejecutar_worker(candado, modulo: str, argumentos: list, timeout: int, ocupado: str, *,
                     visibles=None, registrar_salida: bool = True):
    """Ejecuta `python -m <modulo>` en un proceso aparte (nunca dentro de Streamlit) y va devolviendo (yield)
    sus líneas: todas, o solo las que casan con `visibles`. Devuelve (return) el código de salida."""
    if not candado.acquire(blocking=False):
        raise ServicioError(ocupado)
    proc = None
    try:
        env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"}
        proc = subprocess.Popen(
            [sys.executable, "-u", "-m", modulo, *argumentos],
            cwd=config.BASE_DIR, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        inicio, salida = time.time(), []
        for linea in proc.stdout:
            linea = linea.rstrip()
            salida.append(linea)
            if visibles is None or visibles.match(linea):
                yield linea if visibles is None else linea.strip()
            if time.time() - inicio > timeout:
                proc.kill()
                yield "Se canceló: el proceso superó el tiempo máximo."
                break
        codigo = proc.wait()
        if registrar_salida:
            logger().info("%s terminó con código %s:\n%s", modulo, codigo, "\n".join(salida[-50:]))
        else:
            logger().info("%s terminó con código %s", modulo, codigo)
        return codigo
    finally:
        # Si el operador abandona la página, el generador se cierra: no dejar el proceso huérfano.
        # Es seguro cortarlo: el recolector guarda cada página en su propia transacción y el alertador
        # reserva cada alerta antes de enviarla (nunca la duplica).
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.wait()
        candado.release()


def ejecutar_recolector(paginas: int = 5, timeout: int = 900):
    """Ejecuta workers/recolector.py (python -m workers.recolector) y va devolviendo (yield) las líneas de progreso.
    Solo se muestran líneas conocidas; el detalle técnico va a logs/panel.log.
    Al final devuelve (return) True/False según el resultado."""
    codigo = yield from _ejecutar_worker(_recolector_lock, "workers.recolector", ["--paginas", str(int(paginas))],
                                         timeout, "El recolector ya se está ejecutando.", visibles=_LINEAS_VISIBLES)
    return codigo == 0


def ejecutar_alertador(dry_run: bool = True, ignorar_horario: bool = False, timeout: int = 600):
    """Ejecuta workers/alertador.py bajo demanda y devuelve (yield) su salida, que no contiene secretos ni chat_id.
    Esa salida (con los mensajes del simulacro) no se copia al log: el worker ya registra cada intento.
    Al final devuelve (return) el código de salida: 0 sin fallos, 1 algún envío falló, 2 configuración."""
    argumentos = (["--dry-run"] if dry_run else []) + (["--ignorar-horario"] if ignorar_horario else [])
    return (yield from _ejecutar_worker(_alertador_lock, "workers.alertador", argumentos, timeout,
                                        "El alertador ya se está ejecutando.", registrar_salida=False))


# =========================================================================== servicios con crédito
@dataclass
class ResultadoServicio:
    nombre_archivo: str
    contenido: bytes
    saldo: int
    desde_cache: bool
    simulado: bool
    entregable_id: int
    alertas: list = field(default_factory=list)  # posibles prompt injections reportadas por la IA
    avisos: list = field(default_factory=list)   # avisos operativos (p.ej. bases no verificables)
    semaforo: dict = None                        # reglas_negocio.evaluar_semaforo para ESTE cliente


def documento_bases(con, licitacion_id: str):
    """Documento de bases a analizar: prioriza las 'bases integradas' y luego el más reciente."""
    candidatos = [d for d in database.documentos_de_licitacion(con, licitacion_id)
                  if d["tipo"] == "biddingDocuments" and url_segura(d["url"])]
    if not candidatos:
        return None
    return max(candidatos, key=lambda d: ("integrad" in (d["titulo"] or "").lower(), d["fecha_publicacion"] or ""))


def _analisis_simulado(con, lic) -> dict:
    """Análisis de prueba con la MISMA estructura que el real (validado contra el esquema)."""
    ne = cerebro_ia.NO_ESPECIFICADO
    items = database.items_de_licitacion(con, lic["id"])
    productos = "; ".join(f"{i['producto_id']} {i['producto_desc']}" for i in items)[:500]
    analisis = {
        "resumen_ejecutivo": "[SIMULADO] Análisis de prueba generado sin IA a partir de los datos OCDS. No usar para decidir.",
        "objeto_contratacion": lic["descripcion"] or ne,
        "tipo_procedimiento": lic["metodo"] or ne,
        "nomenclatura": lic["titulo"] or ne,
        "entidad_convocante": lic["entidad"] or ne,
        "valor_referencial_o_cuantia": f"{lic['moneda'] or 'PEN'} {lic['monto']:,.2f}" if lic["monto"] else ne,
        "sistema_contratacion": f"[SIMULADO] {ne}",
        "plazo_ejecucion": f"[SIMULADO] {ne}",
        "lugar_prestacion": " / ".join(x for x in (lic["departamento"], lic["provincia"]) if x) or ne,
        "cronograma": [{"etapa": "[SIMULADO] Presentación de ofertas", "fecha": ne, "pagina": 0}],
        "requisitos_calificacion": {
            "capacidad_legal": [{"requisito": "[SIMULADO] Inscripción vigente en el RNP según el objeto", "pagina": 0}],
            "personal_clave": [{"cargo": "[SIMULADO] Responsable técnico", "profesion": ne, "experiencia_minima": ne,
                                "detalle": f"Productos: {productos or ne}", "pagina": 0}],
            "equipamiento_estrategico": [],
            "experiencia_postor_especialidad": {"monto_minimo": ne, "descripcion": "[SIMULADO] Revisar en las bases", "pagina": 0},
        },
        "factores_evaluacion": [{"factor": "[SIMULADO] Precio", "puntaje_maximo": ne, "tipo": "ECONOMICO", "pagina": 0}],
        "penalidades_y_riesgos": [{"descripcion": "[SIMULADO] Verificar penalidades y garantías en las bases", "nivel": "MEDIO", "pagina": 0}],
        "citas_paginas": [],
        "recomendacion": {"decision": "EVALUAR_CON_CUIDADO", "fundamento": "[SIMULADO] Sin análisis real de las bases."},
        "semaforo": "AMARILLO",
        "fundamento_semaforo": "[SIMULADO] Sin análisis real de las bases: no se evaluaron requisitos ni candados.",
        "alerta_regimen": reglas_negocio.tipo_objeto(lic) in ("BIEN", "OBRA", "BIEN_U_OBRA"),
        "fundamento_alerta_regimen": "[SIMULADO] Deducido de la categoría OCDS del proceso, no de los TDR.",
        "experiencia_requerida_soles": 0,
        "permite_consorcio": "NO_ESPECIFICADO",
        "candados_detectados": [{"descripcion": "[SIMULADO] Revisar requisitos restrictivos y plazos en las bases",
                                 "tipo": "OTRO", "pagina": 0,
                                 "sustento_observacion": "[SIMULADO] Sin análisis real: no presentar como observación."}],
        "alertas_seguridad": [],
    }
    cerebro_ia.validar_esquema(analisis, cerebro_ia.ESQUEMA_ANALISIS)
    analisis["_metadatos"] = {"simulado": True}
    return analisis


def _borrador_simulado(analisis: dict, n_cvs: int) -> dict:
    m = cerebro_ia.MARCADOR_FIRMA
    req = analisis["requisitos_calificacion"]
    borrador = {
        "informe_viabilidad": {"conclusion": "VIABLE_CON_OBSERVACIONES",
                               "fundamento": f"[SIMULADO] Borrador de prueba sin IA. CVs anonimizados disponibles: {n_cvs}.",
                               "riesgos_principales": [r["descripcion"] for r in analisis["penalidades_y_riesgos"]][:5]},
        "matriz_cumplimiento": [{"requisito": r["requisito"], "exigido_en_bases": r["requisito"], "acreditacion_del_postor": m,
                                 "estado": "POR_VERIFICAR", "pagina_bases": r["pagina"]} for r in req["capacidad_legal"]],
        "comparativo_personal_clave": [{"cargo": p["cargo"], "perfil_exigido": f"{p['profesion']} - {p['experiencia_minima']}",
                                        "perfil_propuesto": "[SIMULADO] Ver CVs anonimizados", "brecha": "Por verificar",
                                        "estado": "POR_VERIFICAR"} for p in req["personal_clave"]],
        "documentos_faltantes": ["[SIMULADO] Constancia de inscripción vigente en el RNP"],
        "checklist_presentacion": [{"documento": "Declaración jurada de datos del postor", "obligatorio": True, "observacion": m},
                                   {"documento": "Promesa de consorcio (si corresponde)", "obligatorio": False, "observacion": m}],
        "borrador_propuesta_tecnica": [{"titulo": "1. Presentación del postor", "contenido": f"[SIMULADO] {m}"},
                                       {"titulo": "2. Propuesta técnica", "contenido": f"[SIMULADO] Metodología y plan de trabajo: {m}"}],
        "alertas_seguridad": [],
    }
    cerebro_ia.validar_esquema(borrador, cerebro_ia.ESQUEMA_BORRADOR)
    return cerebro_ia.asegurar_marcadores(borrador)


def _cache_real_licitacion(con, licitacion_id: str):
    fila = con.execute("SELECT * FROM analisis_bases_cache WHERE licitacion_id = ?", (licitacion_id,)).fetchone()
    return fila if fila is not None and not fila["hash_pdf"].startswith(PREFIJO_MOCK) else None


def _preparar_bases_reales(con, lic, pdf_manual):
    """Obtiene el PDF de las bases ANTES de cobrar (flujo híbrido).

    1. PDF subido por el operador -> se usa ese (respaldo ante el HTTP 403 del SEACE).
    2. Si no, descarga automática blindada.
    3. Si la descarga falla y la licitación ya tiene un análisis REAL guardado, se reutiliza con aviso.
    4. Si no hay nada, se pide la subida manual sin cobrar.
    Devuelve (PDFDescargado o None, aviso). None significa 'usar el análisis real guardado'."""
    if pdf_manual is not None:
        return pdf_manual, None
    guardado = _cache_real_licitacion(con, lic["id"])
    doc = documento_bases(con, lic["id"])
    try:
        if doc is None:
            raise lector_pdf.ErrorDescarga("La licitación no tiene un enlace https válido a las bases.")
        lector_pdf.validar_url(doc["url"])  # https + dominio permitido (descargar_pdf lo repite en cada salto)
        return lector_pdf.descargar_pdf(doc["url"]), None
    except (lector_pdf.ErrorDescarga, lector_pdf.ErrorPDF) as e:
        if guardado is None:
            raise ServicioError(f"No se pudieron obtener las bases automáticamente: {e} Descárgalas desde el SEACE "
                                "y súbelas en «Bases PDF (subida manual)». No se cobró ningún crédito.") from None
        logger().warning("Bases no descargables para %s (%s); se reutiliza el análisis guardado", lic["id"], e)
        return None, (f"No se pudo verificar si las bases cambiaron: {e} Se usó el análisis guardado el "
                      f"{a_lima(guardado['fecha_analisis'])}. Si hubo bases integradas nuevas, súbelas manualmente.")


def _aduana_texto(con, pdf, avisos: list):
    """Aduana pre-cobro: el PDF de bases debe tener texto real (no un escaneo en imagen).

    Se ejecuta ANTES de creditos.consumir_creditos: si el PDF no sirve, no hay asiento en el libro
    mayor. Un PDF cuyo SHA-256 ya tiene análisis real se da por válido (ya pasó la aduana) y no se
    vuelve a extraer. Devuelve el TextoPDF (o None) para que _obtener_analisis no extraiga dos veces."""
    if pdf is None or database.obtener_analisis_por_hash(con, pdf.sha256) is not None:
        return None
    try:
        texto = lector_pdf.validar_texto_extraible(pdf.datos)
    except lector_pdf.ErrorPDF as e:
        raise ServicioError(f"PDF de bases rechazado: {e} No se cobró ningún crédito.") from None
    if texto.paginas_sin_texto:
        avisos.append(f"{texto.paginas_sin_texto} de {texto.paginas_incluidas} página(s) de las bases no tienen "
                      "texto extraíble (posible escaneo parcial): su contenido no se analizó. Revísalas a mano.")
    return texto


def _obtener_analisis(con, lic, pdf=None, texto=None) -> tuple:
    """Devuelve (análisis, desde_cache, simulado). Nunca mezcla caché MOCK: con análisis reales.
    En modo real, `pdf` viene de _preparar_bases_reales (None = usar el análisis real guardado) y
    `texto` de _aduana_texto (ya validado antes de cobrar)."""
    if config.ia_simulada():
        fila = con.execute("SELECT * FROM analisis_bases_cache WHERE licitacion_id = ?", (lic["id"],)).fetchone()
        if fila is not None and fila["hash_pdf"].startswith(PREFIJO_MOCK):
            return json.loads(fila["resumen_json"]), True, True
        analisis = _analisis_simulado(con, lic)
        if fila is None:  # si ya hay un análisis REAL, el simulado no lo pisa
            huella = hashlib.sha256((_url_bases(con, lic["id"]) or lic["id"]).encode()).hexdigest()
            database.guardar_analisis_cache(con, lic["id"], PREFIJO_MOCK + huella, analisis, 0)
        return analisis, False, True

    if pdf is None:
        fila = _cache_real_licitacion(con, lic["id"])
        if fila is None:  # defensa: _preparar_bases_reales ya lo garantiza
            raise ServicioError("No hay bases ni análisis guardado para esta licitación.")
        return json.loads(fila["resumen_json"]), True, False
    fila = database.obtener_analisis_por_hash(con, pdf.sha256)
    if fila is not None:  # mismo PDF ya analizado: no se gasta API
        if fila["licitacion_id"] != lic["id"]:
            database.guardar_analisis_cache(con, lic["id"], pdf.sha256, json.loads(fila["resumen_json"]), 0)
        return json.loads(fila["resumen_json"]), True, False
    if texto is None:  # defensa: _aduana_texto ya lo extrajo y validó antes de cobrar
        texto = lector_pdf.validar_texto_extraible(pdf.datos)
    analisis, tokens = cerebro_ia.analizar_bases_pdf_con_uso(texto.texto, paginas_total=texto.paginas_total)
    manual = pdf.url_final == lector_pdf.ORIGEN_MANUAL
    analisis["_metadatos"] = {"simulado": False, "proveedor": config.proveedor_ia(), "modelo": config.modelo_ia(),
                              "origen": "subida manual" if manual else "descarga automática",
                              "documento": "Bases subidas por el operador" if manual
                              else (documento_bases(con, lic["id"]) or {"titulo": "Bases"})["titulo"],
                              "paginas_total": texto.paginas_total, "paginas_analizadas": texto.paginas_incluidas,
                              "truncado": texto.truncado}
    database.guardar_analisis_cache(con, lic["id"], pdf.sha256, analisis, tokens)
    return analisis, False, False


def _cvs_anonimizados(cliente_id: int, nombres_a_ocultar=None) -> tuple:
    """Texto de los CVs del cliente, anonimizado en local. Devuelve (texto, n_cvs, n_datos_ocultos).
    `nombres_a_ocultar`: nombres completos del personal clave indicados por el operador.
    Los nombres de archivo no se envían (suelen contener el nombre de la persona)."""
    partes, ocultos = [], 0
    for ruta in archivos.listar_archivos_cliente(config.CARPETA_CVS, cliente_id, ".pdf")[:10]:
        try:
            texto = lector_pdf.extraer_texto(archivos.leer_archivo_cliente(config.CARPETA_CVS, cliente_id, ruta.name),
                                             max_caracteres=40_000).texto
        except lector_pdf.ErrorPDF as e:
            logger().warning("CV omitido (cliente=%s): %s", cliente_id, e)
            continue
        resultado = privacidad_pii.anonimizar(texto, nombres_a_ocultar)
        ocultos += resultado.total
        partes.append(f"=== CV {len(partes) + 1} ===\n{resultado.texto}")
    texto = "\n\n".join(partes)[:cerebro_ia.MAX_CARACTERES_CVS]
    if residuales := privacidad_pii.verificar_sin_pii(texto, nombres_a_ocultar):
        raise ServicioError(f"Quedaron datos personales sin anonimizar en los CVs ({', '.join(residuales)}).")
    return texto, len(partes), ocultos


# --------------------------------------------------------------------------- Word
_AZUL, _BLANCO = "1F4E79", (0xFF, 0xFF, 0xFF)


def _sombrear(celda, color: str) -> None:
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    shd = OxmlElement("w:shd")
    shd.set(qn("w:val"), "clear")
    shd.set(qn("w:color"), "auto")
    shd.set(qn("w:fill"), color)
    celda._tc.get_or_add_tcPr().append(shd)


def _escribir(parrafo, texto) -> None:
    """Escribe texto resaltando en amarillo cada marcador [COMPLETAR / FIRMAR POR EL POSTOR]."""
    from docx.enum.text import WD_COLOR_INDEX

    marcador = cerebro_ia.MARCADOR_FIRMA
    for n, trozo in enumerate(str(texto).split(marcador)):
        if n:
            run = parrafo.add_run(marcador)
            run.bold = True
            run.font.highlight_color = WD_COLOR_INDEX.YELLOW
        if trozo:
            parrafo.add_run(trozo)


def _pag(n) -> str:
    return str(n) if n else "—"


def _tabla(doc, encabezados: list, filas: list) -> None:
    from docx.shared import RGBColor

    if not filas:
        doc.add_paragraph("Sin información.").italic = True
        return
    tabla = doc.add_table(rows=1, cols=len(encabezados))
    tabla.style = "Table Grid"
    for celda, texto in zip(tabla.rows[0].cells, encabezados):
        run = celda.paragraphs[0].add_run(texto)
        run.bold = True
        run.font.color.rgb = RGBColor(*_BLANCO)
        _sombrear(celda, _AZUL)
    for fila in filas:
        for celda, valor in zip(tabla.add_row().cells, fila):
            _escribir(celda.paragraphs[0], valor)
    doc.add_paragraph()


def _lista(doc, elementos) -> None:
    if not elementos:
        doc.add_paragraph("Sin información.")
    for e in elementos:
        _escribir(doc.add_paragraph(style="List Bullet"), e)


_COLOR_SEMAFORO = {"VERDE": "1E8449", "AMARILLO": "B7950B", "ROJO": "C0392B"}
_TIPO_CANDADO = {"REQUISITO_RESTRICTIVO": "Requisito restrictivo", "PLAZO_CRITICO": "Plazo crítico",
                 "DIRECCIONAMIENTO": "Posible direccionamiento", "OTRO": "Otro"}


def _seccion_viabilidad(doc, cliente, semaforo: dict) -> None:
    """Semáforo por cliente + candados para la etapa de consultas y observaciones (Ley N° 32069)."""
    from docx.shared import Pt, RGBColor

    doc.add_heading(f"Semáforo de viabilidad para {cliente['nombre_empresa']}", level=1)
    tabla = doc.add_table(rows=1, cols=1)
    tabla.style = "Table Grid"
    celda = tabla.rows[0].cells[0]
    _sombrear(celda, _COLOR_SEMAFORO[semaforo["semaforo"]])
    run = celda.paragraphs[0].add_run(f"SEMÁFORO: {semaforo['semaforo']}")
    run.bold = True
    run.font.size = Pt(14)
    run.font.color.rgb = RGBColor(*_BLANCO)
    doc.add_paragraph()
    _lista(doc, semaforo["motivos"])
    regimen = reglas_negocio.REGIMENES.get(cliente["regimen_tributario"], cliente["regimen_tributario"])
    doc.add_paragraph(f"Régimen del cliente: {regimen}. Alerta de régimen en las bases: "
                      f"{'SÍ (exigen factura, bienes/materiales o ejecución a todo costo)' if semaforo['alerta_regimen'] else 'No'}.")
    doc.add_heading("Candados para la etapa de consultas y observaciones", level=2)
    _tabla(doc, ["Tipo", "Requisito o plazo", "Sustento para observar", "Pág."],
           [[_TIPO_CANDADO.get(c.get("tipo"), "Otro"), c.get("descripcion", ""), c.get("sustento_observacion", ""),
             _pag(c.get("pagina"))] for c in semaforo["candados"]])


def _motor(meta: dict) -> str:
    """'Gemini (gemini-3.5-flash-lite)' / 'Claude (…)'. Los análisis anteriores a PROVEEDOR_IA no guardan proveedor: Claude."""
    proveedor = meta.get("proveedor") or "anthropic"
    modelo = meta.get("modelo") or (config.modelo_gemini() if proveedor == "gemini" else config.modelo_claude())
    return f"{config.NOMBRES_PROVEEDOR.get(proveedor, proveedor)} ({modelo})"


def _docx(cliente, lic, tipo: str, resumen: dict, simulado: bool, borrador: dict = None, semaforo: dict = None) -> bytes:
    from docx import Document
    from docx.shared import Pt, RGBColor

    doc = Document()
    doc.styles["Normal"].font.name = "Calibri"
    doc.styles["Normal"].font.size = Pt(10)
    doc.add_heading(NOMBRES[tipo], level=0)
    meta = resumen.get("_metadatos", {})

    def aviso(texto, color):
        run = doc.add_paragraph().add_run(texto)
        run.bold = True
        run.font.color.rgb = RGBColor(*color)

    if simulado:
        aviso("DOCUMENTO DE PRUEBA - generado en modo simulado (sin IA). No enviar al cliente.", (0xC0, 0, 0))
    if meta.get("truncado"):
        aviso(f"Bases extensas: se analizaron {meta.get('paginas_analizadas')} de {meta.get('paginas_total')} páginas. "
              "Revise manualmente las páginas restantes.", (0xC5, 0x5A, 0x11))

    _tabla(doc, ["Campo", "Detalle"], [
        ["Cliente", cliente["nombre_empresa"]], ["RUC", cliente["ruc"] or "—"],
        ["Proceso", resumen.get("nomenclatura") or lic["titulo"]], ["Entidad", resumen.get("entidad_convocante") or lic["entidad"]],
        ["Tipo de procedimiento", resumen.get("tipo_procedimiento", "—")],
        ["Valor referencial / cuantía", resumen.get("valor_referencial_o_cuantia", "—")],
        ["Sistema de contratación", resumen.get("sistema_contratacion", "—")],
        ["Plazo de ejecución", resumen.get("plazo_ejecucion", "—")], ["Lugar", resumen.get("lugar_prestacion", "—")],
        ["Publicación (Lima)", a_lima(lic["fecha_publicacion"])], ["Generado (Lima)", ahora_lima().strftime("%d/%m/%Y %H:%M")],
        ["Motor", "Simulado" if simulado else _motor(meta)],
    ])

    alertas = list(resumen.get("alertas_seguridad", [])) + list((borrador or {}).get("alertas_seguridad", []))
    if alertas:
        doc.add_heading("⚠ Alertas de seguridad (posibles instrucciones ocultas en los documentos)", level=1)
        _lista(doc, alertas)

    _seccion_viabilidad(doc, cliente, semaforo or reglas_negocio.evaluar_semaforo(resumen, cliente, lic))

    if tipo == "ANALISIS_BASES":
        doc.add_heading("Resumen ejecutivo", level=1)
        _escribir(doc.add_paragraph(), resumen["resumen_ejecutivo"])
        rec = resumen["recomendacion"]
        p = doc.add_paragraph()
        p.add_run(f"Recomendación preliminar: {rec['decision'].replace('_', ' ')}. ").bold = True
        p.add_run(rec["fundamento"])
        doc.add_heading("Objeto de la contratación", level=1)
        doc.add_paragraph(resumen["objeto_contratacion"])
        doc.add_heading("Cronograma", level=1)
        _tabla(doc, ["Etapa", "Fecha", "Pág."], [[c["etapa"], c["fecha"], _pag(c["pagina"])] for c in resumen["cronograma"]])
        req = resumen["requisitos_calificacion"]
        doc.add_heading("Requisitos de calificación", level=1)
        doc.add_heading("Capacidad legal", level=2)
        _tabla(doc, ["Requisito", "Pág."], [[r["requisito"], _pag(r["pagina"])] for r in req["capacidad_legal"]])
        doc.add_heading("Personal clave", level=2)
        _tabla(doc, ["Cargo", "Profesión", "Experiencia mínima", "Detalle", "Pág."],
               [[p["cargo"], p["profesion"], p["experiencia_minima"], p["detalle"], _pag(p["pagina"])] for p in req["personal_clave"]])
        doc.add_heading("Equipamiento estratégico", level=2)
        _tabla(doc, ["Descripción", "Pág."], [[e["descripcion"], _pag(e["pagina"])] for e in req["equipamiento_estrategico"]])
        doc.add_heading("Experiencia del postor en la especialidad", level=2)
        exp = req["experiencia_postor_especialidad"]
        _tabla(doc, ["Monto mínimo", "Descripción", "Pág."], [[exp["monto_minimo"], exp["descripcion"], _pag(exp["pagina"])]])
        doc.add_heading("Factores de evaluación", level=1)
        _tabla(doc, ["Factor", "Tipo", "Puntaje máximo", "Pág."],
               [[f["factor"], f["tipo"], f["puntaje_maximo"], _pag(f["pagina"])] for f in resumen["factores_evaluacion"]])
        doc.add_heading("Penalidades y riesgos", level=1)
        _tabla(doc, ["Nivel", "Descripción", "Pág."],
               [[r["nivel"], r["descripcion"], _pag(r["pagina"])] for r in resumen["penalidades_y_riesgos"]])
        doc.add_heading("Citas de páginas", level=1)
        _tabla(doc, ["Requisito", "Páginas"],
               [[c["requisito"], ", ".join(map(str, c["paginas"])) or "—"] for c in resumen["citas_paginas"]])
    else:
        b = borrador
        iv = b["informe_viabilidad"]
        doc.add_heading("Informe de viabilidad", level=1)
        doc.add_paragraph().add_run(f"Conclusión: {iv['conclusion'].replace('_', ' ')}").bold = True
        _escribir(doc.add_paragraph(), iv["fundamento"])
        _lista(doc, iv["riesgos_principales"])
        doc.add_heading("Matriz de cumplimiento del postor", level=1)
        _tabla(doc, ["Requisito", "Exigido en bases", "Acreditación del postor", "Estado", "Pág."],
               [[m["requisito"], m["exigido_en_bases"], m["acreditacion_del_postor"], m["estado"].replace("_", " "),
                 _pag(m["pagina_bases"])] for m in b["matriz_cumplimiento"]])
        doc.add_heading("Personal clave: exigido vs. propuesto (anonimizado)", level=1)
        _tabla(doc, ["Cargo", "Perfil exigido", "Perfil propuesto", "Brecha", "Estado"],
               [[c["cargo"], c["perfil_exigido"], c["perfil_propuesto"], c["brecha"], c["estado"].replace("_", " ")]
                for c in b["comparativo_personal_clave"]])
        doc.add_heading("Documentos faltantes", level=1)
        _lista(doc, b["documentos_faltantes"])
        doc.add_heading("Checklist de presentación", level=1)
        _tabla(doc, ["☐", "Documento", "Obligatorio", "Observación"],
               [["☐", c["documento"], "Sí" if c["obligatorio"] else "No", c["observacion"]] for c in b["checklist_presentacion"]])
        doc.add_heading("Borrador técnico de propuesta", level=1)
        for seccion in b["borrador_propuesta_tecnica"]:
            doc.add_heading(seccion["titulo"], level=2)
            for linea in seccion["contenido"].split("\n"):
                if linea.strip():
                    _escribir(doc.add_paragraph(), linea)

    pie = doc.sections[0].footer.paragraphs[0]
    pie.text = (f"Confidencial - {cliente['nombre_empresa']}. Documento preparado con apoyo de IA: verifique contra las "
                "bases oficiales publicadas en el SEACE antes de presentar.")
    pie.runs[0].font.size = Pt(8)
    buffer = io.BytesIO()
    doc.save(buffer)
    return buffer.getvalue()


# --------------------------------------------------------------------------- orquestación
def ejecutar_servicio(con, cliente_id: int, licitacion_id: str, tipo: str, *, pdf_bases: bytes = None,
                      nombres_a_ocultar=None) -> ResultadoServicio:
    """`pdf_bases`: PDF de las bases subido por el operador (opcional; respaldo ante el 403 del SEACE).
    `nombres_a_ocultar`: lista o texto separado por comas con nombres del personal clave (Ley 29733)."""
    if tipo not in COSTOS:
        raise ServicioError("Tipo de servicio inválido.")
    costo = COSTOS[tipo]

    # ---- 1. Validaciones antes de cobrar
    cliente = database.obtener_cliente(con, cliente_id)
    if cliente is None:
        raise ServicioError("Cliente inexistente.")
    if not cliente["activo"]:
        raise ServicioError("El cliente está inactivo.")
    lic = database.obtener_licitacion(con, licitacion_id)
    if lic is None:
        raise ServicioError("Licitación inexistente.")
    # Motor de reglas (Ley 32069): descarte determinístico ANTES de leer PDFs, cobrar o gastar tokens.
    if motivo := reglas_negocio.motivo_descarte(cliente, lic):
        logger().info("Servicio %s descartado por reglas de negocio: cliente=%s licitacion=%s", tipo, cliente_id, lic["id"])
        raise ServicioError(f"{motivo}. Licitación descartada antes de cobrar: no se cobró ningún crédito "
                            "ni se usó la IA.")
    pdf_manual = None
    if pdf_bases is not None:  # mismas verificaciones que la descarga: 50 MB, %PDF-, SHA-256
        try:
            pdf_manual = lector_pdf.cargar_pdf_manual(pdf_bases)
        except lector_pdf.ErrorPDF as e:
            raise ServicioError(f"PDF de bases rechazado: {e}") from None
    elif not lic["tiene_bases"]:
        raise ServicioError("Esta licitación no tiene bases publicadas: sube el PDF de las bases manualmente.")
    if isinstance(nombres_a_ocultar, str):
        nombres_a_ocultar = privacidad_pii.separar_nombres(nombres_a_ocultar)
    pdf, avisos = None, []
    if not config.ia_simulada():
        if tipo == "BORRADOR_WORD" and config.proveedor_ia() == "gemini":  # CVs y datos del cliente: no al nivel gratuito
            raise ServicioError(f"{cerebro_ia.MENSAJE_BORRADOR_GEMINI} No se cobró ningún crédito.")
        try:
            cerebro_ia.verificar_disponible()
        except cerebro_ia.ErrorIA as e:
            raise ServicioError(str(e)) from None
        pdf, aviso = _preparar_bases_reales(con, lic, pdf_manual)  # antes de cobrar: un 403 no genera cobro
        if aviso:
            avisos.append(aviso)
    # Aduana de texto (ambos modos): un PDF escaneado se rechaza aquí, sin asiento en el libro mayor
    texto_bases = _aduana_texto(con, pdf if pdf is not None else pdf_manual, avisos)

    # ---- 2. Cobro (atómico; lanza SaldoInsuficienteError sin efectos)
    saldo = creditos.consumir_creditos(cliente_id, costo, f"{NOMBRES[tipo]} - {lic['titulo']}", lic["id"], con=con)

    # ---- 3. Producción del entregable; ante cualquier fallo, reembolso automático
    ruta = None
    try:
        analisis, desde_cache, simulado = _obtener_analisis(con, lic, pdf, texto_bases)
        borrador = None
        if tipo == "BORRADOR_WORD":
            texto_cvs, n_cvs, n_ocultos = _cvs_anonimizados(cliente_id, nombres_a_ocultar)
            borrador = (_borrador_simulado(analisis, n_cvs) if simulado
                        else cerebro_ia.generar_borrador_propuesta(analisis, texto_cvs, dict(cliente),
                                                                   nombres_ocultos=nombres_a_ocultar))
            logger().info("Borrador: cliente=%s cvs=%s datos_personales_ocultos=%s", cliente_id, n_cvs, n_ocultos)
        semaforo = reglas_negocio.evaluar_semaforo(analisis, cliente, lic)  # por cliente: el análisis es compartido
        contenido = _docx(cliente, lic, tipo, analisis, simulado, borrador, semaforo)
        # sufijo aleatorio: dos entregables en el mismo segundo no deben chocar (escribir_nuevo no sobrescribe)
        nombre = nombre_seguro(f"{tipo}_{lic['titulo']}_{ahora_lima():%Y%m%d-%H%M%S}_{uuid.uuid4().hex[:6]}", ".docx")
        ruta = ruta_en_carpeta_cliente(config.CARPETA_BORRADORES, cliente_id, nombre)
        escribir_nuevo(ruta, contenido)
        entregable_id = database.registrar_entregable(con, cliente_id, lic["id"], tipo, ruta)
        alertas = list(analisis.get("alertas_seguridad", [])) + list((borrador or {}).get("alertas_seguridad", []))
        if alertas:
            logger().warning("IA reportó %s alerta(s) de seguridad en licitación %s", len(alertas), lic["id"])
        logger().info("Servicio %s entregado: cliente=%s licitacion=%s cache=%s simulado=%s",
                      tipo, cliente_id, lic["id"], desde_cache, simulado)
        return ResultadoServicio(nombre, contenido, saldo, desde_cache, simulado, entregable_id, alertas, avisos, semaforo)
    except BaseException as e:
        if ruta is not None and ruta.exists():
            ruta.unlink(missing_ok=True)
        try:
            creditos.reembolsar_creditos(cliente_id, costo, f"Reembolso automático: falló {NOMBRES[tipo]}", lic["id"], con=con)
        except Exception:
            logger().critical("NO se pudo reembolsar %s crédito(s) al cliente %s (licitación %s)",
                              costo, cliente_id, lic["id"], exc_info=True)
            raise ServicioError(f"Falló el servicio y NO se pudo reembolsar automáticamente. "
                                f"Reembolsa {costo} crédito(s) manualmente y revisa logs/panel.log.") from e
        logger().error("Servicio %s falló y se reembolsó: cliente=%s licitacion=%s",
                       tipo, cliente_id, lic["id"], exc_info=True)
        if isinstance(e, (ServicioError, cerebro_ia.ErrorIA, lector_pdf.ErrorDescarga, lector_pdf.ErrorPDF)):
            raise ServicioError(f"{e} Se reembolsaron {costo} crédito(s) automáticamente.") from e
        if isinstance(e, Exception):
            raise ServicioError(f"No se pudo generar el entregable. Se reembolsaron {costo} crédito(s) automáticamente.") from e
        raise
