"""archivos.py - Manejo seguro de archivos privados por cliente (borradores y CVs).

Toda ruta se construye como <base>/cliente_<id>/<nombre_saneado> y se valida con
Path.resolve() (config.ruta_dentro_de) para que nunca salga de la carpeta de ESE cliente.
"""
import re
import unicodedata
from datetime import datetime
from pathlib import Path, PurePosixPath, PureWindowsPath

from backend import config

MAX_PDF_BYTES = 10 * 1024 * 1024  # 10 MB
_RESERVADOS_WINDOWS = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}


class ArchivoInvalidoError(ValueError):
    """Archivo rechazado (tipo, tamaño o nombre). El mensaje es apto para mostrar al usuario."""


def nombre_seguro(nombre: str, extension: str, max_largo: int = 80) -> str:
    """'../../Mi CV (José).PDF' -> 'Mi_CV_Jose.pdf'. Quita rutas, acentos y caracteres raros."""
    nombre = PureWindowsPath(PurePosixPath(nombre or "").name).name  # descarta cualquier carpeta (/ o \)
    tallo = nombre[: -len(Path(nombre).suffix)] if Path(nombre).suffix else nombre
    tallo = unicodedata.normalize("NFKD", tallo).encode("ascii", "ignore").decode("ascii")
    tallo = re.sub(r"[^A-Za-z0-9_-]+", "_", tallo).strip("._-")[:max_largo] or "archivo"
    if tallo.upper() in _RESERVADOS_WINDOWS:
        tallo = f"_{tallo}"
    return f"{tallo}{extension.lower()}"


def carpeta_cliente(base: Path, cliente_id: int) -> Path:
    return config.carpeta_privada_cliente(base, cliente_id)


def ruta_en_carpeta_cliente(base: Path, cliente_id: int, nombre: str) -> Path:
    """Ruta validada de un archivo dentro de la carpeta privada del cliente."""
    carpeta = carpeta_cliente(base, cliente_id)
    ruta = config.ruta_dentro_de(carpeta, nombre)
    if ruta.parent != carpeta:  # solo archivos en la raíz de la carpeta del cliente
        raise ArchivoInvalidoError("Ruta no permitida")
    return ruta


def escribir_nuevo(ruta: Path, datos: bytes) -> None:
    """Escribe sin sobrescribir nunca un archivo existente (modo 'xb')."""
    with open(ruta, "xb") as f:
        f.write(datos)


def guardar_pdf_cliente(cliente_id: int, nombre_original: str, datos: bytes) -> Path:
    """Guarda un PDF en cvs_privados/cliente_<id>/ tras validar tamaño y contenido real."""
    if not datos:
        raise ArchivoInvalidoError("El archivo está vacío.")
    if len(datos) > MAX_PDF_BYTES:
        raise ArchivoInvalidoError(f"Supera el máximo de {MAX_PDF_BYTES // (1024 * 1024)} MB.")
    if not datos.startswith(b"%PDF-"):  # la extensión se puede falsificar; la firma del archivo no tanto
        raise ArchivoInvalidoError("No es un PDF válido.")
    nombre = f"{datetime.now():%Y%m%d-%H%M%S}_{nombre_seguro(nombre_original, '.pdf')}"
    ruta = ruta_en_carpeta_cliente(config.CARPETA_CVS, cliente_id, nombre)
    escribir_nuevo(ruta, datos)
    return ruta


def listar_archivos_cliente(base: Path, cliente_id: int, extension: str = None) -> list:
    carpeta = carpeta_cliente(base, cliente_id)
    archivos = [p for p in carpeta.iterdir() if p.is_file() and not p.is_symlink() and not p.name.startswith(".")]
    if extension:
        archivos = [p for p in archivos if p.suffix.lower() == extension]
    return sorted(archivos, key=lambda p: p.stat().st_mtime, reverse=True)


def leer_archivo_cliente(base: Path, cliente_id: int, nombre: str) -> bytes:
    return ruta_en_carpeta_cliente(base, cliente_id, nombre).read_bytes()


def eliminar_archivo_cliente(base: Path, cliente_id: int, nombre: str) -> None:
    ruta_en_carpeta_cliente(base, cliente_id, nombre).unlink()


def leer_entregable(cliente_id: int, ruta_relativa: str) -> bytes:
    """Lee un entregable registrado en la BD, validando que esté en la carpeta del cliente dueño."""
    ruta = config.ruta_dentro_de(config.DATA_DIR, ruta_relativa)  # rutas guardadas relativas a data/
    carpeta = carpeta_cliente(config.CARPETA_BORRADORES, cliente_id)
    if ruta.parent != carpeta:
        raise ArchivoInvalidoError("El entregable no pertenece a este cliente.")
    return ruta.read_bytes()
