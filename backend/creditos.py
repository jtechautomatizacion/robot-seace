"""creditos.py - Operaciones de créditos con transacciones atómicas (BEGIN IMMEDIATE).

Cada operación, dentro de UNA transacción:
    1. lee el saldo del cliente (con el lock de escritura ya tomado: nadie más puede escribir),
    2. valida reglas de negocio,
    3. inserta el movimiento en el libro mayor con su saldo_resultante,
    4. actualiza clientes.creditos_disponibles.
Si algo falla, ROLLBACK: o se aplican ambos cambios o ninguno. Además, los triggers de database.py
rechazan cualquier saldo que no cuadre con el libro mayor y cualquier saldo negativo.
"""
import sqlite3
from contextlib import contextmanager

from backend import database

MAX_POR_OPERACION = 100_000  # tope de seguridad contra errores de tipeo (p.ej. 10000 en vez de 10)
MAX_TEXTO = 500


# =========================================================================== errores controlados
class CreditosError(Exception):
    """Base de los errores de negocio de créditos."""


class SaldoInsuficienteError(CreditosError):
    def __init__(self, cliente_id: int, saldo: int, costo: int):
        self.cliente_id, self.saldo, self.costo = cliente_id, saldo, costo
        super().__init__(f"Saldo insuficiente del cliente {cliente_id}: tiene {saldo}, requiere {costo}.")


class DatoInvalidoError(CreditosError, ValueError):
    """Parámetro inválido (texto vacío, id mal formado, etc.)."""


class CantidadInvalidaError(DatoInvalidoError):
    pass


class ClienteNoEncontradoError(CreditosError):
    pass


class ClienteInactivoError(CreditosError):
    pass


class LicitacionNoEncontradaError(CreditosError):
    pass


class ReembolsoInvalidoError(CreditosError):
    pass


# =========================================================================== validaciones
def _validar_cantidad(valor, campo: str) -> int:
    # type() y no isinstance(): rechaza True/False (bool es subclase de int) y floats como 2.5
    if type(valor) is not int or valor <= 0:
        raise CantidadInvalidaError(f"{campo} debe ser un entero mayor que 0 (recibido: {valor!r}).")
    if valor > MAX_POR_OPERACION:
        raise CantidadInvalidaError(f"{campo}={valor} supera el máximo por operación ({MAX_POR_OPERACION}).")
    return valor


def _validar_texto(valor, campo: str) -> str:
    if not isinstance(valor, str) or not valor.strip():
        raise DatoInvalidoError(f"{campo} es obligatorio.")
    texto = valor.strip()
    if len(texto) > MAX_TEXTO:
        raise DatoInvalidoError(f"{campo} supera {MAX_TEXTO} caracteres.")
    return texto


def _validar_cliente_id(cliente_id) -> int:
    if type(cliente_id) is not int or cliente_id <= 0:
        raise DatoInvalidoError(f"cliente_id inválido: {cliente_id!r}")
    return cliente_id


@contextmanager
def _conexion(con):
    """Usa la conexión dada o abre (y luego cierra) una propia."""
    if con is not None:
        yield con
        return
    propia = database.abrir()
    try:
        yield propia
    finally:
        propia.close()


def _leer_cliente(con, cliente_id: int):
    fila = con.execute(
        "SELECT creditos_disponibles, activo FROM clientes WHERE id = ?", (cliente_id,)
    ).fetchone()
    if fila is None:
        raise ClienteNoEncontradoError(f"No existe el cliente {cliente_id}.")
    return fila["creditos_disponibles"], bool(fila["activo"])


def _validar_licitacion(con, licitacion_id) -> str:
    licitacion_id = _validar_texto(licitacion_id, "licitacion_id")
    if con.execute("SELECT 1 FROM licitaciones WHERE id = ?", (licitacion_id,)).fetchone() is None:
        raise LicitacionNoEncontradaError(f"No existe la licitación {licitacion_id}.")
    return licitacion_id


def _aplicar(con, cliente_id, tipo, cantidad, saldo_nuevo, descripcion, licitacion_id) -> int:
    """Asiento en el libro mayor + nuevo saldo. Se llama SIEMPRE dentro de una transacción."""
    con.execute(
        """INSERT INTO movimientos_creditos
           (cliente_id, tipo, cantidad, saldo_resultante, descripcion, licitacion_id)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (cliente_id, tipo, cantidad, saldo_nuevo, descripcion, licitacion_id),
    )
    cur = con.execute("UPDATE clientes SET creditos_disponibles = ? WHERE id = ?", (saldo_nuevo, cliente_id))
    if cur.rowcount != 1:  # defensa adicional: nunca debería ocurrir
        raise RuntimeError(f"No se pudo actualizar el saldo del cliente {cliente_id}.")
    return saldo_nuevo


# =========================================================================== API pública
def recargar_creditos(cliente_id: int, cantidad: int, nota: str, *, con: sqlite3.Connection = None) -> int:
    """Suma créditos y registra RECARGA. Devuelve el nuevo saldo."""
    cliente_id = _validar_cliente_id(cliente_id)
    cantidad = _validar_cantidad(cantidad, "cantidad")
    nota = _validar_texto(nota, "nota")
    with _conexion(con) as c, database.transaccion(c):
        saldo, _ = _leer_cliente(c, cliente_id)
        return _aplicar(c, cliente_id, "RECARGA", cantidad, saldo + cantidad, nota, None)


def consumir_creditos(cliente_id: int, costo: int, descripcion: str, licitacion_id: str,
                      *, con: sqlite3.Connection = None) -> int:
    """Descuenta créditos y registra CONSUMO. Lanza SaldoInsuficienteError si no alcanza.
    Devuelve el nuevo saldo."""
    cliente_id = _validar_cliente_id(cliente_id)
    costo = _validar_cantidad(costo, "costo")
    descripcion = _validar_texto(descripcion, "descripcion")
    with _conexion(con) as c, database.transaccion(c):
        saldo, activo = _leer_cliente(c, cliente_id)
        if not activo:
            raise ClienteInactivoError(f"El cliente {cliente_id} está inactivo.")
        licitacion_id = _validar_licitacion(c, licitacion_id)
        if saldo < costo:
            raise SaldoInsuficienteError(cliente_id, saldo, costo)
        return _aplicar(c, cliente_id, "CONSUMO", costo, saldo - costo, descripcion, licitacion_id)


def reembolsar_creditos(cliente_id: int, costo: int, motivo: str, licitacion_id: str,
                        *, con: sqlite3.Connection = None) -> int:
    """Devuelve créditos (p.ej. si falló la llamada a la IA) y registra REEMBOLSO.

    Solo se puede reembolsar lo efectivamente consumido por ese cliente en esa licitación y aún no
    reembolsado, para que un reintento o un error de código no genere créditos de la nada.
    Devuelve el nuevo saldo."""
    cliente_id = _validar_cliente_id(cliente_id)
    costo = _validar_cantidad(costo, "costo")
    motivo = _validar_texto(motivo, "motivo")
    with _conexion(con) as c, database.transaccion(c):
        saldo, _ = _leer_cliente(c, cliente_id)
        licitacion_id = _validar_licitacion(c, licitacion_id)
        neto = c.execute(
            """SELECT COALESCE(SUM(CASE tipo WHEN 'CONSUMO' THEN cantidad ELSE -cantidad END), 0)
               FROM movimientos_creditos
               WHERE cliente_id = ? AND licitacion_id = ? AND tipo IN ('CONSUMO', 'REEMBOLSO')""",
            (cliente_id, licitacion_id),
        ).fetchone()[0]
        if costo > neto:
            raise ReembolsoInvalidoError(
                f"Reembolso de {costo} rechazado: el cliente {cliente_id} tiene solo {neto} crédito(s) "
                f"consumidos y no reembolsados en {licitacion_id}."
            )
        return _aplicar(c, cliente_id, "REEMBOLSO", costo, saldo + costo, motivo, licitacion_id)


def obtener_saldo(cliente_id: int, *, con: sqlite3.Connection = None) -> int:
    with _conexion(con) as c:
        return _leer_cliente(c, _validar_cliente_id(cliente_id))[0]


def verificar_cuadre(cliente_id: int, *, con: sqlite3.Connection = None) -> dict:
    """Auditoría: compara el saldo del cliente con lo que dice el libro mayor."""
    with _conexion(con) as c:
        saldo, _ = _leer_cliente(c, _validar_cliente_id(cliente_id))
        fila = c.execute(
            """SELECT
                 COALESCE(SUM(CASE tipo WHEN 'RECARGA' THEN cantidad END), 0)   AS recargas,
                 COALESCE(SUM(CASE tipo WHEN 'CONSUMO' THEN cantidad END), 0)   AS consumos,
                 COALESCE(SUM(CASE tipo WHEN 'REEMBOLSO' THEN cantidad END), 0) AS reembolsos,
                 COUNT(*) AS movimientos
               FROM movimientos_creditos WHERE cliente_id = ?""",
            (cliente_id,),
        ).fetchone()
        ultimo = c.execute(
            "SELECT saldo_resultante FROM movimientos_creditos WHERE cliente_id = ? ORDER BY id DESC LIMIT 1",
            (cliente_id,),
        ).fetchone()
    calculado = fila["recargas"] - fila["consumos"] + fila["reembolsos"]
    ultimo_saldo = ultimo[0] if ultimo else 0
    return {
        "saldo_cliente": saldo,
        "saldo_libro_mayor": calculado,
        "ultimo_saldo_resultante": ultimo_saldo,
        "recargas": fila["recargas"],
        "consumos": fila["consumos"],
        "reembolsos": fila["reembolsos"],
        "movimientos": fila["movimientos"],
        "cuadra": saldo == calculado == ultimo_saldo,
    }
