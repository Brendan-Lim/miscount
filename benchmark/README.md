# Test against known answers

This checks Miscount on SQL that other people wrote, where the right answer is worked out without Miscount.

| Data | A row repeats: found | missed | No row repeats: passed | false alarm | No answer |
|---|--:|--:|--:|--:|--:|
| As published | 72 | **0** | 456 | **0** | 35 |
| Rows of one table doubled | 624 | **0** | 605 | **0** | 81 |
| One blank row added | 159 | **0** | 1,070 | **0** | 81 |
| **All** | **855** | **0** | **2,131** | **0** | **197** |

Measured on 30 December 2026 with Miscount 0.0.1, DuckDB 2.0.1 and sqlglot 30.41.0.

## Run it yourself

After the [install steps](../README.md#try-it), from the `miscount` folder:

```
.venv/bin/python benchmark/known_answers.py
```

It downloads about 550 MB, needs about 3 GB of free disk, and takes about 10 minutes on a laptop. The files are checked against a fingerprint, so you get the same data. Everything goes into `benchmark/data`, which you can delete afterwards. It ends with an error if Miscount misses a repeat or raises a false alarm.

## How it works

1. **The queries** are the answers in [Spider](https://yale-lily.github.io/spider) and [BIRD](https://bird-bench.github.io/), two public tests for turning questions into SQL. That is 8,887 different queries on 217 databases.
2. **The right answer** comes from `truth` in [known_answers.py](known_answers.py). It asks DuckDB for the rows behind each total, and checks if one row of the table being added up is there twice in the same group. It does not call Miscount.
3. **The data is changed** to make more cases. Doubling every row of a table often makes a row repeat. One blank row matches nothing and never adds a repeat, so a new warning there would be a false alarm.
4. **Miscount is asked** the same question, and the two answers are compared.

To check the test itself, we broke Miscount on purpose, so that it only noticed rows that appear three times or more. The test then reported 486 misses.

## What it does not cover

- **Simple queries only.** `truth` stays simple enough to trust, so it only judges a `SUM`, `AVG` or `COUNT` of one column, in one `SELECT` with a join. That is 540 of the queries. The tests in [`tests/`](../tests) cover `WITH` blocks, subqueries and windows.
- **No answer** means numbers stored as text. DuckDB cannot add those up, and Miscount says so.
- **Repeated rows only.** It does not score the rows a join leaves out.
- Tables with more than 400,000 rows are skipped, because they are copied for every case.

Spider and BIRD are the work of their authors, shared under [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/). They are downloaded, not included here.
