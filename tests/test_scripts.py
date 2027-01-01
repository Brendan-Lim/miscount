"""A script that makes tables before its one query."""
from pathlib import Path

import pytest
from helpers import amount, database, run, table

from miscount.cli import main, show
from miscount.load import Problem
from miscount.run import check

SHOP = Path(__file__).parent.parent / "examples" / "shop"
JOIN = "SELECT o.* FROM orders o JOIN payments p ON p.order_id = o.order_id"


@pytest.fixture
def shop():
    return database({
        "orders": table("order_id total", (1, 100), (2, 50), (3, 70)),
        "payments": table("order_id amount", (1, 60), (1, 40), (2, 50)),
    })


def one(con, sql, dialect="duckdb"):
    [r] = run(con, sql, dialect).results
    return r


@pytest.mark.parametrize("sql, dialect", [
    (f"CREATE TEMP TABLE paid AS {JOIN}; SELECT SUM(total) FROM paid;", "duckdb"),
    (f"CREATE TABLE paid AS {JOIN}; SELECT SUM(total) FROM paid", "duckdb"),
    (f"CREATE TABLE paid AS ({JOIN}); SELECT SUM(total) FROM PAID", "duckdb"),
    (f"CREATE OR REPLACE TABLE paid AS {JOIN}; SELECT SUM(total) FROM paid", "duckdb"),
    (f"CREATE VIEW paid AS {JOIN}; SELECT SUM(total) FROM paid", "duckdb"),
    (f"DROP TABLE IF EXISTS paid; CREATE TABLE paid AS {JOIN}; SELECT SUM(total) FROM paid", "duckdb"),
    (f"CREATE TABLE paid AS {JOIN}; SELECT SUM(total) FROM paid; DROP TABLE paid; -- done", "duckdb"),
    (f"CREATE TABLE tmp.paid AS {JOIN}; SELECT SUM(total) FROM tmp.paid", "spark"),
    (f"DROP TABLE IF EXISTS tmp.paid; CREATE TABLE tmp.paid USING parquet AS {JOIN}; "
     "SELECT SUM(total) FROM `tmp`.`paid`", "spark"),
])
def test_same_answer_as_a_with_block(sql, dialect):
    report = check(sql, SHOP, dialect)
    assert show(report) == show(check(f"WITH paid AS ({JOIN}) SELECT SUM(total) FROM paid", SHOP))
    [r] = report.results
    assert (r.value, amount(r, "twice"), amount(r, "left_out")) == (10777, 1634, 748)
    assert r.findings[0].text.endswith("by the join to payments in paid")


def test_every_statement_is_translated(shop):
    r = one(shop, "CREATE TABLE a AS SELECT `total`, NVL(order_id, 0) AS id FROM orders; "
                  "SELECT SUM(NVL(`total`, 0)) FROM a", "spark")
    assert (r.status, r.value) == ("ok", 220)


def test_rows_are_followed_through_two_tables(shop):
    r = one(shop, f"CREATE TABLE paid AS {JOIN}; CREATE TABLE big AS SELECT * FROM paid WHERE total > 60; "
                  "SELECT SUM(total) FROM big")
    assert (r.value, r.once, amount(r, "twice")) == (200, 100, 100)


@pytest.mark.parametrize("sql", [
    f"CREATE TABLE paid AS WITH x AS ({JOIN}) SELECT * FROM x; SELECT SUM(total) FROM paid",
    f"CREATE TABLE paid AS {JOIN}; WITH x AS (SELECT * FROM paid) SELECT SUM(total) FROM x",
    f"CREATE TABLE paid AS {JOIN}; WITH paid AS (SELECT * FROM paid) SELECT SUM(total) FROM paid",
    f"CREATE TABLE tmp.paid AS WITH paid AS ({JOIN}) SELECT * FROM paid; SELECT SUM(total) FROM tmp.paid",
])
def test_with_blocks_inside_a_script(shop, sql):
    r = one(shop, sql)
    assert (r.status, r.value, r.once, amount(r, "twice")) == ("look", 250, 150, 100)


def test_a_table_with_the_name_of_a_file_reads_the_file_first():
    [r] = check("CREATE TABLE orders AS SELECT * FROM orders WHERE total > 50; SELECT SUM(total) FROM orders",
                SHOP).results
    assert (r.status, r.value) == ("ok", 8941)


@pytest.mark.parametrize("sql", [
    "CREATE TABLE mart.orders AS SELECT * FROM raw.orders WHERE total > 60; SELECT SUM(total) FROM mart.orders",
    "CREATE VIEW mart.orders AS SELECT * FROM raw.orders WHERE total > 60; SELECT SUM(total) FROM mart.orders",
    "CREATE TABLE a AS SELECT * FROM orders WHERE total > 60; CREATE TABLE orders AS SELECT 1 AS x; "
    "SELECT SUM(total) FROM a",
])
def test_each_name_means_what_it_meant_on_that_line(shop, sql):
    r = one(shop, sql)
    assert (r.status, r.value) == ("ok", 170)


@pytest.mark.parametrize("sql, message", [
    ("CREATE TABLE paid AS SELECT 1 AS x; CREATE TABLE paid AS SELECT 2 AS x; SELECT SUM(x) FROM paid",
     "creates paid twice"),
    ("CREATE TABLE paid AS SELECT 1 AS x; DROP TABLE paid; CREATE TABLE PAID AS SELECT 2 AS x; "
     "SELECT SUM(x) FROM paid", "creates paid twice"),
    ("SELECT 1; SELECT 2", "^Expected one query, found 2\\."),
    ("CREATE TABLE a AS SELECT 1 AS x; CREATE TABLE b AS SELECT 1 AS x", "^Expected one query, found 0\\."),
    ("SELECT SUM(total) FROM orders; CREATE TABLE a AS SELECT 1 AS x", "after its query"),
    ("CREATE TABLE a AS SELECT 1 AS x", "only reads SELECT"),
    # a table that does not hold the rows its SELECT gives, or may not
    ("CREATE TABLE orders AS SELECT * FROM orders WITH NO DATA; SELECT SUM(total) FROM orders", "WITH NO DATA"),
    ("CREATE TABLE IF NOT EXISTS orders AS SELECT 1 AS total; SELECT SUM(total) FROM orders", "IF NOT EXISTS"),
    ("CREATE TABLE a (x INT); SELECT SUM(x) FROM a", "a SELECT"),
    ("CREATE TABLE a (y) AS SELECT 1 AS x; SELECT SUM(y) FROM a", "a SELECT"),
    ("CREATE TABLE a AS (SELECT * FROM orders ORDER BY total) LIMIT 1; SELECT SUM(total) FROM a", "after the brackets"),
    # a name that no longer means the same
    ("DROP TABLE orders; SELECT SUM(total) FROM orders", "orders after it was dropped"),
    ("DROP TABLE orders; CREATE TABLE orders AS SELECT * FROM orders; SELECT SUM(total) FROM orders",
     "orders after it was dropped"),
    ("CREATE VIEW v AS SELECT * FROM orders; CREATE TABLE orders AS SELECT 1 AS total; SELECT SUM(total) FROM v",
     "view v reads orders"),
    ("CREATE VIEW v AS SELECT * FROM orders; DROP TABLE orders; SELECT SUM(total) FROM v", "view v reads orders"),
    ("CREATE VIEW orders AS SELECT * FROM orders; SELECT SUM(total) FROM orders", "view orders reads orders"),
    ("CREATE TABLE tmp.orders AS SELECT 1 AS total; SELECT SUM(total) FROM orders", "both tmp.orders and orders"),
    ("CREATE TABLE tmp.a AS SELECT 1 AS x; WITH a AS (SELECT 2 AS x) SELECT SUM(t.x) FROM tmp.a t, a",
     "both tmp.a and"),
    ("CREATE SCHEMA tmp; SELECT SUM(total) FROM orders", "CREATE SCHEMA"),
    ("DROP SCHEMA tmp; SELECT SUM(total) FROM orders", "DROP SCHEMA"),
    ("CREATE MACRO f(x) AS x + 1; SELECT SUM(f(total)) FROM orders", "CREATE"),
])
def test_it_stops_when_it_is_not_sure(shop, sql, message):
    with pytest.raises(Problem, match=message):
        run(shop, sql)


def test_rows_deleted_on_commit():
    with pytest.raises(Problem, match="ON COMMIT DELETE ROWS"):
        check("CREATE TEMP TABLE a ON COMMIT DELETE ROWS AS SELECT * FROM orders; SELECT SUM(total) FROM a",
              SHOP, "postgres")


@pytest.mark.parametrize("statement", [
    "INSERT INTO orders SELECT * FROM orders", "UPDATE orders SET total = 0", "DELETE FROM orders",
    "COPY orders TO '{out}'", "SET threads = 4", "ALTER TABLE orders DROP COLUMN total",
])
@pytest.mark.parametrize("script", [
    "{x}; SELECT SUM(total) FROM orders", "SELECT SUM(total) FROM orders; {x}",
    "CREATE TABLE a AS SELECT * FROM orders; {x}; SELECT SUM(total) FROM a",
])
def test_nothing_but_select_is_run(tmp_path, capsys, statement, script):
    out = tmp_path / "out.csv"
    q = tmp_path / "q.sql"
    q.write_text(script.format(x=statement.format(out=out)))
    assert main([str(q), "--data", str(SHOP)]) == 2
    assert statement.split()[0] in capsys.readouterr().err
    assert not out.exists()


def test_creating_a_table_twice_exits_with_2(tmp_path, capsys):
    q = tmp_path / "q.sql"
    q.write_text(f"CREATE TABLE paid AS {JOIN}; CREATE TABLE paid AS {JOIN}; SELECT SUM(total) FROM paid")
    assert main([str(q), "--data", str(SHOP)]) == 2
    assert "creates paid twice" in capsys.readouterr().err


def test_the_loaded_tables_stay_as_they_were(shop):
    before = shop.execute("FROM orders").fetchall()
    run(shop, "DROP TABLE IF EXISTS orders; CREATE TABLE orders AS SELECT 1 AS total; SELECT SUM(total) FROM orders")
    assert shop.execute("FROM orders").fetchall() == before
