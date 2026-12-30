"""Score Miscount on SQL that other people wrote, where the right answer is known.

    python benchmark/known_answers.py

It takes the answer queries of Spider and BIRD, two public tests for turning questions into SQL.
For each total after a join, `truth` works out whether a row is repeated. It uses DuckDB and does
not call Miscount. Then the data is changed: every row of one table is doubled, or one blank row is
added, and both are asked again. See benchmark/README.md.
"""
from __future__ import annotations

import argparse
import collections
import concurrent.futures
import contextlib
import hashlib
import json
import os
import re
import shutil
import sys
import threading
import urllib.request
import zipfile
from pathlib import Path

import duckdb
import sqlglot
from sqlglot import exp
from sqlglot.optimizer.qualify import qualify

from miscount.run import check_loaded

DATA = Path(__file__).parent / "data"
HUGGING_FACE = "https://huggingface.co/datasets/"
FILES = {  # name: (address of one exact version, SHA-256)
    "spider.zip": (HUGGING_FACE + "HAL-9001/spider-databases/resolve/4a01bbac6520cd35b216db9e1724e5e1ada60aa4/"
                   "spider_data.zip", "00636695dabed6b5f4b8328a16b13e069a2f16591d5efcce57660669c85b121b"),
    "bird.zip": ("https://bird-bench.oss-cn-beijing.aliyuncs.com/dev.zip", "cdd6d19faeb45a23970b98d3ef6c40a87987c95459c2cf12076897a60cf5a630"),
    "bird_corrected.json": (HUGGING_FACE + "birdsql/bird_sql_dev_20251106/resolve/"
                            "3c11fb193e5439b338e23677fa0aae11e8b85db9/data/dev_20251106-00000-of-00001.json",
                            "ffd8018378ddb1a8794753e0a31cfc81862ff7318a5184c22f3dc4ce03a03feb"),
    "bird_mini.jsonl": (HUGGING_FACE + "birdsql/bird_mini_dev/resolve/5b256b5a9c17478f06ed6912612e9a14d17065c8/"
                        "data/mini_dev_sqlite.jsonl",
                        "926af2a0d1b47e5d0d15a7aa8a34d4721007f4550a881555b6a89496b54a2606"),
}
BIG = 400_000  # rows. Larger tables would be copied many times over.
SECONDS = 20   # for each question
SMALL = {"threads": 1, "memory_limit": "1GB"}  # several run at once


def quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


@contextlib.contextmanager
def time_limit(con):
    timer = threading.Timer(SECONDS, con.interrupt)
    timer.start()
    try:
        yield
    finally:
        timer.cancel()


# -- the data ---------------------------------------------------------------------------------

def download() -> None:
    DATA.mkdir(exist_ok=True)
    for name, (address, expected) in FILES.items():
        path = DATA / name
        if not path.exists():
            print(f"Downloading {name}", flush=True)
            part = path.with_suffix(".part")
            with urllib.request.urlopen(address) as source, part.open("wb") as target:
                shutil.copyfileobj(source, target)
            part.rename(path)
        with path.open("rb") as f:
            if hashlib.file_digest(f, "sha256").hexdigest() != expected:
                raise SystemExit(f"{path} is not the file this test was made with. Delete it and try again.")


def databases(jobs: int) -> dict[str, Path]:
    """Every SQLite database, as a DuckDB file. Unpacks only the .sqlite files and the questions."""
    out = DATA / "databases"
    if not (out / "done").exists():
        print("Unpacking", flush=True)
        shutil.rmtree(out, ignore_errors=True)
        out.mkdir()
        with zipfile.ZipFile(DATA / "spider.zip") as z:
            for n in z.namelist():
                m = re.fullmatch(r"spider_data/(?:test_)?database/([^/]+)/\1\.sqlite", n)
                if m and not (out / f"spider_{m[1]}.sqlite").exists():
                    unpack(z, n, out / f"spider_{m[1]}.sqlite")
            for n in ("train_spider", "train_others", "dev", "test"):
                unpack(z, f"spider_data/{n}.json", out / f"{n}.json")
        with zipfile.ZipFile(DATA / "bird.zip") as z:
            unpack(z, "dev_20240627/dev.json", out / "bird.json")
            unpack(z, "dev_20240627/dev_databases.zip", out / "bird_databases.zip")
        with zipfile.ZipFile(out / "bird_databases.zip") as z:
            for n in z.namelist():
                m = re.fullmatch(r"dev_databases/([^/]+)/\1\.sqlite", n)
                if m:
                    unpack(z, n, out / f"bird_{m[1]}.sqlite")
        (out / "bird_databases.zip").unlink()
        duckdb.sql("INSTALL sqlite")
        with concurrent.futures.ProcessPoolExecutor(jobs) as pool:
            list(pool.map(convert, sorted(out.glob("*.sqlite"))))
        (out / "done").touch()
    return {p.stem: p for p in sorted(out.glob("*.duckdb"))}


def unpack(z: zipfile.ZipFile, name: str, to: Path) -> None:
    with z.open(name) as source, to.open("wb") as target:
        shutil.copyfileobj(source, target)


def convert(path: Path) -> None:
    con = duckdb.connect(str(path.with_suffix(".duckdb")), config=SMALL)
    con.execute("LOAD sqlite")

    def attach(as_text):
        con.execute(f"SET sqlite_all_varchar = {as_text}")
        con.execute(f"ATTACH '{str(path).replace(chr(39), chr(39) * 2)}' AS s (TYPE sqlite, READ_ONLY)")

    attach(False)
    for [t] in con.execute("SELECT table_name FROM duckdb_tables() WHERE database_name = 's'").fetchall():
        for as_text in (False, True):  # SQLite allows the text 'n/a' in a column of numbers, DuckDB does not
            try:
                con.execute(f"CREATE TABLE {quote(t)} AS SELECT * FROM s.{quote(t)}")
                break
            except duckdb.Error:
                con.execute("DETACH s")
                attach(not as_text)
        else:
            continue
        if as_text:
            con.execute("DETACH s")
            attach(False)
    con.close()
    path.unlink()


def questions() -> dict[str, list[str]]:
    """Each different query once, by database."""
    out = DATA / "databases"
    found = [("spider_" + q["db_id"], q["query"]) for f in ("train_spider", "train_others", "dev", "test")
             for q in json.loads((out / f"{f}.json").read_text(encoding="utf-8"))]
    bird = json.loads((out / "bird.json").read_text(encoding="utf-8"))
    bird += json.loads((DATA / "bird_corrected.json").read_text(encoding="utf-8"))
    bird += [json.loads(line) for line in (DATA / "bird_mini.jsonl").read_text(encoding="utf-8").splitlines()]
    found += [("bird_" + q["db_id"], q["SQL"]) for q in bird]
    by = collections.defaultdict(dict)
    for db, sql in found:
        by[db][" ".join(sql.split()).rstrip(" ;")] = None
    return {db: list(sqls) for db, sqls in by.items()}


# -- the right answer, without Miscount ---------------------------------------------------------

class NoTruth(Exception):
    """This query has no total that `truth` can judge."""


def schema_of(con) -> dict:
    out = collections.defaultdict(dict)
    for table, column, kind in con.execute("SELECT table_name, column_name, data_type "
                                           "FROM information_schema.columns").fetchall():
        out[table.lower()][column.lower()] = kind
    return dict(out)


def understood(sql: str, schema: dict) -> exp.Select:
    """The query with every column's table filled in, if it is one SELECT with a join and nothing inside it."""
    try:
        tree = sqlglot.parse_one(sqlglot.transpile(sql, read="sqlite", write="duckdb")[0], read="duckdb")
        if not isinstance(tree, exp.Select) or not tree.args.get("joins") or \
                tree.find(exp.Subquery, exp.CTE, exp.SetOperation, exp.Having, exp.Window) or \
                len(list(tree.find_all(exp.Select))) > 1:
            raise NoTruth
        tree = qualify(tree, schema=schema, dialect="duckdb")
        tree.sql("duckdb")
        return tree
    except NoTruth:
        raise
    except Exception as e:  # SQL that only SQLite understands
        raise NoTruth from e


def truth(con, tree: exp.Select) -> dict[str, bool]:
    """{"sum(t1.price)": does one row of t1 count more than once in the same group?}"""
    group = tree.args.get("group")
    keys = "".join(f", {k.sql('duckdb')} AS k{i}" for i, k in enumerate(group.expressions if group else []))
    body = exp.Select()
    for part in ("from_", "from", "joins", "where"):
        if tree.args.get(part):
            body.set(part, tree.args[part])
    out = {}
    for total in tree.find_all(exp.Sum, exp.Avg, exp.Count):
        column = total.this
        if not isinstance(column, exp.Column) or total.expressions:
            continue
        value = column.sql("duckdb")
        counts = f"{value} IS NOT NULL" + (f" AND {value} <> 0" if isinstance(total, exp.Sum) else "")
        rows = f"SELECT {quote(column.table)}.rowid AS id{keys} {body.sql('duckdb')[len('SELECT'):]}"
        rows += f" {'AND' if tree.args.get('where') else 'WHERE'} ({counts})"
        try:
            n, different = con.execute(f"WITH r AS ({rows}) SELECT (SELECT count(*) FROM r), "
                                       "(SELECT count(*) FROM (SELECT DISTINCT * FROM r))").fetchone()
        except duckdb.Error as e:
            raise NoTruth from e
        out[plain(total.sql("duckdb"))] = n > different
    if not out:
        raise NoTruth
    return out


def plain(sql: str) -> str:
    return sql.replace('"', "").lower()


# -- ask Miscount ---------------------------------------------------------------------------------

def ask(con, sql: str) -> dict[str, str]:
    """{"sum(t1.price)": "repeat", "clean" or "no answer"}"""
    try:
        with time_limit(con):
            results = check_loaded(con, sql, "sqlite").results
    except Exception:
        return {}
    return {plain(r.total): "repeat" if any(f.kind == "twice" for f in r.findings) else
            "no answer" if r.status == "unknown" else "clean" for r in results}


def cases(job) -> list:
    """[(change, does a row repeat, what Miscount said, database, table, total, sql)]"""
    path, queries = job
    source = duckdb.connect(str(path), read_only=True, config=SMALL)
    sizes = {t.lower(): n for t, n in source.execute(
        "SELECT table_name, estimated_size FROM duckdb_tables()").fetchall()}
    schema = schema_of(source)
    columns = {c for t in schema.values() for c in t}
    source.close()
    out = []
    for sql in queries:
        # SQLite reads "France" as text when there is no such column. Other databases do not.
        sql = re.sub(r'"([^"]*)"', lambda m: m[0] if m[1].lower() in columns else
                     "'" + m[1].replace("'", "''") + "'", sql)
        try:
            tree = understood(sql, schema)
        except NoTruth:
            continue
        used = sorted({t.name.lower() for t in tree.find_all(exp.Table)} & set(sizes))
        if sum(sizes[t] for t in used) > BIG:
            continue
        for change, table in [("as published", None)] + [(c, t) for t in used for c in ("rows doubled", "blank row")]:
            con = duckdb.connect(config=SMALL)
            con.execute(f"ATTACH '{str(path).replace(chr(39), chr(39) * 2)}' AS s (READ_ONLY)")
            for t in used:
                con.execute(f"CREATE TABLE {quote(t)} AS SELECT * FROM s.{quote(t)}")
            con.execute("DETACH s")
            if change == "rows doubled":
                con.execute(f"INSERT INTO {quote(table)} SELECT * FROM {quote(table)}")
            if change == "blank row":
                con.execute(f"INSERT INTO {quote(table)} VALUES ({', '.join(['NULL'] * len(schema[table]))})")
            try:
                with time_limit(con):
                    right = truth(con, tree)
            except NoTruth:
                break
            said = ask(con, sql)
            out += [(change, repeats, said.get(total, "no answer"), path.stem, table, total, sql)
                    for total, repeats in right.items()]
            con.close()
    return out


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--jobs", type=int, default=max(1, (os.cpu_count() or 2) // 2), help="how many run at once")
    p.add_argument("--save", type=Path, help="write every case to this JSON file")
    a = p.parse_args()
    download()
    paths = databases(a.jobs)
    asked = questions()
    jobs = [(paths[db], sqls[i::parts]) for db, sqls in asked.items() if db in paths
            for parts in [len(sqls) // 25 + 1] for i in range(parts)]
    print(f"{sum(map(len, asked.values())):,} different queries, {len(paths)} databases", flush=True)
    with concurrent.futures.ProcessPoolExecutor(a.jobs) as pool:
        found = [case for part in pool.map(cases, jobs) for case in part]
    if a.save:
        a.save.write_text(json.dumps(found, indent=0), encoding="utf-8")

    count = collections.Counter((c[0], c[1], c[2]) for c in found)
    print(f"{len({(c[3], c[6]) for c in found}):,} of them have a total after a join that can be judged\n")
    print(f"{'':<14}{'a row repeats':>24}{'':>4}{'no row repeats':>26}{'':>4}{'no':>6}")
    print(f"{'data':<14}{'found':>12}{'missed':>12}{'':>4}{'passed':>12}{'false alarm':>14}{'':>4}{'answer':>6}")
    changes = ("as published", "rows doubled", "blank row")
    for name, group in [(c, [c]) for c in changes] + [("all", changes)]:
        n = [sum(count[c, repeats, said] for c in group) for repeats, said in
             ((True, "repeat"), (True, "clean"), (False, "clean"), (False, "repeat"))]
        silent = sum(count[c, r, "no answer"] for c in group for r in (True, False))
        print(f"{name:<14}{n[0]:>12,}{n[1]:>12,}{'':>4}{n[2]:>12,}{n[3]:>14,}{'':>4}{silent:>6,}")
    wrong = [c for c in found if (c[1], c[2]) in ((True, "clean"), (False, "repeat"))]
    for c in wrong[:10]:
        print(f"\nWrong: {c[5]} in {c[3]}, {c[0]}{' (' + c[4] + ')' if c[4] else ''}\n{c[6]}")
    return 1 if wrong else 0


if __name__ == "__main__":
    sys.exit(main())
