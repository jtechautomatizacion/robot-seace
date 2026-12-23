# robot-seace — guía técnica y de seguridad

Sistema de monitoreo y análisis de licitaciones del SEACE (Perú, Ley N° 32069) bajo un modelo
**Concierge SaaS**: un operador atiende a varios clientes desde un panel interno; la base es multi-cliente.

## Arquitectura

- **Python 3.12 + SQLite** (`data/seace.db`) en modo **WAL**, `foreign_keys=ON`, `synchronous=FULL`.
  Transacciones explícitas con `database.transaccion()` (`BEGIN IMMEDIATE`); la conexión usa `isolation_level=None`.
- **Libro mayor de créditos inmutable**, protegido por **triggers** en la propia base (ver regla 2).
- **Streamlit** (`frontend/panel_admin.py`) escuchando solo en **127.0.0.1** (`.streamlit/config.toml`), con login propio.
- **IA según `PROVEEDOR_IA`** (`mock` | `gemini` | `anthropic`): Claude vía SDK oficial `anthropic` 2.x (API `2026-10-21`) o
  Gemini (`gemini-3.5-flash-lite`) vía SDK oficial `google-genai`. Ambos con el mismo prompt, salida JSON con esquema estricto y
  la misma validación local. `PROVEEDOR_IA` vacío = compatibilidad (`MOCK_IA` + `ANTHROPIC_API_KEY`).
- Fechas: **UTC en la BD** (`CURRENT_TIMESTAMP`), **America/Lima en la interfaz** (`utilidades.a_lima`).
- Datos públicos (licitaciones) en tablas globales; datos de clientes siempre filtrados por `cliente_id`.

## Estructura por capas

```
robot-seace/
├── frontend/   panel_admin.py                    (1 · Presentación)
├── backend/    config, database, creditos, auth, archivos, utilidades, servicios,
│               lector_pdf, privacidad_pii, cerebro_ia, reglas_negocio (2 · Servicios / Seguridad)
├── workers/    recolector.py, ocds.py, alertador.py (3 · Workers)
├── tests/      prueba_creditos, prueba_ia, prueba_alertas, prueba_panel, probar_api
├── data/       seace.db, borradores_clientes/, cvs_privados/, logs/   (4 · Persistencia; ignorado por git)
├── .streamlit/config.toml · .env (no se sube) · .env.example · requirements.txt
└── CLAUDE.md · ARQUITECTURA.md
```

- **Importaciones absolutas desde la raíz**, siempre iguales: `from backend import config`,
  `from backend.utilidades import logger`, `from workers import ocds`. Nunca `import config` suelto: crearía un
  segundo módulo con otro estado y las pruebas (que sustituyen `config.DATA_DIR`, `cerebro_ia.crear_cliente`…)
  dejarían de aislarse.
- Los puntos de entrada (`frontend/panel_admin.py`, `workers/recolector.py`, `workers/alertador.py`, `tests/*.py`) añaden la raíz a
  `sys.path`; se ejecutan **desde la raíz** (ver Comandos).
- `config.BASE_DIR` = raíz (`.env`, `.streamlit/`); `config.DATA_DIR` = `data/` (variable `DATA_DIR`). Las rutas de
  `entregables_cliente.ruta_archivo` se guardan **relativas a `DATA_DIR`**.
- Dependencia conocida: `backend/database.py` importa `workers.ocds` (parseo de releases al migrar la Fase 1).

## Mapa de módulos

| Módulo | Responsabilidad |
|---|---|
| `backend/config.py` | Lee `.env` / entorno. `BASE_DIR`, `DATA_DIR`, `secreto()`, `proveedor_ia()`, `ia_simulada()`, `modelo_ia()` / `modelo_claude()` / `modelo_gemini()`, `ruta_dentro_de()` (anti path traversal) |
| `backend/database.py` | Esquema, migraciones (`PRAGMA user_version`), triggers, consultas. Todo SQL parametrizado |
| `backend/creditos.py` | `recargar_creditos` / `consumir_creditos` / `reembolsar_creditos` / `verificar_cuadre` (atómicos) |
| `workers/ocds.py` | Limpieza de texto (`¿` usado como comilla/guion en el origen) y parseo de releases OCDS |
| `workers/recolector.py` | Descarga la API OCDS del OECE (UA `Mozilla/5.0`, pausas aleatorias 1.5–3 s) y hace UPSERT por `ocid` |
| `workers/alertador.py` | Alertas automáticas por Telegram Bot API y webhook genérico (n8n/WhatsApp): cruces compatibles (motor de reglas) aún no alertados, mensaje solo con `servicios.texto_mensaje`, `--dry-run`, idempotencia por `alertas_enviadas` |
| `backend/auth.py` | Login con `hmac.compare_digest`, bloqueo 5 intentos/60 s (sesión + global), inactividad 30 min |
| `backend/archivos.py` | Archivos privados por cliente: nombres saneados, firma `%PDF-`, nunca sobrescribe |
| `backend/utilidades.py` | Hora de Lima, `data/logs/panel.log`, exportación CSV/Excel sin inyección de fórmulas |
| `backend/servicios.py` | Cruces, ejecución de los workers en subproceso (`python -m workers.recolector` / `workers.alertador`), servicios con crédito (cobro → producción → reembolso si falla), Word |
| `frontend/panel_admin.py` | Solo interfaz (4 módulos). Sin lógica de negocio ni SQL de escritura |
| `backend/lector_pdf.py` | Descarga blindada de bases (https, dominios permitidos, 45 s, 50 MB, SHA-256), `cargar_pdf_manual` (mismas verificaciones para PDFs subidos), extracción `[PÁGINA N]` y aduana `validar_texto_extraible` (rechaza escaneos sin texto antes de cobrar) |
| `backend/privacidad_pii.py` | Anonimización local de CVs (Ley N° 29733), `nombres_a_ocultar` + `separar_nombres`, verificación fail-closed `verificar_sin_pii` |
| `backend/cerebro_ia.py` | Prompts, esquemas JSON, validación local común a los proveedores (`_parsear`), `_llamar_anthropic` / `_llamar_gemini`, `analizar_bases_pdf` (incluye `semaforo`, `alerta_regimen`, `candados_detectados`, `experiencia_requerida_soles`, `permite_consorcio`), `generar_borrador_propuesta` |
| `backend/reglas_negocio.py` | Motor de reglas Ley N° 32069, puro (sin BD ni IA): perfil del cliente (`validar_perfil`), descarte pre-IA (`motivo_descarte`), semáforo por cliente (`evaluar_semaforo`) y cronograma (`evaluar_cronograma`: VENCIDA / URGENTE < 48 h) |

## Reglas de seguridad innegociables

1. **Nunca almacenar credenciales SEACE ni firmas digitales de clientes.** Ni en la BD, ni en archivos,
   ni en logs. Los borradores dejan `[COMPLETAR / FIRMAR POR EL POSTOR]`: la firma la pone el cliente.
2. **Nunca tocar ni eludir los triggers del libro mayor** (`movimientos_creditos`: sin UPDATE/DELETE,
   saldo coherente con el movimiento anterior, saldo de `clientes` respaldado por el libro, clientes
   nacen con 0). Toda variación de saldo pasa por `creditos.py`. Corregir un error = nuevo `REEMBOLSO`
   o `RECARGA`, jamás editar un movimiento.
3. **Todo PDF externo del SEACE es entrada no confiable** (prompt injection indirecto). Su texto va solo
   dentro de `<bases_licitacion>`, con las etiquetas delimitadoras neutralizadas (`neutralizar_etiquetas`),
   y la salida de la IA se valida contra el esquema y el rango real de páginas.
4. **Todo CV pasa por `privacidad_pii.anonimizar` en local antes de salir hacia la API de Anthropic** (nunca hacia Gemini, ver abajo),
   y `verificar_sin_pii` debe devolver `[]` (si no, no se envía nada). Los nombres de archivo de los CVs
   no se envían. El RUC de persona natural (10…) se enmascara. Los nombres que indica el operador
   (`nombres_a_ocultar`) se ocultan con todas sus combinaciones y se re-verifican (también en
   `cerebro_ia.generar_borrador_propuesta`); nunca se guardan ni se escriben en logs.
5. **Nunca mezclar caché `MOCK:` con análisis reales.** El modo simulado no pisa un análisis real; el modo
   real ignora y reemplaza los `MOCK:`; `obtener_analisis_por_hash` excluye `MOCK:`.

Además:
- Sin secretos en el código: todo por `config.secreto()`. `.gitignore` bloquea `.env`, `*.db*`, `*.bak*`, `logs/`
  y **todo `data/` por defecto** (solo se suben los `.gitkeep` de `data/borradores_clientes/` y `data/cvs_privados/`).
- Toda ruta de archivo se valida con `config.ruta_dentro_de()` / `archivos.ruta_en_carpeta_cliente()`.
- Validar antes de cobrar (motor de reglas y aduana de texto del PDF incluidos); si algo falla después del cobro,
  `ejecutar_servicio` reembolsa automáticamente. Todo rechazo previsible va antes del cobro: un reembolso
  también deja asientos en el libro mayor.
- Diagrama de capas, aduanas de seguridad y plan de evolución (PostgreSQL, workers de alertas): `ARQUITECTURA.md`.
- Errores internos al log con código de referencia; al operador, mensajes limpios.
- No enviar `temperature`, `top_p` ni `top_k` a Claude: la API `2026-10-21` los rechaza (400).
- **Gemini (nivel gratuito) solo para bases públicas.** Sus términos permiten a Google usar y revisar lo enviado y piden
  no enviar datos personales ni confidenciales: con `PROVEEDOR_IA=gemini` el borrador (CVs y datos del cliente) se rechaza
  antes de cobrar (`servicios`) y otra vez en `cerebro_ia.generar_borrador_propuesta`. Un 429 (cuota gratuita) no se
  reintenta; 5xx y red sí (3 intentos, 2 y 4 s). `GEMINI_API_KEY` solo por `config.secreto()`; los detalles de error
  pasan por `_sin_clave` antes del log. Si Google se paga algún día, revisar esta regla antes de habilitar borradores.
- Las pruebas vacían `PROVEEDOR_IA` y `GEMINI_API_KEY` antes de importar `config`: el `.env` real nunca debe colarse.

## Flujo IA real (`PROVEEDOR_IA=gemini|anthropic`, o `MOCK_IA=false` + `ANTHROPIC_API_KEY`) — flujo híbrido de bases

**Limitación conocida (dic-2026):** `prod1.seace.gob.pe` responde **HTTP 403** a la descarga automatizada
de bases. No eludir esa protección (no rotar User-Agents ni simular navegadores). Por eso la **subida manual**
es el flujo principal y la descarga automática, un intento de respaldo.

El PDF se obtiene **antes de cobrar** (`servicios._preparar_bases_reales`), en este orden:
1. **PDF subido por el operador** (Módulo 3 → «📎 Bases PDF (subida manual)», `pdf_bases=` en
   `ejecutar_servicio`): `lector_pdf.cargar_pdf_manual` verifica no vacío, ≤50 MB, firma `%PDF-` y calcula
   SHA-256. Un PDF inválido se rechaza sin cobrar. Permite analizar licitaciones sin enlace a bases.
2. Si no se subió nada: `documento_bases` (prioriza bases integradas) → `validar_url` → `descargar_pdf`.
3. Si la descarga falla (403, timeout…) y la licitación **ya tiene un análisis real**, se reutiliza y se
   devuelve un aviso (`ResultadoServicio.avisos`, se muestra con `st.warning`).
4. Si no hay PDF ni análisis real: `ServicioError` pidiendo la subida manual, **sin movimiento en el libro mayor**.
0. **Motor de reglas** (`reglas_negocio.motivo_descarte`, en ambos modos y antes de leer cualquier PDF): si la
   entidad está en `entidades_excluidas` del cliente → «Entidad excluida por regla de impedimento/jurisdicción»;
   si el cliente es `RUC10_RHE` y el objeto es bien u obra (OCDS `mainProcurementCategory`, o Licitación Pública
   si falta) → descarte. `ServicioError` sin cobro, sin descarga y sin tokens. Los cruces descartados no van al mensaje.
5. **Aduana de texto** (`servicios._aduana_texto` → `lector_pdf.validar_texto_extraible`, en modo real y simulado):
   exige ≥ 300 caracteres alfanuméricos útiles (sin contar `[PÁGINA N]`) y que ≥ 25 % de las páginas tengan
   ≥ 200 (el sello «Firmado digitalmente por…» de un escaneo no cuenta como texto). Si no, `ErrorPDFSinTexto` →
   `ServicioError` «… No se cobró ningún crédito.», **sin asiento en el libro mayor**. Un escaneo parcial pasa con
   aviso. Un PDF cuyo SHA-256 ya tiene análisis real no se vuelve a validar. No se hace OCR.

Después: cobro → si ya hay análisis real con ese SHA-256 (de cualquier licitación), se reutiliza (se cobra,
no se gasta API) → texto ya extraído y validado en la aduana (≤180 000 caracteres) → `cerebro_ia.analizar_bases_pdf_con_uso` →
`analisis_bases_cache` (`licitacion_id` + `hash_pdf`, `_metadatos.origen` = subida manual / descarga
automática) → Word. Cualquier fallo tras el cobro reembolsa.

Borrador: análisis + CVs anonimizados + datos mínimos del cliente → `generar_borrador_propuesta` → Word.
Antes de generarlo, el operador puede escribir «Nombres completos del personal clave a anonimizar
(separados por coma)»: `separar_nombres` → `nombres_a_ocultar`, que oculta el nombre completo, sus tramos
de 2+ palabras y «título + apellido» (p. ej. «Ing. Mamani»), sin distinguir tildes ni mayúsculas.

`.streamlit/config.toml` permite subidas de hasta 50 MB (bases); los CVs siguen limitados a 10 MB en `archivos.py`.

## Comandos

```bash
pip install -r requirements.txt
# Todo desde la raíz del proyecto
streamlit run frontend/panel_admin.py     # requiere ADMIN_PANEL_PASSWORD (>= 12 caracteres) en .env
python -m workers.recolector --paginas 5  # actualiza licitaciones
python -m workers.alertador --dry-run     # simulacro de alertas (sin --dry-run envía; programar cada 30 min tras el recolector)
python tests/prueba_creditos.py           # libro mayor, triggers y concurrencia (base temporal)
python tests/prueba_panel.py              # panel de punta a punta con AppTest (entorno aislado; simula la subida de bases y el 403)
python tests/prueba_alertas.py           # migración v3, consentimiento, --dry-run, Telegram/webhook con HTTP falso, duplicados, exclusiones
python tests/prueba_ia.py                 # PII y nombres, esquemas, descarga/subida, extracción, aduana de escaneos, flujo híbrido e IA con cliente falso (sin gastar API)
```

Las pruebas usan bases y carpetas temporales: nunca crear clientes de prueba en `data/seace.db`
(el libro mayor es inmutable y quedarían para siempre).

## Convenciones

- Código, mensajes y nombres en español. Errores de negocio como excepciones propias con mensaje apto para el operador.
- Esquemas JSON de la IA: todos los campos `required`, `additionalProperties: false`, sin `null`
  (usar `"NO ESPECIFICADO EN LAS BASES"` y página `0`).
- Al cambiar el esquema de la BD, subir `ESQUEMA_VERSION` y añadir la migración en `database.MIGRACIONES` (se respalda
  sola y va en una transacción). `ESQUEMA` es el v1 y no se edita. Versión actual: **3** (v2: perfil Ley 32069 en `clientes`; v3: alertas, `alertas_enviadas`).
- **Semáforo:** la IA (Claude o Gemini) evalúa solo las bases (análisis genérico, cacheado por SHA-256 y compartido entre clientes);
  `reglas_negocio.evaluar_semaforo` lo combina con el perfil de cada cliente y **solo puede empeorarlo**. Nunca guardar
  datos de un cliente en `analisis_bases_cache` ni enviar su perfil comercial a la API. `entidades_excluidas` puede
  revelar parentescos: no va a logs ni a la IA; el panel solo muestra cuántas hay.
- **Alertas (Ley N° 29733):** solo a clientes activos con `alertas_consentimiento_en`; la baja borra chat y fecha.
  `telegram_chat_id`, `TELEGRAM_BOT_TOKEN` y `ALERTAS_WEBHOOK_URL` nunca van a logs ni a la consola (`_sin_secretos`).
  El texto sale solo de `servicios.texto_mensaje` sobre cruces ya filtrados por el motor de reglas. Una alerta por
  `(cliente_id, ocid, canal)`: se reserva (`ENVIANDO`) antes de enviar y, si el resultado es incierto, no se reintenta
  (mejor perder un aviso que duplicarlo). `alertas_enviadas` no admite DELETE y una `ENVIADA` no se modifica.
  El webhook recibe `cliente_id` y resuelve el destinatario de su lado: esta base no guarda teléfonos. Sin cobro por alerta.
- **Cronograma:** una convocatoria `VENCIDA` (registro de participantes cerrado) va a `descartadas` y nunca se alerta;
  si faltan < 48 h para el cierre del registro o de consultas/observaciones, `texto_mensaje` antepone
  `[⚠️ URGENTE - Cierra pronto]` y el alertador la envía primero. Ojo: el OCDS del OECE publica `tenderPeriod` como
  marcador (inicio = fin = 00:00 del día de la convocatoria); se ignora. No inventar el cierre del registro a partir de
  otras fechas: descartaría oportunidades vivas.

## Reels de Facebook (JTech) — reglas obligatorias

Todo Reel nuevo nace con estas cinco reglas. El primer Reel de SEACE (`reel/reel_seace_facebook.mp4`,
16-dic-2026) duraba **73,7 s** y abría con una pregunta: 68 reproducciones, solo 14 (20,6 %) llegaron a 3 s, 0 a
1 minuto, 4,4 s de media, 63 % del tráfico por el Feed y 4,4 % por la pestaña Reels. Quien pasaba los 3 s se
quedaba: fallaron el gancho y la duración. La plantilla de producción vigente es la del Reel de SAC-GEO
(`Sac-Geo/reel/`, Remotion + Playwright + edge-tts), con todo lo que se ha aprendido allí.

1. **Resultado desde el fotograma 0.** Sin intro, logo ni pregunta: en el frame 0, la pantalla REAL con el
   resultado (la alerta de la convocatoria filtrada en WhatsApp, el borrador en Word) y un subtítulo de ≤ 6
   palabras. La voz empieza en 0,0 s con una afirmación («Mi sistema revisa el SEACE por mí»).
2. **Un cambio visual cada 1,5–2,5 s, transiciones de 6 frames.** Segundo gancho entre los 8 y 10 s.
3. **Duración 15–25 s** (objetivo 18–20). Las explicaciones largas (bases de 100 páginas, seguridad, claves y
   firma digital) van como Enlace o Foto, no como Reel.
4. **Subtítulos quemados, palabra por palabra** (≤ 4 por bloque; blanco con contorno azul marino y la palabra
   que se dice en naranja `#FF7A00`), dentro de las zonas seguras: 150 px arriba, **350 px abajo**, 120 px a
   la derecha. Portada con una promesa concreta («Ya no reviso el SEACE a mano»).
5. **UN solo llamado a la acción, medible y al ~70 %**: «Comenta SEACE» (o «Escríbeme SEACE por WhatsApp»),
   dicho con la voz y visible como botón. Comentario fijado con el enlace; responder en los primeros 30 min.

**Datos reales y privacidad.** Un Reel nunca muestra datos personales ni de clientes reales (`privacidad_pii.py`
sigue vigente): ni RUC, ni correos, ni teléfonos, ni borradores de `data/borradores_clientes/`. Se graba con datos
sintéticos; nunca con `data/seace.db` real ni con credenciales del SEACE. No se prometen cifras que no se hayan
medido (ahorro de horas, etc.). Medir un solo cambio por Reel (reproducciones de 3 s y retención por segundo).
