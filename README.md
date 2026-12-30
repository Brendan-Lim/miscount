<div align="center">

<picture>
  <source media="(max-width: 600px) and (prefers-color-scheme: dark)" srcset="docs/media/hero-phone-dark.webp">
  <source media="(max-width: 600px)" srcset="docs/media/hero-phone-light.webp">
  <source media="(prefers-color-scheme: dark)" srcset="docs/media/hero-dark.webp">
  <img src="docs/media/hero-light.webp" width="100%" alt="Miscount. Find the rows your SQL total counted twice, or left out. Order rows drawn as solid blocks: order 2 is red and has a second copy floating above it, and order 10 is only a dashed outline.">
</picture>

<br>

**Your query ran. Your total looks believable. Is it right?**<br>
Miscount follows every row from your data to the total, and shows you the ones a join repeated or dropped.

<br>

[**Try it**](#try-it) &nbsp;·&nbsp; [**See it catch one**](#miscount-names-the-join-that-did-it) &nbsp;·&nbsp; [**How it works**](#how-it-works)

<p>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-6b7280?style=flat&amp;labelColor=3a3f48" alt="MIT license"></a>
  <a href="https://github.com/Brendan-Lim/miscount/actions/workflows/tests.yml"><img src="https://img.shields.io/github/actions/workflow/status/Brendan-Lim/miscount/tests.yml?branch=main&amp;style=flat&amp;label=tests&amp;labelColor=3a3f48" alt="Tests on Linux, macOS and Windows"></a>
  <a href="pyproject.toml"><img src="https://img.shields.io/badge/Python-3.11+-6b7280?style=flat&amp;labelColor=3a3f48&amp;logo=python&amp;logoColor=white" alt="Python 3.11 or newer"></a>
</p>

<sub>Free and open source &nbsp;·&nbsp; Runs on your computer &nbsp;·&nbsp; Spark, Hive, Postgres, BigQuery, Snowflake and more</sub>

</div>

## One order, two payments, double the money

You join `orders` to `payments` and add up the order totals. It looks harmless. But order 2 was paid in two parts, so it now appears twice. Order 10 was never paid, so it disappears.

<picture>
  <source media="(max-width: 600px) and (prefers-color-scheme: dark)" srcset="docs/media/join-phone-dark.webp">
  <source media="(max-width: 600px)" srcset="docs/media/join-phone-light.webp">
  <source media="(prefers-color-scheme: dark)" srcset="docs/media/join-dark.webp">
  <img src="docs/media/join-light.webp" width="100%" alt="Four rows from orders joined to payments. Order 2, worth 108, has two payments of 54, so it appears twice after the join. Order 10, worth 68, has no payment and is gone. In the full example, SUM(total) is 10,777, the repeated rows add 1,634, and each paid order once is 9,143.">
</picture>

## The report still looks fine

There is no error, and nothing on the chart looks strange. In this example, **1,634 of the 10,777 is money counted a second time**.

<picture>
  <source media="(max-width: 600px) and (prefers-color-scheme: dark)" srcset="docs/media/report-phone-dark.webp">
  <source media="(max-width: 600px)" srcset="docs/media/report-phone-light.webp">
  <source media="(prefers-color-scheme: dark)" srcset="docs/media/report-dark.webp">
  <img src="docs/media/report-light.webp" width="100%" alt="Revenue by month. October 2,589 plus 413 counted a second time, November 3,149 plus 698, December 3,405 plus 523. The report says 10,777. Counting each paid order once gives 9,143.">
</picture>

## Miscount names the join that did it

<picture>
  <source media="(max-width: 600px) and (prefers-color-scheme: dark)" srcset="docs/media/output-phone-dark.webp">
  <source media="(max-width: 600px)" srcset="docs/media/output-phone-light.webp">
  <source media="(prefers-color-scheme: dark)" srcset="docs/media/output-dark.webp">
  <img src="docs/media/output-light.webp" width="100%" alt="Miscount in a terminal. SUM(total) = 10,777. Repeated: 1,634, 20 rows from orders are repeated by the join to payments in paid. Left out: 748, 10 rows from orders have no match in payments. If each orders row should count once, the right total is 9,143. If the value applies to each payments row, 10,777 is right.">
</picture>

It gives you two totals because only you know what a value means. An order's total should count once. A $5 voucher used on two orders is $10.

<details>
<summary>The same output as text</summary>

```
$ miscount examples/shop/revenue_by_month.sql

!  SUM(total) = 10,777
     repeated       1,634  20 rows from orders are repeated by the join to payments in paid
     note           By group: 2026-11-01: 698; 2026-12-01: 523; 2026-10-01: 413
     left out       748  10 rows from orders have no match in payments (inside paid)
     If each orders row should count once, the right total is 9,143.
     If the value applies to each payments row, like a price or a fee, 10,777 is right.

1 to look at
```

</details>

## Then fix the join

Each payment repeats its order. So add the payments up first, and each order meets one row at most:

```sql
WITH paid AS (
  SELECT order_id, SUM(amount) AS amount
  FROM payments
  GROUP BY order_id
)
SELECT SUM(o.total) AS ordered, SUM(p.amount) AS paid
FROM orders o
LEFT JOIN paid p ON p.order_id = o.order_id
```

Which fix is right depends on what you want to add up:

| You want | Write | `SUM(o.total)` |
|---|---|--:|
| Every order, paid or not | `LEFT JOIN`, as above | **9,891** |
| Only the orders that were paid | `JOIN` instead of `LEFT JOIN` | **9,143** |
| The same, without any payment amounts | `WHERE EXISTS` on `payments`, and no join | **9,143** |

`SUM(DISTINCT o.total)` looks like a shortcut, but it gives 6,848. It also drops orders that happen to cost the same as another one. Miscount flags that too.

## It happens with real data

The data below is correct. An ordinary join repeats some of its rows, and the total goes wrong:

| Data | The question | After the join | Once each |
|---|---|--:|--:|
| **Hospital**<br>[MIMIC-IV demo](https://physionet.org/content/mimic-iv-demo/2.2/) | How many intensive care patients died in hospital? | 20 | **15** |
| **Cancer**<br>[TCGA](https://gdc.cancer.gov/about-data/publications/mc3-2017) | How many breast tumor samples have a TP53 mutation listed? | 375 | **351** |

- **Hospital:** some patients went into intensive care more than once in the same visit, so their death is counted more than once.
- **Cancer:** some tumors appear more than once in the mutation list, so they are counted more than once.

It also happens in published answers. [BIRD](https://bird-bench.github.io/) is a well-known test for AI models that write SQL. Its original answer for what customer 38508 spent was 68,740, because a join counted each purchase 20 times. Miscount flags that query. BIRD's team has since [corrected it](https://huggingface.co/datasets/birdsql/bird_sql_dev_20251106) by removing the join, which gives **3,437**.

<details>
<summary>The two queries, and how they were checked</summary>

<br>

```sql
-- Hospital: 128 hospital visits, 140 intensive care stays
SELECT SUM(a.hospital_expire_flag) AS deaths
FROM admissions a
JOIN icustays i ON i.hadm_id = a.hadm_id

-- Cancer: 351 tumor samples, 375 mutation rows
SELECT COUNT(e.sample_barcode) AS samples
FROM expression e
JOIN mutations m ON m.sample_barcode = e.sample_barcode
```

These queries were written for this page. Each number was also worked out without Miscount or SQL. With the repeated rows removed, Miscount reports no repeats.

- **Hospital:** the MIMIC-IV demo is an open set of 100 real patients with identifying details removed.
- **Cancer:** TP53 rows from the public MC3 mutation file, with no quality filter, joined to TCGA breast cancer expression data from [cBioPortal](https://www.cbioportal.org). Of the 24 extra rows, 16 repeat a mutation already listed for that tumor and 8 are a second, different mutation.

</details>

## Try it

You need Python 3.11 or newer. Check yours with `python3 --version`. If it is older, install a newer one and use its name in the third line below, such as `python3.12`.

```
git clone https://github.com/Brendan-Lim/miscount
cd miscount
python3 -m venv .venv
.venv/bin/pip install -e .
.venv/bin/miscount examples/shop/revenue_by_month.sql
```

For your own query, save each table as a CSV, TSV or Parquet file named after the table, such as `orders.csv`:

```
.venv/bin/miscount report.sql --data folder/with/files --dialect spark
```

Did it catch something? [Give Miscount a star](https://github.com/Brendan-Lim/miscount) so that other people can find it too.

## What the answers mean

| | |
|:-:|---|
| `!` | Rows were repeated or left out. Check that you meant it. |
| `i` | Good to know, such as which rows a `COUNT(*)` really counts, or a group that is missing. |
| `✓` | No row was repeated, and no join dropped any. |
| `?` | Miscount can't tell, and says why. It does not guess. |

It exits with 0 when there is nothing to look at, 1 when there is, and 2 when it could not check everything, so you can use it in a script.

## How it works

**Every row gets an identity, and keeps it all the way to the total.**

```mermaid
flowchart TD
    A["Your SQL and data files"] --> B["Give every row an identity"]
    B --> C["Follow it through joins, WITH blocks and subqueries"]
    C --> D{"At the total:<br/>how often is it there?"}
    D -->|Once| E["✓ Fine"]
    D -->|Twice or more| F["Repeated, and by which join"]
    D -->|Never| G["Left out, and by which join"]
    classDef row fill:#f4f5f7,stroke:#8b919b,color:#1c1f24
    classDef twice fill:#cf141d,stroke:#8a0a10,color:#ffffff
    classDef gone fill:#f4f5f7,stroke:#5b616b,color:#1c1f24,stroke-dasharray:6 4
    class A,B,C,D,E row
    class F twice
    class G gone
```

It checks `SUM`, `COUNT`, `AVG`, `MIN` and `MAX`, including running totals, `HAVING` and subqueries. The database work is done by [DuckDB](https://duckdb.org), and [sqlglot](https://github.com/tobymao/sqlglot) translates other kinds of SQL.

## Built to be trusted

- **Tried on 4,893 queries other people wrote**, from BIRD, ClinSQL and public GitHub projects about a real online marketplace.
- **Nothing slipped through.** Duplicating rows in two standard benchmarks changed 576 totals. Miscount flagged every one.
- **Tested against known answers.** In 2,986 test cases built from Spider and BIRD, two well-known sets of SQL questions, Miscount caught all 855 repeats and raised no false alarms on the other 2,131. It gave no answer in 197 more, where numbers were stored as text. [Run the test yourself](benchmark/).
- **No guessing.** Use it on SQL written by you or by AI. Miscount follows fixed rules, so the same query on the same data gives the same answer.
- **Your data stays with you.** The query can only read the files in the folder you choose, and it cannot use the network.

**What's next:** `ROLLUP`, `STDDEV` and percentiles, and subqueries that run once per row. Today, Miscount answers `?` for these.

## Help out

- **Star the repo.** It takes a second, and it helps other people find Miscount.
- **Tell us when it is wrong.** [Open an issue](https://github.com/Brendan-Lim/miscount/issues/new/choose) with the query and a few made-up rows.
- **Fix something.** Pick an [open issue](https://github.com/Brendan-Lim/miscount/issues) and read the [contributing guide](CONTRIBUTING.md). Most of them need only Python and a little SQL.

<br>

<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/media/mark-dark.webp">
  <img src="docs/media/mark-light.webp" width="43" alt="">
</picture>

<sub>Every row counts. Once.</sub><br>
<sub>Built by <a href="https://github.com/Brendan-Lim">Brendan Lim</a> &nbsp;·&nbsp; MIT license</sub>

</div>
