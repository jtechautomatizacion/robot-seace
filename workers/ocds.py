"""ocds.py - Limpieza de texto y transformación de un release OCDS (OECE/SEACE) a las tablas propias."""
import json
import re

RECORD_URL = "https://contratacionesabiertas.oece.gob.pe/api/v1/record/{ocid}"

_MOJIBAKE = re.compile(r"[ÃÂ][\u0080-¿]|â€")


def limpiar_texto(s):
    """Normaliza el texto que viene de la API.

    1. Repara doble codificación (UTF-8 leído como Latin-1: 'construcciÃ³n' -> 'construcción').
    2. El origen usa '¿' como comilla de apertura/cierre y como guion; se convierte a '"' o '-'.
    3. Unifica 'Nº' / 'N°' y colapsa espacios.
    """
    if not s:
        return s
    if _MOJIBAKE.search(s):
        try:
            s = s.encode("latin-1").decode("utf-8")
        except (UnicodeEncodeError, UnicodeDecodeError):
            pass
    s = s.replace("�", "")  # carácter de reemplazo: el dato original ya se perdió
    s = re.sub(r"\s¿\s", " - ", s)            # 'MOHO ¿ PROVINCIA' -> guion
    s = re.sub(r"(?<=[\w)\]])¿", '"', s)      # 'TCP¿' o 'PUNO¿.' -> comilla de cierre
    s = re.sub(r"¿(?=[\w(])", '"', s)         # '¿MEJORAMIENTO' -> comilla de apertura
    s = s.replace("¿", "-")                    # restos (p.ej. ':¿ ')
    s = re.sub(r"\bN[º°o]\s*(?=\d)", "N° ", s)  # 'Nº 12' / 'N°12' -> 'N° 12'
    return re.sub(r"[ \t]+", " ", s).strip()


def _direccion_comprador(release):
    """buyer solo trae id y name; la dirección está en parties[] (mismo id o rol 'buyer')."""
    buyer_id = (release.get("buyer") or {}).get("id")
    partes = release.get("parties") or []
    for p in partes:
        if p.get("id") == buyer_id and p.get("address"):
            return p["address"]
    for p in partes:
        if "buyer" in (p.get("roles") or []) and p.get("address"):
            return p["address"]
    return {}


def es_licitacion_valida(release) -> bool:
    return bool(release.get("ocid") and (release.get("tender") or {}).get("title"))


def parsear_release(release: dict) -> dict:
    """Convierte un release OCDS en {'licitacion': {...}, 'items': [...], 'documentos': [...]}."""
    ocid = release["ocid"]
    tender = release.get("tender") or {}
    buyer = release.get("buyer") or {}
    addr = _direccion_comprador(release)
    value = tender.get("value") or {}
    docs = tender.get("documents") or []

    licitacion = {
        "id": ocid,
        "titulo": limpiar_texto(tender.get("title")),
        "descripcion": limpiar_texto(tender.get("description")),
        "entidad": limpiar_texto(buyer.get("name")),
        "monto": value.get("amount") or None,  # 0 en la API = no informado -> NULL
        "moneda": value.get("currency"),
        "fecha_publicacion": tender.get("datePublished"),
        "url_ocds": RECORD_URL.format(ocid=ocid),
        "raw_json": json.dumps(release, ensure_ascii=False),
        "entidad_id": buyer.get("id"),
        "departamento": limpiar_texto(addr.get("department")),
        "provincia": limpiar_texto(addr.get("region")),  # address.region de la API es la provincia
        "metodo": limpiar_texto(tender.get("procurementMethodDetails")),
        "categoria": tender.get("mainProcurementCategory"),
        "fecha_release": release.get("date"),
        "tiene_bases": int(any(d.get("documentType") == "biddingDocuments" for d in docs)),
    }
    items = []
    for n, it in enumerate(tender.get("items") or [], 1):
        cl = it.get("classification") or {}
        extra = (it.get("additionalClassifications") or [{}])[0]
        items.append({
            "item_id": str(it.get("id") or n),
            "producto_id": cl.get("id"),
            "producto_desc": limpiar_texto(cl.get("description")),
            "esquema": cl.get("scheme"),
            "unspsc_id": extra.get("id"),
            "unspsc_desc": limpiar_texto(extra.get("description")),
        })
    documentos = [
        {
            "doc_id": str(d.get("id") or n),
            "titulo": limpiar_texto(d.get("title")),
            "url": d.get("url"),
            "formato": d.get("format"),
            "tipo": d.get("documentType"),
            "fecha_publicacion": d.get("datePublished"),
        }
        for n, d in enumerate(docs, 1)
    ]
    return {"licitacion": licitacion, "items": items, "documentos": documentos}
