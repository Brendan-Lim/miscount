# Miscount

Find the rows your SQL total counted twice, or left out.

Joining orders to payments looks harmless. But an order paid in two parts now appears twice, so its value is added twice. An order with no payment disappears. The query still runs, and the total looks believable.

Miscount follows every row from your files to the total and measures both:

```
$ miscount examples/shop/revenue_by_month.sql

!  SUM(total) = 10,777
     counted twice  1,634  20 rows from orders appear more than once after JOIN payments in paid
     note           By group: 2026-11-01: 698; 2026-12-01: 523; 2026-10-01: 413
     left out       10 rows from orders have no match in payments (inside paid)
     Counting each row once gives 9,143.

1 to look at
```

## Try it

You need Python 3.11 or newer.

```
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'
.venv/bin/miscount examples/shop/revenue_by_month.sql
```

For your own query, save each table as a CSV, TSV or Parquet file with the table's name, such as `orders.csv`:

```
miscount report.sql --data folder/with/files
miscount report.sql --data folder/with/files --dialect spark
```

Everything runs on your computer. The query can read the files in that folder and nothing else, and it cannot use the network.

## What the answers mean

| | |
|---|---|
| `!` | Rows were counted twice or left out. Check that you meant it. |
| `i` | Good to know, such as which rows a `COUNT(*)` really counts. |
| `✓` | Each row was counted once, and no join dropped any. |
| `?` | Miscount can't tell, and says why. It does not guess. |

A `✓` is only about repeated and missing rows. It does not mean the filter, the dates or the definition of the number are right.

The exit code is 0 when there is nothing to look at, 1 when there is, and 2 when Miscount could not check everything.

## What it understands

`SUM`, `COUNT`, `AVG`, `MIN` and `MAX`, through joins, `WITH` blocks, subqueries, `GROUP BY`, `DISTINCT` and `UNION ALL`. SQL for Spark, Hive, Postgres, BigQuery, Snowflake and others is translated first. Unusual functions may not translate.

Not yet: `ROLLUP`, `CUBE`, `STDDEV` and other statistics, totals from window functions, and recursive queries. With `FROM a, b WHERE ...`, it finds repeated rows but cannot name the join.

## How it works

- `src/miscount/load.py` loads the files into a private in-memory database (DuckDB).
- `src/miscount/trace.py` gives each row an identity and keeps it through every step.
- `src/miscount/check.py` looks for identities that appear twice, or not at all.

Run the tests with `.venv/bin/python -m pytest`. `tests/test_random.py` compares 150 random queries with the same sums done in plain Python.
