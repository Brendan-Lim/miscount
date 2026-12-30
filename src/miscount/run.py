"""From a SQL text and a folder to a list of results."""
from __future__ import annotations

from pathlib import Path

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError

from .check import Checker, Result
from .load import Problem, connect, load_folder, lock
from .trace import Tracer


def parse(sql: str, dialect: str):
    try:
        trees = [t for t in sqlglot.parse(sql, read=dialect) if t is not None]
        if len(trees) != 1:
            raise Problem(f"Expected one query, found {len(trees)}.")
        if dialect != "duckdb":
            trees = [sqlglot.parse_one(trees[0].sql("duckdb"), read="duckdb")]
    except SqlglotError as e:
        raise Problem(f"Could not read the SQL: {str(e).splitlines()[0]}") from e
    if not isinstance(trees[0], (exp.Query, exp.Subquery)):
        raise Problem("Miscount only reads SELECT queries.")
    return trees[0]


def drop_schemas(tree) -> None:
    """sales.orders is read from orders.csv. Two schemas with one table name would be ambiguous."""
    seen = {}
    for t in tree.find_all(exp.Table):
        if t.db:
            full = f"{t.db}.{t.name}".lower()
            if seen.setdefault(t.name.lower(), full) != full:
                raise Problem(f"The query uses both {seen[t.name.lower()]} and {full}. "
                              "Miscount cannot tell their files apart.")
            t.set("db", None)
            t.set("catalog", None)


def check_loaded(con, sql: str, dialect: str = "duckdb") -> list[Result]:
    schema: dict = {}
    for table, column, kind in con.execute(
            "SELECT table_name, column_name, data_type FROM information_schema.columns "
            "WHERE table_schema = 'main' AND table_name NOT LIKE '__miscount%' ORDER BY ordinal_position").fetchall():
        if column.lower() == "rowid":
            raise Problem(f"{table} has a column called rowid, which Miscount needs for itself. Rename it.")
        schema.setdefault(table, {})[column] = kind
    tree = parse(sql, dialect)
    drop_schemas(tree)
    tracer = Tracer(con, schema)
    tree = tracer.prepare(tree)
    tracer.query(tree, {}, "")
    checker = Checker(tracer)
    return [r for scope in tracer.scopes for r in checker.scope(scope)]


def check(sql: str, folder: Path, dialect: str = "duckdb") -> list[Result]:
    con = connect()
    load_folder(con, folder)
    lock(con)
    return check_loaded(con, sql, dialect)
