# Arquitectura de robot-seace

Documento vivo: describe cómo está construido el sistema **hoy** y hacia dónde evoluciona.
Las reglas obligatorias de código y seguridad están en [`CLAUDE.md`](CLAUDE.md); si este documento y
`CLAUDE.md` discrepan, manda `CLAUDE.md` y hay que corregir este archivo.

*Última revisión: 23-dic-2026 (worker de alertas), esquema de BD versión 3 (`PRAGMA user_version`).*

---

## 1. Flujo de datos en 4 capas

```mermaid
flowchart TB
    subgraph EXT["Fuentes externas (no confiables)"]
        OCDS["API OCDS del OECE<br/>(licitaciones públicas)"]
        SEACE["prod1.seace.gob.pe<br/>(PDF de bases; suele dar 403)"]
        OPER_PDF["PDF subido por el operador<br/>(bases / CVs)"]
        CLAUDE["API de Anthropic (Claude) o de Google (Gemini 3.5 Flash-Lite, solo bases públicas)<br/>(JSON con esquema estricto)"]
        MSG["Telegram Bot API / webhook (n8n)<br/>(salida de alertas)"]
    end

    subgraph P["1 · Presentación"]
        PANEL["frontend/panel_admin.py<br/>(Streamlit, solo 127.0.0.1)"]
        AUTH["backend/auth.py<br/>(login, bloqueo, inactividad)"]
    end

    subgraph S["2 · Servicios / Seguridad"]
        SERV["backend/servicios.py<br/>(orquestación: validar → cobrar → producir → reembolsar)"]
        LECTOR["backend/lector_pdf.py<br/>(descarga blindada, aduana de texto)"]
        PII["backend/privacidad_pii.py<br/>(anonimización local, fail-closed)"]
        IA["backend/cerebro_ia.py<br/>(prompts, esquemas, validación)"]
        CRED["backend/creditos.py<br/>(movimientos atómicos)"]
        ARCH["backend/archivos.py + config.py<br/>(rutas seguras, secretos)"]
    end

    subgraph W["3 · Workers"]
        RECO["workers/recolector.py + ocds.py<br/>(subproceso, 1 a la vez)"]
        ALERT["workers/alertador.py<br/>(subproceso o tarea programada, --dry-run)"]
    end

    subgraph D["4 · Persistencia"]
        DB[("data/seace.db: SQLite WAL<br/>triggers del libro mayor")]
        FS[("data/borradores_clientes/ · data/cvs_privados/<br/>(carpeta por cliente)")]
        LOG[("data/logs/panel.log")]
    end

    PANEL --> AUTH
    PANEL --> SERV
    OPER_PDF --> PANEL
    SERV --> LECTOR
    SERV --> PII
    SERV --> IA
    SERV --> CRED
    SERV --> ARCH
    SERV -- "lanza" --> RECO
    LECTOR -- "https + dominios permitidos" --> SEACE
    RECO -- "UPSERT por ocid" --> DB
    OCDS --> RECO
    IA -- "solo texto anonimizado y delimitado" --> CLAUDE
    CRED --> DB
    SERV --> DB
    ARCH --> FS
    SERV --> LOG
    SERV -- "lanza (botón)" --> ALERT
    ALERT -- "cruces + alertas_enviadas" --> DB
    ALERT -- "solo texto_mensaje" --> MSG
```

| Capa | Módulos | Responsabilidad | Lo que **no** hace |
|---|---|---|---|
| **1. Presentación** — `frontend/` | `frontend/panel_admin.py` (usa `backend/auth.py` como guardia de acceso) | Interfaz del operador (4 módulos), login con `hmac.compare_digest`, bloqueo de 5 intentos / 60 s, cierre por 30 min de inactividad | No tiene lógica de negocio ni SQL de escritura |
| **2. Servicios / Seguridad** — `backend/` | `servicios`, `reglas_negocio`, `lector_pdf`, `privacidad_pii`, `cerebro_ia`, `creditos`, `archivos`, `auth`, `config`, `utilidades` | Reglas de negocio y todas las aduanas de seguridad; orquesta cada servicio con crédito | No guarda credenciales SEACE ni firmas; no se salta los triggers |
| **3. Workers** — `workers/` | `recolector.py` + `ocds.py` (parseo OCDS); `alertador.py` (Telegram / webhook) | Trabajo fuera de la petición del operador: recolectar licitaciones y avisar a los clientes de las nuevas | El recolector no toca datos de clientes; el alertador solo lee clientes con consentimiento y escribe `alertas_enviadas` (nunca el libro mayor) |
| **4. Persistencia** — `data/` | `backend/database.py` (esquema, triggers, consultas) + `data/seace.db`, carpetas privadas y `data/logs/` | SQLite en WAL (`foreign_keys=ON`, `synchronous=FULL`), migraciones con respaldo, libro mayor inmutable por triggers | Nada de datos de clientes en tablas globales; todo filtrado por `cliente_id` |

**Datos públicos y privados.** Licitaciones, ítems, documentos y la caché de análisis son públicos y van
en tablas globales. Clientes, movimientos y entregables son privados, siempre ligados a `cliente_id`.
Los CVs y borradores viven en disco, en `data/<carpeta>/cliente_<id>/`, nunca en la BD.

**Organización del código.** Cada capa es un paquete (`frontend/`, `backend/`, `workers/`, `tests/`) con
importaciones absolutas desde la raíz (`from backend import config`). Los datos están fuera del código, en
`data/`, que git bloquea por defecto. `backend/database.py` importa `workers.ocds` para parsear releases; es la
única dependencia de `backend` hacia `workers` y conviene moverla a `backend/` si el parseo crece.

---

## 2. Ciclo de vida de un servicio con crédito

Principio: **todo rechazo previsible ocurre antes del cobro.** Un reembolso es correcto, pero deja dos
asientos en un libro que no se puede borrar. Por eso el cobro va lo más tarde posible.

```mermaid
sequenceDiagram
    autonumber
    actor Op as Operador
    participant S as servicios.ejecutar_servicio
    participant L as lector_pdf
    participant C as creditos
    participant IA as cerebro_ia → Claude / Gemini
    participant DB as SQLite

    Op->>S: Analizar bases / Borrador (+ PDF opcional)
    S->>DB: cliente activo, licitación existe
    S->>S: reglas_negocio.motivo_descarte (entidad excluida, RUC 10 RHE vs bien/obra)
    Note over S: descarte → ServicioError sin cobro, sin descarga, sin tokens
    S->>L: cargar_pdf_manual (≤50 MB, %PDF-, SHA-256)
    alt sin PDF subido (modo real)
        S->>L: validar_url + descargar_pdf
        Note over S,L: 403/timeout → análisis real guardado con aviso,<br/>o ServicioError «súbelas a mano» (sin cobro)
    end
    S->>L: validar_texto_extraible (ADUANA PRE-COBRO)
    Note over S,L: escaneo sin texto → ServicioError<br/>«No se cobró ningún crédito» (0 asientos)
    S->>C: consumir_creditos (BEGIN IMMEDIATE)
    C->>DB: CONSUMO + saldo (triggers validan)
    alt mismo SHA-256 ya analizado
        S->>DB: reutiliza análisis real (sin API)
    else análisis nuevo
        S->>IA: texto en <bases_licitacion> + esquema estricto
        IA-->>S: JSON validado (esquema + páginas reales)
        S->>DB: analisis_bases_cache
    end
    S->>S: Word (.docx) en carpeta del cliente
    opt cualquier fallo después del cobro
        S->>C: reembolsar_creditos (REEMBOLSO)
    end
    S-->>Op: entregable + saldo + avisos
```

---

## 3. Aduanas de seguridad activas

| # | Aduana | Dónde | Qué bloquea | Si falla | Prueba |
|---|---|---|---|---|---|
| 1 | **Libro mayor atómico e inmutable** | Triggers en `database.py` + `creditos.py` | UPDATE/DELETE de movimientos, saldos incoherentes, saldo de cliente sin respaldo, clientes con saldo inicial ≠ 0 | La BD aborta la transacción (`BEGIN IMMEDIATE` + rollback) | `tests/prueba_creditos.py` (incluye concurrencia) |
| 2a | **Motor de reglas Ley N° 32069 (pre-IA)** | `reglas_negocio.motivo_descarte` ← `servicios.ejecutar_servicio` / `cruces_y_descartes` | Postular ante una entidad con impedimento (parentesco/cargo, jurisdicción) o con RUC 10 RHE a bienes u obras | `ServicioError` antes de leer el PDF y de cobrar; el cruce no llega al mensaje | `tests/prueba_ia.py` → `TestReglasNegocio`, `test_8h`, `test_8i`; `tests/prueba_panel.py` 4c |
| 2a′ | **Cronograma (vigencia)** | `reglas_negocio.evaluar_cronograma` ← `cruces_y_descartes`, `texto_mensaje`, alertador | Gastar mensajes en convocatorias cerradas; perder un cierre inminente | VENCIDA → descartada (nunca se alerta); URGENTE (< 48 h) → etiqueta y prioridad. `tenderPeriod` marcador del OECE ignorado | `tests/prueba_alertas.py` → `TestCronograma` |
| 2b | **Semáforo por cliente** | `cerebro_ia` (evaluación de las bases) + `reglas_negocio.evaluar_semaforo` | Un semáforo personalizado servido desde la caché compartida a otro cliente; una IA más optimista que las reglas duras | Las reglas solo empeoran el semáforo de la IA; el perfil no sale a la API | `test_8j`, `TestReglasNegocio.test_semaforo_*` |
| 2c | **Aduana de texto pre-cobro** | `lector_pdf.validar_texto_extraible` ← `servicios._aduana_texto` | PDFs escaneados en imagen (también los que solo traen el sello «Firmado digitalmente por…»): < 300 caracteres alfanuméricos útiles o < 25 % de páginas con ≥ 200 | `ServicioError` antes de `consumir_creditos`: **saldo y movimientos intactos** | `tests/prueba_ia.py` → `test_aduana_*`, `test_8e`, `test_8f`, `test_8g` |
| 3 | **Anti-prompt injection** (Rule 3) | `cerebro_ia.py` | Instrucciones ocultas en las bases del SEACE | El texto va solo dentro de `<bases_licitacion>` con las etiquetas neutralizadas; la respuesta se valida contra un esquema estricto (`additionalProperties: false`) y el rango real de páginas; si no cuadra, no se guarda y se reembolsa | `tests/prueba_ia.py` → `TestCerebroIA`, `TestEsquemas` |
| 4 | **PII, Ley N° 29733** (Rule 4) | `privacidad_pii.py` | DNI, correos, teléfonos, RUC 10…, direcciones y nombres indicados por el operador (con sus variantes) saliendo hacia Anthropic | **Fail-closed:** si `verificar_sin_pii` no devuelve `[]`, no se envía nada. Los nombres de archivo de los CVs no salen y los nombres ocultos no van al log | `tests/prueba_ia.py` → `TestAnonimizacionPII`, `test_4`, `test_8d` |
| 5 | **Descarga blindada (anti-SSRF / DoS)** | `lector_pdf.descargar_pdf` | URLs no https, dominios no permitidos, credenciales embebidas, redirecciones a otros dominios, > 50 MB, > 45 s, no-PDF | `ErrorDescarga` / `ErrorPDF` antes del cobro | `tests/prueba_ia.py` → `TestDescargaPDF` |
| 6 | **Separación MOCK / real** (Rule 5) | `servicios._obtener_analisis`, `database.obtener_analisis_por_hash` | Que un análisis simulado pase por real o lo pise | El modo simulado no escribe sobre análisis reales; el real ignora los `MOCK:` | `tests/prueba_ia.py` → `test_1`–`test_3` |
| 6b | **Alertas automáticas** | `workers/alertador.py`, `database.reservar_alertas` | Avisos duplicados, alertas a quien no consintió, entidades impedidas en el mensaje, filtración del token, del chat o de la URL del webhook | `UNIQUE(cliente_id, ocid, canal)` + reserva antes de enviar; solo con consentimiento; texto solo de `texto_mensaje` sobre cruces filtrados; `_sin_secretos`; webhook solo https (http para localhost) y sin redirecciones | `tests/prueba_alertas.py`; `tests/prueba_panel.py` 3b |
| 7 | **Archivos privados** | `archivos.py`, `config.ruta_dentro_de` | Path traversal, nombres maliciosos, sobrescritura, archivos que no son PDF | Excepción; nunca se escribe fuera de `data/<carpeta>/cliente_<id>/` | `tests/prueba_panel.py` |
| 8 | **Acceso al panel** | `auth.py`, `.streamlit/config.toml` | Acceso desde la red, fuerza bruta, sesiones abandonadas | Solo 127.0.0.1; bloqueo; cierre por inactividad | `tests/prueba_panel.py` (bloqueo por sesión y global); 127.0.0.1 e inactividad se revisan por configuración |
| 9 | **Secretos y repositorio** | `config.secreto()`, `.gitignore` | Claves en el código; `.env`, `*.db*`, `*.bak*`, logs, CVs, borradores o videos en el repo público | Ningún secreto en el código fuente; `git status` revisado antes de cada commit | Revisión en el commit `c33ce5e` |
| 10 | **Exportaciones** | `utilidades.py` | Inyección de fórmulas en CSV/Excel (`=`, `+`, `-`, `@`) | Celdas escapadas | `tests/prueba_panel.py` |

**Fuera del alcance a propósito:**
- No se hace OCR: un escaneo se rechaza y se pide el PDF digital.
- No se eluden los bloqueos del SEACE: sin rotar User-Agent ni simular navegadores.
- No se guardan credenciales SEACE ni firmas digitales (Rule 1).

---

## 4. Plan de evolución: de SQLite a PostgreSQL + workers de alertas

### 4.1 Estado honesto (dic-2026)

- ✅ Panel, libro mayor, recolector, análisis y borradores con IA (probados con un cliente Anthropic falso).
- ✅ **Proveedor Gemini 3.5 Flash-Lite** (`PROVEEDOR_IA=gemini`, nivel gratuito) integrado para la primera prueba real
  sin gastar saldo de Anthropic. Solo analiza bases públicas: los borradores con CVs se bloquean (términos del nivel
  gratuito y Ley N° 29733). Probado con un cliente falso que usa los tipos reales de `google-genai`.
- ✅ **Primera llamada real (23-dic-2026)** con bases sintéticas de 3 páginas: Gemini aceptó el esquema estricto,
  la respuesta pasó la validación local, detectó la inyección de prueba y los candados (3 498 tokens, 6,6 s).
  `gemini-2.5-flash` ya no está disponible para cuentas nuevas (404): el modelo por defecto es `gemini-3.5-flash-lite`.
  Ese modelo marcó `alerta_regimen` en una supervisión: se precisó el criterio del prompt (solo bienes/licencias,
  obras o suministro «a todo costo» / factura).
- ⚠️ **Falta probar con bases reales.** Siguiente prueba: una sola licitación con Gemini,
  revisando tokens (`tokens_entrada`, `tokens_salida`, `tokens_razonamiento` en `data/logs/panel.log`) y la calidad del
  análisis frente a las bases. Los análisis de Gemini quedan en la caché por SHA-256 y se reutilizan aunque luego se
  cambie a Claude (el Word indica el motor).
- ✅ **Alertas automáticas (Fase 1, §4.3) implementadas** en `workers/alertador.py`: Telegram y webhook genérico
  (WhatsApp vía n8n), probadas con una capa HTTP falsa.
- ⚠️ **Aún no se han enviado alertas reales.** Primera prueba: `--dry-run`, luego un solo cliente de confianza
  (`--cliente <id>`) y revisar `alertas_enviadas` en el panel. Falta programar la tarea en Windows.
- SQLite es suficiente mientras haya **un solo operador, un solo equipo y el panel en 127.0.0.1**.

### 4.2 Cuándo migrar (disparadores, no fechas)

Se migra a PostgreSQL cuando se cumpla **cualquiera** de estas condiciones:
1. Más de un operador o el panel accesible fuera de la máquina local.
2. Workers concurrentes (alertas + recolector + análisis en segundo plano) escribiendo a la vez.
3. Más de ~50 clientes activos, o necesidad de respaldos con recuperación a un punto en el tiempo.

### 4.3 Fase 1: worker de alertas (todavía sobre SQLite) — implementada

Construido **antes** de migrar, con un diseño que pasa igual a PostgreSQL (`workers/alertador.py`, esquema v3):

- **Proceso aparte:** `python -m workers.alertador` desde el Programador de tareas de Windows (cada 30 min,
  después del recolector) o desde el botón del panel, que lo lanza en subproceso; nunca dentro de Streamlit.
  `--dry-run` muestra los mensajes sin enviarlos ni registrarlos (el panel lo trae marcado por defecto).
- **Idempotencia:** `alertas_enviadas` con `UNIQUE(cliente_id, ocid, canal)`. Cada alerta se reserva (`ENVIANDO`)
  dentro de `BEGIN IMMEDIATE` antes de enviarla, así dos procesos no pueden mandar la misma. Estados:
  `ENVIADA` (inmutable), `ERROR` (se reintenta), `FALLIDA` (agotó 5 intentos) y `ENVIANDO` (resultado incierto:
  el proceso murió o la respuesta no llegó a tiempo; no se reintenta). La tabla no admite DELETE.
- **Consentimiento explícito (Ley 29733):** `clientes.alertas_consentimiento_en` (fecha del primer consentimiento) y
  `telegram_chat_id`, que la propia base rechaza sin consentimiento. La baja borra ambos de inmediato y el chat
  nunca va al log ni a la consola.
- **Contenido:** solo `servicios.texto_mensaje` sobre los cruces que ya pasaron el motor de reglas (título, entidad,
  departamento, monto, fecha, descripción breve y enlace a las bases). Hasta 5 convocatorias por mensaje y una
  vez por ejecución; el resto sale en la siguiente. Nunca datos de otros clientes, perfil ni entidades excluidas.
- **Canales:**
  - Telegram Bot API (`TELEGRAM_BOT_TOKEN`), en HTML escapado;
  - webhook genérico (`ALERTAS_WEBHOOK_URL`, https, o http solo para localhost; sin redirecciones), que recibe
    `cliente_id`, `ocids` y `mensaje`, con firma HMAC-SHA256 opcional (`ALERTAS_WEBHOOK_SECRETO`).
  WhatsApp va por el webhook (n8n → WhatsApp Business Cloud API, con plantillas aprobadas por Meta), así esta base
  no guarda teléfonos. Los secretos se leen con `config.secreto()`.
- **Robustez:**
  - en cada ejecución, hasta 3 intentos con espera exponencial (2 y 4 s) ante 429, 5xx o fallos de conexión;
  - respeta el `retry_after` de Telegram y deja 1 s entre envíos;
  - entre ejecuciones, máximo 5 intentos y luego `FALLIDA`, visible en el panel;
  - horario silencioso según America/Lima (`ALERTAS_HORARIO_SILENCIOSO`, por defecto 21-7), con `--ignorar-horario` para forzar.
- **Sin cobro por alerta** mientras no se defina el modelo comercial. Si algún día se cobra, el cobro pasa por
  `backend/creditos.py` como cualquier otro servicio.

### 4.4 Fase 2: migración a PostgreSQL

| Hoy (SQLite) | PostgreSQL | Notas |
|---|---|---|
| Triggers del libro mayor (`movimientos_no_update`, `movimientos_no_delete`, `movimientos_saldo_coherente`, `clientes_saldo_respaldado`, …) | Triggers `plpgsql` equivalentes **+** `REVOKE UPDATE, DELETE ON movimientos_creditos` al rol de la aplicación | Dos barreras: permisos y triggers. Se migran **antes** que los datos y se prueban con `tests/prueba_creditos.py` adaptada |
| `BEGIN IMMEDIATE` (bloqueo de toda la BD) | `SELECT … FROM clientes WHERE id = $1 FOR UPDATE` dentro de la transacción del movimiento (o `SERIALIZABLE` con reintento) | Bloqueo por cliente: dos clientes ya no se esperan entre sí |
| Filtrado por `cliente_id` en cada consulta | **Row-Level Security** por `cliente_id` en `clientes`, `movimientos_creditos`, `entregables_cliente` | Defensa en profundidad si una consulta olvida el filtro |
| Un solo usuario de archivo | Roles separados: `panel` (lectura y escritura vía funciones), `recolector` (solo tablas públicas), `alertas` (lectura de cruces + `alertas_enviadas`) | Mínimo privilegio |
| `PRAGMA user_version` + `_respaldar` | Migraciones numeradas en SQL (o Alembic), con respaldo previo (`pg_dump`) | Se mantiene `ESQUEMA_VERSION` como fuente de verdad |
| `CURRENT_TIMESTAMP` en texto UTC | `timestamptz` (UTC); la interfaz sigue en America/Lima | `utilidades.a_lima` no cambia |
| `resumen_json` como TEXT | `jsonb` | Permite consultar alertas de la IA |
| Cola implícita (subproceso + `threading.Lock`) | Tabla `trabajos` con `SELECT … FOR UPDATE SKIP LOCKED` | Varios workers sin pisarse; sin infraestructura extra (no hace falta Redis al inicio) |
| Respaldo copiando `data/seace.db` | `pg_dump` diario + WAL archiving (recuperación a un punto en el tiempo) | Probar la restauración, no solo el respaldo |

**Pasos de la migración:**
1. Crear una capa de acceso: hoy el SQL vive en `backend/database.py` y `backend/creditos.py`, y debe quedarse ahí.
2. Pasar la suite actual contra PostgreSQL en un contenedor de prueba.
3. Exportar e importar con verificación por cliente: `verificar_cuadre` en cada uno y conteo de movimientos igual antes y después.
4. Pasar un periodo en solo lectura y luego cambiar la conexión.

El libro mayor **se copia, no se recalcula**.

### 4.5 Fase 3: escala

Esta fase solo se aborda si el negocio lo pide:
- análisis en segundo plano con cola (el operador no espera la llamada a Claude);
- Message Batches para análisis masivos;
- panel detrás de un proxy con TLS y 2FA si sale de 127.0.0.1.

### Lo que no cambia en ninguna fase

Las 5 reglas de `CLAUDE.md` siguen igual:
1. Sin credenciales SEACE ni firmas.
2. Triggers del libro mayor intocables.
3. PDFs tratados como entrada no confiable.
4. PII anonimizada en local y fail-closed.
5. Sin mezclar `MOCK:` y análisis reales.

A esto se suma: **validar antes de cobrar**.
