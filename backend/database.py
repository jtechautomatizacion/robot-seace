"""database.py - Acceso a SQLite (WAL + FOREIGN KEYS) con tablas globales y tablas aisladas por cliente.

Tablas globales (datos públicos, compartidos):
    licitaciones, licitacion_items, licitacion_documentos, analisis_bases_cache
Tablas privadas (siempre filtradas por cliente_id):
    clientes, movimientos_creditos (libro mayor inmutable), entregables_cliente,
    alertas_enviadas (auditoría de alertas, v3: una sola alerta por cliente + licitación + canal)

Invariantes de integridad financiera, garantizadas por la propia base (no solo por Python):
    * movimientos_creditos no admite UPDATE ni DELETE.
    * Cada movimiento debe cuadrar con el anterior: saldo_resultante = saldo previo ± cantidad.
    * clientes.creditos_disponibles solo puede tomar el valor del último saldo_resultante del libro
      mayor: ningún UPDATE manual puede crear o borrar créditos sin un movimiento que lo respalde.
    * Un cliente nace con 0 créditos; los créditos entran solo por RECARGA.

Versiones del esquema (PRAGMA user_version): v1 = ESQUEMA; v2 = perfil Ley 32069 en clientes;
v3 = alertas automáticas (consentimiento y chat de Telegram en clientes + tabla alertas_enviadas).
"""
import json
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from backend import config
from backend import reglas_negocio
from workers import ocds

ESQUEMA_VERSION = 3

ESQUEMA = [
    # ------------------------------------------------------------------ GLOBALES
    """CREATE TABLE IF NOT EXISTS licitaciones (
        id                 TEXT PRIMARY KEY,           -- ocid del proceso
        titulo             TEXT,                       -- nomenclatura (tender.title)
        descripcion        TEXT,
        entidad            TEXT,
        monto              REAL,
        moneda             TEXT,
        fecha_publicacion  TEXT,
        url_ocds           TEXT,
        raw_json           TEXT,
        creado_en          TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
        -- columnas adicionales de la Fase 1 (filtros por cliente / ubicación de las bases)
        entidad_id         TEXT,
        departamento       TEXT,
        provincia          TEXT,
        metodo             TEXT,
        categoria          TEXT,
        fecha_release      TEXT,
        tiene_bases        INTEGER NOT NULL DEFAULT 0 CHECK (tiene_bases IN (0, 1)),
        actualizado_en     TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""",
    """CREATE TABLE IF NOT EXISTS licitacion_items (
        licitacion_id  TEXT NOT NULL REFERENCES licitaciones(id) ON DELETE CASCADE,
        item_id        TEXT NOT NULL,
        producto_id    TEXT,
        producto_desc  TEXT,
        esquema        TEXT,
        unspsc_id      TEXT,
        unspsc_desc    TEXT,
        PRIMARY KEY (licitacion_id, item_id)
    )""",
    """CREATE TABLE IF NOT EXISTS licitacion_documentos (
        licitacion_id      TEXT NOT NULL REFERENCES licitaciones(id) ON DELETE CASCADE,
        doc_id             TEXT NOT NULL,
        titulo             TEXT,
        url                TEXT,
        formato            TEXT,
        tipo               TEXT,
        fecha_publicacion  TEXT,
        PRIMARY KEY (licitacion_id, doc_id)
    )""",
    """CREATE TABLE IF NOT EXISTS analisis_bases_cache (
        licitacion_id   TEXT PRIMARY KEY REFERENCES licitaciones(id),
        hash_pdf        TEXT NOT NULL,
        resumen_json    TEXT NOT NULL,
        tokens_usados   INTEGER NOT NULL DEFAULT 0 CHECK (tokens_usados >= 0),
        fecha_analisis  TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""",
    "CREATE INDEX IF NOT EXISTS ix_lic_fecha ON licitaciones(fecha_publicacion)",
    "CREATE INDEX IF NOT EXISTS ix_lic_departamento ON licitaciones(departamento)",
    # ------------------------------------------------------------------ PRIVADAS (multi-tenant)
    """CREATE TABLE IF NOT EXISTS clientes (
        id                    INTEGER PRIMARY KEY AUTOINCREMENT,
        nombre_empresa        TEXT NOT NULL CHECK (length(trim(nombre_empresa)) > 0),
        ruc                   TEXT UNIQUE CHECK (ruc IS NULL OR (length(ruc) = 11 AND ruc NOT GLOB '*[^0-9]*')),
        rubro_palabras_clave  TEXT,
        monto_minimo          REAL NOT NULL DEFAULT 0 CHECK (monto_minimo >= 0),
        creditos_disponibles  INTEGER NOT NULL DEFAULT 0 CHECK (creditos_disponibles >= 0),
        activo                BOOLEAN NOT NULL DEFAULT 1 CHECK (activo IN (0, 1)),
        creado_en             TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""",
    """CREATE TABLE IF NOT EXISTS movimientos_creditos (
        id                INTEGER PRIMARY KEY AUTOINCREMENT,
        cliente_id        INTEGER NOT NULL,
        tipo              TEXT NOT NULL CHECK (tipo IN ('RECARGA', 'CONSUMO', 'REEMBOLSO')),
        cantidad          INTEGER NOT NULL CHECK (cantidad > 0),
        saldo_resultante  INTEGER NOT NULL CHECK (saldo_resultante >= 0),
        descripcion       TEXT NOT NULL CHECK (length(trim(descripcion)) > 0),
        licitacion_id     TEXT,
        fecha             TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (cliente_id) REFERENCES clientes(id),
        FOREIGN KEY (licitacion_id) REFERENCES licitaciones(id),
        CHECK (tipo = 'RECARGA' OR licitacion_id IS NOT NULL)
    )""",
    "CREATE INDEX IF NOT EXISTS ix_mov_cliente ON movimientos_creditos(cliente_id, id)",
    """CREATE TABLE IF NOT EXISTS entregables_cliente (
        id               INTEGER PRIMARY KEY AUTOINCREMENT,
        cliente_id       INTEGER NOT NULL,
        licitacion_id    TEXT NOT NULL,
        tipo_entregable  TEXT NOT NULL CHECK (tipo_entregable IN ('ANALISIS_BASES', 'BORRADOR_WORD')),
        ruta_archivo     TEXT,
        fecha            TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (cliente_id) REFERENCES clientes(id),
        FOREIGN KEY (licitacion_id) REFERENCES licitaciones(id)
    )""",
    "CREATE INDEX IF NOT EXISTS ix_entregables_cliente ON entregables_cliente(cliente_id)",
    # ------------------------------------------------------------------ TRIGGERS de integridad
    """CREATE TRIGGER IF NOT EXISTS movimientos_no_update
       BEFORE UPDATE ON movimientos_creditos
       BEGIN SELECT RAISE(ABORT, 'movimientos_creditos es inmutable: registra un REEMBOLSO o RECARGA'); END""",
    """CREATE TRIGGER IF NOT EXISTS movimientos_no_delete
       BEFORE DELETE ON movimientos_creditos
       BEGIN SELECT RAISE(ABORT, 'movimientos_creditos es inmutable: no se pueden borrar movimientos'); END""",
    """CREATE TRIGGER IF NOT EXISTS movimientos_saldo_coherente
       BEFORE INSERT ON movimientos_creditos
       WHEN NEW.saldo_resultante IS NOT
            COALESCE((SELECT saldo_resultante FROM movimientos_creditos
                      WHERE cliente_id = NEW.cliente_id ORDER BY id DESC LIMIT 1), 0)
            + CASE NEW.tipo WHEN 'CONSUMO' THEN -NEW.cantidad ELSE NEW.cantidad END
       BEGIN SELECT RAISE(ABORT, 'movimiento incoherente con el saldo anterior del libro mayor'); END""",
    """CREATE TRIGGER IF NOT EXISTS clientes_saldo_inicial_cero
       BEFORE INSERT ON clientes
       WHEN NEW.creditos_disponibles IS NOT 0
       BEGIN SELECT RAISE(ABORT, 'un cliente nace con 0 créditos: usa recargar_creditos'); END""",
    """CREATE TRIGGER IF NOT EXISTS clientes_saldo_respaldado
       BEFORE UPDATE OF creditos_disponibles ON clientes
       WHEN NEW.creditos_disponibles IS NOT
            COALESCE((SELECT saldo_resultante FROM movimientos_creditos
                      WHERE cliente_id = NEW.id ORDER BY id DESC LIMIT 1), 0)
       BEGIN SELECT RAISE(ABORT, 'saldo sin respaldo en movimientos_creditos'); END""",
    """CREATE TRIGGER IF NOT EXISTS clientes_id_inmutable
       BEFORE UPDATE OF id ON clientes
       BEGIN SELECT RAISE(ABORT, 'el id de un cliente no se puede cambiar'); END""",
]

# Migraciones incrementales sobre el esquema v1 (ESQUEMA). Una base nueva aplica ESQUEMA y luego todas;
# una existente se respalda (_respaldar) y aplica solo las pendientes. Cada versión va en su propia
# transacción junto con el cambio de PRAGMA user_version: o se aplica entera o no se aplica.
MIGRACIONES = {
    # v2: perfil del cliente para el motor de reglas de la Ley N° 32069 (backend/reglas_negocio.py)
    2: [
        """ALTER TABLE clientes ADD COLUMN regimen_tributario TEXT NOT NULL DEFAULT 'RUC20_FACTURA'
           CHECK (regimen_tributario IN ('RUC10_RHE', 'RUC20_FACTURA'))""",
        """ALTER TABLE clientes ADD COLUMN capitulos_rnp TEXT NOT NULL DEFAULT '[]'
           CHECK (json_valid(capitulos_rnp) AND json_type(capitulos_rnp) = 'array')""",
        """ALTER TABLE clientes ADD COLUMN experiencia_acumulada_soles INTEGER NOT NULL DEFAULT 0
           CHECK (experiencia_acumulada_soles >= 0)""",
        """ALTER TABLE clientes ADD COLUMN entidades_excluidas TEXT NOT NULL DEFAULT '[]'
           CHECK (json_valid(entidades_excluidas) AND json_type(entidades_excluidas) = 'array')""",
        # Conservador: un RUC 10 existente se asume RHE (no puede contratar bienes ni obras) hasta que
        # el operador confirme en su perfil que emite factura. Un RUC 20 nunca emite RHE.
        "UPDATE clientes SET regimen_tributario = 'RUC10_RHE' WHERE ruc LIKE '10%'",
    ],
    # v3: alertas automáticas (workers/alertador.py). El chat de Telegram es un dato personal (Ley N° 29733):
    # solo puede existir con un consentimiento registrado; la baja borra ambos.
    3: [
        "ALTER TABLE clientes ADD COLUMN alertas_consentimiento_en TIMESTAMP",
        """ALTER TABLE clientes ADD COLUMN telegram_chat_id TEXT
           CHECK (telegram_chat_id IS NULL OR (alertas_consentimiento_en IS NOT NULL
                  AND length(telegram_chat_id) BETWEEN 1 AND 20 AND ltrim(telegram_chat_id, '-') <> ''
                  AND ltrim(telegram_chat_id, '-') NOT GLOB '*[^0-9]*'))""",
        """CREATE TABLE IF NOT EXISTS alertas_enviadas (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            cliente_id   INTEGER NOT NULL REFERENCES clientes(id),
            ocid         TEXT NOT NULL REFERENCES licitaciones(id),
            canal        TEXT NOT NULL CHECK (canal IN ('TELEGRAM', 'WEBHOOK')),
            -- ENVIANDO: reservada antes de enviar (si el proceso muere aquí no se reintenta: nunca duplicar)
            -- ERROR: falló y se reintenta en la próxima ejecución; FALLIDA: agotó los intentos
            estado       TEXT NOT NULL CHECK (estado IN ('ENVIANDO', 'ENVIADA', 'ERROR', 'FALLIDA')),
            intentos     INTEGER NOT NULL DEFAULT 0 CHECK (intentos >= 0),
            fecha_envio  TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,  -- último intento (UTC)
            UNIQUE (cliente_id, ocid, canal)
        )""",
        "CREATE INDEX IF NOT EXISTS ix_alertas_cliente ON alertas_enviadas(cliente_id, canal, estado)",
        """CREATE TRIGGER IF NOT EXISTS alertas_no_delete
           BEFORE DELETE ON alertas_enviadas
           BEGIN SELECT RAISE(ABORT, 'alertas_enviadas es un registro de auditoría: no se borra'); END""",
        """CREATE TRIGGER IF NOT EXISTS alertas_enviada_inmutable
           BEFORE UPDATE ON alertas_enviadas
           WHEN OLD.estado = 'ENVIADA' OR NEW.cliente_id IS NOT OLD.cliente_id
                OR NEW.ocid IS NOT OLD.ocid OR NEW.canal IS NOT OLD.canal
           BEGIN SELECT RAISE(ABORT, 'una alerta enviada no se modifica'); END""",
    ],
}

CANALES_ALERTA = ("TELEGRAM", "WEBHOOK")
MAX_INTENTOS_ALERTA = 5  # luego la alerta queda FALLIDA (visible en el panel) y no se reintenta


# =========================================================================== conexión
def conectar(db_path=None) -> sqlite3.Connection:
    """Abre una conexión con WAL, claves foráneas activas y espera ante bloqueos.

    isolation_level=None: Python no abre transacciones implícitas; se usan explícitamente con
    `transaccion()` (BEGIN IMMEDIATE), lo que evita condiciones de carrera entre procesos.
    """
    con = sqlite3.connect(Path(db_path or config.DB_PATH), timeout=30, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    con.execute("PRAGMA journal_mode = WAL")
    con.execute("PRAGMA synchronous = FULL")  # máxima durabilidad: hay saldos de clientes
    con.execute("PRAGMA busy_timeout = 30000")
    if con.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
        con.close()
        raise RuntimeError("SQLite no activó FOREIGN KEYS")
    return con


@contextmanager
def transaccion(con: sqlite3.Connection, modo: str = "IMMEDIATE"):
    """BEGIN IMMEDIATE ... COMMIT, con ROLLBACK ante cualquier excepción."""
    if modo not in ("DEFERRED", "IMMEDIATE", "EXCLUSIVE"):
        raise ValueError(modo)
    con.execute(f"BEGIN {modo}")
    try:
        yield con
    except BaseException:
        con.execute("ROLLBACK")
        raise
    else:
        con.execute("COMMIT")


def _ahora_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")  # mismo formato que CURRENT_TIMESTAMP


def _columnas(con, tabla) -> set:
    return {r[1] for r in con.execute(f"PRAGMA table_info({tabla})")}


def _respaldar(con) -> Path:
    """Copia de seguridad consistente (API de backup de SQLite) antes de migrar."""
    ruta_db = Path(con.execute("PRAGMA database_list").fetchone()[2])
    destino = ruta_db.with_name(f"{ruta_db.name}.bak-{datetime.now():%Y%m%d-%H%M%S}")
    with sqlite3.connect(destino) as copia:
        con.backup(copia)
    copia.close()
    return destino


def inicializar(con: sqlite3.Connection) -> None:
    """Deja la base en ESQUEMA_VERSION.

    * Base nueva o de la Fase 1: crea el esquema v1 (_crear_esquema_v1) y aplica todas las migraciones.
    * Base existente en una versión anterior: respaldo consistente y luego solo las migraciones pendientes.
    Cada migración vuelve a leer user_version dentro de su transacción (BEGIN IMMEDIATE): si otro proceso
    (p. ej. el recolector) ya la aplicó, se salta."""
    version = con.execute("PRAGMA user_version").fetchone()[0]
    if version == ESQUEMA_VERSION:
        return
    if version > ESQUEMA_VERSION:
        raise RuntimeError(f"La base tiene esquema v{version}, más nuevo que este código (v{ESQUEMA_VERSION}).")
    if version == 0:
        _crear_esquema_v1(con)
        version = 1
    else:
        print(f"Migrando esquema v{version} -> v{ESQUEMA_VERSION}. Respaldo: {_respaldar(con).name}")
    for destino in range(version + 1, ESQUEMA_VERSION + 1):
        with transaccion(con):
            if con.execute("PRAGMA user_version").fetchone()[0] >= destino:
                continue  # otro proceso la aplicó mientras esperábamos el bloqueo
            for sql in MIGRACIONES[destino]:
                con.execute(sql)
            con.execute(f"PRAGMA user_version = {destino}")


def _crear_esquema_v1(con: sqlite3.Connection) -> None:
    """Crea el esquema v1. Si encuentra la base de la Fase 1 (tabla con columna 'ocid'), la respalda
    y migra sus licitaciones reprocesando raw_json, todo en una sola transacción."""
    legado = "ocid" in _columnas(con, "licitaciones")
    if legado:
        print(f"Migrando base de la Fase 1. Respaldo: {_respaldar(con).name}")
    with transaccion(con):
        if con.execute("PRAGMA user_version").fetchone()[0] >= 1:
            return  # otro proceso ya creó el esquema mientras esperábamos el bloqueo
        filas = []
        if legado:
            filas = con.execute("SELECT raw_json, capturado_en FROM licitaciones").fetchall()
            for tabla in ("items", "documentos", "licitaciones"):
                con.execute(f"DROP TABLE IF EXISTS {tabla}")
        for sql in ESQUEMA:
            con.execute(sql)
        for raw, capturado_en in filas:
            creado = None
            if capturado_en:  # hora local de la Fase 1 -> UTC, como CURRENT_TIMESTAMP
                creado = datetime.fromisoformat(capturado_en).astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            upsert_licitacion(con, ocds.parsear_release(json.loads(raw)), creado_en=creado)
        con.execute("PRAGMA user_version = 1")  # las versiones siguientes las aplica MIGRACIONES
    if legado:
        print(f"Migración completa: {len(filas)} licitaciones.")


def abrir(db_path=None) -> sqlite3.Connection:
    """conectar() + inicializar(): punto de entrada recomendado."""
    con = conectar(db_path)
    inicializar(con)
    return con


# =========================================================================== licitaciones (global)
_COLS_LIC = ["id", "titulo", "descripcion", "entidad", "monto", "moneda", "fecha_publicacion",
             "url_ocds", "raw_json", "entidad_id", "departamento", "provincia", "metodo",
             "categoria", "fecha_release", "tiene_bases"]


def upsert_licitacion(con, datos: dict, creado_en: str = None) -> str:
    """Inserta o actualiza (por id/ocid) una licitación ya parseada con ocds.parsear_release.
    Debe llamarse dentro de una transacción. Devuelve 'nueva' o 'actualizada'."""
    lic = datos["licitacion"]
    existia = con.execute("SELECT 1 FROM licitaciones WHERE id = ?", (lic["id"],)).fetchone() is not None
    columnas = ", ".join(_COLS_LIC)
    marcadores = ", ".join("?" for _ in _COLS_LIC)
    actualizar = ", ".join(f"{c} = excluded.{c}" for c in _COLS_LIC if c != "id")
    con.execute(
        f"""INSERT INTO licitaciones ({columnas}, creado_en, actualizado_en)
            VALUES ({marcadores}, COALESCE(?, CURRENT_TIMESTAMP), CURRENT_TIMESTAMP)
            ON CONFLICT(id) DO UPDATE SET {actualizar}, actualizado_en = CURRENT_TIMESTAMP""",
        [lic[c] for c in _COLS_LIC] + [creado_en],
    )
    # Ítems y documentos reflejan siempre el estado más reciente del proceso.
    con.execute("DELETE FROM licitacion_items WHERE licitacion_id = ?", (lic["id"],))
    con.execute("DELETE FROM licitacion_documentos WHERE licitacion_id = ?", (lic["id"],))
    con.executemany(
        "INSERT OR REPLACE INTO licitacion_items VALUES (?, ?, ?, ?, ?, ?, ?)",
        [(lic["id"], i["item_id"], i["producto_id"], i["producto_desc"], i["esquema"],
          i["unspsc_id"], i["unspsc_desc"]) for i in datos["items"]],
    )
    con.executemany(
        "INSERT OR REPLACE INTO licitacion_documentos VALUES (?, ?, ?, ?, ?, ?, ?)",
        [(lic["id"], d["doc_id"], d["titulo"], d["url"], d["formato"], d["tipo"],
          d["fecha_publicacion"]) for d in datos["documentos"]],
    )
    return "actualizada" if existia else "nueva"


def obtener_analisis_cache(con, licitacion_id: str, hash_pdf: str):
    """Devuelve el análisis cacheado solo si corresponde exactamente al mismo PDF (mismo hash)."""
    return con.execute(
        "SELECT * FROM analisis_bases_cache WHERE licitacion_id = ? AND hash_pdf = ?",
        (licitacion_id, hash_pdf),
    ).fetchone()


def obtener_analisis_por_hash(con, hash_pdf: str):
    """Análisis REAL (nunca MOCK:) de un PDF idéntico, aunque sea de otra licitación."""
    if not hash_pdf or hash_pdf.startswith("MOCK:"):
        return None
    return con.execute(
        "SELECT * FROM analisis_bases_cache WHERE hash_pdf = ? AND hash_pdf NOT LIKE 'MOCK:%' LIMIT 1",
        (hash_pdf,),
    ).fetchone()


def guardar_analisis_cache(con, licitacion_id: str, hash_pdf: str, resumen: dict, tokens_usados: int) -> None:
    """Guarda/reemplaza el análisis de las bases (si cambian las bases, cambia el hash)."""
    with transaccion(con):
        con.execute(
            """INSERT INTO analisis_bases_cache (licitacion_id, hash_pdf, resumen_json, tokens_usados, fecha_analisis)
               VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
               ON CONFLICT(licitacion_id) DO UPDATE SET hash_pdf = excluded.hash_pdf,
                 resumen_json = excluded.resumen_json, tokens_usados = excluded.tokens_usados,
                 fecha_analisis = CURRENT_TIMESTAMP""",
            (licitacion_id, hash_pdf, json.dumps(resumen, ensure_ascii=False), int(tokens_usados)),
        )


# =========================================================================== clientes (privado)
def crear_cliente(con, nombre_empresa: str, ruc: str = None, rubro_palabras_clave: str = None,
                  monto_minimo: float = 0, *, regimen_tributario: str = None, capitulos_rnp=None,
                  experiencia_acumulada_soles=0, entidades_excluidas=None) -> int:
    """Crea un cliente con 0 créditos (los créditos se cargan solo con creditos.recargar_creditos).
    Perfil Ley 32069: si no se indica el régimen, se deduce del RUC (10 -> RUC10_RHE, conservador)."""
    nombre_empresa = (nombre_empresa or "").strip()
    if not nombre_empresa:
        raise ValueError("nombre_empresa es obligatorio")
    ruc = (ruc or "").strip() or None
    if ruc is not None and not (len(ruc) == 11 and ruc.isdigit()):
        raise ValueError("El RUC debe tener 11 dígitos")
    perfil = reglas_negocio.validar_perfil(regimen_tributario or reglas_negocio.regimen_por_defecto(ruc),
                                           capitulos_rnp or [], experiencia_acumulada_soles,
                                           entidades_excluidas or [], ruc=ruc)
    with transaccion(con):
        cur = con.execute(
            """INSERT INTO clientes (nombre_empresa, ruc, rubro_palabras_clave, monto_minimo, regimen_tributario,
                                     capitulos_rnp, experiencia_acumulada_soles, entidades_excluidas)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (nombre_empresa, ruc, rubro_palabras_clave, monto_minimo, perfil["regimen_tributario"],
             perfil["capitulos_rnp"], perfil["experiencia_acumulada_soles"], perfil["entidades_excluidas"]),
        )
    return cur.lastrowid


def actualizar_perfil_cliente(con, cliente_id: int, *, regimen_tributario: str, capitulos_rnp,
                              experiencia_acumulada_soles, entidades_excluidas) -> None:
    """Actualiza el perfil Ley 32069 del cliente. No toca saldo ni libro mayor (los triggers lo vigilan)."""
    fila = obtener_cliente(con, cliente_id)
    if fila is None:
        raise ValueError(f"No existe el cliente {cliente_id}")
    perfil = reglas_negocio.validar_perfil(regimen_tributario, capitulos_rnp, experiencia_acumulada_soles,
                                           entidades_excluidas, ruc=fila["ruc"])
    with transaccion(con):
        con.execute(
            """UPDATE clientes SET regimen_tributario = ?, capitulos_rnp = ?, experiencia_acumulada_soles = ?,
                                   entidades_excluidas = ? WHERE id = ?""",
            (perfil["regimen_tributario"], perfil["capitulos_rnp"], perfil["experiencia_acumulada_soles"],
             perfil["entidades_excluidas"], cliente_id),
        )


def obtener_cliente(con, cliente_id: int):
    return con.execute("SELECT * FROM clientes WHERE id = ?", (cliente_id,)).fetchone()


def movimientos_de_cliente(con, cliente_id: int) -> list:
    """Historial de créditos de UN cliente (el filtro por cliente_id es obligatorio)."""
    return con.execute(
        "SELECT * FROM movimientos_creditos WHERE cliente_id = ? ORDER BY id", (cliente_id,)
    ).fetchall()


def entregables_de_cliente(con, cliente_id: int) -> list:
    return con.execute(
        "SELECT * FROM entregables_cliente WHERE cliente_id = ? ORDER BY id", (cliente_id,)
    ).fetchall()


def registrar_entregable(con, cliente_id: int, licitacion_id: str, tipo_entregable: str, ruta_archivo) -> int:
    """Registra un entregable. El archivo debe estar dentro de la carpeta privada de ESE cliente."""
    carpeta = config.carpeta_privada_cliente(config.CARPETA_BORRADORES, cliente_id)
    ruta = Path(ruta_archivo).resolve()
    if carpeta not in ruta.parents:
        raise ValueError(f"El archivo debe estar dentro de {carpeta}")
    with transaccion(con):
        cur = con.execute(
            "INSERT INTO entregables_cliente (cliente_id, licitacion_id, tipo_entregable, ruta_archivo) VALUES (?, ?, ?, ?)",
            # relativa a DATA_DIR: la carpeta de datos se puede reubicar sin reescribir la BD
            (cliente_id, licitacion_id, tipo_entregable, ruta.relative_to(config.DATA_DIR.resolve()).as_posix()),
        )
    return cur.lastrowid


def actualizar_alertas_cliente(con, cliente_id: int, *, telegram_chat_id, consentimiento: bool) -> None:
    """Alta o baja de las alertas automáticas (Ley N° 29733).
    * Con consentimiento: guarda el chat (opcional) y la fecha del PRIMER consentimiento.
    * Sin consentimiento (baja): borra el chat y la fecha de inmediato.
    Nunca registrar el chat_id en logs."""
    if obtener_cliente(con, cliente_id) is None:
        raise ValueError(f"No existe el cliente {cliente_id}")
    chat = str(telegram_chat_id or "").strip() or None
    if chat is not None and not re.fullmatch(r"-?\d{1,19}", chat):
        raise ValueError("El chat_id de Telegram debe ser numérico (p. ej. 123456789 o -1001234567890).")
    if chat is not None and not consentimiento:
        raise ValueError("Para guardar el chat de Telegram se necesita el consentimiento expreso del cliente (Ley N° 29733).")
    with transaccion(con):
        if consentimiento:
            con.execute("""UPDATE clientes SET telegram_chat_id = ?,
                             alertas_consentimiento_en = COALESCE(alertas_consentimiento_en, CURRENT_TIMESTAMP)
                           WHERE id = ?""", (chat, cliente_id))
        else:
            con.execute("UPDATE clientes SET telegram_chat_id = NULL, alertas_consentimiento_en = NULL WHERE id = ?",
                        (cliente_id,))


def clientes_con_alertas(con, cliente_id: int = None) -> list:
    """Clientes activos que consintieron recibir alertas (opcionalmente, solo uno)."""
    sql = "SELECT * FROM clientes WHERE activo = 1 AND alertas_consentimiento_en IS NOT NULL"
    if cliente_id is None:
        return con.execute(sql + " ORDER BY id").fetchall()
    return con.execute(sql + " AND id = ?", (cliente_id,)).fetchall()


def ocids_con_alerta(con, cliente_id: int, canal: str) -> set:
    """Licitaciones que ya NO se deben alertar a ese cliente por ese canal (todo salvo ERROR, que se reintenta)."""
    return {r[0] for r in con.execute(
        "SELECT ocid FROM alertas_enviadas WHERE cliente_id = ? AND canal = ? AND estado <> 'ERROR'",
        (cliente_id, canal))}


def reservar_alertas(con, cliente_id: int, canal: str, ocids: list) -> list:
    """Reserva (estado ENVIANDO) las alertas antes de enviarlas y devuelve las que se pudieron reservar.
    UNIQUE(cliente_id, ocid, canal) + BEGIN IMMEDIATE: si dos procesos compiten, solo uno la obtiene.
    Solo se re-reserva una alerta en ERROR; ENVIANDO, ENVIADA y FALLIDA nunca se vuelven a enviar."""
    if canal not in CANALES_ALERTA:
        raise ValueError(f"Canal desconocido: {canal}")
    reservados = []
    with transaccion(con):
        for ocid in ocids:
            cur = con.execute(
                """INSERT INTO alertas_enviadas (cliente_id, ocid, canal, estado) VALUES (?, ?, ?, 'ENVIANDO')
                   ON CONFLICT(cliente_id, ocid, canal) DO UPDATE SET estado = 'ENVIANDO', fecha_envio = CURRENT_TIMESTAMP
                   WHERE alertas_enviadas.estado = 'ERROR'""",
                (cliente_id, ocid, canal))
            if cur.rowcount == 1:
                reservados.append(ocid)
    return reservados


def cerrar_alertas(con, cliente_id: int, canal: str, ocids: list, exito: bool) -> None:
    """Cierra un intento: ENVIADA, o ERROR (se reintenta) / FALLIDA al llegar a MAX_INTENTOS_ALERTA."""
    with transaccion(con):
        for ocid in ocids:
            con.execute(
                """UPDATE alertas_enviadas SET intentos = intentos + 1, fecha_envio = CURRENT_TIMESTAMP,
                     estado = CASE WHEN ? THEN 'ENVIADA' WHEN intentos + 1 >= ? THEN 'FALLIDA' ELSE 'ERROR' END
                   WHERE cliente_id = ? AND canal = ? AND ocid = ? AND estado = 'ENVIANDO'""",
                (1 if exito else 0, MAX_INTENTOS_ALERTA, cliente_id, canal, ocid))


def alertas_recientes(con, limite: int = 100) -> list:
    """Últimas alertas (auditoría) con el nombre del cliente y la nomenclatura; sin datos de contacto."""
    return con.execute(
        """SELECT a.*, c.nombre_empresa, l.titulo FROM alertas_enviadas a
           JOIN clientes c ON c.id = a.cliente_id JOIN licitaciones l ON l.id = a.ocid
           ORDER BY a.fecha_envio DESC, a.id DESC LIMIT ?""", (int(limite),)).fetchall()


def resumen_alertas(con) -> dict:
    return {r[0]: r[1] for r in con.execute("SELECT estado, COUNT(*) FROM alertas_enviadas GROUP BY estado")}


def listar_clientes(con, solo_activos: bool = False) -> list:
    sql = "SELECT * FROM clientes" + (" WHERE activo = 1" if solo_activos else "") + " ORDER BY nombre_empresa"
    return con.execute(sql).fetchall()


def cambiar_estado_cliente(con, cliente_id: int, activo: bool) -> None:
    with transaccion(con):
        cur = con.execute("UPDATE clientes SET activo = ? WHERE id = ?", (1 if activo else 0, cliente_id))
        if cur.rowcount != 1:
            raise ValueError(f"No existe el cliente {cliente_id}")


def movimientos(con, cliente_id: int = None) -> list:
    """Libro mayor con el nombre del cliente. Con cliente_id, SOLO los de ese cliente."""
    sql = """SELECT m.*, c.nombre_empresa FROM movimientos_creditos m
             JOIN clientes c ON c.id = m.cliente_id"""
    if cliente_id is None:
        return con.execute(sql + " ORDER BY m.id DESC").fetchall()
    return con.execute(sql + " WHERE m.cliente_id = ? ORDER BY m.id", (cliente_id,)).fetchall()


# =========================================================================== consultas del panel
def metricas(con) -> dict:
    return dict(con.execute(
        """SELECT (SELECT COUNT(*) FROM licitaciones)                              AS licitaciones,
                  (SELECT COUNT(*) FROM licitaciones WHERE tiene_bases = 1)        AS con_bases,
                  (SELECT COUNT(*) FROM clientes WHERE activo = 1)                 AS clientes_activos,
                  (SELECT COALESCE(SUM(creditos_disponibles), 0) FROM clientes)    AS creditos_circulacion,
                  (SELECT MAX(actualizado_en) FROM licitaciones)                   AS ultima_actualizacion"""
    ).fetchone())


def valores_distintos(con, columna: str, departamento: str = None) -> list:
    if columna not in ("departamento", "provincia"):  # nunca interpolar columnas arbitrarias
        raise ValueError(columna)
    sql = f"SELECT DISTINCT {columna} FROM licitaciones WHERE {columna} IS NOT NULL AND {columna} <> ''"
    params = []
    if departamento:
        sql += " AND departamento = ?"
        params.append(departamento)
    return [r[0] for r in con.execute(sql + f" ORDER BY {columna}", params)]


def _escapar_like(texto: str) -> str:
    return texto.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def buscar_licitaciones(con, texto: str = "", departamento: str = None, provincia: str = None,
                        monto_min: float = None, monto_max: float = None, incluir_sin_monto: bool = True,
                        solo_con_bases: bool = False, limite: int = 500) -> list:
    condiciones, params = [], []
    for palabra in (texto or "").split():
        condiciones.append("(titulo LIKE ? ESCAPE '\\' OR descripcion LIKE ? ESCAPE '\\')")
        patron = f"%{_escapar_like(palabra)}%"
        params += [patron, patron]
    if departamento:
        condiciones.append("departamento = ?")
        params.append(departamento)
    if provincia:
        condiciones.append("provincia = ?")
        params.append(provincia)
    rango = []
    if monto_min is not None:
        rango.append("monto >= ?")
        params.append(monto_min)
    if monto_max is not None:
        rango.append("monto <= ?")
        params.append(monto_max)
    if rango:
        filtro = " AND ".join(rango)
        condiciones.append(f"(({filtro}) OR monto IS NULL)" if incluir_sin_monto else f"({filtro})")
    elif not incluir_sin_monto:
        condiciones.append("monto IS NOT NULL")
    if solo_con_bases:
        condiciones.append("tiene_bases = 1")
    where = (" WHERE " + " AND ".join(condiciones)) if condiciones else ""
    params.append(int(limite))
    return con.execute(
        f"""SELECT id, titulo, descripcion, entidad, departamento, provincia, monto, moneda,
                   fecha_publicacion, tiene_bases, categoria, metodo, url_ocds
            FROM licitaciones{where} ORDER BY fecha_publicacion DESC LIMIT ?""",
        params,
    ).fetchall()


def obtener_licitacion(con, licitacion_id: str):
    return con.execute("SELECT * FROM licitaciones WHERE id = ?", (licitacion_id,)).fetchone()


def items_de_licitacion(con, licitacion_id: str) -> list:
    return con.execute(
        "SELECT * FROM licitacion_items WHERE licitacion_id = ? ORDER BY item_id", (licitacion_id,)
    ).fetchall()


def documentos_de_licitacion(con, licitacion_id: str) -> list:
    return con.execute(
        """SELECT * FROM licitacion_documentos WHERE licitacion_id = ?
           ORDER BY (tipo = 'biddingDocuments') DESC, fecha_publicacion""",
        (licitacion_id,),
    ).fetchall()


def licitaciones_recientes(con, limite: int = 2000) -> list:
    return con.execute(
        """SELECT id, titulo, descripcion, entidad, entidad_id, departamento, provincia, monto, moneda,
                  fecha_publicacion, tiene_bases, categoria, metodo,
                  -- cronograma para reglas_negocio.evaluar_cronograma (json_valid: un raw_json dañado no rompe la consulta)
                  CASE WHEN json_valid(raw_json) THEN json_extract(raw_json, '$.tender.tenderPeriod.startDate') END AS registro_inicio,
                  CASE WHEN json_valid(raw_json) THEN json_extract(raw_json, '$.tender.tenderPeriod.endDate') END AS registro_fin,
                  CASE WHEN json_valid(raw_json) THEN json_extract(raw_json, '$.tender.enquiryPeriod.endDate') END AS consultas_fin
           FROM licitaciones ORDER BY fecha_publicacion DESC LIMIT ?""",
        (int(limite),),
    ).fetchall()
