"""Random queries, checked against a second calculation in plain Python loops.

Miscount measures everything with SQL. This does the same joins row by row in Python,
so a mistake in Miscount's SQL cannot hide in the expected answer.
"""
import random

import pytest
from helpers import database, run

KEYS = {"items": "order_id", "payments": "order_id", "refunds": "order_id", "customers": "customer_id"}
VALUES = {
    "orders": ("orders.total", lambda r: r["total"]),
    "items": ("items.price * items.qty", lambda r: r["price"] * r["qty"]),
    "payments": ("payments.amount", lambda r: r["amount"]),
    "refunds": ("refunds.amount", lambda r: r["amount"]),
}


def shop(rng):
    data = {t: [] for t in ["orders", *KEYS]}
    for o in range(1, 31):
        data["orders"].append({"order_id": o, "customer_id": rng.choice([None, *range(1, 9)]),
                               "status": rng.choice(["paid", "shipped", "cancelled"]), "total": rng.randrange(1, 90)})
        for t, most in (("items", 3), ("payments", 2), ("refunds", 1)):
            for _ in range(rng.randrange(most + 1)):
                row = {"order_id": o if rng.random() > 0.05 else 900 + o}
                row |= ({"product": rng.choice("abc"), "price": rng.randrange(1, 40), "qty": rng.randrange(1, 4)}
                        if t == "items" else {"amount": rng.randrange(1, 90)})
                data[t].append(row)
    for c in range(1, 8):  # customer 8 is missing, and some customers are in the file twice
        data["customers"] += [{"customer_id": c, "region": rng.choice(["SG", "MY"])}] * rng.choice([1, 1, 1, 2])
    return data


@pytest.mark.parametrize("seed", range(150))
def test_matches_plain_python(seed):
    rng = random.Random(seed)
    data = shop(rng)
    tables = rng.sample(sorted(KEYS), rng.randrange(0, 4))
    kinds = {t: rng.choice(["JOIN", "LEFT JOIN"]) for t in tables}
    summed = rng.choice([t for t in ["orders", *tables] if t in VALUES])
    text, value = VALUES[summed]
    keep = rng.choice([None, "cancelled"])
    group = rng.choice([None, "orders.status"] + (["items.product"] if "items" in tables else []))

    # The same join, by hand: each result is {table: row number or None}
    joined = [{"orders": i} for i in range(len(data["orders"]))]
    before = None
    for t in tables:
        out = []
        for row in joined:
            key = data["orders"][row["orders"]][KEYS[t]]
            match = [i for i, r in enumerate(data[t]) if key is not None and r[KEYS[t]] == key]
            out += [{**row, t: i} for i in match] or ([{**row, t: None}] if kinds[t] == "LEFT JOIN" else [])
        joined = out
    before = {r[summed] for r in joined} - {None}
    if keep:
        joined = [r for r in joined if data["orders"][r["orders"]]["status"] != keep]

    def group_of(row):
        if group is None:
            return None
        table, column = group.split(".")
        return None if row[table] is None else data[table][row[table]][column]

    used = [(group_of(r), r[summed]) for r in joined if r[summed] is not None]
    total = sum(value(data[summed][i]) for _, i in used)
    once = sum(value(data[summed][i]) for _, i in set(used))
    in_any_group = sum(value(data[summed][i]) for i in {i for _, i in used})
    on_purpose = {i for i, r in enumerate(data[summed]) if summed == "orders" and keep and r["status"] == keep}
    lost = sum(value(r) for i, r in enumerate(data[summed]) if i not in before | on_purpose)

    joins = "".join(f" {kinds[t]} {t} ON {t}.{KEYS[t]} = orders.{KEYS[t]}" for t in tables)
    where = f" WHERE orders.status <> '{keep}'" if keep else ""
    by = f" GROUP BY {group}" if group else ""
    sql = f"SELECT {group + ', ' if group else ''}SUM({text}) FROM orders{joins}{where}{by}"
    [r] = run(database(data), sql).results

    amounts = {k: sum(float(f.amount) for f in r.findings if f.kind == k) for k in ("twice", "overlap", "left_out")}
    assert r.status == ("look" if total != once or once != in_any_group or lost or not used else "ok"), sql
    assert (r.value or 0) == total, sql
    assert amounts == {"twice": total - once, "overlap": once - in_any_group, "left_out": lost}, sql

    # Hiding the join in a WITH block must not change what was counted twice.
    if tables:
        columns = ", ".join(["orders.status AS s", f"{text} AS v"] + (["items.product AS p"] if "items" in tables else []))
        short = {"orders.status": "s", "items.product": "p"}.get(group)
        sql = f"WITH j AS (SELECT {columns} FROM orders{joins}{where}) SELECT SUM(v) FROM j" + \
              (f" GROUP BY {short}" if group else "")
        [r] = run(database(data), sql).results
        assert (r.value or 0) == total, sql
        assert sum(float(f.amount) for f in r.findings if f.kind == "twice") == total - once, sql
