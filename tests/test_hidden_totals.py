"""Totals outside the SELECT list, rows a COUNT(*) never saw, and values that may repeat."""
import pytest
from helpers import amount, kinds, run
from test_queries import one, shop  # noqa: F401

JOIN = "FROM orders o JOIN payments p USING (order_id)"


def total(con, sql, where, dialect="duckdb"):
    [r] = [r for r in run(con, sql, dialect).results if r.where == where]
    return r


@pytest.mark.parametrize("sql, where", [
    (f"SELECT (SELECT SUM(o.total) {JOIN}) AS t", "a subquery in SELECT"),
    (f"SELECT order_id FROM orders WHERE total > (SELECT SUM(o.total) / 9 {JOIN})", "a subquery in WHERE"),
    (f"SELECT status FROM orders GROUP BY 1 HAVING MAX(total) < (SELECT SUM(o.total) {JOIN})", "a subquery in HAVING"),
    (f"SELECT c.region FROM customers c JOIN orders x ON x.total < (SELECT SUM(o.total) {JOIN})", "a subquery in JOIN"),
    (f"SELECT o.status {JOIN} GROUP BY 1 HAVING SUM(o.total) > 10", "HAVING"),
    (f"SELECT o.status {JOIN} GROUP BY 1 ORDER BY SUM(o.total)", ""),
    (f"SELECT o.status, RANK() OVER (ORDER BY SUM(o.total)) {JOIN} GROUP BY 1", ""),
    (f"SELECT o.order_id, SUM(o.total) OVER () {JOIN}", ""),
    (f"SELECT o.order_id, SUM(o.total) OVER (PARTITION BY o.status ORDER BY o.day) AS running {JOIN}", ""),
    (f"WITH x AS (SELECT (SELECT SUM(o.total) {JOIN}) AS t) SELECT t FROM x", "x > a subquery in SELECT"),
])
def test_found_wherever_the_total_is(shop, sql, where):  # noqa: F811
    assert amount(total(shop, sql, where), "twice") == 100


def test_hidden_groups_count_in_having(shop):  # noqa: F811
    # Order 1 is hidden only because its total was doubled to 200.
    sql = f"SELECT o.order_id, SUM(o.total) {JOIN} GROUP BY 1 HAVING SUM(o.total) < 150"
    assert "twice" not in kinds(total(shop, sql, ""))
    assert amount(total(shop, sql, "HAVING"), "twice") == 100


def test_same_answer_is_not_repeated(shop):  # noqa: F811
    assert len(run(shop, f"SELECT o.status, SUM(o.total) {JOIN} GROUP BY 1 HAVING SUM(o.total) > 0").results) == 1


@pytest.mark.parametrize("sql", [
    "SELECT o.order_id FROM orders o WHERE o.total > (SELECT SUM(p.amount) FROM payments p WHERE p.order_id = o.order_id)",
    "SELECT o.order_id, (SELECT SUM(p.amount) FROM payments p WHERE p.order_id = o.order_id) AS paid FROM orders o",
    "SELECT o.order_id, x.paid FROM orders o, LATERAL (SELECT SUM(p.amount) AS paid FROM payments p WHERE p.order_id = o.order_id) x",
    "SELECT status, STDDEV(total) OVER () FROM orders",
    "SELECT order_id, SUM(total) OVER w FROM orders WINDOW w AS (PARTITION BY status)",
    "SELECT status, COUNT(*) OVER () FROM orders GROUP BY 1",
    "SELECT * FROM payments PIVOT (SUM(amount) FOR method IN ('card', 'cash'))",
])
def test_says_so_when_it_cannot_check_a_hidden_total(shop, sql):  # noqa: F811
    r = one(shop, sql)
    assert r.status == "unknown" and r.reason


def test_plain_windows_are_fine(shop):  # noqa: F811
    r = one(shop, "SELECT order_id, SUM(total) OVER (ORDER BY day) FROM orders")
    assert r.status == "ok"
    for sql in ("SELECT ROW_NUMBER() OVER (ORDER BY day) FROM orders", "SELECT LAG(total) OVER (ORDER BY day) FROM orders",
                "SELECT LAST_VALUE(total IGNORE NULLS) OVER (ORDER BY day) FROM orders", "SELECT order_id FROM orders"):
        assert run(shop, sql).results == []


def test_window_groups_and_filters(shop):  # noqa: F811
    r = one(shop, f"SELECT p.payment_id, SUM(o.total) OVER (PARTITION BY p.payment_id) {JOIN}")
    assert kinds(r) == {"overlap", "left_out"}  # once in each part, but in two parts
    r = one(shop, f"SELECT SUM(o.total) FILTER (WHERE o.order_id = 1) OVER () {JOIN}")
    assert (r.value, amount(r, "twice")) == (None, 100)


def test_count_star_says_what_a_join_dropped(shop):  # noqa: F811
    r = one(shop, "SELECT COUNT(*) FROM orders o JOIN customers c USING (customer_id)")
    assert (r.status, r.value) == ("look", 3)
    assert r.findings[0].text == "1 row from orders has no match in customers"
    # A cancelled order without a payment would not have been counted anyway.
    assert one(shop, f"SELECT COUNT(*) {JOIN} WHERE o.status <> 'cancelled'").status == "info"


def test_a_count_of_zero_is_not_an_alarm(shop):  # noqa: F811
    r = one(shop, "SELECT COUNT(*) FROM orders WHERE total < 0")
    assert (r.status, r.value, r.findings[0].text) == ("ok", 0, "Your filters remove every orders row")


def test_missing_group(shop):  # noqa: F811
    shop.execute("INSERT INTO customers VALUES (12, 'ID')")
    sql = "SELECT c.region, COUNT(*) FROM customers c {} JOIN orders o USING (customer_id) GROUP BY c.region"
    r = run(shop, sql.format("")).results[-1]
    assert (r.total, r.status) == ("GROUP BY c.region", "info")
    assert r.findings[0].text == "1 group is missing (c.region = ID), because it has no match in orders"
    assert not any(r.total.startswith("GROUP BY") for r in run(shop, sql.format("LEFT")).results)
    # Leaving it out with a filter is a choice.
    filtered = sql.format("").replace("GROUP", "WHERE c.region <> 'ID' GROUP")
    assert not any(r.total.startswith("GROUP BY") for r in run(shop, filtered).results)
    # A blank region was never a group.
    shop.execute("UPDATE customers SET region = NULL WHERE customer_id = 12")
    assert not any(r.total.startswith("GROUP BY") for r in run(shop, sql.format("")).results)


def test_a_repeat_can_be_right(shop):  # noqa: F811
    """A $5 voucher used on two orders is $10. The same shape as a double count, so say both."""
    shop.execute("CREATE TABLE vouchers AS SELECT 'paid' AS status, 5 AS discount")
    r = one(shop, "SELECT SUM(v.discount) FROM orders o JOIN vouchers v ON v.status = o.status")
    assert (r.status, r.value, r.once) == ("look", 15, 5)
    assert r.findings[0].text == "1 row from vouchers is repeated by the join to orders"
    assert r.repeated_for == ("vouchers", "orders")
