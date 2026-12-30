from miscount.load import connect
from miscount.run import check_loaded


def database(tables: dict):
    """{"orders": [{"order_id": 1, ...}, ...]} -> a database with those tables."""
    con = connect()
    for name, rows in tables.items():
        columns = list(dict.fromkeys(c for r in rows for c in r))
        kinds = {c: "VARCHAR" if any(isinstance(r.get(c), str) for r in rows) else
                 "DOUBLE" if any(isinstance(r.get(c), float) for r in rows) else "BIGINT" for c in columns}
        con.execute(f"CREATE TABLE {name} ({', '.join(f'{c} {k}' for c, k in kinds.items())})")
        if rows:
            con.executemany(f"INSERT INTO {name} VALUES ({', '.join('?' * len(columns))})",
                            [[r.get(c) for c in columns] for r in rows])
    return con


def run(con, sql, dialect="duckdb"):
    return check_loaded(con, sql, dialect)


def table(header: str, *rows):
    names = header.split()
    return [dict(zip(names, r)) for r in rows]


def kinds(result):
    return {f.kind for f in result.findings if f.kind != "note"}


def amount(result, kind):
    return sum(float(f.amount) for f in result.findings if f.kind == kind)
