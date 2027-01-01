"""Things that real queries and real files do, found by running Miscount on 4,000 of them."""
import gzip

import pytest
from helpers import amount, database, kinds, run, table
from test_queries import one, shop  # noqa: F401

from miscount.cli import main, show
from miscount.run import check

JOIN = "FROM orders o JOIN payments p USING (order_id)"


def files(folder, **contents):
    for name, text in contents.items():
        (folder / f"{name}.csv").write_bytes(text if isinstance(text, bytes) else text.encode())
    return folder


ORDERS = "order_id,total\n1,10\n2,20\n"
PAYMENTS = "order_id,amount\n1,4\n1,6\n"
QUERY = "SELECT SUM(o.total) FROM orders o JOIN payments p ON p.order_id = o.order_id"


# -- the same question, written in different ways -------------------------------------

@pytest.mark.parametrize("sql", [
    f"SELECT SUM(o.total) {JOIN}",
    f"SELECT sum(O.TOTAL) {JOIN.upper()}",
    "SELECT SUM(o.total) FROM payments p JOIN orders o USING (order_id)",
    f"WITH j AS (SELECT o.total AS v {JOIN}) SELECT SUM(v) FROM j",
    f"WITH a AS (SELECT o.* {JOIN}), b AS (SELECT * FROM a) SELECT SUM(b.total) FROM b",
    f"SELECT (SELECT SUM(o.total) {JOIN})",
    "WITH orders AS (SELECT * FROM orders) SELECT SUM(o.total) FROM orders o JOIN payments p USING (order_id)",
])
def test_same_answer_however_it_is_written(shop, sql):  # noqa: F811
    r = one(shop, sql)
    assert (r.value, r.once, amount(r, "twice"), amount(r, "left_out")) == (300, 200, 100, 70)


def test_capital_letters():
    con = database({"Orders": table("Order_ID Total", (1, 10), (2, 20)), "payments": table("ORDER_ID amount", (1, 4), (1, 6))})
    r = one(con, "SELECT SUM(o.Total) FROM Orders o JOIN Payments p ON p.order_id = o.Order_ID")
    assert (r.value, r.once, amount(r, "twice"), amount(r, "left_out")) == (20, 10, 10, 20)


# -- rows that were never wanted ------------------------------------------------------

def test_a_filter_can_explain_a_missing_row(shop):  # noqa: F811
    # Order 3 has no payment. It could not have been paid by card, so nobody expects it here.
    r = one(shop, f"SELECT SUM(o.total) {JOIN} WHERE p.method = 'cash'")
    assert (r.status, r.value) == ("ok", 50)
    # "Not cash" does not explain why an order has no payment at all.
    r = one(shop, f"SELECT SUM(o.total) {JOIN} WHERE p.method <> 'cash'")
    assert amount(r, "left_out") == 70
    # "Has a payment" was asked for.
    assert one(shop, f"SELECT SUM(o.total) {JOIN} WHERE p.method IS NOT NULL").status == "look"  # order 1 is repeated
    assert "left_out" not in kinds(one(shop, f"SELECT SUM(o.total) {JOIN} WHERE p.method IS NOT NULL"))
    # Order 4 is paid but has no customer. The filter on orders does not explain that.
    r = one(shop, "SELECT SUM(i.price * i.qty) FROM items i JOIN orders o USING (order_id) "
                  "JOIN customers c USING (customer_id) WHERE o.status = 'paid'")
    assert amount(r, "left_out") == 50
    # The filter is on another table.
    r = one(shop, f"SELECT SUM(o.total) {JOIN} JOIN customers c USING (customer_id) WHERE c.region = 'SG'")
    assert amount(r, "left_out") == 70


def test_a_case_can_explain_a_missing_row(shop):  # noqa: F811
    r = one(shop, f"SELECT SUM(CASE WHEN p.method = 'cash' THEN o.total ELSE 0 END) {JOIN}")
    assert (r.status, r.value) == ("ok", 50)
    r = one(shop, f"SELECT SUM(CASE WHEN o.status = 'cancelled' THEN o.total ELSE 0 END) {JOIN}")
    assert amount(r, "left_out") == 70


def test_blank_rows_lost_inside_a_with_block(shop):  # noqa: F811
    shop.execute("UPDATE orders SET total = NULL WHERE order_id = 3")
    r = one(shop, f"WITH j AS (SELECT o.total AS v {JOIN}) SELECT SUM(v) FROM j")
    assert kinds(r) == {"twice"}


def test_a_filter_on_a_window_inside_a_with_block(shop):  # noqa: F811
    r = one(shop, f"""WITH x AS (SELECT o.total, ROW_NUMBER() OVER (PARTITION BY o.order_id ORDER BY p.payment_id) AS n {JOIN})
                      SELECT SUM(total) FILTER (WHERE n = 1) FROM x""")
    assert (r.value, kinds(r)) == (200, {"left_out"})


def test_two_subqueries_with_the_same_names(shop):  # noqa: F811
    joined, alone = run(shop, f"SELECT (SELECT SUM(o.total) {JOIN}), (SELECT SUM(o.total) FROM orders o)").results
    assert (joined.status, alone.status) == ("look", "ok")


def test_a_filter_is_mentioned_once(shop):  # noqa: F811
    r = one(shop, "SELECT SUM(total - customer_id) FROM orders WHERE status = 'paid'")
    assert [f.text for f in r.findings if "filters" in f.text] == ["Your filters leave out 1 row from orders"]


# -- counts and shares ----------------------------------------------------------------

@pytest.mark.parametrize("total, value", [
    ("SUM(o.status = 'paid')", 4), ("COUNT(CASE WHEN o.status = 'paid' THEN 1 END)", 4),
    ("AVG(CASE WHEN o.status = p.method THEN 1 ELSE 0 END)", 0),
])
def test_conditions_are_counted(shop, total, value):  # noqa: F811
    r = one(shop, f"SELECT {total} {JOIN}")
    assert (r.status, r.value) == ("info", value)
    assert ("averages over" if "AVG" in total else "counts") + " 4 rows from payments, not 3" in r.findings[-1].text


def test_a_share_is_about_its_own_rows(shop):  # noqa: F811
    # 3 of 4 orders are paid. After the join, order 1 is there twice and the unpaid order is gone.
    r = one(shop, f"SELECT AVG(CASE WHEN o.status = 'paid' THEN 1 ELSE 0 END) {JOIN}")
    assert (r.status, r.value, kinds(r)) == ("look", 1, {"twice", "left_out"})


def test_a_count_that_counts_every_row(shop):  # noqa: F811
    # COUNT counts the 0 as well, a common slip.
    r = one(shop, "SELECT COUNT(CASE WHEN o.status = 'paid' THEN o.order_id ELSE 0 END) "
                  "FROM items i LEFT JOIN orders o ON o.order_id = i.order_id AND o.order_id = 1")
    assert (r.status, r.value) == ("info", 5)


def test_counting_groups_from_a_with_block(shop):  # noqa: F811
    r = one(shop, "WITH c AS (SELECT customer_id FROM orders GROUP BY 1) SELECT COUNT(customer_id) FROM c")
    assert (r.status, r.value) == ("ok", 2)


def test_says_what_the_count_is_right_for(shop):  # noqa: F811
    text = show(run(shop, f"SELECT COUNT(o.order_id) {JOIN}"))
    assert "If you are counting orders rows, the right total is 3." in text
    assert "If you are counting payments rows, 4 is right." in text
    # Payments and items repeat each other: 4 is right for neither.
    r = one(shop, "SELECT COUNT(p.payment_id) FROM payments p JOIN items i USING (order_id)")
    assert r.repeated_for is None and r.once == 4


def test_time_differences(shop):  # noqa: F811
    r = one(shop, "SELECT AVG(TIMESTAMP '2026-12-31' - CAST(day AS TIMESTAMP)) FROM orders")
    assert (r.status, float(r.value)) == ("ok", 39.5)
    assert r.findings[0].text == "Time differences are shown in days"


def test_two_parts_of_one_row_give_one_message(shop):  # noqa: F811
    r = one(shop, "SELECT SUM(i.price + i.qty) FROM items i JOIN payments p USING (order_id)")
    assert [f.kind for f in r.findings] == ["twice", "left_out"]
    assert r.findings[0].text == "2 rows from items are repeated by the join to payments"


# -- files ----------------------------------------------------------------------------

@pytest.mark.parametrize("coding", ["utf-8-sig", "utf-16", "latin-1"])
def test_files_from_windows(tmp_path, coding, capsys):
    files(tmp_path, orders="order_id,total,name\n1,10,José\n2,20,Ann\n".encode(coding), payments=PAYMENTS)
    q = tmp_path / "q.sql"
    q.write_bytes(f"{QUERY}; -- José\r\n".encode(coding))
    assert main([str(q)]) == 1
    assert "SUM(o.total) = 20" in capsys.readouterr().out


def test_odd_files(tmp_path, capsys):
    files(tmp_path, **{"orders.2024": ORDERS, "payments": PAYMENTS, "odd": 'k,v\n"\x1b[31mred",nan\n'})
    r = check(QUERY.replace("orders o", '"orders.2024" o'), tmp_path).results[0]
    assert (r.value, r.once) == (20, 10)
    text = show(check("SELECT k, SUM(v) FROM odd o JOIN payments p ON p.order_id = 1 GROUP BY k", tmp_path))
    assert "SUM(o.v) = nan" in text and "\x1b" not in text


@pytest.mark.parametrize("orders, message", [
    ("", "orders.csv is empty."), ("order_id,total\n1,$10\n", "may have been read as text")])
def test_helpful_messages(tmp_path, capsys, orders, message):
    files(tmp_path, orders=orders, payments=PAYMENTS)
    (tmp_path / "q.sql").write_text(QUERY)
    assert main([str(tmp_path / "q.sql")]) == 2
    assert message in capsys.readouterr().err


@pytest.mark.parametrize("filename, content", [
    ("orders.csv.gz", ORDERS),
    ("orders.tsv.gz", ORDERS.replace(",", "\t")),
    ("ORDERS.CSV.GZ", ORDERS),
])
def test_compressed_files_load_and_stay_untouched(tmp_path, capsys, filename, content):
    raw = gzip.compress(content.encode("utf-8"))
    gz = tmp_path / filename
    gz.write_bytes(raw)
    (tmp_path / "payments.csv").write_text(PAYMENTS, encoding="utf-8")
    q = tmp_path / "q.sql"
    q.write_text(QUERY, encoding="utf-8")
    before = sorted(p.name for p in tmp_path.iterdir())
    assert main([str(q)]) == 1
    assert "SUM(o.total) = 20" in capsys.readouterr().out
    assert sorted(p.name for p in tmp_path.iterdir()) == before
    assert gz.read_bytes() == raw


@pytest.mark.parametrize("coding", ["utf-8-sig", "utf-16", "latin-1"])
def test_compressed_files_from_windows(tmp_path, coding, capsys):
    content = "order_id,total,name\n1,10,José\n2,20,Ann\n".encode(coding)
    (tmp_path / "orders.csv.gz").write_bytes(gzip.compress(content))
    (tmp_path / "payments.csv").write_text(PAYMENTS, encoding="utf-8")
    q = tmp_path / "q.sql"
    q.write_bytes(f"{QUERY} WHERE o.name = 'José'; -- José\r\n".encode(coding))
    assert main([str(q)]) == 1
    assert "SUM(o.total) = 20" in capsys.readouterr().out


def test_duplicate_plain_and_compressed_table(tmp_path, capsys):
    files(tmp_path, orders=ORDERS, payments=PAYMENTS)
    (tmp_path / "orders.csv.gz").write_bytes(gzip.compress(ORDERS.encode("utf-8")))
    q = tmp_path / "q.sql"
    q.write_text(QUERY, encoding="utf-8")
    assert main([str(q)]) == 2
    assert "orders.csv and orders.csv.gz would both be the table orders. Rename one." in capsys.readouterr().err


@pytest.mark.parametrize("bad", [
    b"not actually gzip",
    gzip.compress((ORDERS * 200).encode("utf-8"))[:30],
    gzip.compress((ORDERS * 200).encode("utf-16"))[:30],
])
def test_bad_compressed_file_stops_cleanly(tmp_path, capsys, bad):
    (tmp_path / "orders.csv.gz").write_bytes(bad)
    (tmp_path / "payments.csv").write_text(PAYMENTS, encoding="utf-8")
    q = tmp_path / "q.sql"
    q.write_text(QUERY, encoding="utf-8")
    assert main([str(q)]) == 2
    err = capsys.readouterr().err
    assert err.startswith("Could not read orders.csv.gz:")
    assert "Traceback" not in err


@pytest.mark.parametrize("ignored", ["notes.gz", "backup.tar.gz", "orders.parquet.gz"])
def test_other_gz_files_are_skipped(tmp_path, capsys, ignored):
    files(tmp_path, orders=ORDERS, payments=PAYMENTS)
    (tmp_path / ignored).write_bytes(b"not read")
    q = tmp_path / "q.sql"
    q.write_text(QUERY, encoding="utf-8")
    assert main([str(q)]) == 1
    assert "SUM(o.total) = 20" in capsys.readouterr().out
