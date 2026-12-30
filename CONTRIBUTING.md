# Contributing to Miscount

Miscount reads a SQL query and finds rows that a total counted twice, or left out. If you know what a `JOIN` does and can write a little Python, you can help. If joins are still new to you, the [README](README.md#one-order-two-payments-double-the-money) shows the whole idea with four orders.

**The rule that matters most: Miscount would rather say "I can't tell" than be wrong.** A `✓` on a wrong total is the worst thing it can do, because someone will trust that number. A `!` on a correct total is nearly as bad. When Miscount cannot be sure, it says `?` and why.

## The short version

1. Pick an [open issue](https://github.com/Brendan-Lim/miscount/issues) that nobody is assigned to, and comment with a [short plan](#write-a-short-plan).
2. Wait to be assigned, then make the change and its tests on a new branch.
3. Check that `python -m pytest` passes.
4. Open a pull request that links the issue, does only what it asks, and has the template filled in.

## Pick an issue

- **New here?** Start with a [`good first issue`](https://github.com/Brendan-Lim/miscount/labels/good%20first%20issue). [`help wanted`](https://github.com/Brendan-Lim/miscount/labels/help%20wanted) issues need a little more reading.
- **Ask before you start.** Comment on the issue with a [short plan](#write-a-short-plan) and wait to be assigned, so that two people do not do the same work. The first person with a clear plan usually gets it.
- **One at a time.** Finish or hand back one issue before you ask for another.
- **Stuck or busy?** Say so in the issue. After 7 days with no word, it may go to someone else.

Each issue has a **Done when** section. That section is the whole job: if everything in it is true, the issue is done. If a line in it is unclear or looks wrong, ask in the issue before you write code.

**Found a bug, or have an idea?** Open an issue first, so that we can agree on it. For a wrong total, include the query, a few rows of made-up data that show the problem, what Miscount said, and what you expected. Please do not send a pull request for something we have not discussed.

### Write a short plan

Before an issue is assigned to you, say in a few sentences how you will tackle it. For an `Easy` issue, two sentences are enough:

- **What you will change**, and in which file or function
- **What you will test**: at least one query or file where Miscount should now do something new, and one it should treat as before
- **Anything you are unsure about**, if there is something

For example:

> I'd like to work on this. I'll add `.tab` to the `READERS` list in `src/miscount/load.py`. I'll test that `orders.tab` is loaded as the table `orders`, and that a `.docx` file is still skipped. I'm not sure if `.txt` should count too. Should it?

Use your own words. It does not have to be perfect, and you can change your mind once you start: it shows that you have read the issue, and lets us catch a wrong turn early. If your comment has no plan, we will ask for one before assigning the issue.

## Set up

You need git and [Python](https://www.python.org/downloads/) 3.11 or later. Linux, macOS and Windows all work. You do not need a database: everything runs on your computer.

Fork the repo on GitHub, then:

```sh
git clone https://github.com/YOUR-NAME/miscount.git
cd miscount
python3 -m venv .venv
.venv/bin/python -m pip install -e ".[dev]"
.venv/bin/python -m pytest
git switch -c my-change
```

Check your version with `python3 --version`. If it is older than 3.11, use the name of a newer one in the third line, such as `python3.12`.

The tests take about half a minute. On Windows, use `py -m venv .venv` for the third line, and `.venv\Scripts\python` instead of `.venv/bin/python`.

To try your change, put a query in a file and run it on the example shop:

```sh
.venv/bin/miscount my.sql --data examples/shop
```

On Windows, that is `.venv\Scripts\miscount`. Your edits work straight away, with no need to install again. Leave `my.sql` out of your commit.

## Find your way around

Miscount gives every row an identity, follows it through the query, and counts how often it is there at each total.

| To change | Look in |
|---|---|
| Which files it can load | `src/miscount/load.py` |
| Which SQL it accepts | `parse` in `src/miscount/run.py` |
| How it follows rows through joins, `WITH` blocks and subqueries | `src/miscount/trace.py` |
| Which totals it knows, and what it says about each one | `aggregate` in `src/miscount/check.py` |
| The options, and how the report is printed | `src/miscount/cli.py` |

[sqlglot](https://github.com/tobymao/sqlglot) turns the SQL into a tree, and [DuckDB](https://duckdb.org) runs it. To see the tree for a query:

```sh
.venv/bin/python -c "import sqlglot; print(repr(sqlglot.parse_one('SELECT SUM(x) FROM t')))"
```

Each total ends with a status, which decides the sign in the report:

| Status | Sign | Meaning |
|---|:-:|---|
| `look` | `!` | Rows were repeated or left out |
| `info` | `i` | Good to know, but it may well be on purpose |
| `ok` | `✓` | No row was repeated, and no join dropped any |
| `unknown` | `?` | Miscount can't tell, and says why |

## Write the tests

Every change to what Miscount reports needs both kinds of test:

- a query with a problem it **should** find
- a correct query that should get **no** `!`, or one it cannot be sure about that should get `?`

`tests/helpers.py` makes a small database for you. Keep the data small enough to add up by hand:

```python
from helpers import amount, database, run, table


def test_an_order_with_two_payments_is_counted_twice():
    con = database({
        "orders": table("order_id total", (1, 100), (2, 50)),
        "payments": table("order_id amount", (1, 60), (1, 40), (2, 50)),
    })
    join = "FROM orders o JOIN payments p ON p.order_id = o.order_id"

    [r] = run(con, f"SELECT SUM(o.total) {join}").results
    assert (r.value, r.once, amount(r, "twice")) == (250, 150, 100)

    [r] = run(con, f"SELECT SUM(p.amount) {join}").results
    assert (r.status, r.value) == ("ok", 150)
```

Here order 1 is in the join twice, so the first total is 100 + 100 + 50. The second query adds up payments, and each payment is there once.

Cover everything under "Done when" in the issue. Your new tests should fail without your change: that is how we know that they test it. If the issue names a test that expects the old behavior, change that test too.

To run one file, or only the tests with a word in their name:

```sh
.venv/bin/python -m pytest tests/test_queries.py
.venv/bin/python -m pytest -k rollup
```

**Then try to break it.** This is optional for `Easy` issues, and expected for `Medium` and `Hard` ones. Take a few queries that are close to yours but not in the issue: with a `LEFT JOIN`, a `GROUP BY`, a `WITH` block or some `NULL` values. Run each one once on `main` and once on your branch. Look at each answer that changed and ask: is it really right? If not, you have found a case to fix and test.

## Keep to these limits

- **No new dependencies.** Miscount has two, sqlglot and DuckDB.
- **Never run anything but a query that reads.** Miscount must not write, change or delete the user's data, even if the SQL file asks for it.
- **Keep the query locked in.** It cannot read files outside the data folder or use the network. Do not loosen `connect` or `lock` in `src/miscount/load.py`.
- **Use made-up data.** Never put real customer, patient or company data, or a query from your work, in a test or an issue.
- **Match the code around you.** Write a comment only to explain why something is done.
- **Leave `README.md` and the version alone.** The maintainer updates them for each release.

## Open a pull request

Keep it to one issue. Leave out refactoring, reformatting and other fixes, even good ones: open an issue for those.

Fill in the template: the issue it closes (`Fixes #12`), what you changed, how you checked it, and any AI tools you used. A draft pull request is a good way to ask for early help.

When you change something after a review, push new commits instead of rewriting the old ones, so that it is easy to see what is new. They are squashed when merged. If `main` has moved and there is a conflict, merge `main` into your branch.

### What the review checks

1. Everything under "Done when" is true.
2. The new tests fail without the change and pass with it.
3. No correct total gets a `!`, and no wrong total gets a `✓`.
4. The change does only what the issue asks.
5. You can explain it.

Reviews happen about once a week. If you have heard nothing after 7 days, leave a comment. Checks on your first pull request wait until a maintainer starts them, so do not worry if they have not run.

### What will be closed

- Pull requests with no agreed issue, or for an issue assigned to someone else
- Changes to behavior with no tests
- Changes to spelling, formatting or style alone
- Work that its author cannot explain

A closed pull request is not a judgment of you, and you are welcome to try again.

## Using AI tools

AI tools are welcome here. You are still the author, so:

- **Understand every line.** You may be asked why something is there, and "the AI wrote it" is not an answer.
- **Say what you used** in the pull request, such as "Claude Code wrote the first version of the tests".
- **Write to us in your own words.** Short and imperfect is fine. If you use a tool to translate, that is fine too: just say so.
- **No unattended agents.** A person must choose the issue, read the change and answer the review.

## Here for Social Winter of Code?

Welcome! Issues for it have the `SWoC27` label and a level: `Easy`, `Medium` or `Hard`. Everything above applies in the same way, and only merged pull requests count. SWoC runs the points and the leaderboard, so please ask them about those.

## Report a security problem

Do not open a public issue. [Report it privately on GitHub](https://github.com/Brendan-Lim/miscount/security/advisories/new) instead. A wrong total is a normal bug, so an open issue is right for that.

## Be kind

Be patient and assume good intent. Rude or hostile comments will be removed, and so will people who keep making them.

## License

By contributing, you agree that your work is released under the [MIT license](LICENSE).

If you like Miscount, [give it a star](https://github.com/Brendan-Lim/miscount). It helps the next contributor find it, and it has no effect on your issue or pull request.
