# Miscount

Find the rows your SQL total counted twice, or left out.

Joining orders to payments looks harmless. But an order paid in two parts now appears twice, so its value is added twice. An order with no payment disappears. The query still runs, and the total looks believable.

Miscount follows every row from your files to the total and measures both:

```
$ miscount examples/shop/revenue_by_month.sql

!  SUM(total) = 10,777
     repeated       1,634  20 rows from orders are repeated by the join to payments in paid
     note           By group: 2026-11-01: 698; 2026-12-01: 523; 2026-10-01: 413
     left out       10 rows from orders have no match in payments (inside paid)
     If each orders row should count once, the right total is 9,143.
     If the value applies to each payments row, like a price or a fee, 10,777 is right.

1 to look at
```

The last two lines are there because Miscount cannot know what a value means. An order's total should count once. A $5 voucher used on two orders is $10.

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
| `!` | Rows were repeated or left out. Check that you meant it. |
| `i` | Good to know, such as which rows a `COUNT(*)` really counts, or a group that is missing. |
| `✓` | Each row was counted once, and no join dropped any. |
| `?` | Miscount can't tell, and says why. It does not guess. |

Miscount does not report a dropped row that your query never asked for. With `WHERE payments.method = 'card'`, an order without a payment is not missing. With `<> 'cash'`, it is.

A `✓` is only about repeated and missing rows. It does not mean the filter, the dates or the definition of the number are right.

The exit code is 0 when there is nothing to look at, 1 when there is, and 2 when Miscount could not check everything.

## What it understands

`SUM`, `COUNT`, `AVG`, `MIN` and `MAX`, through joins, `WITH` blocks, subqueries, `GROUP BY`, `HAVING`, `DISTINCT`, `UNION ALL` and running totals such as `SUM(x) OVER (...)`. SQL for Spark, Hive, Postgres, BigQuery, Snowflake and others is translated first. Unusual functions may not translate.

Not yet: `ROLLUP`, `CUBE`, `STDDEV`, percentiles and other statistics, `PIVOT`, recursive queries, and subqueries that run again for each outer row. Miscount answers `?` for these. With `FROM a, b WHERE ...`, it finds repeated rows but cannot name the join.

## How it works

- `src/miscount/load.py` loads the files into a private in-memory database (DuckDB).
- `src/miscount/trace.py` gives each row an identity and keeps it through every step.
- `src/miscount/check.py` looks for identities that appear twice, or not at all.

Run the tests with `.venv/bin/python -m pytest`. `tests/test_random.py` compares 150 random queries with the same sums done in plain Python.
