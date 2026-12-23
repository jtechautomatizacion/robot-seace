"""lector_pdf.py - Descarga blindada de bases del SEACE y extracción de texto con PyMuPDF.

Descarga (descargar_pdf):
    * solo https:// y solo dominios permitidos (config.dominios_pdf_permitidos) -> anti-SSRF;
      cada redirección se valida igual que la URL original;
    * cabecera User-Agent Mozilla/5.0, timeout estricto de 45 s (también como tope total);
    * streaming con límite de 50 MB: aborta en cuanto se excede (anti-DoS de RAM/disco);
    * verifica la firma %PDF- y calcula SHA-256.
Extracción (extraer_texto):
    * texto página por página con marcador [PÁGINA N] para trazabilidad;
    * elimina caracteres nulos/de control y recorta a 180 000 caracteres, informando el truncado.

Todo PDF externo es ENTRADA NO CONFIABLE: su texto solo se entrega a la IA como datos pasivos
(ver cerebro_ia.py), nunca como instrucciones.
"""
import hashlib
import re
import time
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit

import httpx

import config

MAX_BYTES = 50 * 1024 * 1024
TIMEOUT_SEGUNDOS = 45.0
MAX_REDIRECCIONES = 5
MAX_CARACTERES = 180_000
MAX_PAGINAS = 2000
CABECERAS = {"User-Agent": "Mozilla/5.0", "Accept": "application/pdf,*/*;q=0.8"}

_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


class ErrorDescarga(Exception):
    """Fallo de descarga. Mensaje apto para el operador."""


class ErrorPDF(Exception):
    """PDF inválido, protegido o sin texto. Mensaje apto para el operador."""


@dataclass
class PDFDescargado:
    datos: bytes
    sha256: str
    url_final: str


@dataclass
class TextoPDF:
    texto: str
    paginas_total: int
    paginas_incluidas: int
    truncado: bool

    @property
    def caracteres(self) -> int:
        return len(self.texto)


# =========================================================================== descarga
def validar_url(url: str) -> str:
    """Exige https, puerto estándar, sin credenciales embebidas y dominio permitido."""
    if not isinstance(url, str):
        raise ErrorDescarga("URL inválida.")
    partes = urlsplit(url.strip())
    if partes.scheme != "https":
        raise ErrorDescarga("Solo se permiten descargas https://.")
    if partes.username or partes.password:
        raise ErrorDescarga("URL con credenciales embebidas no permitida.")
    try:
        puerto = partes.port
    except ValueError:
        raise ErrorDescarga("Puerto inválido en la URL.") from None
    if puerto not in (None, 443):
        raise ErrorDescarga("Puerto no permitido.")
    host = (partes.hostname or "").lower().rstrip(".")
    if not host or not any(host == d or host.endswith("." + d) for d in config.dominios_pdf_permitidos()):
        raise ErrorDescarga(f"Dominio no permitido para descargas: {host or '(vacío)'}.")
    return partes.geturl()


def verificar_pdf(datos: bytes) -> None:
    if not datos:
        raise ErrorPDF("El archivo descargado está vacío.")
    if b"%PDF-" not in datos[:1024]:
        raise ErrorPDF("El documento descargado no es un PDF (firma %PDF- ausente).")


ORIGEN_MANUAL = "subida-manual"


def cargar_pdf_manual(datos: bytes, *, max_bytes: int = MAX_BYTES) -> PDFDescargado:
    """PDF de bases subido por el operador (respaldo ante el HTTP 403 del SEACE).
    Mismas verificaciones que la descarga: tamaño máximo, firma %PDF- y SHA-256."""
    if datos is None or len(datos) == 0:
        raise ErrorPDF("El archivo subido está vacío.")
    if len(datos) > max_bytes:
        raise ErrorPDF(f"El PDF supera el máximo de {max_bytes // (1024 * 1024)} MB.")
    verificar_pdf(datos)
    return PDFDescargado(bytes(datos), hashlib.sha256(datos).hexdigest(), ORIGEN_MANUAL)


def descargar_pdf(url: str, *, max_bytes: int = MAX_BYTES, timeout: float = TIMEOUT_SEGUNDOS,
                  transport: httpx.BaseTransport = None) -> PDFDescargado:
    """Descarga un PDF con todas las protecciones. `transport` solo se usa en pruebas."""
    inicio = time.monotonic()
    actual = validar_url(url)
    try:
        with httpx.Client(headers=CABECERAS, timeout=httpx.Timeout(timeout), follow_redirects=False,
                          transport=transport) as cliente:
            for _ in range(MAX_REDIRECCIONES + 1):
                with cliente.stream("GET", actual) as r:
                    if r.is_redirect:
                        destino = r.headers.get("location")
                        if not destino:
                            raise ErrorDescarga("Redirección sin destino.")
                        actual = validar_url(urljoin(actual, destino))
                        continue
                    if r.status_code != 200:
                        raise ErrorDescarga(f"El servidor respondió HTTP {r.status_code}.")
                    declarado = r.headers.get("content-length", "")
                    if declarado.isdigit() and int(declarado) > max_bytes:
                        raise ErrorDescarga(f"El archivo declara {int(declarado) // (1024 * 1024)} MB; "
                                            f"el máximo es {max_bytes // (1024 * 1024)} MB.")
                    buffer = bytearray()
                    for trozo in r.iter_bytes(chunk_size=64 * 1024):
                        buffer.extend(trozo)
                        if len(buffer) > max_bytes:  # se corta aunque el servidor mienta en Content-Length
                            raise ErrorDescarga(f"Descarga abortada: supera el máximo de {max_bytes // (1024 * 1024)} MB.")
                        if time.monotonic() - inicio > timeout:
                            raise ErrorDescarga(f"Descarga abortada: superó {timeout:.0f} s.")
                    datos = bytes(buffer)
                    break
            else:
                raise ErrorDescarga("Demasiadas redirecciones.")
    except httpx.TimeoutException:
        raise ErrorDescarga(f"Tiempo de espera agotado ({timeout:.0f} s).") from None
    except httpx.HTTPError as e:
        raise ErrorDescarga(f"Error de red al descargar las bases ({type(e).__name__}).") from None
    verificar_pdf(datos)
    return PDFDescargado(datos, hashlib.sha256(datos).hexdigest(), actual)


# =========================================================================== extracción
def _limpiar(texto: str) -> str:
    texto = _CONTROL.sub("", (texto or "").replace("\r\n", "\n").replace("\r", "\n"))
    texto = re.sub(r"[ \t]+\n", "\n", texto)
    return re.sub(r"\n{3,}", "\n\n", texto).strip()


def extraer_texto(datos: bytes, *, max_caracteres: int = MAX_CARACTERES, max_paginas: int = MAX_PAGINAS) -> TextoPDF:
    """Texto con marcadores [PÁGINA N]. Si excede `max_caracteres` se recorta y se indica al final."""
    import pymupdf  # import diferido: solo se necesita en modo IA real

    verificar_pdf(datos)
    try:
        doc = pymupdf.open(stream=datos, filetype="pdf")
    except Exception:
        raise ErrorPDF("El PDF está dañado o no se puede leer.") from None
    with doc:
        if doc.needs_pass:
            raise ErrorPDF("El PDF está protegido con contraseña.")
        total = doc.page_count
        if total == 0:
            raise ErrorPDF("El PDF no tiene páginas.")
        partes, usados, incluidas, truncado = [], 0, 0, False
        for indice in range(total):
            if indice >= max_paginas:
                truncado = True
                break
            bloque = f"[PÁGINA {indice + 1}]\n{_limpiar(doc[indice].get_text('text'))}\n\n"
            if usados + len(bloque) > max_caracteres:
                restante = max_caracteres - usados
                if restante > 500:  # se incluye la parte inicial de la página que no entra completa
                    partes.append(bloque[:restante])
                    incluidas += 1
                truncado = True
                break
            partes.append(bloque)
            usados += len(bloque)
            incluidas += 1

    texto = "".join(partes).rstrip()
    if len(re.sub(r"\[PÁGINA \d+\]|\s", "", texto)) < 50:
        raise ErrorPDF("El PDF no tiene texto extraíble (probablemente escaneado; requiere OCR).")
    if truncado:
        texto += (f"\n\n[TEXTO TRUNCADO: se incluyeron {incluidas} de {total} páginas "
                  f"({len(texto):,} caracteres). Los requisitos de las páginas restantes no fueron analizados.]")
    return TextoPDF(texto, total, incluidas, truncado)
