"""privacidad_pii.py - Anonimización local de datos personales (Ley N° 29733) antes de enviar CVs a la IA.

Reemplaza por etiquetas neutras:
    DNI / Carné de Extranjería (8-9 dígitos)   -> [DNI_OCULTO]
    RUC de persona natural (10 + DNI)           -> [RUC_OCULTO]
    Teléfonos celulares y fijos peruanos        -> [TELEFONO_OCULTO]
    Correos electrónicos                        -> [EMAIL_OCULTO]
    Direcciones domiciliarias                   -> [DIRECCION_OCULTA]
    Nombre (solo si viene rotulado o se indica) -> [NOMBRE_OCULTO]
    Fecha de nacimiento / edad (rotuladas)      -> [FECHA_NACIMIENTO_OCULTA] / [EDAD_OCULTA]

Conserva (necesario para evaluar requisitos de calificación, Ley N° 32069): años de experiencia,
fechas de inicio/fin de obras o servicios, cargos, entidades contratantes, profesión,
colegiatura (CIP/CAP) y especialidad, montos y códigos de obra (CUI/SNIP).

Nombres: se ocultan los indicados por el operador (`nombres_a_ocultar`) y los que el propio CV rotula
("Nombres y Apellidos: ..."), en cualquier parte del texto, sin distinguir tildes ni mayúsculas, incluidos
tramos de 2+ palabras ("Pérez Quispe") y apellidos tras un título ("Ing. Pérez"). Un nombre de un tercero
que no se indique ni esté rotulado no se puede detectar con expresiones regulares.
"""
import re
import unicodedata
from dataclasses import dataclass, field

DNI = "[DNI_OCULTO]"
RUC = "[RUC_OCULTO]"
TELEFONO = "[TELEFONO_OCULTO]"
EMAIL = "[EMAIL_OCULTO]"
DIRECCION = "[DIRECCION_OCULTA]"
NOMBRE = "[NOMBRE_OCULTO]"
NACIMIENTO = "[FECHA_NACIMIENTO_OCULTA]"
EDAD = "[EDAD_OCULTA]"

# Un número "suelto": no forma parte de otro número, de un monto (1,250,000.00) ni de una fecha (15/03/2018).
_NO_ANTES = r"(?<![\d.,/\-])"
_NO_DESPUES = r"(?![\d]|[.,/\-]\d)"

_PATRONES = [
    # --- correo electrónico (primero: puede contener dígitos)
    ("email", re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b"), EMAIL),
    # --- rótulos personales: se oculta el valor hasta el fin de la línea
    ("nombre", re.compile(r"(?im)^(\s*(?:apellidos\s+y\s+nombres|nombres?\s+y\s+apellidos|nombre\s+completo|nombres?|apellidos)\s*[:\-]\s*)(\S.*)$"), r"\1" + NOMBRE),
    ("nacimiento", re.compile(r"(?i)(fecha\s+de\s+nacimiento|f\.\s*nac\.?|nacid[oa]\s+el)\s*[:\-]?\s*[^\n;]+"), r"\1: " + NACIMIENTO),
    ("edad", re.compile(r"(?im)^(\s*edad\s*[:\-]\s*)(\S.*)$"), r"\1" + EDAD),
    ("direccion_rotulada", re.compile(r"(?i)(direcci[oó]n(?:\s+domiciliaria)?|domicilio|domiciliad[oa]\s+en|residencia)\s*[:\-]?\s*[^\n;]+"), r"\1: " + DIRECCION),
    # --- RUC de persona natural (10 + DNI + dígito): revela el DNI
    ("ruc_persona", re.compile(_NO_ANTES + r"\b10\d{9}\b" + _NO_DESPUES), RUC),
    # --- teléfonos (antes que DNI: un celular tiene 9 dígitos)
    ("celular", re.compile(r"(?<![\w])(?:\+?51[\s\-]?)?9\d{2}[\s\-]?\d{3}[\s\-]?\d{3}" + _NO_DESPUES), TELEFONO),
    ("fijo_internacional", re.compile(r"\+51[\s\-]?\(?\d{1,2}\)?[\s\-]?\d{3}[\s\-]?\d{3,4}" + _NO_DESPUES), TELEFONO),
    ("fijo_parentesis", re.compile(r"\(\s*0?\d{1,2}\s*\)\s?\d{3}[\s\-]?\d{3,4}" + _NO_DESPUES), TELEFONO),
    ("fijo_codigo", re.compile(_NO_ANTES + r"\b0\d{1,2}[\s\-]\d{6,7}\b" + _NO_DESPUES), TELEFONO),
    ("telefono_rotulado", re.compile(r"(?i)((?:tel[eé]fonos?|telf?\.?|tlf\.?|fono|celular|cel\.?|m[oó]vil|whatsapp)\s*(?:n[°ºo]\.?\s*)?[:\-]?\s*)(\+?[\d][\d\s()\-]{5,}\d)"), r"\1" + TELEFONO),
    # --- DNI (8) / Carné de Extranjería (9), sueltos o rotulados
    ("dni", re.compile(_NO_ANTES + r"\b\d{8,9}\b" + _NO_DESPUES), DNI),
    # --- direcciones con número, manzana o lote (las de obras sin número se conservan)
    ("direccion", re.compile(
        r"(?i)\b(?:jr\.?|jir[oó]n|av\.?|avenida|calle|ca\.|psje\.?|pasaje|prolongaci[oó]n|prol\.?|urb\.?|urbanizaci[oó]n|"
        r"aa\.?\s?hh\.?|asentamiento\s+humano|asoc\.?|asociaci[oó]n|cooperativa|coop\.?)\s+[^\n,;]{1,60}?"
        r"(?:\b(?:n[°ºo]\.?|nro\.?|n[uú]mero|#)\s*\d+|\s\d{1,5}\b|\bmz\.?\s*[\w\-]+)(?:[^\n;]{0,40}?\blt\.?\s*[\w\-]+)?"), DIRECCION),
    ("manzana_lote", re.compile(r"(?i)\b(?:mz\.?|manzana)\s*[\w\-]{1,4}\s*,?\s*(?:lt\.?|lote)\s*[\w\-]{1,4}\b"), DIRECCION),
]


@dataclass
class ResultadoAnonimizacion:
    texto: str
    reemplazos: dict = field(default_factory=dict)  # tipo -> cantidad (nunca los valores originales)

    @property
    def total(self) -> int:
        return sum(self.reemplazos.values())


_CONECTORES = {"de", "del", "la", "las", "los", "y", "e", "da", "van", "von", "san"}
_TITULOS = r"(?:ing|arq|lic|dr|dra|sr|sra|srta|abog|econ|mg|mag|bach|tec|prof)\.?"
_VOCALES = {"a": "aáàäâ", "e": "eéèëê", "i": "iíìïî", "o": "oóòöô", "u": "uúùüû", "n": "nñ"}
_ROTULO_NOMBRE = re.compile(r"(?im)^\s*(?:apellidos\s+y\s+nombres|nombres?\s+y\s+apellidos|nombre\s+completo|nombres?)\s*[:\-]\s*(\S.*)$")


def _sin_tildes(texto: str) -> str:
    return unicodedata.normalize("NFKD", texto).encode("ascii", "ignore").decode("ascii").lower()


def _patron_token(token: str) -> str:
    """'Pérez' -> 'p[eéèëê]r[eéèëê]z' (con IGNORECASE: coincide con PEREZ, Perez, PÉREZ...)."""
    return "".join(f"[{_VOCALES[c]}]" if c in _VOCALES else re.escape(c) for c in _sin_tildes(token))


def _limpiar_nombres(nombres) -> list:
    vistos = []
    for nombre in nombres or []:
        nombre = re.sub(r"\s+", " ", str(nombre)).strip(" .,;")
        if len(nombre) >= 3 and nombre.lower() not in (v.lower() for v in vistos):
            vistos.append(nombre)
    return vistos


def _variantes(nombre: str) -> list:
    """Nombre completo y cada tramo contiguo de 2+ palabras ('Carlos Pérez', 'Pérez Quispe'),
    sin empezar ni terminar en conectores ('de', 'la'...). Ordenadas de más larga a más corta."""
    tokens = nombre.split()
    if len(tokens) == 1:
        return [_patron_token(tokens[0])]
    variantes = []
    for largo in range(len(tokens), 1, -1):
        for inicio in range(len(tokens) - largo + 1):
            tramo = tokens[inicio:inicio + largo]
            if _sin_tildes(tramo[0]) in _CONECTORES or _sin_tildes(tramo[-1]) in _CONECTORES:
                continue
            variantes.append(r"\s+".join(_patron_token(t) for t in tramo))
    return variantes


def nombres_rotulados(texto: str) -> list:
    """Nombres que el propio CV declara ('Nombres y Apellidos: ...'), para ocultarlos en todo el texto."""
    return [m.group(1).strip() for m in _ROTULO_NOMBRE.finditer(texto or "") if len(m.group(1).split()) >= 2]


def _ocultar_nombres(texto: str, nombres) -> tuple:
    total = 0
    for nombre in sorted(_limpiar_nombres(nombres), key=len, reverse=True):
        for variante in _variantes(nombre):
            texto, n = re.subn(r"(?<!\w)" + variante + r"(?!\w)", NOMBRE, texto, flags=re.IGNORECASE)
            total += n
        for token in nombre.split():  # 'Ing. Pérez' -> 'Ing. [NOMBRE_OCULTO]'
            if len(token) >= 3 and _sin_tildes(token) not in _CONECTORES:
                texto, n = re.subn(r"(?i)\b(" + _TITULOS + r"\s+)" + _patron_token(token) + r"(?!\w)", r"\1" + NOMBRE, texto)
                total += n
    return texto, total


def anonimizar(texto: str, nombres_a_ocultar=None) -> ResultadoAnonimizacion:
    """Reemplaza PII por etiquetas neutras. Todo ocurre en local, sin red.
    `nombres_a_ocultar`: nombres completos del personal (se suman a los rotulados en el propio CV)."""
    texto = (texto or "").replace("\x00", "")
    conteo = {}
    texto, n = _ocultar_nombres(texto, list(nombres_a_ocultar or []) + nombres_rotulados(texto))
    if n:
        conteo["nombre"] = n
    for tipo, patron, reemplazo in _PATRONES:
        texto, n = patron.subn(reemplazo, texto)
        if n:
            conteo[tipo] = conteo.get(tipo, 0) + n
    return ResultadoAnonimizacion(texto, conteo)


# Detectores para la verificación final (fail-closed): si algo queda, NO se envía a la API.
_RESIDUALES = {
    "email": _PATRONES[0][1],
    "celular": re.compile(r"(?<![\w])(?:\+?51[\s\-]?)?9\d{2}[\s\-]?\d{3}[\s\-]?\d{3}(?!\d)"),
    "dni": re.compile(_NO_ANTES + r"\b\d{8,9}\b" + _NO_DESPUES),
    "ruc_persona": re.compile(_NO_ANTES + r"\b10\d{9}\b" + _NO_DESPUES),
}


def verificar_sin_pii(texto: str, nombres=None) -> list:
    """Devuelve los tipos de PII que siguen presentes (lista vacía = apto para enviar).
    Con `nombres`, también falla si queda cualquiera de ellos (o un tramo de 2+ palabras)."""
    texto = texto or ""
    hallados = [tipo for tipo, patron in _RESIDUALES.items() if patron.search(texto)]
    for nombre in _limpiar_nombres(nombres):
        if any(re.search(r"(?<!\w)" + v + r"(?!\w)", texto, flags=re.IGNORECASE) for v in _variantes(nombre)):
            hallados.append("nombre")
            break
    return hallados


def separar_nombres(texto: str) -> list:
    """'Juan Pérez, María Quispe; Ana Soto' -> lista limpia (máx. 50 nombres de hasta 120 caracteres)."""
    return _limpiar_nombres(n[:120] for n in re.split(r"[,;\n]+", texto or ""))[:50]


def enmascarar_ruc_cliente(ruc) -> str:
    """El RUC de una empresa (20...) es dato público; el de persona natural (10 + DNI) es dato personal."""
    if not ruc:
        return "NO INFORMADO"
    return RUC if str(ruc).startswith("10") else str(ruc)
