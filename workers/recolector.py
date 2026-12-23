"""recolector.py - Recolecta licitaciones OCDS (OECE/SEACE) y las guarda en la base (database.py).

- Recorre las primeras N páginas de la API (order=desc => las más recientes primero).
- Inserta o actualiza por ocid (UPSERT): nunca duplica un proceso.
- Pausa aleatoria de 1.5 a 3 s entre peticiones; ante 429 respeta Retry-After y ante 403
  repetido se detiene en lugar de insistir.

Uso (desde la raíz del proyecto):
    python -m workers.recolector                 # 5 páginas (100 licitaciones)
    python -m workers.recolector --paginas 2     # también vale: python workers/recolector.py
"""
import argparse
import json
import random
import sys
import time
from pathlib import Path

_RAIZ = str(Path(__file__).resolve().parents[1])
if _RAIZ not in sys.path:  # permite `python workers/recolector.py` además de `python -m workers.recolector`
    sys.path.insert(0, _RAIZ)

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

try:
    import requests
except ImportError:
    print("ERROR: falta la librería 'requests'.\nInstálala con:   python -m pip install requests")
    sys.exit(1)

from backend import config
from backend import database
from workers import ocds

URL = "https://contratacionesabiertas.oece.gob.pe/api/v1/releases"
HEADERS = {"User-Agent": "Mozilla/5.0", "Accept": "application/json"}
TIMEOUT = 60
REINTENTOS = 3


class BloqueoServidorError(RuntimeError):
    """El servidor rechaza las peticiones (403 persistente): no insistir."""


def pausa(minimo: float = 1.5, maximo: float = 3.0) -> None:
    time.sleep(random.uniform(minimo, maximo))


def descargar_pagina(sesion: requests.Session, pagina: int) -> list:
    """Descarga una página con reintentos. Decodifica como UTF-8 y, si falla, como Latin-1."""
    ultimo_error = None
    for intento in range(1, REINTENTOS + 1):
        try:
            r = sesion.get(URL, params={"page": pagina, "order": "desc"}, timeout=TIMEOUT)
            if r.status_code == 429:
                espera = float(r.headers.get("Retry-After", "") or 0) or 10 * intento
                print(f"  página {pagina}: 429 (demasiadas peticiones), esperando {espera:.0f}s")
                time.sleep(min(espera, 120))
                continue
            if r.status_code == 403:
                ultimo_error = f"403 Forbidden: {r.text[:150]}"
                print(f"  página {pagina}: intento {intento}/{REINTENTOS} -> {ultimo_error}")
                pausa(5, 10)
                continue
            r.raise_for_status()
            try:
                texto = r.content.decode("utf-8")
            except UnicodeDecodeError:
                texto = r.content.decode("latin-1")
            return json.loads(texto).get("releases", [])
        except (requests.exceptions.RequestException, ValueError) as e:
            ultimo_error = repr(e)
            print(f"  página {pagina}: intento {intento}/{REINTENTOS} falló: {ultimo_error}")
            pausa(2 * intento, 3 * intento)
    if ultimo_error and ultimo_error.startswith("403"):
        raise BloqueoServidorError(f"El servidor bloquea las peticiones (página {pagina}): {ultimo_error}")
    raise RuntimeError(f"No se pudo descargar la página {pagina}: {ultimo_error}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--paginas", type=int, default=5, help="páginas a recorrer (20 licitaciones c/u)")
    args = ap.parse_args()

    con = database.abrir()
    sesion = requests.Session()
    sesion.headers.update(HEADERS)
    nuevas = actualizadas = omitidas = 0
    vistos = set()
    codigo_salida = 0

    try:
        for pagina in range(1, args.paginas + 1):
            if pagina > 1:
                pausa()
            try:
                releases = descargar_pagina(sesion, pagina)
            except (BloqueoServidorError, RuntimeError) as e:
                print(f"ERROR: {e}")
                codigo_salida = 1
                break
            if not releases:
                print(f"Página {pagina}: vacía, fin de resultados.")
                break
            with database.transaccion(con):  # una transacción por página: todo o nada
                for rel in releases:
                    if not ocds.es_licitacion_valida(rel) or rel["ocid"] in vistos:
                        omitidas += 1
                        continue
                    vistos.add(rel["ocid"])
                    if database.upsert_licitacion(con, ocds.parsear_release(rel)) == "nueva":
                        nuevas += 1
                    else:
                        actualizadas += 1
            print(f"Página {pagina}: {len(releases)} registros procesados")

        total = con.execute("SELECT COUNT(*) FROM licitaciones").fetchone()[0]
    finally:
        con.close()
        sesion.close()

    print(f"\nNuevas: {nuevas} | Actualizadas (ya existían): {actualizadas} | Omitidas: {omitidas}")
    print(f"Total en {config.DB_PATH.name}: {total} licitaciones")
    return codigo_salida


if __name__ == "__main__":
    sys.exit(main())
