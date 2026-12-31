"""Many totals over many joins: the value Miscount prints must be the database's own."""
import math
from pathlib import Path

import pytest

from miscount.load import connect
from miscount.run import check_loaded

SHOP = Path(__file__).parent.parent / "examples" / "shop"
TOTALS = ["SUM({x})", "AVG({x})", "STDDEV({x})", "STDDEV_POP({x})", "STDDEV_SAMP({x})",
          "VARIANCE({x})", "VAR_POP({x})", "VAR_SAMP({x})", "MEDIAN({x})",
          "COUNT({x})", "COUNT(*)", "SUM(DISTINCT {x})", "AVG(DISTINCT {x})", "STDDEV(DISTINCT {x})",
          "MEDIAN(DISTINCT {x})", "COUNT(DISTINCT {x})", "SUM({x}) FILTER ({x} > 50)", "AVG({x}) FILTER ({x} > 50)",
          "STDDEV({x}) FILTER ({x} > 50)", "AVG(DISTINCT {x}) FILTER ({x} > 50)", "SUM(-{x})", "SUM({x} * 2)",
          "AVG(DISTINCT {x} * 2)",
          "SUM(CASE WHEN {x} > 50 THEN {x} END)", "SUM(CASE WHEN {x} > 50 THEN 1 END)",
          "AVG(CASE WHEN {x} > 50 THEN 1 ELSE 0 END)", "COUNT(CASE WHEN {x} > 50 THEN 1 END)", "COUNT_IF({x} > 50)",
          "SUM(COALESCE({x}, 0))", "AVG(COALESCE({x}, 0))", "COUNT(DISTINCT CASE WHEN {x} > 50 THEN {x} END)"]
JOINS = ["orders o JOIN payments p ON p.order_id = o.order_id",
         "orders o LEFT JOIN payments p ON p.order_id = o.order_id",
         "orders o LEFT JOIN payments p ON p.order_id = o.order_id AND p.amount > 100",
         "orders o RIGHT JOIN payments p ON p.order_id = o.order_id",
         "orders o, payments p WHERE p.order_id = o.order_id",
         "orders o JOIN items i ON i.order_id = o.order_id JOIN payments p ON p.order_id = o.order_id"]


@pytest.fixture(scope="module")
def con():
    con = connect()
    for t in ("orders", "payments", "items"):
        con.execute(f"CREATE TABLE {t} AS SELECT * FROM read_csv('{SHOP}/{t}.csv')")
    return con


@pytest.mark.parametrize("total", TOTALS)
def test_the_value_is_the_databases_own(con, total):
    answers = 0
    for join in ["orders o"] + JOINS:
        for x in ("o.total", "p.amount") if " p " in join else ("o.total",):
            sql = f"SELECT {total.format(x=x)} FROM {join}"
            [r] = check_loaded(con, sql).results
            if r.status == "unknown":
                continue
            [want] = con.execute(sql).fetchone()
            assert math.isclose(float(want or 0), float(r.value or 0), rel_tol=1e-9), sql
            answers += 1
    assert answers > 6
