"""Makes the small shop used in the README and the tests. The files are already here."""
import csv
import random
from pathlib import Path

HERE = Path(__file__).parent


def write(name, header, rows):
    with open(HERE / f"{name}.csv", "w", newline="") as f:
        csv.writer(f).writerows([header, *rows])


random.seed(4)
orders, items, payments = [], [], []
for order in range(1, 121):
    lines = [(order, n, random.choice(["tea", "mug", "tin"]), random.randrange(4, 40), random.randrange(1, 4))
             for n in range(1, random.randrange(2, 5))]
    total = sum(price * qty for *_, price, qty in lines)
    status = random.choices(["paid", "shipped", "cancelled"], [5, 4, 1])[0]
    customer = "" if random.random() < 0.05 else random.randrange(1, 31)
    orders.append((order, customer, f"2026-{random.randrange(10, 13)}-{random.randrange(1, 29):02}", status, total))
    items += lines
    if status != "cancelled":
        parts = [total] if random.random() < 0.8 else [total // 2, total - total // 2]
        payments += [(1000 + len(payments) + i, order, p) for i, p in enumerate(parts)]
write("orders", ["order_id", "customer_id", "ordered_on", "status", "total"], orders)
write("items", ["order_id", "line", "product", "price", "qty"], items)
write("payments", ["payment_id", "order_id", "amount"], payments)
write("customers", ["customer_id", "region"], [(i, random.choice(["SG", "MY", "ID"])) for i in range(1, 31)])
