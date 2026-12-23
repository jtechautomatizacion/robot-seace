"""prueba_creditos.py - Verifica el módulo de créditos de punta a punta.

Por defecto usa una base TEMPORAL (se borra al terminar), porque el libro mayor es inmutable:
un cliente de prueba creado en seace.db quedaría ahí para siempre.

    python tests/prueba_creditos.py                      # base temporal
    python tests/prueba_creditos.py --db data/seace.db   # crea el cliente piloto en la base real (sin tests destructivos)
"""
import argparse
import sqlite3
import sys
import tempfile
import threading
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

_RAIZ = str(Path(__file__).resolve().parents[1])
if _RAIZ not in sys.path:  # permite `python tests/prueba_creditos.py` desde cualquier carpeta
    sys.path.insert(0, _RAIZ)

from backend import creditos
from backend import database
from workers import ocds

LICITACION_PRUEBA = {"ocid": "ocds-prueba-0001", "tender": {"title": "PRUEBA-0001"},
                     "buyer": {"name": "ENTIDAD DE PRUEBA"}}
fallos = 0


def verificar(condicion: bool, mensaje: str) -> None:
    global fallos
    print(f"  [{'OK' if condicion else 'FALLA'}] {mensaje}")
    fallos += 0 if condicion else 1


def espera_error(tipo, funcion, mensaje: str) -> None:
    try:
        funcion()
    except tipo as e:
        verificar(True, f"{mensaje} -> {type(e).__name__}: {e}")
    except Exception as e:  # noqa: BLE001
        verificar(False, f"{mensaje} -> se esperaba {tipo.__name__}, llegó {type(e).__name__}: {e}")
    else:
        verificar(False, f"{mensaje} -> no lanzó {tipo.__name__}")


def prueba_piloto(con, licitacion_id: str) -> int:
    print("\n1) Cliente piloto: recargar 10, consumir 2")
    cid = database.crear_cliente(con, "Cliente Piloto S.A.C.", rubro_palabras_clave="obra,supervision")
    s1 = creditos.recargar_creditos(cid, 10, "Recarga inicial piloto", con=con)
    s2 = creditos.consumir_creditos(cid, 2, "Análisis de bases", licitacion_id, con=con)
    verificar((s1, s2) == (10, 8), f"saldos devueltos 10 -> 8 (obtenido {s1} -> {s2})")

    hist = database.movimientos_de_cliente(con, cid)
    filas = [(m["tipo"], m["cantidad"], m["saldo_resultante"]) for m in hist]
    for m in hist:
        print(f"     #{m['id']} {m['tipo']:<9} {m['cantidad']:>3}  saldo={m['saldo_resultante']:>3}  {m['descripcion']}")
    verificar(filas == [("RECARGA", 10, 10), ("CONSUMO", 2, 8)], "historial exacto: RECARGA 10 (saldo 10), CONSUMO 2 (saldo 8)")
    cuadre = creditos.verificar_cuadre(cid, con=con)
    verificar(cuadre["cuadra"] and cuadre["saldo_cliente"] == 8,
              f"cuadre: cliente={cuadre['saldo_cliente']}, libro mayor={cuadre['saldo_libro_mayor']} "
              f"(+{cuadre['recargas']} -{cuadre['consumos']} +{cuadre['reembolsos']})")
    return cid


def pruebas_de_seguridad(con, cid: int, licitacion_id: str) -> None:
    print("\n2) Reglas de negocio (no deben alterar el saldo)")
    espera_error(creditos.SaldoInsuficienteError,
                 lambda: creditos.consumir_creditos(cid, 9, "Excede saldo", licitacion_id, con=con),
                 "consumir 9 con saldo 8")
    for malo in (0, -5, 2.5, True, "3"):
        espera_error(creditos.CantidadInvalidaError,
                     lambda m=malo: creditos.recargar_creditos(cid, m, "x", con=con), f"recargar {malo!r}")
    espera_error(creditos.DatoInvalidoError,
                 lambda: creditos.recargar_creditos(cid, 1, "   ", con=con), "recarga sin nota")
    espera_error(creditos.ReembolsoInvalidoError,
                 lambda: creditos.reembolsar_creditos(cid, 3, "Falla IA", licitacion_id, con=con),
                 "reembolsar 3 cuando se consumieron 2")
    espera_error(creditos.LicitacionNoEncontradaError,
                 lambda: creditos.consumir_creditos(cid, 1, "x", "no-existe", con=con), "consumir en licitación inexistente")
    espera_error(creditos.ClienteNoEncontradoError,
                 lambda: creditos.recargar_creditos(999_999, 1, "x", con=con), "recargar a cliente inexistente")
    verificar(creditos.obtener_saldo(cid, con=con) == 8 and len(database.movimientos_de_cliente(con, cid)) == 2,
              "tras los errores: saldo sigue en 8 y siguen 2 movimientos")

    print("\n3) Reembolso válido (falla de IA simulada)")
    s = creditos.reembolsar_creditos(cid, 2, "Falla de la API de IA", licitacion_id, con=con)
    verificar(s == 10, f"reembolso de 2 -> saldo 10 (obtenido {s})")
    espera_error(creditos.ReembolsoInvalidoError,
                 lambda: creditos.reembolsar_creditos(cid, 1, "Doble reembolso", licitacion_id, con=con),
                 "segundo reembolso de lo ya reembolsado")

    print("\n4) Protecciones en la base (SQL directo, saltándose creditos.py)")
    for sql, desc in [
        ("UPDATE movimientos_creditos SET cantidad = 1000 WHERE cliente_id = ?", "editar un movimiento"),
        ("DELETE FROM movimientos_creditos WHERE cliente_id = ?", "borrar movimientos"),
        ("UPDATE clientes SET creditos_disponibles = 1000 WHERE id = ?", "inflar saldo sin movimiento"),
    ]:
        espera_error(sqlite3.IntegrityError, lambda q=sql: con.execute(q, (cid,)), desc)
    espera_error(sqlite3.IntegrityError,
                 lambda: con.execute("""INSERT INTO movimientos_creditos (cliente_id, tipo, cantidad, saldo_resultante, descripcion)
                                        VALUES (?, 'RECARGA', 5, 500, 'asiento falso')""", (cid,)),
                 "asiento con saldo_resultante que no cuadra")
    espera_error(sqlite3.IntegrityError,
                 lambda: con.execute("INSERT INTO clientes (nombre_empresa, creditos_disponibles) VALUES ('X', 50)"),
                 "crear cliente con créditos regalados")
    verificar(creditos.verificar_cuadre(cid, con=con)["cuadra"], "el libro mayor sigue cuadrando")


def prueba_concurrencia(db_path: Path, licitacion_id: str) -> None:
    print("\n5) Concurrencia: 10 hilos (conexiones distintas) consumen 1 crédito de un saldo de 7")
    con = database.abrir(db_path)
    cid = database.crear_cliente(con, "Cliente Concurrencia")
    creditos.recargar_creditos(cid, 7, "Recarga concurrencia", con=con)
    barrera, resultados, lock = threading.Barrier(10), [], threading.Lock()

    def trabajador():
        c = database.conectar(db_path)
        try:
            barrera.wait()
            creditos.consumir_creditos(cid, 1, "consumo concurrente", licitacion_id, con=c)
            r = "ok"
        except creditos.SaldoInsuficienteError:
            r = "sin_saldo"
        except Exception as e:  # noqa: BLE001
            r = f"error:{e!r}"
        finally:
            c.close()
        with lock:
            resultados.append(r)

    hilos = [threading.Thread(target=trabajador) for _ in range(10)]
    for h in hilos:
        h.start()
    for h in hilos:
        h.join()
    cuadre = creditos.verificar_cuadre(cid, con=con)
    con.close()
    verificar(resultados.count("ok") == 7 and resultados.count("sin_saldo") == 3,
              f"7 consumos exitosos y 3 rechazos (obtenido {sorted(resultados)})")
    verificar(cuadre["saldo_cliente"] == 0 and cuadre["cuadra"], f"saldo final 0 y cuadra ({cuadre})")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", help="ruta de la base a usar (por defecto: una temporal)")
    args = ap.parse_args()

    temporal = None
    if args.db:
        db_path = Path(args.db).resolve()
    else:
        temporal = tempfile.TemporaryDirectory(prefix="prueba_creditos_")
        db_path = Path(temporal.name) / "prueba.db"
    print(f"Base: {db_path}")

    con = database.abrir(db_path)
    try:
        lic = con.execute("SELECT id FROM licitaciones ORDER BY fecha_publicacion DESC LIMIT 1").fetchone()
        if lic:
            licitacion_id = lic["id"]
        else:
            with database.transaccion(con):
                database.upsert_licitacion(con, ocds.parsear_release(LICITACION_PRUEBA))
            licitacion_id = LICITACION_PRUEBA["ocid"]
        print(f"Licitación usada: {licitacion_id}")

        cid = prueba_piloto(con, licitacion_id)
        if temporal:  # las pruebas destructivas solo en la base temporal
            pruebas_de_seguridad(con, cid, licitacion_id)
    finally:
        con.close()
    if temporal:
        prueba_concurrencia(db_path, licitacion_id)
        temporal.cleanup()

    print(f"\n{'TODO OK' if fallos == 0 else f'{fallos} VERIFICACIÓN(ES) FALLIDA(S)'}")
    return 1 if fallos else 0


if __name__ == "__main__":
    sys.exit(main())
