"""reglas_negocio.py - Motor de reglas de negocio (Ley N° 32069). Determinístico, sin IA ni base de datos.

Dos momentos:

1. DESCARTE PRE-IA (motivo_descarte): reglas duras que se aplican ANTES de cobrar y de gastar tokens.
     * La entidad convocante está en `entidades_excluidas` del cliente (bloqueo preventivo de
       impedimentos por parentesco/cargo o jurisdicción).
     * Cliente RUC 10 con recibos por honorarios (RHE) frente a bienes u obras (exigen factura).
   Una licitación descartada no genera asiento en el libro mayor ni llamada a la API.

2. SEMÁFORO POR CLIENTE (evaluar_semaforo): combina la evaluación de Claude de las bases (genérica,
   cacheada por SHA-256 del PDF y compartida entre clientes) con el perfil del cliente.
   Las reglas solo pueden EMPEORAR el semáforo de la IA (VERDE -> AMARILLO -> ROJO), nunca mejorarlo.

3. CRONOGRAMA (evaluar_cronograma): vigencia y urgencia según las fechas del OCDS, comparadas con la hora actual
   (las fechas llevan zona; sin zona se asumen de Lima).
     * VENCIDA: ya cerró el registro de participantes. Nunca se alerta ni entra en el mensaje.
     * URGENTE: faltan menos de HORAS_URGENCIA (48 h) para el cierre del registro o de consultas y observaciones.
   Limitación del origen: el OCDS del OECE publica tenderPeriod como marcador (inicio = fin = 00:00 del día de la
   convocatoria), no como el cierre real del registro; ese marcador se ignora. Hoy, en la práctica, VENCIDA solo
   aparece si llega un tenderPeriod real, y URGENTE sale de enquiryPeriod.endDate (consultas y observaciones).

¿Por qué el semáforo final no lo calcula Claude con los datos del cliente? Porque el análisis se
reutiliza entre clientes por hash del PDF: un semáforo personalizado quedaría servido al cliente
equivocado. Además, así el perfil comercial del cliente (experiencia facturada, régimen, entidades
excluidas) no sale hacia la API (minimización, Ley N° 29733) y el resultado es reproducible.
"""
import json
import re
import unicodedata
from datetime import datetime, timedelta, timezone

REGIMENES = {
    "RUC20_FACTURA": "Emite factura (RUC 20, o RUC 10 con negocio)",
    "RUC10_RHE": "RUC 10 · Recibos por honorarios (solo servicios y consultorías personales)",
}
CAPITULOS_RNP = {
    "BIENES": "Bienes",
    "SERVICIOS": "Servicios",
    "CONSULTORIA_OBRAS": "Consultoría de obras",
    "EJECUCION_OBRAS": "Ejecución de obras",
}
SEMAFOROS = ("VERDE", "AMARILLO", "ROJO")  # de menor a mayor gravedad

MOTIVO_ENTIDAD_EXCLUIDA = "Entidad excluida por regla de impedimento/jurisdicción"
MOTIVO_RHE = ("Cliente con RUC 10 y recibos por honorarios (RHE): no puede contratar bienes ni obras, "
              "que exigen factura")

MAX_ENTIDADES = 100
MIN_LARGO_ENTIDAD = 3
MAX_LARGO_ENTIDAD = 200
MAX_EXPERIENCIA = 10**12  # S/ 1 billón: cualquier valor mayor es un error de digitación

# Objeto de la contratación. OCDS: tender.mainProcurementCategory. Si falta, se deduce del método:
# en la Ley N° 32069 la Licitación Pública es para bienes y obras y el Concurso Público para servicios.
_CATEGORIAS = {"goods": "BIEN", "works": "OBRA", "services": "SERVICIO"}
_CAPITULOS_POR_OBJETO = {"BIEN": {"BIENES"}, "OBRA": {"EJECUCION_OBRAS"},
                         "SERVICIO": {"SERVICIOS", "CONSULTORIA_OBRAS"}}


class PerfilInvalidoError(ValueError):
    """Dato del perfil del cliente inválido. Mensaje apto para el operador."""


# =========================================================================== utilidades
def normalizar(texto) -> str:
    """Minúsculas, sin tildes, solo letras y números separados por un espacio."""
    texto = unicodedata.normalize("NFKD", str(texto or "")).encode("ascii", "ignore").decode("ascii").lower()
    return re.sub(r"[^a-z0-9]+", " ", texto).strip()


def _campo(fila, clave, por_defecto=None):
    """Lee un campo de un dict o sqlite3.Row sin fallar si la columna no existe (base sin migrar)."""
    try:
        valor = fila[clave]
    except (KeyError, IndexError):
        return por_defecto
    return por_defecto if valor is None else valor


def lista_json(valor) -> list:
    """Lista de textos desde la columna JSON de la BD (tolerante: [] si está vacía o dañada)."""
    if isinstance(valor, (list, tuple)):
        return [str(v) for v in valor]
    try:
        datos = json.loads(valor or "[]")
    except (TypeError, ValueError):
        return []
    return [str(v) for v in datos] if isinstance(datos, list) else []


def separar_lista(valor) -> list:
    """'Muni A, Muni B; Muni C\\nMuni D' o una lista -> textos limpios, sin duplicados (sin distinguir tildes)."""
    partes = valor if isinstance(valor, (list, tuple)) else re.split(r"[,;\n]+", str(valor or ""))
    vistos, resultado = set(), []
    for parte in partes:
        limpio = re.sub(r"\s+", " ", str(parte)).strip()
        clave = normalizar(limpio)
        if clave and clave not in vistos:
            vistos.add(clave)
            resultado.append(limpio)
    return resultado


# =========================================================================== perfil del cliente
def regimen_por_defecto(ruc) -> str:
    """Conservador: un RUC 10 se asume RHE (el operador lo cambia si emite factura)."""
    return "RUC10_RHE" if str(ruc or "").startswith("10") else "RUC20_FACTURA"


def validar_perfil(regimen_tributario, capitulos_rnp, experiencia_acumulada_soles, entidades_excluidas,
                   *, ruc=None) -> dict:
    """Valida y normaliza el perfil Ley 32069. Devuelve valores listos para guardar (listas como JSON)."""
    if regimen_tributario not in REGIMENES:
        raise PerfilInvalidoError(f"Régimen tributario inválido: elige {' o '.join(REGIMENES)}.")
    if regimen_tributario == "RUC10_RHE" and str(ruc or "").startswith("20"):
        raise PerfilInvalidoError("Un RUC 20 (persona jurídica) no emite recibos por honorarios: usa RUC20_FACTURA.")

    capitulos = []
    por_etiqueta = {normalizar(v): k for k, v in CAPITULOS_RNP.items()} | {normalizar(k): k for k in CAPITULOS_RNP}
    for cap in separar_lista(capitulos_rnp):
        clave = por_etiqueta.get(normalizar(cap))
        if clave is None:
            raise PerfilInvalidoError(f"Capítulo RNP desconocido: {cap!r}. Válidos: {', '.join(CAPITULOS_RNP.values())}.")
        if clave not in capitulos:
            capitulos.append(clave)
    capitulos.sort(key=list(CAPITULOS_RNP).index)

    if isinstance(experiencia_acumulada_soles, bool):
        raise PerfilInvalidoError("La experiencia acumulada debe ser un monto en soles.")
    try:
        experiencia = round(float(experiencia_acumulada_soles or 0))
    except (TypeError, ValueError):
        raise PerfilInvalidoError("La experiencia acumulada debe ser un monto en soles.") from None
    if not 0 <= experiencia <= MAX_EXPERIENCIA:
        raise PerfilInvalidoError("La experiencia acumulada debe estar entre S/ 0 y S/ 1 000 000 000 000.")

    entidades = separar_lista(entidades_excluidas)
    if len(entidades) > MAX_ENTIDADES:
        raise PerfilInvalidoError(f"Máximo {MAX_ENTIDADES} entidades excluidas.")
    for entidad in entidades:
        if len(normalizar(entidad)) < MIN_LARGO_ENTIDAD or len(entidad) > MAX_LARGO_ENTIDAD:
            raise PerfilInvalidoError(f"Entidad excluida inválida ({MIN_LARGO_ENTIDAD}-{MAX_LARGO_ENTIDAD} caracteres): "
                                      f"{entidad[:40]!r}.")
    return {"regimen_tributario": regimen_tributario,
            "capitulos_rnp": json.dumps(capitulos, ensure_ascii=False),
            "experiencia_acumulada_soles": experiencia,
            "entidades_excluidas": json.dumps(entidades, ensure_ascii=False)}


# =========================================================================== 1. descarte pre-IA
def tipo_objeto(lic):
    """'BIEN', 'OBRA', 'SERVICIO', 'BIEN_U_OBRA' (solo se sabe por el método) o None si no se puede saber."""
    categoria = _CATEGORIAS.get(str(_campo(lic, "categoria", "")).strip().lower())
    if categoria:
        return categoria
    metodo = normalizar(_campo(lic, "metodo", ""))
    if metodo.startswith("licitacion publica"):
        return "BIEN_U_OBRA"
    if metodo.startswith("concurso publico"):
        return "SERVICIO"
    return None


def entidad_excluida(cliente, lic):
    """Término de `entidades_excluidas` que coincide con la entidad (nombre o ID OCDS), o None.

    Coincide si el término aparece como palabras completas, sin distinguir tildes ni mayúsculas:
    «Municipalidad Provincial de Huancayo» bloquea «MUNICIPALIDAD PROVINCIAL DE HUANCAYO», pero «Jaqui»
    no bloquea «Jaquira». En un bloqueo preventivo de impedimentos, ante la duda se descarta."""
    objetivos = [f" {normalizar(_campo(lic, c, ''))} " for c in ("entidad", "entidad_id")]
    for termino in lista_json(_campo(cliente, "entidades_excluidas", "[]")):
        clave = normalizar(termino)
        if len(clave) >= MIN_LARGO_ENTIDAD and any(f" {clave} " in objetivo for objetivo in objetivos):
            return termino
    return None


def motivo_descarte(cliente, lic):
    """Motivo para descartar la licitación SIN cobrar ni llamar a la IA, o None si pasa las reglas duras."""
    if entidad_excluida(cliente, lic):
        return MOTIVO_ENTIDAD_EXCLUIDA
    objeto = tipo_objeto(lic)
    if _campo(cliente, "regimen_tributario") == "RUC10_RHE" and objeto in ("BIEN", "OBRA", "BIEN_U_OBRA"):
        return f"{MOTIVO_RHE} (objeto: {objeto.replace('_', ' ').lower()})"
    return None


# =========================================================================== 2. semáforo por cliente
def _peor(a: str, b: str) -> str:
    return max(a, b, key=SEMAFOROS.index)


def _soles(monto) -> str:
    return f"S/ {monto:,.0f}"


def evaluar_semaforo(analisis: dict, cliente, lic=None) -> dict:
    """Semáforo de viabilidad para ESTE cliente.

    Parte de la evaluación de Claude (`semaforo`, calculado solo con las bases) y aplica reglas
    del perfil que solo pueden empeorarlo:
      * alerta_regimen + cliente RUC10_RHE                              -> ROJO
      * experiencia acumulada < experiencia exigida, sin consorcio      -> ROJO
      * experiencia acumulada < experiencia exigida, consorcio posible  -> AMARILLO (viable en consorcio)
      * sin capítulo RNP del objeto (si el perfil declara capítulos)     -> AMARILLO (consorcio con socio inscrito)
    Devuelve {"semaforo", "semaforo_ia", "motivos", "alerta_regimen", "candados"}."""
    analisis = analisis or {}
    motivos = []
    ia = analisis.get("semaforo")
    if ia in SEMAFOROS:
        nivel = ia
        motivos.append(f"Evaluación de las bases (IA, Ley N° 32069): {ia}. {analisis.get('fundamento_semaforo', '')}".strip())
    else:
        ia, nivel = None, "AMARILLO"
        motivos.append("El análisis guardado es anterior al semáforo de viabilidad: vuelve a analizar las bases "
                       "para que la IA evalúe candados y régimen.")

    regimen = _campo(cliente, "regimen_tributario", "RUC20_FACTURA")
    alerta = analisis.get("alerta_regimen") is True
    if alerta and regimen == "RUC10_RHE":
        nivel = "ROJO"
        motivos.append("Las bases exigen factura, bienes/materiales o ejecución a todo costo: inviable con RUC 10 RHE. "
                       f"{analisis.get('fundamento_alerta_regimen', '')}".strip())

    requerida = analisis.get("experiencia_requerida_soles")
    experiencia = int(_campo(cliente, "experiencia_acumulada_soles", 0) or 0)
    if type(requerida) is int and requerida > 0:
        if experiencia < requerida:
            faltante = f"experiencia acumulada {_soles(experiencia)} < exigida {_soles(requerida)}"
            if analisis.get("permite_consorcio") == "NO":
                nivel = "ROJO"
                motivos.append(f"No viable: {faltante} y las bases no permiten consorcio.")
            else:
                nivel = _peor(nivel, "AMARILLO")
                motivos.append(f"Viable en consorcio: {faltante} (falta {_soles(requerida - experiencia)}).")
        else:
            motivos.append(f"La experiencia acumulada ({_soles(experiencia)}) cubre la exigida ({_soles(requerida)}).")

    if lic is not None:
        objeto = tipo_objeto(lic)
        necesarios = _CAPITULOS_POR_OBJETO.get(objeto)
        capitulos = set(lista_json(_campo(cliente, "capitulos_rnp", "[]")))
        if not capitulos:
            motivos.append("El perfil no registra capítulos del RNP: verifica la inscripción vigente antes de postular.")
        elif necesarios and not capitulos & necesarios:
            nivel = _peor(nivel, "AMARILLO")
            etiquetas = " o ".join(CAPITULOS_RNP[c] for c in sorted(necesarios))
            motivos.append(f"Sin capítulo RNP de {etiquetas}: solo viable en consorcio con un socio inscrito.")

    return {"semaforo": nivel, "semaforo_ia": ia, "motivos": motivos, "alerta_regimen": alerta,
            "candados": list(analisis.get("candados_detectados") or [])}


# =========================================================================== 3. cronograma
HORAS_URGENCIA = 48
ETIQUETA_URGENTE = "[⚠️ URGENTE - Cierra pronto]"
VIGENTE, URGENTE, VENCIDA = "VIGENTE", "URGENTE", "VENCIDA"
MOTIVO_VENCIDA = "Convocatoria vencida: el registro de participantes cerró"
HITOS = {"registro": "registro de participantes", "consultas": "plazo de consultas y observaciones"}
_LIMA = timezone(timedelta(hours=-5), "America/Lima")  # Perú no usa horario de verano


def _fecha(valor):
    """Fecha ISO del OCDS -> datetime con zona (sin zona se asume Lima); None si falta o no se entiende."""
    if not valor:
        return None
    try:
        dt = datetime.fromisoformat(str(valor).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=_LIMA)


def _texto_lima(dt) -> str:
    return dt.astimezone(_LIMA).strftime("%d/%m/%Y %H:%M")


def fechas_cronograma(lic) -> dict:
    """{'registro': cierre del registro de participantes, 'consultas': cierre de consultas y observaciones}
    (datetime o None). Campos de database.licitaciones_recientes: registro_inicio / registro_fin
    (tender.tenderPeriod) y consultas_fin (tender.enquiryPeriod.endDate). Un tenderPeriod con fin <= inicio
    es el marcador que publica el OECE, no un cierre real: se ignora."""
    inicio, fin = _fecha(_campo(lic, "registro_inicio")), _fecha(_campo(lic, "registro_fin"))
    return {"registro": fin if fin and (inicio is None or fin > inicio) else None,
            "consultas": _fecha(_campo(lic, "consultas_fin"))}


def evaluar_cronograma(lic, ahora=None) -> dict:
    """Vigencia de la convocatoria frente a la hora actual. Devuelve
    {"estado": VIGENTE|URGENTE|VENCIDA, "registro", "consultas", "hito", "horas_restantes", "motivo"}."""
    ahora = ahora or datetime.now(timezone.utc)
    fechas = fechas_cronograma(lic)
    if fechas["registro"] and fechas["registro"] <= ahora:
        return {"estado": VENCIDA, **fechas, "hito": "registro", "horas_restantes": 0.0,
                "motivo": f"{MOTIVO_VENCIDA} el {_texto_lima(fechas['registro'])} (hora de Lima)"}
    urgentes = sorted((fecha - ahora, hito) for hito, fecha in fechas.items()
                      if fecha and timedelta(0) < fecha - ahora <= timedelta(hours=HORAS_URGENCIA))
    if urgentes:
        falta, hito = urgentes[0]
        horas = round(falta.total_seconds() / 3600, 1)
        return {"estado": URGENTE, **fechas, "hito": hito, "horas_restantes": horas,
                "motivo": f"Cierra el {HITOS[hito]} el {_texto_lima(fechas[hito])} (en {horas:g} h)"}
    return {"estado": VIGENTE, **fechas, "hito": None, "horas_restantes": None, "motivo": None}
