"""Check each total in a query: was a row counted twice, or left out?"""
from __future__ import annotations

from dataclasses import dataclass, field

from sqlglot import exp

from .load import quote
from .trace import (Rid, Scope, Tracer, Unknown, aggregates, flat, group_keys, has_subtotals, join_labels, plain,
                    totals)

UNAFFECTED = (exp.Min, exp.Max, exp.AnyValue)  # repeating a row does not change these


@dataclass
class Finding:
    kind: str      # "twice", "overlap", "merged", "blank", "left_out", "empty" or "note"
    text: str
    amount: float | None = None


@dataclass
class Result:
    total: str                 # the total as written, such as SUM(o.total)
    where: str                 # the WITH block or subquery it is in, or ""
    value: float | None = None
    status: str = "ok"         # "ok", "look", "info" or "unknown"
    reason: str = ""           # why the status is "unknown"
    findings: list = field(default_factory=list)
    once: float | None = None  # the value if every row counted once
    repeated_for: tuple | None = None  # ("orders", "payments"): orders rows repeat for each payments row

    def kinds(self) -> set:
        return {f.kind for f in self.findings if f.kind != "note"}

    def add(self, kind, text, amount=None):
        self.findings.append(Finding(kind, text, amount))
        if kind != "note" and self.status != "unknown":
            self.status = "look"


@dataclass
class Item:
    """One piece of an aggregate: in SUM(a - b), a and b are checked separately."""
    value: str          # SQL for the value of one row
    ids: tuple          # every identity the value depends on
    terms: frozenset    # the same identities, grouped (see trace.py)
    node: exp.Expression


def num(x) -> str:
    if x is None:
        return "nothing"
    x = float(x)
    return f"{x:,.0f}" if abs(x - round(x)) < 0.005 else f"{x:,.2f}"


def rows(n: int, label: str, verb: str = "") -> str:
    """rows(1, "orders", "appear") -> "1 row from orders appears"."""
    if verb and n == 1:
        verb = {"are": "is", "have": "has"}.get(verb, verb + "s")
    return f"{n:,} row{'' if n == 1 else 's'} from {label}{' ' + verb if verb else ''}"


def terms(node, sign=1):
    """a - (b + c)  ->  [(1, a), (-1, b), (-1, c)]"""
    if isinstance(node, exp.Paren):
        return terms(node.this, sign)
    if isinstance(node, exp.Add):
        return terms(node.this, sign) + terms(node.expression, sign)
    if isinstance(node, exp.Sub):
        return terms(node.this, sign) + terms(node.expression, -sign)
    return [(sign, node)]


class Checker:
    def __init__(self, tracer: Tracer):
        self.t = tracer
        self.dropped: set = set()  # (scope, alias) whose unmatched rows a total has reported

    def one(self, sql):
        return self.t.run(sql).fetchone()

    def scope(self, scope: Scope) -> list[Result]:
        seen: dict = {}
        out = []
        for part, node in totals(scope.select):
            text = self.written(scope, node)
            if isinstance(node, exp.Window):
                res = seen.get(text) or self.window(scope, node, text)
            else:
                res = self.aggregate(scope, node, text, shown_only=part != "HAVING")
            if part == "HAVING":
                # It decides which groups are hidden, so it can be wrong when the shown total is not.
                res.where = join_labels(scope.label, part)
            if text not in seen or (part == "HAVING" and res.kinds() != seen[text].kinds()):
                seen.setdefault(text, res)
                out.append(res)
        missing = self.missing_groups(scope)
        return out + ([missing] if missing else [])

    def skipped(self) -> list[Result]:
        return [Result(plain(node), where, status="unknown", reason=reason)
                for where, node, reason in self.t.skipped]

    @staticmethod
    def written(scope, agg) -> str:
        if len(scope.sources) == 1:  # SUM(orders.total) -> SUM(total)
            agg = agg.copy()
            for c in agg.find_all(exp.Column):
                c.set("table", None)
        return plain(agg)

    # -- the rows behind the totals ----------------------------------------------

    def frame(self, scope, values: dict, by=None, shown_only=True) -> tuple[str, list]:
        """The joined and filtered rows, before they are grouped. `by` replaces the GROUP BY columns."""
        s = scope.select
        body = exp.Select()
        for key in ("from_", "from", "joins", "laterals", "where"):
            if s.args.get(key):
                body.set(key, s.args[key].copy() if not isinstance(s.args[key], list)
                         else [x.copy() for x in s.args[key]])
        groups = group_keys(s) if by is None else by
        keys = []
        for i, g in enumerate(groups):
            keys.append(f"g{i}")
            body.append("expressions", exp.alias_(g.copy(), f"g{i}", quoted=True))
        for name, sql in values.items():
            body.append("expressions", exp.maybe_parse(f"{sql} AS {quote(name)}", dialect="duckdb"))
        name = self.t.fresh()
        self.t.run(f"CREATE OR REPLACE TEMP TABLE {quote(name)} AS {body.sql('duckdb')}")
        having = s.args.get("having")
        if having is not None and keys and by is None and shown_only:  # only look at the groups the query shows
            kept = s.copy()
            for key in ("order", "limit", "offset", "qualify", "distinct"):
                kept.set(key, None)
            kept.set("expressions", [exp.alias_(g.copy(), k, quoted=True) for g, k in zip(groups, keys)])
            same = " AND ".join(f"k.{k} IS NOT DISTINCT FROM f.{k}" for k in keys)
            self.t.run(f"DELETE FROM {quote(name)} f WHERE NOT EXISTS "
                       f"(SELECT 1 FROM ({kept.sql('duckdb')}) k WHERE {same})")
        return name, keys

    # -- one aggregate -------------------------------------------------------------

    def window(self, scope: Scope, node, text: str) -> Result:
        """SUM(x) OVER (PARTITION BY y): each part is a group, and there is no single value to show."""
        res = Result(text, scope.label)
        if node.args.get("alias"):
            return self.unknown(res, "it uses a named window")
        if group_keys(scope.select) or any(aggregates(e) for e in scope.select.expressions):
            return self.unknown(res, "it uses a window function on grouped rows")
        res = self.aggregate(scope, node.this, text, by=node.args.get("partition_by") or [])
        res.value = res.once = res.repeated_for = None
        return res

    def missing_groups(self, scope: Scope) -> Result | None:
        """GROUP BY product after a join: a product with no match is not shown as 0, it is not shown."""
        if has_subtotals(scope.select):
            return None
        keys = group_keys(scope.select)
        for alias in dict.fromkeys(c.table for k in keys for c in k.find_all(exp.Column)):
            source = scope.relation(alias)
            mine = [k for k in keys if {c.table for c in k.find_all(exp.Column)} == {alias} and
                    not k.find(exp.Query, exp.Subquery)]
            if source is None or not mine or (id(scope), alias) in self.dropped:
                continue  # the last: a total has already said that these rows have no match
            steps = self.steps(scope, Rid(alias, "rowid"))
            for (_, before), (src, after) in zip(steps or [], (steps or [])[1:]):
                if src.join.kind in ("SEMI", "ANTI"):
                    continue
                cols = ", ".join(k.sql("duckdb") for k in mine)
                some = " OR ".join(f"{k.sql('duckdb')} IS NOT NULL" for k in mine)
                found = f"SELECT DISTINCT {cols} FROM {quote(source.name)} AS {quote(alias)} " \
                        f"WHERE ({some}) AND {quote(alias)}.rowid IN (SELECT id FROM {{}})"
                gone = self.t.run(f"{found.format(before)} EXCEPT {found.format(after)} ORDER BY ALL").fetchall()
                if gone:
                    names = "; ".join(", ".join(f"{plain(k)} = {show(x)}" for k, x in zip(mine, g)) for g in gone[:3])
                    more = f"; and {len(gone) - 3} more" if len(gone) > 3 else ""
                    what, has = ("1 group is", "it has") if len(gone) == 1 else (f"{len(gone):,} groups are", "they have")
                    res = Result(f"GROUP BY {', '.join(plain(k) for k in mine)}", scope.label, status="info")
                    res.add("note", f"{what} missing ({names}{more}), because {has} no match in "
                                    f"{others(scope, src, Rid(alias, 'rowid'))}")
                    return res
        return None

    def aggregate(self, scope: Scope, agg, text: str, by=None, shown_only=True) -> Result:
        res = Result(text, scope.label)
        view = {"by": by, "shown_only": shown_only}
        if has_subtotals(scope.select):
            return self.unknown(res, "it uses ROLLUP, CUBE or GROUPING SETS")
        cond, inner = None, agg
        if isinstance(agg, exp.Filter):
            cond, inner = agg.expression.this, agg.this
        if isinstance(inner, UNAFFECTED):
            res.add("note", "Repeated rows cannot change this.")
            return res
        if not isinstance(inner, (exp.Sum, exp.Avg, exp.Count, exp.CountIf)):
            return self.unknown(res, f"Miscount does not know {inner.key.upper()} yet")

        arg = inner.this
        distinct = isinstance(arg, exp.Distinct)
        if distinct:
            if len(arg.expressions) != 1:
                return self.unknown(res, "it counts several columns at once")
            arg = arg.expressions[0]
        elif isinstance(inner, exp.Count) and inner.expressions:
            return self.unknown(res, "it counts several columns at once")

        def guarded(node_sql):
            return f"CASE WHEN {cond.sql('duckdb')} THEN {node_sql} END" if cond is not None else node_sql

        if isinstance(inner, exp.Count) and (arg is None or isinstance(arg, (exp.Star, exp.Literal))):
            return self.counting(scope, res, guarded("1"), view)
        if arg.find(exp.Query, exp.Subquery):
            return self.unknown(res, "it uses a subquery as a value")
        if isinstance(inner, exp.CountIf):
            return self.counting(scope, res, guarded(f"CASE WHEN {arg.sql('duckdb')} THEN 1 END"), view)
        if isinstance(inner, exp.Sum) and not distinct and self.t.origin(scope, arg) == frozenset():
            return self.counting(scope, res, guarded(arg.sql("duckdb")), view)  # SUM(CASE WHEN ... THEN 1 ELSE 0 END)

        items = []
        split = isinstance(inner, exp.Sum) and not distinct
        whole = arg.sql("duckdb")
        for sign, node in (terms(arg) if split else [(1, arg)]):
            if split and not node.find(exp.Column) and len(terms(arg)) > 1:
                return self.unknown(res, "it adds a fixed number to each row")
            got = self.t.origin(scope, node)
            if isinstance(got, Unknown):
                return self.unknown(res, got.reason)
            if not got:
                return self.unknown(res, "it does not use a column from your files")
            sql = node.sql("duckdb")
            if isinstance(inner, exp.Count) and not distinct:
                sql = f"CASE WHEN {sql} IS NOT NULL THEN 1 END"
            elif sign < 0:
                sql = f"-({sql})"
            items.append(Item(sql, tuple(sorted(flat(got), key=lambda r: (r.alias, r.column))), got, node))

        values, rid_cols = {}, {}
        for item in items:
            for rid in item.ids:
                rid_cols.setdefault(rid, f"r{len(rid_cols)}")
        for rid, col in rid_cols.items():
            values[col] = f"{quote(rid.alias)}.{quote(rid.column)}"
        many = len(items) > 1
        for i, item in enumerate(items):
            v = item.value
            if many:  # a - b is blank when b is blank, and then a is not counted either
                values[f"w{i}"] = guarded(v)
                v = f"CASE WHEN ({whole}) IS NOT NULL THEN {v} END"
            values[f"v{i}"] = guarded(v)
        f, keys = self.frame(scope, values, **view)
        f = quote(f)

        if isinstance(inner, exp.Avg):
            res.value = self.one(f"SELECT avg(v0) FROM {f}")[0]
        elif distinct:
            fn = "count" if isinstance(inner, exp.Count) else "sum"
            by = f" GROUP BY {', '.join(keys)}" if keys else ""
            res.value = self.one(f"SELECT sum(v) FROM (SELECT {fn}(DISTINCT v0) v FROM {f}{by})")[0]
        else:
            res.value = self.one("SELECT " + " + ".join(
                f"coalesce(sum(v{i}), 0)" for i in range(len(items))) + f" FROM {f}")[0]
            if self.one(f"SELECT count(v0) FROM {f}")[0] == 0 and not isinstance(inner, exp.Count):
                res.value = None

        good = res.value
        for i, item in enumerate(items):
            chosen = self.identity(f, f"v{i}", keys, [frozenset(rid_cols[r] for r in t) for t in item.terms])
            if chosen is None:
                labels = " and ".join(sorted({scope.label_of(r) for r in item.ids}))
                return self.unknown(res, f"rows from {labels} repeat in different ways here")
            rid = item.ids[[rid_cols[r] for r in item.ids].index(chosen[0])]
            name = plain(item.node) if many else ""
            if distinct:
                good = self.distinct(res, scope, f, keys, chosen, inner)
            else:
                extra = self.repeats(res, scope, f, f"v{i}", keys, chosen, rid, inner, name)
                if extra is None:
                    return res
                good = (extra if isinstance(inner, exp.Avg) else
                        None if good is None else good - extra)
            if many:
                self.blanks(res, f, i, chosen, scope.label_of(rid), name)
            self.left_out(res, scope, rid, item, f, chosen, inner, distinct, cond, name)
        if any(x.kind in ("twice", "merged") for x in res.findings):
            res.once = good
        return res

    @staticmethod
    def unknown(res, reason) -> Result:
        res.status, res.reason, res.findings = "unknown", reason, []
        return res

    # -- counted twice --------------------------------------------------------------

    def identity(self, f, v, keys, terms):
        """The identity that should appear once per group. None when that is a judgement call."""
        cols = sorted(flat(terms))
        if len(cols) == 1:
            return cols
        used = f"FROM {f} WHERE {v} IS NOT NULL AND {v} <> 0"

        def repeats(ids):
            by = ", ".join(keys + ids)
            some = " OR ".join(f"{c} IS NOT NULL" for c in ids)
            return self.one(f"SELECT count(*) FROM (SELECT 1 {used} AND ({some}) GROUP BY {by} "
                            "HAVING count(*) > 1)")[0] > 0

        once = [c for c in cols if not repeats([c])]
        if all(set(term) & set(once) for term in terms):
            # Prefer the row that is always there: with a LEFT JOIN the other side can be blank.
            return [min(once, key=lambda c: self.one(f"SELECT count(*) {used} AND {c} IS NULL")[0])]
        return cols if repeats(cols) else None

    def repeats(self, res, scope, f, v, keys, ids, rid, inner, name):
        """Report repeats. Returns the surplus (for AVG: the corrected average), or None if unsure."""
        label = scope.label_of(rid)
        by = ", ".join(keys + ids)
        no_blank = " AND ".join(f"{c} IS NULL" for c in ids)
        used = f"FROM {f} WHERE {v} IS NOT NULL AND {v} <> 0"
        if self.one(f"SELECT count(*) {used} AND {no_blank}")[0]:
            self.unknown(res, f"some values are added where there is no {label} row")
            return None
        # A repeated AVG row matters even when its value is 0.
        if isinstance(inner, exp.Avg):
            used = f"FROM {f} WHERE {v} IS NOT NULL"
        self.t.run(f"CREATE OR REPLACE TEMP TABLE __miscount_rep AS SELECT {by}, count(*) n, sum({v}) s, "
                   f"min({v}) lo, max({v}) hi {used} GROUP BY {by}")
        again, extra, differs = self.one(
            "SELECT count(*) FILTER (n > 1), coalesce(sum(s - lo) FILTER (n > 1), 0), "
            "count(*) FILTER (n > 1 AND lo <> hi) FROM __miscount_rep")
        if differs:
            self.unknown(res, f"a repeated {label} row has a different value each time")
            return None
        prefix = f"{name}: " if name else ""
        if again:
            cause, partner = self.culprit(scope, rid)
            if partner and not name and isinstance(inner, exp.Sum):
                res.repeated_for = (label, partner)
            if isinstance(inner, exp.Avg):
                text = f"{prefix}{rows(again, label, "are")} {cause}, which shifts the average"
            else:
                text = f"{prefix}{rows(again, label, "are")} {cause}"
            res.add("twice", text, None if isinstance(inner, exp.Avg) else extra)
            if keys and not isinstance(inner, exp.Avg):
                worst = self.t.run(f"SELECT {', '.join(keys)}, sum(s - lo) x FROM __miscount_rep WHERE n > 1 "
                                   f"GROUP BY {', '.join(keys)} ORDER BY abs(x) DESC, {', '.join(keys)}").fetchall()
                shown = "; ".join(f"{', '.join(show(k) for k in w[:-1])}: {num(w[-1])}" for w in worst[:3])
                more = f"; and {len(worst) - 3} more groups" if len(worst) > 3 else ""
                res.add("note", f"By group: {shown}{more}")
        if keys and not isinstance(inner, exp.Avg):
            many, over = self.one(
                f"SELECT count(*), coalesce(sum(t - lo), 0) FROM (SELECT {', '.join(ids)}, sum(lo) t, min(lo) lo, "
                f"count(*) n, count(DISTINCT lo) d FROM __miscount_rep GROUP BY {', '.join(ids)}) WHERE n > 1 AND d = 1")
            if many:
                res.add("overlap", f"{prefix}{rows(many, label, "are")} in more than one group. "
                                   "Each group can be right, but do not add the groups together", over)
        if isinstance(inner, exp.Avg):
            return self.one("SELECT avg(lo) FROM __miscount_rep")[0]
        return extra

    def distinct(self, res, scope, f, keys, ids, inner):
        if isinstance(inner, exp.Count):
            return res.value
        by = ", ".join(keys + ids)
        by_group = ", ".join(keys) or "()"
        should, lost = self.one(
            f"SELECT sum(a), sum(a - b) FROM (SELECT sum(lo) a, sum(DISTINCT lo) b FROM "
            f"(SELECT {by}, any_value(v0) lo FROM {f} WHERE v0 IS NOT NULL GROUP BY {by}) "
            f"GROUP BY {by_group})") if keys else self.one(
            f"SELECT sum(lo), sum(lo) - sum(DISTINCT lo) FROM (SELECT any_value(v0) lo FROM {f} "
            f"WHERE v0 IS NOT NULL GROUP BY {by})")
        if lost and abs(float(lost)) > 1e-9:
            res.add("merged", "DISTINCT treats different rows with the same value as one row", lost)
        return should

    def blanks(self, res, f, i, ids, label, name):
        by = ", ".join(ids)
        n, lost = self.one(f"SELECT count(*), sum(w) FROM (SELECT {by}, any_value(w{i}) w FROM {f} "
                           f"GROUP BY {by} HAVING count(v{i}) = 0 AND any_value(w{i}) <> 0)")
        if n:
            res.add("blank", f"{name}: {rows(n, label, "are")} skipped because another part of the sum is blank", lost)

    # -- left out ---------------------------------------------------------------------

    def steps(self, scope: Scope, rid: Rid):
        """How often each row of `rid` appears after each join: [(join, table of (id, n))]."""
        start = scope.index(rid.alias)
        for s in scope.sources[1:]:
            on = s.join.args.get("on")
            if s.join.args.get("using") or (on is None and not explicit_cross(s.join)):
                return None  # FROM a, b WHERE ...: the join and the filter cannot be told apart
        if scope.select.args.get("laterals"):
            return None
        keep = " AND ".join(f"({c.sql('duckdb')})" for c in self.own_filters(scope, rid.alias)) or "true"
        ref = f"{quote(rid.alias)}.{quote(rid.column)}"
        source = scope.relation(rid.alias)
        first = f"SELECT {ref} id, count(*) n FROM {quote(source.name)} AS {quote(rid.alias)} " \
                f"WHERE {keep} AND {ref} IS NOT NULL GROUP BY 1"
        out = [(None, self.temp(first))]
        from_ = scope.select.args.get("from_") or scope.select.args.get("from")
        for k in range(max(start, 1), len(scope.sources)):
            joins = " ".join(s.join.sql("duckdb") if s.join.sql("duckdb").strip()[0] != ","
                             else f"CROSS JOIN {s.join.this.sql('duckdb')}" for s in scope.sources[1:k + 1])
            sql = f"SELECT {ref} id, count(*) n {from_.sql('duckdb')} {joins} " \
                  f"WHERE {keep} AND {ref} IS NOT NULL GROUP BY 1"
            out.append((scope.sources[k], self.temp(sql)))
        return out

    def temp(self, sql) -> str:
        name = self.t.fresh()
        self.t.run(f"CREATE OR REPLACE TEMP TABLE {quote(name)} AS {sql}")
        return quote(name)

    def own_filters(self, scope, alias):
        """Conditions that only look at this table. Rows they remove were left out on purpose."""
        aliases = {s.alias for s in scope.sources}
        conds = []
        where = scope.select.args.get("where")
        if where is not None:
            conds += list(where.this.flatten() if isinstance(where.this, exp.And) else [where.this])
        me = scope.sources[scope.index(alias)]
        if me.join is not None and me.join.args.get("on") is not None and me.join.side not in ("RIGHT", "FULL"):
            on = me.join.args["on"]
            conds += list(on.flatten() if isinstance(on, exp.And) else [on])
        out = []
        for c in conds:
            used = {col.table for col in c.find_all(exp.Column)}
            if alias in used and not (used & aliases) - {alias} and not c.find(exp.Window):
                out.append(c)
        return out

    def culprit(self, scope: Scope, rid: Rid) -> tuple[str, str]:
        """("repeated by the join to payments", "payments"). The name is "" when it is not one join."""
        steps = self.steps(scope, rid)
        if steps is None:
            return "repeated by a join", ""
        if self.one(f"SELECT coalesce(max(n), 0) FROM {steps[0][1]}")[0] > 1:
            rel = scope.relation(rid.alias)
            if rel.scope is not None and rid.column in rel.inner:
                text, partner = self.culprit(rel.scope, rel.inner[rid.column])
                return f"{text} in {rel.label}", partner
            return f"repeated in {rel.label}", ""
        names = []
        for (_, before), (src, after) in zip(steps, steps[1:]):
            if self.one(f"SELECT count(*) FROM {after} a JOIN {before} b USING (id) WHERE a.n > b.n")[0]:
                names.append(others(scope, src, rid))
        return f"repeated by the join to {' and '.join(names)}", names[0] if len(names) == 1 else ""

    def left_out(self, res, scope, rid, item, f, ids, inner, distinct, cond, name):
        label = scope.label_of(rid)
        prefix = f"{name}: " if name else ""
        steps = self.steps(scope, rid)
        source = scope.relation(rid.alias)
        if steps is None:
            total = self.one(f"SELECT count(DISTINCT {quote(rid.column)}) FROM {quote(source.name)}")[0]
            kept = self.one(f"SELECT count(DISTINCT {ids[0]}) FROM {f}")[0]
            if total > kept:
                res.add("note", f"{prefix}{rows(total - kept, label, "are")} not used. The query joins tables with "
                                "commas, so Miscount cannot tell if a join or a filter removed them")
            return
        for (_, before), (src, after) in zip(steps, steps[1:]):
            lost = f"SELECT id FROM {before} WHERE id NOT IN (SELECT id FROM {after})"
            n = self.one(f"SELECT count(*) FROM ({lost})")[0]
            if not n:
                continue
            alias_only = {c.table for c in item.node.find_all(exp.Column)} <= {rid.alias} and \
                (cond is None or {c.table for c in cond.find_all(exp.Column)} <= {rid.alias})
            amount = None
            if alias_only and not distinct and not isinstance(inner, exp.Avg):
                v = item.value if cond is None else f"CASE WHEN {cond.sql('duckdb')} THEN {item.value} END"
                amount = self.one(
                    f"SELECT sum(v) FROM (SELECT any_value({v}) v FROM {quote(source.name)} AS {quote(rid.alias)} "
                    f"WHERE {quote(rid.alias)}.{quote(rid.column)} IN ({lost}) "
                    f"GROUP BY {quote(rid.alias)}.{quote(rid.column)})")[0]
                if not amount:
                    continue  # these rows would have added nothing
                if amount == n:
                    amount = None  # a count: the text already says it
            if src.join.kind in ("SEMI", "ANTI"):
                res.add("note", f"{prefix}{rows(n, label, "are")} removed by {describe(src)}, as asked")
            else:
                res.add("left_out", f"{prefix}{rows(n, label, "have")} no match in {others(scope, src, rid)}", amount)
                self.dropped.add((id(scope), rid.alias))
        self.earlier(res, scope, rid, prefix, distinct)
        eligible = self.one(f"SELECT count(*) FROM {steps[-1][1]}")[0]
        everything = self.one(f"SELECT count(DISTINCT {quote(rid.column)}) FROM {quote(source.name)}")[0]
        first = self.one(f"SELECT count(*) FROM {steps[0][1]}")[0]
        kept = self.one(f"SELECT count(DISTINCT {ids[0]}) FROM {f}")[0]
        filtered = (everything - first) + max(eligible - kept, 0)
        if filtered and not kept:
            # A count of 0 speaks for itself, and checks for bad rows hope for it. An empty SUM is blank.
            res.add("note" if res.value == 0 else "empty", f"{prefix}Your filters remove every {label} row")
        elif filtered:
            res.add("note", f"{prefix}Your filters leave out {rows(filtered, label)}")

    def earlier(self, res, scope, rid, prefix, distinct):
        """Rows that a join inside a WITH block or subquery had already dropped."""
        rel = scope.relation(rid.alias)
        if rel.scope is None or rid.column not in rel.inner:
            return
        inner = rel.inner[rid.column]
        steps = self.steps(rel.scope, inner)
        label = rel.ids[rid.column]
        for (_, before), (src, after) in zip(steps or [], (steps or [])[1:]):
            n = self.one(f"SELECT count(*) FROM {before} WHERE id NOT IN (SELECT id FROM {after})")[0]
            if n and src.join.kind not in ("SEMI", "ANTI"):
                res.add("left_out", f"{prefix}{rows(n, label, "have")} no match in "
                                    f"{others(rel.scope, src, inner)} (inside {rel.label})")
        self.earlier(res, rel.scope, inner, prefix, distinct)

    # -- COUNT(*) -----------------------------------------------------------------------

    def counting(self, scope, res, value, view) -> Result:
        """COUNT(*) and friends count joined rows. Say which rows those are, and which are missing."""
        rids = [Rid(s.alias, c) for s in scope.sources if s.relation is not None and
                (s.join is None or s.join.kind not in ("SEMI", "ANTI")) for c in s.relation.ids]
        if not rids:
            return self.unknown(res, "it does not count rows from your files")
        names = {f"r{i}": f"{quote(r.alias)}.{quote(r.column)}" for i, r in enumerate(rids)}
        f, _ = self.frame(scope, {**names, "v0": value}, **view)
        f = quote(f)
        res.value, n = self.one(f"SELECT coalesce(sum(v0), 0), count(*) FILTER (v0 <> 0) FROM {f}")
        counts = [self.one(f"SELECT count(r{i}), count(DISTINCT r{i}) FROM {f} WHERE v0 <> 0")
                  for i in range(len(rids))]
        single = [i for i, (some, d) in enumerate(counts) if some == d == n]
        repeated = [(scope.label_of(r), d) for r, (some, d) in zip(rids, counts) if some > d]
        if single:
            # Rows that came through a WITH block are followed back to the file they came from.
            i = next((i for i in single if rids[i].column != "rowid"), single[0])
            node = exp.maybe_parse(value, dialect="duckdb")
            item = Item(value, (rids[i],), frozenset(), node)
            self.left_out(res, scope, rids[i], item, f, [f"r{i}"], None, False, None, "")
        if repeated:
            what = rows(n, scope.label_of(rids[single[0]])) if single else f"{n:,} joined rows"
            others_ = " or ".join(f"{d:,} from {label}" for label, d in repeated)
            res.add("note", f"This counts {what}, not {others_}")
        if repeated and res.status == "ok":
            res.status = "info"
        return res


def explicit_cross(join) -> bool:
    return (join.kind or "").upper() == "CROSS"


def describe(src) -> str:
    table = src.relation.label if src.relation else src.alias
    how = " ".join(x for x in (src.join.side, src.join.kind if src.join.kind != "OUTER" else "") if x)
    return f"{(how + ' ') if how else ''}JOIN {table or 'UNNEST'}"


def others(scope, src, rid) -> str:
    """The table a row found no match in: the joined one, or the ones before it."""
    if src.alias != rid.alias:
        return src.relation.label if src.relation else src.alias
    before = scope.sources[:scope.index(src.alias)]
    return " and ".join(s.relation.label if s.relation else s.alias for s in before)


def show(x) -> str:
    if x is None:
        return "(blank)"
    text = str(x)
    return text.removesuffix(" 00:00:00")
