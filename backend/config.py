"""config.py - Configuración central. Los secretos se leen del entorno o de .env, nunca del código.

Prioridad: variable de entorno real > archivo .env > valor por defecto (solo para valores no secretos).

Rutas:
    BASE_DIR  raíz del proyecto (backend/..): .env, .streamlit/ y paquetes frontend/backend/workers/tests.
    DATA_DIR  datos privados, fuera del código: data/ por defecto (variable DATA_DIR).
              Contiene seace.db, borradores_clientes/, cvs_privados/ y logs/ (todo ignorado por git).
"""
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent


class ConfiguracionError(RuntimeError):
    """Falta una variable obligatoria de configuración."""


def _cargar_env(ruta: Path = BASE_DIR / ".env") -> None:
    """Carga un .env simple (CLAVE=valor) sin depender de librerías externas."""
    if not ruta.is_file():
        return
    for linea in ruta.read_text(encoding="utf-8").splitlines():
        linea = linea.strip()
        if not linea or linea.startswith("#") or "=" not in linea:
            continue
        clave, valor = linea.split("=", 1)
        valor = valor.strip()
        if len(valor) >= 2 and valor[0] == valor[-1] and valor[0] in "\"'":
            valor = valor[1:-1]
        os.environ.setdefault(clave.strip(), valor)  # el entorno real tiene prioridad


def _ruta_proyecto(valor: str) -> Path:
    p = Path(valor)
    return p if p.is_absolute() else BASE_DIR / p


_cargar_env()

DATA_DIR = _ruta_proyecto(os.getenv("DATA_DIR", "data"))
DB_PATH = _ruta_proyecto(os.getenv("DB_PATH", "data/seace.db"))  # relativa a la raíz del proyecto
CARPETA_BORRADORES = DATA_DIR / "borradores_clientes"
CARPETA_CVS = DATA_DIR / "cvs_privados"
CARPETA_LOGS = DATA_DIR / "logs"


def _bool_env(nombre: str, por_defecto: bool = False) -> bool:
    valor = os.getenv(nombre)
    if valor is None or not valor.strip():
        return por_defecto
    return valor.strip().lower() in ("1", "true", "si", "sí", "yes", "on")


def modelo_claude() -> str:
    """Modelo para análisis y borradores (configurable). Sin temperature: la API 2026-10-21 la rechaza."""
    return os.getenv("CLAUDE_MODEL_SONNET", "").strip() or "claude-sonnet-4-6"


def esfuerzo_claude() -> str:
    valor = os.getenv("CLAUDE_EFFORT", "").strip().lower() or "high"
    return valor if valor in ("low", "medium", "high", "max") else "high"


def dominios_pdf_permitidos() -> tuple:
    """Dominios desde los que se permite descargar bases (anti-SSRF). Se aceptan subdominios."""
    valor = os.getenv("PDF_DOMINIOS_PERMITIDOS", "").strip() or "seace.gob.pe,oece.gob.pe"
    return tuple(d.strip().lower().lstrip(".") for d in valor.split(",") if d.strip())


PROVEEDORES_IA = ("mock", "gemini", "anthropic")
NOMBRES_PROVEEDOR = {"mock": "Simulado", "gemini": "Gemini", "anthropic": "Claude"}


def modelo_gemini() -> str:
    return os.getenv("GEMINI_MODEL", "").strip() or "gemini-3.5-flash-lite"


def proveedor_ia() -> str:
    """'mock', 'gemini' o 'anthropic'.
    * PROVEEDOR_IA definido: manda él. Si falta la clave de ese proveedor NO se simula en silencio:
      cerebro_ia.verificar_disponible() lo rechaza antes de cobrar.
    * PROVEEDOR_IA vacío (compatibilidad): 'anthropic' si MOCK_IA=false y hay ANTHROPIC_API_KEY; si no, 'mock'."""
    valor = os.getenv("PROVEEDOR_IA", "").strip().lower()
    if not valor:
        return "anthropic" if not _bool_env("MOCK_IA", True) and os.getenv("ANTHROPIC_API_KEY", "").strip() else "mock"
    if valor not in PROVEEDORES_IA:
        raise ConfiguracionError(f"PROVEEDOR_IA debe ser {', '.join(PROVEEDORES_IA)} (no '{valor[:20]}').")
    return valor


def modelo_ia() -> str:
    """Modelo del proveedor activo ('' en modo simulado)."""
    return {"gemini": modelo_gemini, "anthropic": modelo_claude}.get(proveedor_ia(), str)()


def ia_simulada() -> bool:
    """True si la IA se simula (sin llamadas a ninguna API). Un PROVEEDOR_IA inválido también simula:
    nunca se gasta API por un error de configuración (el panel lo muestra)."""
    try:
        return proveedor_ia() == "mock"
    except ConfiguracionError:
        return True


def alertas_canales_configurados() -> dict:
    """Qué canales de alertas tienen su secreto en el entorno (sin leer ni devolver el secreto)."""
    return {"TELEGRAM": bool(os.getenv("TELEGRAM_BOT_TOKEN", "").strip()),
            "WEBHOOK": bool(os.getenv("ALERTAS_WEBHOOK_URL", "").strip())}


def alertas_horario_silencioso():
    """(hora_inicio, hora_fin) en hora de Lima en que el alertador no envía, o None si está desactivado.
    ALERTAS_HORARIO_SILENCIOSO=21-7 (por defecto) cruza la medianoche; vacío, 'no' u 'off' lo desactiva."""
    valor = os.getenv("ALERTAS_HORARIO_SILENCIOSO")
    valor = "21-7" if valor is None else valor.strip().lower()
    if valor in ("", "no", "off", "0", "false"):
        return None
    partes = valor.split("-")
    if len(partes) != 2 or not all(p.strip().isdigit() and 0 <= int(p) <= 23 for p in partes) \
            or int(partes[0]) == int(partes[1]):
        raise ConfiguracionError("ALERTAS_HORARIO_SILENCIOSO debe tener la forma H-H (p. ej. 21-7) o estar vacía.")
    return int(partes[0]), int(partes[1])


def ruta_dentro_de(base: Path, ruta) -> Path:
    """Resuelve `ruta` y exige que quede ESTRICTAMENTE dentro de `base` (anti path traversal:
    rechaza '..', rutas absolutas ajenas y enlaces simbólicos que apunten fuera)."""
    base_r = Path(base).resolve()
    destino = Path(ruta)
    destino = (destino if destino.is_absolute() else base_r / destino).resolve()
    if destino == base_r or not destino.is_relative_to(base_r):
        raise ValueError("Ruta fuera del directorio permitido")
    return destino


def secreto(nombre: str) -> str:
    """Devuelve un secreto obligatorio (p.ej. ANTHROPIC_API_KEY). Nunca lo imprimas ni lo registres en logs."""
    valor = os.getenv(nombre, "").strip()
    if not valor:
        raise ConfiguracionError(f"Falta la variable {nombre}. Copia .env.example como .env y complétala.")
    return valor


def carpeta_privada_cliente(base: Path, cliente_id: int) -> Path:
    """Carpeta aislada de un cliente (borradores_clientes/cliente_<id>/). Rechaza ids no enteros
    para que nunca se pueda construir una ruta fuera de la carpeta base."""
    if type(cliente_id) is not int or cliente_id <= 0:
        raise ValueError(f"cliente_id inválido: {cliente_id!r}")
    carpeta = ruta_dentro_de(base, f"cliente_{cliente_id}")
    carpeta.mkdir(parents=True, exist_ok=True)
    return carpeta
