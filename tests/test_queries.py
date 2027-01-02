"""One small shop, small enough to check every number by hand."""
import math
from pathlib import Path

import pytest
import sqlglot
from helpers import amount, database, kinds, run, table

from miscount.check import num
from miscount.load import Problem, connect
from miscount.run import check_loaded
from miscount.trace import Tracer, totals

SHOP = {
    # order 1 was paid in two parts, order 3 was never paid, order 4 has no customer
    "orders": table("order_id customer_id day status total",
                    (1, 10, "2026-11-01", "paid", 100), (2, 11, "2026-11-20", "paid", 50),
                    (3, 10, "2026-12-02", "cancelled", 70), (4, None, "2026-12-03", "paid", 50)),
    "items": table("order_id product price qty", (1, "tea", 40, 1), (1, "mug", 20, 3), (2, "tea", 50, 1),
                   (3, "mug", 70, 1), (4, "tin", 25, 2)),
    "payments": table("payment_id order_id amount method", (1, 1, 60, "card"), (2, 1, 40, "card"),
                      (3, 2, 50, "cash"), (4, 4, 50, "card")),
    "refunds": table("order_id amount", (1, 10), (1, 5)),
    "customers": table("customer_id region", (10, "SG"), (11, "MY")),
    "rates": table("region rate", ("SG", 2), ("MY", 3)),
}


@pytest.fixture
def shop():
    return database(SHOP)


def one(con, sql, dialect="duckdb"):
    [r] = run(con, sql, dialect).results
    return r


def test_join_counts_a_row_twice_and_drops_another(shop):
    r = one(shop, "SELECT SUM(o.total) FROM orders o JOIN payments p ON p.order_id = o.order_id")
    assert (r.value, r.once, amount(r, "twice"), amount(r, "left_out")) == (300, 200, 100, 70)
    assert r.findings[0].text == "1 row from orders is repeated by the join to payments"


def test_same_join_is_fine_when_the_many_side_is_summed(shop):
    r = one(shop, "SELECT SUM(i.price * i.qty) FROM orders o JOIN items i ON i.order_id = o.order_id")
    assert (r.status, r.value) == ("ok", 270)


def test_a_price_list_may_repeat(shop):
    r = one(shop, """SELECT SUM(o.total * r.rate) FROM orders o JOIN customers c ON c.customer_id = o.customer_id
                     JOIN rates r ON r.region = c.region""")
    assert "twice" not in kinds(r) and r.value == 490


def test_two_equal_values_are_not_the_same_row(shop):
    r = one(shop, "SELECT SUM(total) FROM orders")  # orders 2 and 4 are both 50
    assert (r.status, r.value) == ("ok", 270)


def test_distinct_is_not_a_fix(shop):
    r = one(shop, "SELECT SUM(DISTINCT o.total) FROM orders o LEFT JOIN payments p ON p.order_id = o.order_id")
    assert (r.value, r.once, kinds(r), amount(r, "merged")) == (220, 270, {"merged"}, 50)


@pytest.mark.parametrize("sql", [
    "WITH j AS (SELECT o.* FROM orders o JOIN payments p USING (order_id)) SELECT SUM(total) FROM j",
    "WITH orders AS (SELECT * FROM orders), j AS (SELECT orders.total t FROM orders JOIN payments USING (order_id)) SELECT SUM(t) FROM j",
    "SELECT SUM(x.total) FROM (SELECT o.total FROM orders o JOIN payments p ON p.order_id = o.order_id) x",
    "SELECT SUM(total) FROM (SELECT * FROM (SELECT total, order_id FROM orders) a JOIN payments USING (order_id))",
    "SELECT SUM(o.total) FROM orders o, payments p WHERE p.order_id = o.order_id",
    "SELECT SUM(o.total) FROM payments p JOIN orders o ON p.order_id = o.order_id",
    "SELECT SUM(o.total) FROM sales.orders o JOIN sales.payments p ON p.order_id = o.order_id",
])
def test_found_however_the_query_is_written(shop, sql):
    assert amount(one(shop, sql), "twice") == 100


def test_grouping_first_is_the_right_fix(shop):
    for r in run(shop, """SELECT SUM(o.total), SUM(p.paid) FROM orders o LEFT JOIN
                          (SELECT order_id, SUM(amount) AS paid FROM payments GROUP BY order_id) p
                          ON p.order_id = o.order_id""").results:
        assert r.status == "ok"


def test_group_key_keeps_its_rows(shop):
    # total is a GROUP BY column, so each order is one row again
    fixed = "WITH g AS (SELECT o.order_id, o.total, SUM(p.amount) a FROM orders o LEFT JOIN payments p " \
            "ON p.order_id = o.order_id GROUP BY o.order_id, o.total) SELECT SUM(total) FROM g"
    assert run(shop, fixed).results[-1].status == "ok"
    wrong = fixed.replace("o.order_id, o.total, SUM", "o.order_id, o.total, p.payment_id, SUM") \
                 .replace("BY o.order_id, o.total", "BY o.order_id, o.total, p.payment_id")
    assert amount(run(shop, wrong).results[-1], "twice") == 100


def test_select_distinct(shop):
    fixed = "SELECT SUM(total) FROM (SELECT DISTINCT o.order_id, o.total FROM orders o JOIN items i USING (order_id))"
    assert one(shop, fixed).status == "ok"
    merged = "SELECT SUM(total) FROM (SELECT DISTINCT total FROM orders)"  # loses one of the two 50s
    assert one(shop, merged).status == "unknown"


def test_groups(shop):
    r = one(shop, """SELECT date_trunc('month', CAST(o.day AS DATE)) m, SUM(o.total) FROM orders o
                     JOIN payments p USING (order_id) GROUP BY 1""")
    assert amount(r, "twice") == 100
    assert any("2026-11-01: 100" in f.text for f in r.findings)
    r = one(shop, "SELECT i.product, SUM(o.total) FROM orders o JOIN items i USING (order_id) GROUP BY i.product")
    assert (kinds(r), amount(r, "overlap")) == ({"overlap"}, 100)


def test_having_only_looks_at_shown_groups(shop):
    sql = "SELECT o.order_id, SUM(o.total) FROM orders o JOIN payments p USING (order_id) GROUP BY 1 HAVING SUM(o.total) {} 150"
    assert amount(run(shop, sql.format(">")).results[0], "twice") == 100
    assert "twice" not in kinds(run(shop, sql.format("<")).results[0])


def test_each_part_of_a_difference(shop):
    r = one(shop, "SELECT SUM(o.total - COALESCE(r.amount, 0)) FROM orders o LEFT JOIN refunds r USING (order_id)")
    assert (r.value, r.once, amount(r, "twice")) == (355, 255, 100)
    r = one(shop, "SELECT SUM(o.total - r.amount) FROM orders o LEFT JOIN refunds r USING (order_id)")
    assert amount(r, "blank") == 170  # orders without a refund vanish: 100 - NULL is NULL


def test_one_good_part_does_not_excuse_the_other(shop):
    # i.price appears once per item, but o.total is repeated for each item
    r = one(shop, "SELECT SUM(v) FROM (SELECT i.price - o.total v FROM orders o JOIN items i USING (order_id))")
    assert r.status == "unknown"


def test_average(shop):
    r = one(shop, "SELECT AVG(o.total) FROM orders o LEFT JOIN payments p USING (order_id)")
    assert (r.value, r.once) == (74, 67.5)


def test_counts(shop):
    r = one(shop, "SELECT COUNT(o.order_id) FROM orders o LEFT JOIN payments p USING (order_id)")
    assert (r.value, r.once) == (5, 4)
    for sql in ("COUNT(*)", "SUM(CASE WHEN o.status = 'paid' OR 1 = 1 THEN 1 ELSE 0 END)", "COUNT_IF(o.total > 0)"):
        r = one(shop, f"SELECT {sql} FROM orders o JOIN payments p USING (order_id)")
        assert (r.status, r.value) == ("info", 4)
        assert "4 rows from payments, not 3 from orders" in r.findings[0].text
    assert one(shop, "SELECT COUNT(DISTINCT o.order_id) FROM orders o LEFT JOIN payments p USING (order_id)").status == "ok"


def test_filters_are_on_purpose(shop):
    r = one(shop, "SELECT SUM(total) FROM orders WHERE status <> 'cancelled'")
    assert r.status == "ok"
    r = one(shop, "SELECT SUM(o.total) FROM orders o JOIN payments p USING (order_id) WHERE o.status <> 'cancelled'")
    assert "left_out" not in kinds(r)  # the unpaid order was cancelled anyway
    r = one(shop, "SELECT SUM(total) FROM orders WHERE order_id NOT IN (SELECT customer_id FROM orders WHERE customer_id IS NULL)")
    assert kinds(r) == {"empty"}


def test_which_side_had_no_match(shop):
    shop.execute("INSERT INTO payments VALUES (9, 99, 5, 'card')")
    r = one(shop, "SELECT SUM(p.amount) FROM orders o LEFT JOIN payments p USING (order_id)")
    assert r.findings[0].text == "1 row from payments has no match in orders"


def test_union(shop):
    r = one(shop, "SELECT SUM(v) FROM (SELECT total v FROM orders UNION ALL SELECT -amount FROM refunds)")
    assert (r.status, r.value) == ("ok", 255)
    r = one(shop, "SELECT SUM(v) FROM (SELECT o.total v FROM orders o JOIN payments p USING (order_id) UNION ALL SELECT 1)")
    assert r.status == "unknown"


def test_built_on_a_wrong_total(shop):
    inner, outer = run(shop, "SELECT SUM(t) FROM (SELECT o.status, SUM(o.total) t FROM orders o "
                             "JOIN payments p USING (order_id) GROUP BY 1) x").results
    assert (inner.status, outer.status) == ("look", "info")


def test_spark_and_hive(shop):
    sql = "SELECT date_format(o.day, 'yyyy-MM') m, SUM(o.total) FROM orders o JOIN payments p ON o.order_id = p.order_id GROUP BY date_format(o.day, 'yyyy-MM')"
    assert amount(one(shop, sql, "spark"), "twice") == 100
    r = one(shop, "SELECT SUM(o.total) FROM orders o LATERAL VIEW explode(array(1, 2)) t AS n", "hive")
    assert amount(r, "twice") == 270
    r = one(shop, "SELECT SUM(o.total) FROM orders o LEFT SEMI JOIN payments p ON o.order_id = p.order_id", "spark")
    assert (r.status, r.value) == ("ok", 200)


@pytest.mark.parametrize("sql", [
    "SELECT status, SUM(total) FROM orders GROUP BY CUBE (status)",
    "SELECT BIT_XOR(total) FROM orders",
    "SELECT SUM(i.price * p.amount) FROM orders o JOIN items i USING (order_id) JOIN payments p USING (order_id)",
    "SELECT SUM(s) FROM (SELECT SUM(total) OVER () s FROM orders)",
    "WITH RECURSIVE n AS (SELECT 1 AS i UNION ALL SELECT i + 1 FROM n WHERE i < 3) SELECT SUM(i) FROM n",
    "SELECT SUM(total + (SELECT max(amount) FROM payments)) FROM orders",
])
def test_says_so_when_unsure(shop, sql):
    r = run(shop, sql).results[-1]  # the outer total: the ones inside it are checked separately
    assert (r.status, bool(r.reason), r.findings) == ("unknown", True, [])


def test_window_functions_do_not_get_in_the_way(shop):
    sql = "WITH r AS (SELECT o.total, ROW_NUMBER() OVER (PARTITION BY o.order_id ORDER BY p.payment_id) n " \
          "FROM orders o LEFT JOIN payments p USING (order_id)) SELECT SUM(total) FROM r"
    assert amount(one(shop, sql), "twice") == 100
    assert one(shop, sql + " WHERE n = 1").status == "ok"


def test_exact_copies_in_a_file(shop):
    assert run(shop, "SELECT SUM(total) FROM orders").notes == []
    shop.execute("INSERT INTO orders SELECT * FROM orders WHERE order_id = 1")
    assert run(shop, "SELECT SUM(total) FROM orders").notes == [
        "orders has 1 row that is an exact copy of another row in the file."]


@pytest.mark.parametrize("sql, words", [
    ("SELECT SUM(total) FROM ordrs", "ordrs"),
    ("SELECT SUM(totl) FROM orders", "totl"),
    ("DROP TABLE orders", "only reads SELECT"),
    ("SELECT 1; SELECT 2", "one query"),
    ("SELECT SUM(a.total) FROM x.orders a JOIN y.orders b USING (order_id)", "cannot tell their files apart"),
    ("SELECT SUM(( FROM", "Could not read"),
])
def test_clear_problems(shop, sql, words):
    with pytest.raises(Problem, match=words):
        run(shop, sql)


def visits(*rows):
    return database({"people": table("id town", (1, "A"), (2, "A"), (3, "B"), (4, "B")),
                     "visits": table("person_id n", *rows)})


def test_an_average_with_zeros_for_no_match_is_right():
    """Found in BIRD: the people without visits are not one visits row that repeats."""
    con = visits((1, 6), (2, 2))
    r = one(con, "SELECT AVG(COALESCE(v.n, 0)) FROM people p LEFT JOIN visits v ON v.person_id = p.id")
    assert (r.status, r.value, r.once) == ("ok", 2, None)
    r = one(con, "SELECT p.town, AVG(COALESCE(v.n, 0)) FROM people p LEFT JOIN visits v ON v.person_id = p.id GROUP BY 1")
    assert r.status == "ok"


def test_an_average_with_zeros_still_finds_a_repeat():
    con = visits((1, 6), (2, 2))
    con.execute("CREATE TABLE calls AS SELECT * FROM (VALUES (1), (1)) t(person_id)")
    r = one(con, "SELECT AVG(COALESCE(v.n, 0)) FROM people p LEFT JOIN visits v ON v.person_id = p.id "
                 "LEFT JOIN calls c ON c.person_id = p.id")
    assert r.status == "look" and kinds(r) == {"twice"}
    assert (float(r.value), float(r.once)) == (2.8, 2)
    assert "1 row from visits is repeated by the join to calls" in r.findings[0].text


def test_an_average_whose_zeros_repeat_is_not_guessed():
    con = visits((1, 6), (2, 2))
    con.execute("CREATE TABLE calls AS SELECT * FROM (VALUES (3), (3)) t(person_id)")
    r = one(con, "SELECT AVG(COALESCE(v.n, 0)) FROM people p LEFT JOIN visits v ON v.person_id = p.id "
                 "LEFT JOIN calls c ON c.person_id = p.id")
    assert r.status == "unknown"


def test_a_repeat_that_does_not_move_the_average():
    con = visits((1, 6), (1, 6))
    con.execute("ALTER TABLE people ADD age INT DEFAULT 30")
    r = one(con, "SELECT AVG(p.age) FROM people p JOIN visits v ON v.person_id = p.id")
    assert "shifts" not in r.findings[0].text and "the average is the same" in r.findings[0].text


def test_max_does_not_hide_rows_that_a_join_left_out(shop):
    """It used to say that nothing was left out, without looking."""
    texts = lambda r: " ".join(f.text for f in r.findings)
    r = one(shop, "SELECT MAX(o.total) FROM orders o JOIN payments p ON p.order_id = o.order_id")
    assert r.status == "info" and "1 row from orders has no match in payments" in texts(r)
    r = one(shop, "WITH j AS (SELECT o.total FROM orders o JOIN payments p ON p.order_id = o.order_id) "
                  "SELECT MIN(total) FROM j")
    assert r.status == "info" and "1 row from orders has no match in payments (inside j)" in texts(r)
    r = one(shop, "SELECT o.status, MAX(o.total) FILTER (o.total > 0) FROM orders o "
                  "JOIN payments p ON p.order_id = o.order_id GROUP BY 1")
    assert r.status == "info"
    for sql in ("SELECT MAX(total) FROM orders",
                "SELECT MAX(o.total) FROM orders o LEFT JOIN payments p ON p.order_id = o.order_id",
                "SELECT MAX(p.amount) FROM orders o JOIN payments p ON p.order_id = o.order_id"):
        assert one(shop, sql).status == "ok"


def test_distinct_lists_do_not_hide_rows_a_join_left_out(shop):
    """COLLECT_SET and friends pick each value once, like MIN and MAX."""
    texts = lambda r: " ".join(f.text for f in r.findings)
    join = "FROM orders o JOIN payments p ON p.order_id = o.order_id"
    for sql, dialect in (
        (f"SELECT COLLECT_SET(o.customer_id) {join}", "spark"),
        (f"SELECT ARRAY_AGG(DISTINCT o.customer_id) {join}", "duckdb"),
        (f"SELECT ARRAY_AGG(DISTINCT o.customer_id ORDER BY o.customer_id) {join}", "duckdb"),
        (f"SELECT STRING_AGG(DISTINCT o.status, ', ') {join}", "duckdb"),
        (f"SELECT APPROX_COUNT_DISTINCT(o.customer_id) {join}", "duckdb"),
    ):
        r = one(shop, sql, dialect)
        assert r.status == "info", sql
        assert "Repeated rows cannot change this." in texts(r)
        assert "1 row from orders has no match in payments" in texts(r)
    assert one(shop, "SELECT ARRAY_AGG(DISTINCT customer_id) FROM orders").status == "ok"
    for sql, dialect in (
        (f"SELECT COLLECT_LIST(o.customer_id) {join}", "spark"),
        (f"SELECT ARRAY_AGG(o.customer_id) {join}", "duckdb"),
        (f"SELECT STRING_AGG(o.status, ', ') {join}", "duckdb"),
    ):
        assert one(shop, sql, dialect).status == "unknown", sql


def test_average_of_distinct_values(shop):
    """100, 50, 70 and 50: DISTINCT averages three values, not four rows."""
    r = one(shop, "SELECT AVG(DISTINCT total) FROM orders")
    assert (round(float(r.value), 2), float(r.once), kinds(r)) == (73.33, 67.5, {"merged"})
    r = one(shop, "SELECT AVG(DISTINCT total) FROM orders WHERE order_id <> 4")
    assert (r.status, round(float(r.value), 2), r.once) == ("ok", 73.33, None)
    r = one(shop, "SELECT status, AVG(DISTINCT total) FROM orders GROUP BY status")
    assert kinds(r) == {"merged"}  # the two paid orders of 50


def test_no_total_is_passed_over_in_silence(shop):
    """sqlglot does not know every function that adds rows up. DuckDB can list its own."""
    names = shop.execute("SELECT DISTINCT function_name, len(parameters) FROM duckdb_functions() "
                         "WHERE function_type = 'aggregate' AND function_name <> 'count_star'").fetchall()
    assert len(names) > 80
    for name, n in names:
        tree = Tracer(shop, {"orders": {"total": "BIGINT"}}).prepare(
            sqlglot.parse_one(f"SELECT {name}({', '.join(['total'] * n)}) FROM orders", read="duckdb"))
        assert totals(tree), name


@pytest.mark.parametrize("sql, total", [
    ("SELECT PRODUCT(o.total) FROM orders o JOIN payments p USING (order_id)", "PRODUCT(o.total)"),
    ("SELECT SUM(total), product(total) FILTER (total > 50) FROM orders", "PRODUCT(total) FILTER(WHERE total > 50)"),
    ("SELECT status, FSUM(total) FROM orders GROUP BY ALL", "FSUM(total)"),
    ("SELECT status, PRODUCT(total) OVER (PARTITION BY status) FROM orders", "PRODUCT(total) OVER (PARTITION BY status)"),
    ("SELECT status FROM orders GROUP BY 1 HAVING PRODUCT(total) > 5", "PRODUCT(total)"),
    ("SELECT * FROM (SELECT status, PRODUCT(total) AS x FROM orders GROUP BY 1)", "PRODUCT(total)"),
])
def test_a_total_it_does_not_know_gets_a_question_mark(shop, sql, total):
    [r] = [r for r in run(shop, sql).results if r.status == "unknown"]
    assert r.total.upper() == total.upper()
    assert "does not know PRODUCT yet" in r.reason or "does not know FSUM yet" in r.reason


def test_a_total_built_on_one_it_does_not_know(shop):
    def statuses(fn):
        sql = f"SELECT SUM(x) FROM (SELECT {fn}(o.total) AS x FROM orders o JOIN payments p USING (order_id))"
        return [r.status for r in run(shop, sql).results]
    assert statuses("PRODUCT") == statuses("BIT_XOR") == ["unknown", "info"]
    assert statuses("SUM") == ["look", "info"] and statuses("MAX") == ["info", "ok"]


def test_a_tick_is_not_given_above_a_question_mark(shop):
    sql = ("WITH a AS (SELECT order_id, BIT_XOR(amount) AS x FROM payments GROUP BY 1), b AS (SELECT * FROM a), "
           "c AS (SELECT order_id, SUM(amount) AS y FROM payments GROUP BY 1) ")
    r = run(shop, sql + "SELECT SUM(x) FROM b").results[-1]
    assert (r.status, r.findings[-1].text) == ("info", "This is built on a, which has a total Miscount can't check")
    r = run(shop, sql + "SELECT SUM(y) FROM c").results[-1]  # the total it cannot check is somewhere else
    assert (r.total, r.status) == ("SUM(y)", "ok")


def test_an_ordinary_function_is_not_a_total(shop):
    assert run(shop, "SELECT list_aggregate([total], 'sum'), my_total FROM (SELECT total, total AS my_total FROM orders)").results == []


@pytest.mark.parametrize("fn", ["STDDEV", "STDDEV_POP", "STDDEV_SAMP", "VARIANCE", "VAR_POP", "VAR_SAMP", "MEDIAN"])
def test_spread_and_median_on_example_shop(fn):
    shop_dir = Path(__file__).parent.parent / "examples" / "shop"
    con = connect()
    for name in ("orders", "payments"):
        con.execute(f"CREATE TABLE {name} AS SELECT * FROM read_csv('{shop_dir}/{name}.csv')")
    join = "FROM orders o JOIN payments p ON p.order_id = o.order_id"

    [r] = check_loaded(con, f"SELECT {fn}(o.total) {join}").results
    want = con.execute(f"SELECT {fn}(o.total) {join}").fetchone()[0]
    want_once = con.execute(f"SELECT {fn}(total) FROM orders WHERE order_id IN (SELECT order_id FROM payments)").fetchone()[0]
    assert r.status == "look"
    assert math.isclose(float(r.value), float(want), rel_tol=1e-9)
    assert math.isclose(float(r.once), float(want_once), rel_tol=1e-9)
    assert all(f.amount is None for f in r.findings)
    assert "which shifts the average" not in r.findings[0].text
    assert ("but the result is the same here" if fn == "MEDIAN" else "which shifts the result") in r.findings[0].text

    [ok] = check_loaded(con, f"SELECT {fn}(total) FROM orders").results
    want_ok = con.execute(f"SELECT {fn}(total) FROM orders").fetchone()[0]
    assert ok.status == "ok"
    assert math.isclose(float(ok.value), float(want_ok), rel_tol=1e-9)


def test_spread_median_and_avg_wording_and_edge_cases(shop):
    join = "FROM orders o JOIN payments p ON p.order_id = o.order_id"
    [avg_r] = run(shop, f"SELECT AVG(o.total) {join}").results
    assert "which shifts the average" in avg_r.findings[0].text

    [std_r] = run(shop, f"SELECT STDDEV(o.total) {join}").results
    assert (std_r.status, num(std_r.value), num(std_r.once)) == ("look", "28.87", "28.87")
    assert "but the result is the same here" in std_r.findings[0].text

    [grp_r] = run(shop, f"SELECT o.status, STDDEV(o.total) {join} GROUP BY 1").results
    assert "which can shift the result of a group" in grp_r.findings[0].text

    [dist_r] = run(shop, "SELECT STDDEV(DISTINCT total) FROM orders").results
    assert kinds(dist_r) == {"merged"}

    [win_r] = run(shop, "SELECT status, STDDEV(total) OVER () FROM orders").results
    assert win_r.status == "ok"

    con = database({
        "people": table("id age", (1, 20), (2, 40), (3, 60)),
        "visits": table("person_id n", (1, 2), (1, 2), (2, 4)),
    })
    [left_ok] = run(con, "SELECT STDDEV(COALESCE(v.n, 0)) FROM people p LEFT JOIN visits v ON v.person_id = p.id").results
    assert (left_ok.status, num(left_ok.value)) == ("ok", "1.63")
    [left_look] = run(con, "SELECT STDDEV(p.age) FROM people p LEFT JOIN visits v ON v.person_id = p.id").results
    assert (left_look.status, num(left_look.value), num(left_look.once)) == ("look", "19.15", "20")


@pytest.mark.parametrize("sql, dialect, status", [
    ("SELECT BOOL_AND(total > 0) FROM orders", "duckdb", "ok"),
    ("SELECT BOOL_OR(o.status = 'refunded') {join}", "duckdb", "info"),
    ("SELECT MAX_BY(o.customer_id, o.total) {join}", "duckdb", "info"),
    ("SELECT MIN_BY(o.customer_id, o.total) {join}", "spark", "info"),
    ("SELECT BIT_XOR(o.customer_id) {join}", "duckdb", "unknown"),
])
def test_picking_totals_on_example_shop(sql, dialect, status):
    shop_dir = Path(__file__).parent.parent / "examples" / "shop"
    con = connect()
    for name in ("orders", "payments"):
        con.execute(f"CREATE TABLE {name} AS SELECT * FROM read_csv('{shop_dir}/{name}.csv')")
    sql = sql.format(join="FROM orders o JOIN payments p ON p.order_id = o.order_id")

    [r] = check_loaded(con, sql, dialect).results
    assert r.status == status
    texts = [f.text for f in r.findings]
    if status == "unknown":
        assert "does not know" in r.reason
    else:
        assert "Repeated rows cannot change this." in texts
        assert ("10 rows from orders have no match in payments" in texts) == (status == "info")


def test_max_by_looks_at_the_column_it_orders_by(shop):
    """The value is from orders, but the unmatched payment could have had the biggest amount."""
    shop.execute("INSERT INTO payments VALUES (9, 99, 500, 'card')")
    sql = "SELECT MAX_BY(o.customer_id, p.amount) FROM orders o {} payments p USING (order_id)"
    r = one(shop, sql.format("JOIN"))
    assert r.status == "info"
    assert "1 row from payments has no match in orders" in [f.text for f in r.findings]
    assert one(shop, sql.format("RIGHT JOIN")).status == "ok"  # order 3 has no amount to be picked by


@pytest.mark.parametrize("sql, dialect", [
    ("SELECT MAX_BY(o.customer_id, o.total, 2) {join}", "duckdb"),  # a repeated row can take both places
    ("SELECT MIN_BY(o.customer_id, o.total, 2) {join}", "spark"),
    ("SELECT BIT_AND(o.total) {join}", "duckdb"),
    ("SELECT BIT_OR(o.total) {join}", "duckdb"),
])
def test_picking_totals_it_still_does_not_know(shop, sql, dialect):
    r = one(shop, sql.format(join="FROM orders o JOIN payments p USING (order_id)"), dialect)
    assert (r.status, r.findings) == ("unknown", [])


@pytest.mark.parametrize("group, dialect", [
    ("ROLLUP (o.status)", "duckdb"),
    ("o.status WITH ROLLUP", "spark"),
    ("ROLLUP (p.payment_id)", "duckdb"),
])
def test_rollup_joined_totals(shop, group, dialect):
    join = "FROM orders o JOIN payments p ON p.order_id = o.order_id"
    r = one(shop, f"SELECT SUM(o.total) {join} GROUP BY {group}", dialect)
    assert (r.status, r.value, r.once, amount(r, "twice")) == ("look", 300, 200, 100)


def test_rollup_with_fixed_prefix_has_overlapping_groups(shop):
    sql = "SELECT p.payment_id, o.status, SUM(o.total) FROM orders o JOIN payments p USING (order_id) GROUP BY p.payment_id, ROLLUP (o.status)"
    r = one(shop, sql)
    assert (r.status, r.value) == ("look", 300)
    assert "overlap" in kinds(r)
    assert "twice" not in kinds(r)


@pytest.mark.parametrize("fn, expected", [
    ("SUM(total)", 270), ("AVG(total)", 67.5), ("COUNT(*)", 4),
    ("COUNT(DISTINCT customer_id)", 2), ("MIN(total)", None),
])
def test_rollup_without_join(shop, fn, expected):
    r = one(shop, f"SELECT status, {fn} FROM orders GROUP BY ROLLUP (status)")
    assert r.status == "ok"
    assert r.value == expected


def test_rollup_nested_window_stays_unknown(shop):
    results = run(shop, "SELECT status, SUM(SUM(total)) OVER () FROM orders GROUP BY ROLLUP (status)").results
    [outer] = [r for r in results if " OVER " in r.total.upper()]
    assert outer.status == "unknown"
    assert outer.reason


@pytest.mark.parametrize("group", [
    "CUBE (status)", "GROUPING SETS ((status), ())",
    "ROLLUP (status) HAVING SUM(total) > 100",
])
def test_rollup_unsupported_grouping_stays_unknown(shop, group):
    r = one(shop, f"SELECT SUM(total) FROM orders GROUP BY {group}")
    assert r.status == "unknown"
    assert r.reason



def test_rollup_exact_example_shop():
    shop_dir = Path(__file__).parent.parent / "examples" / "shop"
    con = connect()
    for name in ("orders", "payments"):
        con.execute(f"CREATE TABLE {name} AS SELECT * FROM read_csv('{shop_dir}/{name}.csv')")
    join = "FROM orders o JOIN payments p ON p.order_id = o.order_id"
    for group, dialect in (("ROLLUP (o.status)", "duckdb"),
                           ("o.status WITH ROLLUP", "spark"),
                           ("ROLLUP (p.payment_id)", "duckdb")):
        [r] = check_loaded(con, f"SELECT SUM(o.total) {join} GROUP BY {group}", dialect).results
        assert (r.status, r.value, amount(r, "twice")) == ("look", 10777, 1634)
    [r] = check_loaded(con, f"SELECT p.payment_id, o.status, SUM(o.total) {join} GROUP BY p.payment_id, ROLLUP (o.status)").results
    assert r.status == "look" and "overlap" in kinds(r) and "twice" not in kinds(r)
    [r] = check_loaded(con, "SELECT status, SUM(total) FROM orders GROUP BY ROLLUP (status)").results
    assert (r.status, r.value) == ("ok", 9891)


@pytest.mark.parametrize("fn", ["AVG(o.total)", "COUNT(*)", "COUNT(DISTINCT o.order_id)", "MIN(o.total)"])
def test_rollup_joined_non_sum_matches_grand_total(shop, fn):
    join = "FROM orders o JOIN payments p ON p.order_id = o.order_id"
    ordinary = one(shop, f"SELECT {fn} {join}")
    rolled = one(shop, f"SELECT o.status, {fn} {join} GROUP BY ROLLUP (o.status)")
    assert (rolled.status, rolled.value, kinds(rolled)) == (ordinary.status, ordinary.value, kinds(ordinary))


def test_rollup_left_join_and_null_group_key(shop):
    r = one(shop, "SELECT o.customer_id, SUM(o.total) FROM orders o LEFT JOIN payments p USING (order_id) GROUP BY ROLLUP (o.customer_id)")
    assert (r.status, r.value, r.once, amount(r, "twice")) == ("look", 370, 270, 100)


def test_rollup_multiple_levels_do_not_add_subtotals(shop):
    r = one(shop, "SELECT status, customer_id, SUM(total) FROM orders GROUP BY ROLLUP (status, customer_id)")
    assert (r.status, r.value) == ("ok", 270)


def test_rollup_outer_sum_does_not_claim_subtotals_are_independent(shop):
    results = run(shop, "SELECT SUM(s) FROM (SELECT status, SUM(total) s FROM orders GROUP BY ROLLUP (status)) q").results
    assert results[-1].status == "unknown"


def test_rollup_combination_stays_unknown(shop):
    r = one(shop, "SELECT SUM(total) FROM orders GROUP BY ROLLUP (status), ROLLUP (customer_id)")
    assert r.status == "unknown"
