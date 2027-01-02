"""From a SQL text and a folder to a list of results."""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from pathlib import Path

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError

from .check import Checker, Result
from .load import Problem, connect, load_folder, lock, quote
from .script import one_query
from .trace import Tracer


def parse(sql: str, dialect: str):
    def translate(tree):
        return tree if dialect == "duckdb" else sqlglot.parse_one(tree.sql("duckdb"), read="duckdb")

    try:
        trees = [t for t in sqlglot.parse(sql, read=dialect) if t is not None and not isinstance(t, exp.Semicolon)]
        if not trees:
            raise Problem("Expected one query, found 0.")
        tree = translate(trees[0]) if len(trees) == 1 else one_query(trees, translate)
        tree.sql("duckdb")  # fails here, not halfway through a check
    except SqlglotError as e:
        raise Problem(f"Could not read the SQL: {str(e).splitlines()[0]}") from e
    except (AttributeError, TypeError, KeyError, IndexError) as e:  # sqlglot trips over some odd functions
        raise Problem(f"Could not translate the SQL from {dialect}.") from e
    if isinstance(tree, (exp.Insert, exp.Create)):
        with_ = tree.args.get("with_")
        tree = tree.expression
        if with_ is not None and isinstance(tree, (exp.Query, exp.Subquery)):
            inner = tree.args.get("with_")
            if inner is not None:
                with_ = exp.With(expressions=with_.expressions + inner.expressions,
                                 recursive=with_.args.get("recursive") or inner.args.get("recursive"))
            tree.set("with_", with_)
    if not isinstance(tree, (exp.Query, exp.Subquery)):
        raise Problem("Miscount only reads SELECT queries.")
    return tree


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


@dataclass
class Report:
    results: list[Result]
    notes: list[str]


def exact_copies(con, tables) -> list[str]:
    """A file that holds the same row twice doubles it without any join. It can be real data."""
    notes = []
    for t in tables:
        copies = con.execute(f"SELECT (SELECT count(*) FROM {quote(t)}) - "
                             f"(SELECT count(*) FROM (SELECT DISTINCT * FROM {quote(t)}))").fetchone()[0]
        if copies:
            notes.append(f"{t} has {copies:,} row{'' if copies == 1 else 's'} that "
                         f"{'is an exact copy' if copies == 1 else 'are exact copies'} of another row in the file.")
    return notes


def check_loaded(con, sql: str, dialect: str = "duckdb") -> Report:
    schema: dict = {}
    for table, column, kind in con.execute(
            "SELECT table_name, column_name, data_type FROM information_schema.columns "
            "WHERE table_schema = 'main' AND table_catalog <> 'temp' ORDER BY ordinal_position").fetchall():
        if table.lower().startswith("__miscount"):
            raise Problem(f"Miscount needs names that start with __miscount for itself. Rename {table}.")
        if column.lower() == "rowid":
            raise Problem(f"{table} has a column called rowid, which Miscount needs for itself. Rename it.")
        schema.setdefault(table.lower(), {})[column.lower()] = kind  # SQL ignores case, so CustomerID is customerid
    tree = parse(sql, dialect)
    drop_schemas(tree)
    blocks = {c.alias.lower() for c in tree.find_all(exp.CTE)}
    for t in tree.find_all(exp.Table):
        if isinstance(t.this, exp.Identifier) and t.name.lower() not in blocks | set(schema):
            raise Problem(f"The query uses the table {t.name}, but there is no file with that name. "
                          f"Files found: {', '.join(sorted(schema))}.")
    tracer = Tracer(con, schema)
    tree = original = tracer.prepare(tree)
    tracer.query(tree, {}, "")
    checker = Checker(tracer)
    by_scope = [(scope, checker.scope(scope)) for scope in tracer.scopes]
    doubts = [([scope for scope, results in by_scope if any(r.status == status for r in results)], why)
              for status, why in (("look", "where a total needs a look"), ("unknown", "which has a total Miscount can't check"))]
    for scope, results in by_scope:
        fine = [r for r in results if r.status == "ok"]
        for doubtful, why in doubts:
            below = dict.fromkeys(s.label for s in scope.built_on if any(s is x for x in doubtful))
            for r in fine if below else []:
                r.status = "info"
                r.add("note", f"This is built on {' and '.join(below)}, {why}")
    used = sorted({t.name for t in original.find_all(exp.Table)} & set(schema))
    return Report([r for _, results in by_scope for r in results] + checker.skipped(), exact_copies(con, used))


def check(sql: str, folder: Path, dialect: str = "duckdb", timeout: float | None = None) -> Report:
    """Runs in a second thread, because DuckDB can miss Ctrl-C and has no time limit of its own."""
    con = connect()
    answer: list = []

    def work():
        try:
            load_folder(con, folder)
            lock(con)
            answer.append(check_loaded(con, sql, dialect))
        except RecursionError:
            answer.append(Problem("The query is nested too deeply for Miscount to read."))
        except BaseException as e:
            answer.append(e)

    worker = threading.Thread(target=work, daemon=True)
    end = None if timeout is None else time.monotonic() + timeout
    worker.start()
    try:
        while worker.is_alive() and (end is None or time.monotonic() < end):
            worker.join(0.1)
        if worker.is_alive():
            raise Problem(f"Stopped after {timeout:g} second{'' if timeout == 1 else 's'}. "
                          "Use --timeout to give it longer.")
    finally:
        give_up = time.monotonic() + 5
        while worker.is_alive() and time.monotonic() < give_up:
            con.interrupt()
            worker.join(0.05)
    if isinstance(answer[0], BaseException):
        raise answer[0]
    return answer[0]
