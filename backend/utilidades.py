"""utilidades.py - Zona horaria de Perú, logging interno y exportación segura a CSV/Excel."""
import io
import logging
import uuid
from datetime import datetime, timedelta, timezone
from logging.handlers import RotatingFileHandler

from backend import config

try:
    from zoneinfo import ZoneInfo
    TZ_LIMA = ZoneInfo("America/Lima")
except Exception:  # sin tzdata (Windows): Perú no usa horario de verano, UTC-5 fijo es exacto
    TZ_LIMA = timezone(timedelta(hours=-5), "America/Lima")


# =========================================================================== fechas
def a_lima(valor, formato: str = "%d/%m/%Y %H:%M") -> str:
    """Convierte una fecha de la BD a texto en hora de Lima.
    - 'YYYY-MM-DD HH:MM:SS' sin zona (CURRENT_TIMESTAMP de SQLite) se interpreta como UTC.
    - ISO con zona (fechas OCDS, p.ej. '...-05:00') se respeta y se convierte."""
    if valor is None or valor == "":
        return ""
    try:
        dt = valor if isinstance(valor, datetime) else datetime.fromisoformat(str(valor).replace("Z", "+00:00"))
    except ValueError:
        return str(valor)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(TZ_LIMA).strftime(formato)


def a_datetime(valor):
    """Fecha de la BD -> datetime con zona (o None)."""
    if not valor:
        return None
    try:
        dt = datetime.fromisoformat(str(valor).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def ahora_lima() -> datetime:
    return datetime.now(TZ_LIMA)


# =========================================================================== logging
def logger() -> logging.Logger:
    """Logger del panel en logs/panel.log (rotativo). Nunca registrar contraseñas ni claves."""
    log = logging.getLogger("panel_seace")
    if not log.handlers:
        config.CARPETA_LOGS.mkdir(parents=True, exist_ok=True)
        h = RotatingFileHandler(config.CARPETA_LOGS / "panel.log", maxBytes=2_000_000, backupCount=5, encoding="utf-8")
        h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        log.addHandler(h)
        log.setLevel(logging.INFO)
        log.propagate = False
    return log


def registrar_error(contexto: str) -> str:
    """Registra la excepción actual con traceback y devuelve un código corto para mostrar al usuario."""
    ref = uuid.uuid4().hex[:8]
    logger().exception("[ref=%s] %s", ref, contexto)
    return ref


# =========================================================================== exportación segura
_PELIGROSOS = ("=", "+", "-", "@", "\t", "\r")


def neutralizar_formulas(df):
    """Evita inyección de fórmulas en Excel/CSV: un texto que empieza con = + - @ se prefija con '.
    Solo afecta columnas de texto (los números negativos siguen siendo números)."""
    from pandas.api.types import is_object_dtype, is_string_dtype  # pandas 3 usa dtype 'str' para texto

    df = df.copy()
    for col in df.columns:
        if is_object_dtype(df[col]) or is_string_dtype(df[col]):
            df[col] = df[col].map(lambda v: "'" + v if isinstance(v, str) and v.startswith(_PELIGROSOS) else v)
    return df


def a_csv(df) -> bytes:
    return neutralizar_formulas(df).to_csv(index=False).encode("utf-8-sig")  # BOM: Excel abre bien las tildes


def a_excel(df, hoja: str = "Estado de cuenta") -> bytes:
    buffer = io.BytesIO()
    with __import__("pandas").ExcelWriter(buffer, engine="openpyxl") as writer:
        neutralizar_formulas(df).to_excel(writer, index=False, sheet_name=hoja[:31])
    return buffer.getvalue()
