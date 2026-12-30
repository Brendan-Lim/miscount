"""A query or a data file from a stranger must not be able to do anything but give a wrong-looking total."""
import os
import signal
import subprocess
import sys
import time
from decimal import Decimal
from pathlib import Path

import duckdb
import pytest

from miscount.check import num
from miscount.cli import main
from miscount.load import connect, load_folder, lock
from miscount.run import check

EVIL = "\x1b]52;c;cHduZWQ=\x07\x1b[2J\x1b[31mFAKE\x9b1m\u202eEKAF\x08"
FOREVER = "WITH RECURSIVE r AS (SELECT 1 AS n UNION ALL SELECT n + 1 FROM r) SELECT SUM(n) FROM r"


def folder(path, **files):
    for name, text in ({"t": "id,v\n1,2\n2,3\n", "u": "id\n1\n1\n"} | files).items():
        (path / f"{name}.csv").write_text(text, encoding="utf-8")
    return path


def run(path, sql, *more):
    (path / "q.sql").write_text(sql, encoding="utf-8")
    return main([str(path / "q.sql"), "--data", str(path), *more])


# -- the lock ---------------------------------------------------------------

def test_no_database_function_can_read_a_file(tmp_path):
    """Every function DuckDB has, called with the path of a file outside the folder."""
    secret = tmp_path / "secret.csv"
    secret.write_text("password\nhunter2\n")

    def readers(con):
        found = set()
        for name, kind in con.execute(
                "SELECT DISTINCT function_name, function_type FROM duckdb_functions() "
                "WHERE function_type IN ('table', 'scalar', 'macro', 'table_macro') "
                "AND regexp_full_match(function_name, '[a-z_0-9]+') "
                "AND function_name NOT LIKE 'sleep%' AND function_name NOT LIKE '%profiling%'").fetchall():
            for args in (f"'{secret}'", f"['{secret}']", f"'SELECT * FROM read_text(''{secret}'')'"):
                call = f"{name}({args})"
                try:
                    rows = con.execute(f"SELECT r::TEXT FROM {call} AS r" if "table" in kind else
                                       f"SELECT ({call})::TEXT").fetchmany(9)
                except Exception:  # most functions do not take a path at all
                    continue
                if "hunter2" in str(rows):
                    found.add(name)
        return found

    con = connect()
    assert {"read_csv", "read_text", "read_blob", "query_table"} <= readers(con)  # the test can see a leak
    lock(con)
    assert readers(con) == set()


@pytest.mark.parametrize("sql", [
    "SET enable_external_access = true", "RESET enable_external_access", "SET lock_configuration = false",
    "SET allowed_directories = ['/']", "SET temp_directory = '/'", "INSTALL httpfs", "LOAD httpfs",
    "ATTACH 'x.db'", "COPY (SELECT 1) TO 'x.csv'", "EXPORT DATABASE 'x'", "CREATE SECRET s (TYPE s3)"])
def test_the_lock_cannot_be_opened(sql, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    con = connect()
    lock(con)
    with pytest.raises(duckdb.Error):
        con.execute(sql)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("sql", [
    "COPY t TO 'x.csv'", "SELECT SUM(v) FROM t; COPY t TO 'x.csv'", "ATTACH 'x.db'", "INSTALL httpfs",
    "PRAGMA version", "INSERT INTO t VALUES (1, 1) RETURNING v", "DROP TABLE t", "CREATE TABLE x AS SELECT 1"])
def test_only_a_select_is_run(sql, tmp_path, capsys):
    assert run(folder(tmp_path), sql) == 2
    assert capsys.readouterr().out == ""


def test_saved_passwords_are_not_loaded():
    con = connect()
    assert con.execute("SELECT current_setting('allow_persistent_secrets')").fetchone() == (False,)


# -- file names -------------------------------------------------------------

@pytest.mark.skipif(sys.platform == "win32", reason="Windows does not allow these names")
@pytest.mark.parametrize("name", ["t[1]", "*", "t?", "[!a]1", "t[[1]"])
@pytest.mark.parametrize("parent", ["plain", "a[1]*"])
def test_a_file_name_is_not_a_pattern(name, parent, tmp_path):
    """DuckDB reads t[1].csv as "t1.csv", and *.csv as every file."""
    for other in ("a1", "a1x"):
        (tmp_path / other).mkdir()
        folder(tmp_path / other, **{name: "v\n1000\n"})
    inside = tmp_path / parent
    inside.mkdir()
    folder(inside, **{name: "v\n7\n", "t1": "v\n1000\n", "t[": "v\n1000\n"})
    con = connect()
    load_folder(con, inside)
    assert con.execute(f'SELECT v FROM "{name}"').fetchall() == [(7,)]


def test_a_folder_name_adds_no_column(tmp_path):
    """DuckDB turns a folder called year=2020 into a column, which a USING or NATURAL join would then use."""
    inside = tmp_path / "year=2020"
    inside.mkdir()
    duckdb.sql("SELECT 7 AS v").write_parquet(str(inside / "p.parquet"))
    con = connect()
    load_folder(con, folder(inside))
    assert [c[0] for c in con.execute("SELECT * FROM t").description] == ["id", "v"]
    assert [c[0] for c in con.execute("SELECT * FROM p").description] == ["v"]


@pytest.mark.skipif(sys.platform == "win32", reason="Windows does not allow these names")
def test_names_cannot_add_sql(tmp_path, capsys):
    bad = 'x"; DROP TABLE t; --'
    folder(tmp_path, **{bad: "v\n1\n"}, w='id,v,"x""; DROP TABLE t; --"\n1,2,3\n2,3,4\n')
    column = bad.replace('"', '""')
    assert run(tmp_path, f'SELECT SUM(w."{column}"), SUM(t.v) FROM w JOIN u USING (id) JOIN t USING (id)') == 1
    assert "= 6" in capsys.readouterr().out


def test_a_file_named_like_our_tables(tmp_path, capsys):
    assert run(folder(tmp_path, mymiscount="v\n1\n"), "SELECT SUM(v) FROM mymiscount") == 0
    assert run(folder(tmp_path, __miscount_1="v\n1\n"), "SELECT SUM(v) FROM t") == 2
    assert "Rename __miscount_1" in capsys.readouterr().err


# -- the terminal -----------------------------------------------------------

@pytest.mark.parametrize("sql", [
    f"SELECT COUNT(CASE WHEN id::TEXT <> '{EVIL}' THEN 1 END) FROM t JOIN u USING (id)",
    f"SELECT SUM(\"{EVIL}\") FROM w JOIN u USING (id)",
    f"SELECT SUM(q.v) FROM t AS q JOIN u AS \"{EVIL}\" ON q.id = \"{EVIL}\".id",
    f"WITH \"{EVIL}\" AS (SELECT SUM(v) AS s FROM t JOIN u USING (id)) SELECT s FROM \"{EVIL}\"",
    "SELECT g, SUM(v) FROM w JOIN u USING (id) GROUP BY g",
    f"SELECT 1 FROM \"{EVIL}\"",
    f"SELECT FROM WHERE \"{EVIL}\"",
    f"SELECT SUM(v) FROM t WHERE v = '{EVIL}'",
    f"SELECT SUM(v) AS \"{EVIL}\" FROM t JOIN u USING (id)",
    f"SELECT STDDEV(v + LENGTH('{EVIL}')) FROM t JOIN u USING (id)"])
def test_nothing_can_control_the_terminal(sql, tmp_path, capsys):
    """Codes in a query or a file could hide lines, change the title or write to the clipboard."""
    run(folder(tmp_path, w=f'id,g,v,"{EVIL}"\n1,"{EVIL}",2,3\n2,ok,3,4\n'), sql)
    printed = "".join(capsys.readouterr())
    assert printed and "Could not read w.csv" not in printed
    assert [c for c in printed if c != "\n" and (ord(c) < 32 or 127 <= ord(c) < 160 or c == "\u202e")] == []


def test_a_query_cannot_print_a_result_of_its_own(tmp_path, capsys):
    fake = "x\n\n\u2713  SUM(v) = 2\n"
    run(folder(tmp_path, w=f'id,g,v\n1,"{fake}",2\n'),
        f"SELECT g, SUM(v), COUNT(CASE WHEN g <> '{fake}' THEN 1 END) FROM w JOIN u USING (id) GROUP BY g")
    assert not any(line.startswith("\u2713  SUM") for line in capsys.readouterr().out.splitlines())


# -- too much work ----------------------------------------------------------

@pytest.mark.parametrize("sql", [
    "SELECT SUM(v) FROM t WHERE " + " AND ".join(["v > 0"] * 5000),
    "SELECT " + "(" * 5000 + "1" + ")" * 5000,
    "SELECT * FROM " + "(SELECT * FROM " * 400 + "t" + ")" * 400,
    "SELECT SUM(" + " + ".join(["v"] * 5000) + ") FROM t"])
def test_a_huge_query_gets_an_answer(sql, tmp_path, capsys):
    assert run(folder(tmp_path), sql) in (0, 2)
    out, err = capsys.readouterr()
    assert out or "nested too deeply" in err or "Could not read the SQL" in err


def test_a_query_that_never_ends_is_stopped(tmp_path, capsys):
    start = time.time()
    assert run(folder(tmp_path), FOREVER, "--timeout", "1") == 2
    assert time.time() - start < 10
    assert "Stopped after 1 second" in capsys.readouterr().err


@pytest.mark.parametrize("value", ["nan", "0", "-1", "soon"])
def test_a_time_limit_is_a_real_number(value, tmp_path):
    with pytest.raises(SystemExit):
        run(folder(tmp_path), "SELECT SUM(v) FROM t", "--timeout", value)


@pytest.mark.skipif(sys.platform == "win32", reason="Windows sends Ctrl-C to the whole group")
def test_ctrl_c_stops_it_and_leaves_nothing_behind(tmp_path):
    folder(tmp_path)
    (tmp_path / "q.sql").write_text(FOREVER)
    temp = tmp_path / "temp"
    temp.mkdir()
    code = ("import signal, sys; from miscount.cli import main; "
            "signal.signal(signal.SIGINT, signal.default_int_handler); "  # off when the tests run in the background
            "sys.exit(main())")
    p = subprocess.Popen([sys.executable, "-c", code, str(tmp_path / "q.sql")], encoding="utf-8", stderr=subprocess.PIPE,
                         env={**os.environ, "TMPDIR": str(temp), "PYTHONPATH": str(Path("src").resolve())})
    try:
        time.sleep(3)
        assert len(list(temp.iterdir())) == 1
        p.send_signal(signal.SIGINT)
        err = p.communicate(timeout=10)[1]
    finally:
        p.kill()
    assert (p.returncode, err) == (130, "Stopped.\n")
    assert not list(temp.iterdir())


# -- the same answer on every computer --------------------------------------

def test_the_answer_does_not_depend_on_the_time_zone(tmp_path):
    folder(tmp_path, w="id,at,v\n1,2024-01-01 23:30:00+00,2\n1,2024-01-02 03:00:00+00,3\n")
    (tmp_path / "q.sql").write_text("SELECT at::DATE, SUM(v), MAX(at) FROM w JOIN u USING (id) GROUP BY 1")
    code = "import sys; from miscount.cli import main; sys.exit(main())"
    out = {subprocess.run([sys.executable, "-c", code, str(tmp_path / "q.sql")], capture_output=True, encoding="utf-8",
                          env={**os.environ, "TZ": zone, "PYTHONPATH": str(Path("src").resolve())}).stdout
           for zone in ("Asia/Singapore", "America/New_York", "UTC")}
    assert len(out) == 1
    assert "2024-01-01: 2" in out.pop()


def test_the_answer_does_not_depend_on_the_number_of_cores(tmp_path):
    """DuckDB adds with several threads, so the last digits of a large total can differ from run to run."""
    duckdb.sql("SELECT (hash(range) % 100000000) / 100.0::DOUBLE AS v FROM range(1000000)").write_parquet(
        str(tmp_path / "t.parquet"))
    values = {check("SELECT SUM(v) FROM t", tmp_path).results[0].value for _ in range(5)}
    assert len(values) == 1


def test_large_exact_numbers_are_not_rounded():
    assert num(9007199254740993) == "9,007,199,254,740,993"
    assert num(Decimal("90071992547409.93")) == "90,071,992,547,409.93"
    assert (num(2.0), num(Decimal("2.00")), num(2.5), num(-0.004)) == ("2", "2", "2.50", "0")
