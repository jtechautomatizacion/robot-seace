"""probar_api.py - Fase 1: prueba de conexión a la API OCDS de contrataciones públicas del Perú.

Consulta (GET) las últimas licitaciones publicadas e imprime, para cada una:
    - tender.title      -> título / nomenclatura
    - buyer.name        -> entidad que convoca
    - tender.value      -> monto y moneda

Nota: https://oece.gob.pe es el sitio institucional (HTML), no expone datos OCDS.
Los datos en formato OCDS (tender, buyer, ...) salen de la plataforma de Contrataciones Abiertas.

Uso:
    python tests/probar_api.py
"""
import sys

# Evita UnicodeEncodeError en la consola de Windows (cp1252) con tildes y ñ.
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

try:
    import requests
except ImportError:
    print("ERROR: falta la librería 'requests'.")
    print("Instálala con:   python -m pip install requests")
    sys.exit(1)

URL = "https://contratacionesabiertas.oece.gob.pe/api/v1/releases"
CANTIDAD = 5
TIMEOUT = 30  # segundos

# El servidor responde 403 si el User-Agent no es de tipo navegador (decisión del usuario: Mozilla/5.0).
HEADERS = {
    "User-Agent": "Mozilla/5.0",
    "Accept": "application/json",
}


def fecha_publicacion(release: dict) -> str:
    """Fecha ISO de publicación de la licitación (para ordenar de más reciente a más antigua)."""
    tender = release.get("tender") or {}
    return tender.get("datePublished") or release.get("publishedDate") or ""


def formatear_monto(value) -> str:
    """Convierte tender.value en texto legible. El monto 0 suele significar 'no informado'."""
    if not value or not value.get("amount"):
        return "No informado"
    return f"{value.get('currency', '')} {value['amount']:,.2f}".strip()


def obtener_licitaciones(cantidad: int = CANTIDAD) -> list:
    respuesta = requests.get(URL, params={"page": 1}, headers=HEADERS, timeout=TIMEOUT)
    respuesta.raise_for_status()
    releases = respuesta.json().get("releases", [])
    # Solo registros que realmente traen una licitación (tender) con título.
    licitaciones = [r for r in releases if (r.get("tender") or {}).get("title")]
    licitaciones.sort(key=fecha_publicacion, reverse=True)
    return licitaciones[:cantidad]


def main() -> int:
    print(f"GET {URL}\n")
    try:
        licitaciones = obtener_licitaciones()
    except requests.exceptions.HTTPError as e:
        print(f"ERROR HTTP: {e}")
        print(f"Respuesta del servidor: {e.response.text[:300]}")
        return 1
    except requests.exceptions.Timeout as e:
        print(f"ERROR de tiempo de espera (>{TIMEOUT}s): {e!r}")
        return 1
    except requests.exceptions.ConnectionError as e:
        print(f"ERROR de conexión (sin internet, DNS o firewall): {e!r}")
        return 1
    except ValueError as e:  # JSON inválido
        print(f"ERROR: la respuesta no es JSON válido: {e!r}")
        return 1
    except requests.exceptions.RequestException as e:
        print(f"ERROR en la solicitud: {e!r}")
        return 1

    if not licitaciones:
        print("La API respondió, pero no devolvió licitaciones.")
        return 0

    print(f"Últimas {len(licitaciones)} licitaciones publicadas:\n")
    for i, r in enumerate(licitaciones, 1):
        tender = r["tender"]
        buyer = r.get("buyer") or {}
        print(f"[{i}] Título : {tender.get('title')}")
        print(f"    Entidad: {buyer.get('name', 'No informada')}")
        print(f"    Monto  : {formatear_monto(tender.get('value'))}")
        print(f"    Publicada: {fecha_publicacion(r)}")
        print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
