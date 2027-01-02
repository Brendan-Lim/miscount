"""Follow every row from the data files to the query's totals.

A total is wrong in two common ways: a join repeats a row, so its value is added
again, or a join drops a row, so its value is never added. Neither can be seen in
the SQL alone. Both can be measured if each row keeps an identity on its way
through WITH blocks, subqueries and joins. That is what this file does.

- A `Relation` is a table, or the stored result of a WITH block or subquery.
- An identity (`Rid`) is a column that says which source row a row came from.
- `Relation.cols` maps each column to its terms, or to an `Unknown` with the reason
  why it cannot be followed. A term is a set of identities that multiply each other:
  `price * qty - refund` has the terms {items} and {refunds}, and `qty * products.price`
  has the one term {items, products}. A term is counted right when at least one of its
  identities appears once: a price list may repeat, the items may not.
"""
from __future__ import annotations

import itertools
import re
from dataclasses import dataclass, field

import duckdb
from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.qualify import qualify

from .load import Problem, quote


@dataclass(frozen=True)
class Rid:
    alias: str   # the relation's alias inside the SELECT
    column: str  # the identity column of that relation


@dataclass(frozen=True)
class Unknown:
    reason: str


@dataclass
class Relation:
    name: str                # physical table
    label: str               # what the user calls it
    cols: dict               # output column -> set of terms (sets of identity columns), or Unknown
    ids: dict                # identity column -> label of the rows it identifies
    scope: "Scope | None" = None             # the SELECT that made it, if rows passed through
    inner: dict = field(default_factory=dict)  # identity column -> Rid inside that scope
    built_on: list = field(default_factory=list)  # the SELECTs with totals that this came from


@dataclass
class Source:
    alias: str
    relation: Relation | None  # None for UNNEST and similar
    join: exp.Join | None


@dataclass
class Scope:
    select: exp.Select
    sources: list
    label: str  # "" for the main query

    @property
    def built_on(self) -> list:
        return [s for x in self.sources if x.relation is not None for s in x.relation.built_on]

    @property
    def has_totals(self) -> bool:
        return bool(totals(self.select))

    def relation(self, alias: str) -> Relation | None:
        return next((s.relation for s in self.sources if s.alias == alias), None)

    def index(self, alias: str) -> int:
        return next(i for i, s in enumerate(self.sources) if s.alias == alias)

    def label_of(self, rid: Rid) -> str:
        return self.relation(rid.alias).ids[rid.column]


ROWID = frozenset([frozenset(["rowid"])])  # the value belongs to this relation's own rows


def table(name: str) -> exp.Table:
    """Not exp.to_table, which reads orders.2024 as the table 2024 in the schema orders."""
    return exp.Table(this=exp.to_identifier(name, quoted=True))


def flat(terms) -> frozenset:
    return frozenset().union(*terms)


def own(node, *types):
    """Descendants of the given types, without looking inside subqueries."""
    out, todo = [], [node]
    while todo:
        n = todo.pop()
        if isinstance(n, types):
            out.append(n)
        for child in n.iter_expressions():
            if not isinstance(child, (exp.Query, exp.Subquery)):
                todo.append(child)
    return out


def windowed(window):
    """The function a window runs: COUNT in COUNT(x) FILTER (...) OVER (...)."""
    f = window.this
    while isinstance(f, (exp.IgnoreNulls, exp.RespectNulls, exp.Filter)):
        f = f.this
    return f


def aggregates(node):
    """Aggregates that work on this SELECT's groups. A window function is not one, but in
    SUM(SUM(x)) OVER (ORDER BY SUM(y)) the inner SUM(x) and SUM(y) are."""
    out, todo = [], [node]
    while todo:
        n = todo.pop(0)
        if isinstance(n, (exp.Query, exp.Subquery)):
            continue
        if isinstance(n, exp.Window):
            todo.extend(windowed(n).iter_expressions())
            todo.extend(c for c in n.iter_expressions() if c is not n.this)
        elif isinstance(n, exp.AggFunc) or (isinstance(n, exp.Filter) and isinstance(n.this, exp.AggFunc)):
            out.append(n)
        else:
            todo.extend(n.iter_expressions())
    return out


# Window functions that pick or number rows. They do not add anything up.
NOT_TOTALS = (exp.RowNumber, exp.Rank, exp.DenseRank, exp.PercentRank, exp.CumeDist, exp.Ntile, exp.Lag, exp.Lead,
              exp.FirstValue, exp.LastValue, exp.NthValue, exp.Min, exp.Max, exp.AnyValue)


def window_totals(node, grouped: bool, include_nested=False):
    """Running totals and shares, such as SUM(x) OVER (...)."""
    out = []
    for w in own(node, exp.Window):
        inner = windowed(w)
        if isinstance(inner, NOT_TOTALS) or not isinstance(inner, exp.AggFunc):
            continue
        if include_nested or not (grouped and any(aggregates(c) for c in inner.iter_expressions())):
            out.append(w)
    return out


def totals(select) -> list:
    """Every total in this SELECT, wherever it is: [(part, node)]. Subqueries are SELECTs of their own."""
    grouped = select.args.get("group") is not None or any(aggregates(e) for e in select.expressions)
    out = []
    places = [("", e) for e in select.expressions]
    places += [(part, select.args[key]) for key, part in (("having", "HAVING"), ("qualify", ""), ("order", ""))
               if select.args.get(key) is not None]
    for part, node in places:
        out += [(part, a) for a in aggregates(node)] + [(part, w) for w in window_totals(node, grouped, include_nested=rollup_base_keys(select) is not None)]
    return out


def group_keys(select) -> list:
    group = select.args.get("group")
    if group is None:
        return []
    if group.args.get("all"):  # GROUP BY ALL
        return [e.unalias() for e in select.expressions if not aggregates(e)]
    return list(group.expressions)


def join_labels(*labels) -> str:
    return " > ".join(x for x in labels if x)


def has_subtotals(select) -> bool:
    """GROUP BY ROLLUP, CUBE or GROUPING SETS: every row is in several groups on purpose."""
    group = select.args.get("group")
    return group is not None and (group.find(exp.Rollup, exp.Cube, exp.GroupingSets) is not None or
                                  any(group.args.get(k) for k in ("rollup", "cube", "grouping_sets")))


def rollup_base_keys(select) -> list | None:
    """The fixed keys of a simple ROLLUP; its coarsest level contains every subtotal."""
    group = select.args.get("group")
    if group is None or select.args.get("having") is not None or group.args.get("all"):
        return None
    if (group.find(exp.Cube, exp.GroupingSets) is not None or
            group.args.get("cube") or group.args.get("grouping_sets")):
        return None
    inline = [e for e in group.expressions if isinstance(e, exp.Rollup)]
    suffix = group.args.get("rollup") or []
    if len(inline) == 1 and not suffix:
        base = [e for e in group.expressions if e is not inline[0]]
        rolled = inline[0].expressions
    elif not inline and len(suffix) == 1 and not suffix[0].expressions:
        base, rolled = [], group.expressions  # Spark: GROUP BY a, b WITH ROLLUP
    else:
        return None
    if not rolled or any(e.find(exp.Rollup, exp.Cube, exp.GroupingSets, exp.Tuple) is not None
                         for e in [*base, *rolled]):
        return None
    return base


def value_parts(node):
    """The parts of an expression that supply its value (a CASE condition does not)."""
    if isinstance(node, exp.Case):
        parts = [i.args["true"] for i in node.args.get("ifs") or []]
        if node.args.get("default") is not None:
            parts.append(node.args["default"])
        return parts
    if isinstance(node, exp.If):
        return [x for x in (node.args.get("true"), node.args.get("false")) if x is not None]
    return list(node.iter_expressions())


class Tracer:
    def __init__(self, con, schema: dict):
        self.con = con
        self.schema = schema
        self.count = itertools.count(1)
        self.base = {}
        self.scopes: list[Scope] = []  # every SELECT with a total in it, inner ones first
        self.skipped: list = []        # totals Miscount cannot check: (where, node, reason)
        for table, columns in schema.items():
            self.base[table] = Relation(table, table, {c: ROWID for c in columns}, {"rowid": table})

    # -- plumbing ---------------------------------------------------------------

    def run(self, sql: str):
        try:
            return self.con.execute(sql)
        except duckdb.Error as e:
            text = str(e).splitlines()[0]
            hint = " A column of numbers may have been read as text, because of a symbol such as $ or a comma, or " \
                   "because the file has no rows." if "VARCHAR" in text and "No function matches" in text else ""
            raise Problem(f"The database could not run this query: {text}{hint}") from e

    def fresh(self) -> str:
        return f"__miscount_{next(self.count)}"

    def prepare(self, tree):
        """Give every column its table name, expand *, and turn USING into ON."""
        known = {n for [n] in self.con.execute(
            "SELECT DISTINCT function_name FROM duckdb_functions() WHERE function_type = 'aggregate'").fetchall()}
        for f in list(tree.find_all(exp.Anonymous)):  # sqlglot does not know that PRODUCT(x) is a total
            if f.name.lower() in known:
                f.replace(exp.AnonymousAggFunc(this=f.name, expressions=f.expressions))
        try:
            return qualify(tree, schema=self.schema, dialect="duckdb")
        except SqlglotError as e:
            raise Problem(f"Could not match the query to your files: {str(e).splitlines()[0]}") from e

    # -- relations --------------------------------------------------------------

    def query(self, node, env: dict, label: str) -> None:
        """Trace the main query (its result is not stored)."""
        env, node = self.with_blocks(node, env)
        if isinstance(node, exp.Subquery):
            return self.query(node.this, env, label)
        if isinstance(node, exp.SetOperation):
            self.query(node.this, env, label)
            self.query(node.expression, env, label)
            return
        if not isinstance(node, exp.Select):
            raise Problem("Miscount only reads SELECT queries.")
        self.open_scope(node, env, label)

    def with_blocks(self, node, env: dict):
        with_ = node.args.get("with_") or node.args.get("with")
        if with_ is None:
            return env, node
        node = node.copy()
        with_ = node.args.get("with_") or node.args.get("with")
        node.set("with_" if "with_" in node.args else "with", None)
        env = dict(env)
        if with_.args.get("recursive"):
            for cte in with_.expressions:
                body = exp.select("*").from_(table(cte.alias))
                body.set("with_", with_.copy())
                env[cte.alias] = self.opaque(body, env, cte.alias, "it is a recursive WITH block")
            return env, node
        for cte in with_.expressions:
            env[cte.alias] = self.store(cte.this, env, cte.alias)
        return env, node

    def store(self, node, env: dict, label: str) -> Relation:
        """Run a WITH block or subquery once, keep the result, and remember where its rows came from."""
        env, node = self.with_blocks(node, env)
        if isinstance(node, exp.Subquery) and not node.args.get("joins"):
            return self.store(node.this, env, label)
        if isinstance(node, exp.SetOperation):
            return self.store_union(node, env, label)
        if not isinstance(node, exp.Select):
            return self.opaque(node, env, label, "Miscount cannot follow rows through it")
        return self.store_select(node, env, label)

    def opaque(self, node, env, label, why) -> Relation:
        self.skip(node, label, f"{why} ({label})")
        name = self.fresh()
        self.run(f"CREATE OR REPLACE TEMP TABLE {quote(name)} AS {self.rename(node.copy(), env).sql('duckdb')}")
        cols = [r[0] for r in self.run(f"DESCRIBE {quote(name)}").fetchall()]
        return Relation(name, label, {c: Unknown(f"{why} ({label})") for c in cols}, {"rowid": label})

    def rename(self, node, env):
        """Point table names inside leftover subqueries (WHERE x IN (SELECT ...)) at stored results."""
        inner = {c.alias for w in node.find_all(exp.With) for c in w.expressions}
        for t in list(node.find_all(exp.Table)):
            if t.name in env and t.name not in inner and not t.db:
                alias = t.alias or t.name
                new = table(env[t.name].name)
                new.set("alias", exp.TableAlias(this=exp.to_identifier(alias, quoted=True)))
                for key in ("joins", "sample", "pivots"):
                    if t.args.get(key):
                        new.set(key, t.args[key])
                t.replace(new)
        return node

    # -- one SELECT -------------------------------------------------------------

    def open_scope(self, select, env, label) -> Scope:
        select = select.copy()
        sources = []
        from_ = select.args.get("from_") or select.args.get("from")
        items = ([(from_.this, None)] if from_ is not None else [])
        items += [(j.this, j) for j in select.args.get("joins") or []]
        for node, join in items:
            sources.append(self.source(node, join, env, label))
        self.look_inside(select, env, label)
        # Anything still pointing at a WITH block sits in one of those inner queries.
        self.rename(select, env)
        scope = Scope(select, sources, label)
        if scope.has_totals:
            self.scopes.append(scope)
        return scope

    def look_inside(self, select, env, label) -> None:
        """Trace the queries inside SELECT, WHERE, HAVING, ORDER BY and ON. Their totals matter too."""
        places = [("SELECT", e) for e in select.expressions]
        places += [(name, select.args[key]) for key, name in
                   (("where", "WHERE"), ("having", "HAVING"), ("qualify", "QUALIFY"), ("order", "ORDER BY"))
                   if select.args.get(key) is not None]
        places += [("JOIN", j.args["on"]) for j in select.args.get("joins") or [] if j.args.get("on") is not None]
        for part, node in places:
            for query in outer_queries(node):
                where = join_labels(label, f"a subquery in {part}")
                if query.find(exp.AggFunc) is None:
                    continue
                if self.is_correlated(query):
                    self.skip(query, where, "it runs again for each row of the query around it")
                else:
                    self.query(query.copy(), env, where)

    def skip(self, node, where, reason) -> None:
        for select in node.find_all(exp.Select):
            self.skipped += [(where, total, reason) for _, total in totals(select)]

    def source(self, node, join, env, label) -> Source:
        alias = node.alias_or_name
        lateral = isinstance(node, (exp.Lateral, exp.Unnest)) or not isinstance(node, (exp.Table, exp.Subquery))
        if lateral or (isinstance(node, exp.Table) and not isinstance(node.this, exp.Identifier)):
            for query in outer_queries(node):
                self.skip(query, join_labels(label, alias), "it runs again for each row of the query around it")
            return Source(alias, None, join)
        if isinstance(node, exp.Table):
            rel = env.get(node.name) if not node.db else None
            rel = rel or self.base.get(node.name)
            if rel is None:
                raise Problem(f"The query uses the table {node.name}, but there is no file with that name.")
            extra = node.args.get("pivots") or node.args.get("sample")
        else:
            # sqlglot names an unnamed subquery _0
            inner = join_labels(label, "a subquery in FROM" if re.fullmatch(r"_\d+", alias) else alias)
            if self.is_correlated(node.this):
                self.skip(node.this, inner, "it runs again for each row of the query around it")
                return Source(alias, None, join)
            rel = self.store(node.this, env, inner)
            extra = node.args.get("pivots") or node.args.get("sample")
        if extra:
            for pivot in node.args.get("pivots") or []:
                self.skipped += [(label, a, "it is inside a PIVOT") for a in aggregates(pivot)]
            return Source(alias, None, join)
        stored = table(rel.name)
        stored.set("alias", exp.TableAlias(this=exp.to_identifier(alias, quoted=True)))
        node.replace(stored)
        return Source(alias, rel, join)

    @staticmethod
    def is_correlated(query) -> bool:
        known = {t.alias_or_name for t in query.find_all(exp.Table, exp.Subquery, exp.Unnest, exp.Lateral)}
        known |= {c.alias for c in query.find_all(exp.CTE)}
        return any(c.table and c.table not in known for c in query.find_all(exp.Column))

    # -- where a value comes from -----------------------------------------------

    def origin(self, scope: Scope, node):
        """The terms of a value (see the top of this file), or Unknown."""
        if isinstance(node, exp.Column):
            rel = scope.relation(node.table)
            if rel is None:
                return Unknown(f"{plain(node)} does not come from a table Miscount can follow")
            got = rel.cols.get(node.name)
            if got is None:
                return Unknown(f"{plain(node)} could not be followed")
            if isinstance(got, Unknown):
                return got
            return frozenset(frozenset(Rid(node.table, c) for c in term) for term in got)
        if isinstance(node, (exp.Query, exp.Subquery)):
            return Unknown("it uses a subquery as a value")
        if isinstance(node, exp.Window):
            return Unknown("it uses a window function")
        sides = []
        for part in value_parts(node):
            got = self.origin(scope, part)
            if isinstance(got, Unknown):
                return got
            if got:
                sides.append(got)
        if isinstance(node, (exp.Mul, exp.Div)) and len(sides) == 2:
            return frozenset(a | b for a in sides[0] for b in sides[1])
        return frozenset().union(*sides)

    # -- storing results with identities ----------------------------------------

    def store_select(self, select, env, label) -> Relation:
        scope = self.open_scope(select, env, label)
        select = scope.select
        group = select.args.get("group")
        grouped = group is not None or any(aggregates(e) for e in select.expressions)
        distinct = select.args.get("distinct")
        if has_subtotals(select) or (distinct is not None and (distinct.args.get("on") or grouped or select.args.get("limit"))):
            return self.finish_whole(select, scope, label)

        keyed = grouped or distinct is not None  # several rows become one
        wanted: dict[Rid, str] = {}
        cols = {}
        for e in select.expressions:
            name = e.alias_or_name
            if grouped and aggregates(e):
                cols[name] = ROWID
                continue
            got = self.origin(scope, e)
            if isinstance(got, Unknown):
                cols[name] = got
                continue
            for rid in sorted(flat(got), key=str):
                wanted.setdefault(rid, f"__rid_{len(wanted)}")
            cols[name] = frozenset(frozenset(wanted[r] for r in term) for term in got)

        out = self.fresh()
        body = select.copy()
        if keyed and not grouped:  # SELECT DISTINCT a, b  ->  SELECT a, b ... GROUP BY a, b
            body.set("distinct", None)
            body.set("group", exp.Group(expressions=[e.unalias().copy() for e in select.expressions]))
        extra = []
        for rid, col in wanted.items():
            ref = f"{quote(rid.alias)}.{quote(rid.column)}"
            if keyed:
                extra += [f"min({ref}) AS {quote(col)}", f"count(DISTINCT {ref}) AS {quote(col + '_n')}"]
            else:
                extra.append(f"{ref} AS {quote(col)}")
        for text in extra:
            body.append("expressions", exp.maybe_parse(text, dialect="duckdb"))
        self.run(f"CREATE OR REPLACE TEMP TABLE {quote(out)} AS {body.sql('duckdb')}")

        ids = {"rowid": label}
        for rid, col in wanted.items():
            ids[col] = scope.label_of(rid)
        if keyed:
            for rid, col in wanted.items():
                merged = self.run(f"SELECT max({quote(col + '_n')}) FROM {quote(out)}").fetchone()[0]
                if merged is not None and merged > 1:
                    how = "GROUP BY" if grouped else "DISTINCT"
                    why = Unknown(f"{label} merges several {ids[col]} rows into one ({how})")
                    cols = {n: (why if not isinstance(c, Unknown) and col in flat(c) else c) for n, c in cols.items()}
        return Relation(out, label, cols, ids, scope, {c: r for r, c in wanted.items()},
                        came_from(scope))

    def finish_whole(self, select, scope, label) -> Relation:
        name = self.fresh()
        self.run(f"CREATE OR REPLACE TEMP TABLE {quote(name)} AS {select.sql('duckdb')}")
        cols = {}
        for e in select.expressions:
            summed = bool(aggregates(e)) and select.args.get("distinct") is None and not has_subtotals(select)
            cols[e.alias_or_name] = (ROWID if summed else
                                     Unknown(f"Miscount cannot follow rows through {label}"))
        return Relation(name, label, cols, {"rowid": label}, built_on=came_from(scope))

    def store_union(self, node, env, label) -> Relation:
        """Each column is judged on its own: one that cannot be followed does not spoil the rest."""
        parts, removes, built_on = [], None, []

        def visit(n):
            nonlocal removes
            if isinstance(n, exp.SetOperation) and not (n.args.get("with_") or n.args.get("with")):
                left, right = visit(n.this), visit(n.expression)
                new = n.copy()
                new.set("this", left)
                new.set("expression", right)
                if not (isinstance(n, exp.Union) and not n.args.get("distinct")):
                    removes = Unknown(f"{label} removes matching rows ({n.key.upper()})")
                return new
            if isinstance(n, exp.Subquery) and isinstance(n.this, exp.SetOperation):
                return exp.Subquery(this=visit(n.this))
            rel = self.store(n, env, label)
            built_on.extend(rel.built_on)
            parts.append([self.union_column(rel, c, label) for c in rel.cols])
            names = ", ".join(quote(c) for c in rel.cols)
            return exp.maybe_parse(f"SELECT {names} FROM {quote(rel.name)}", dialect="duckdb")

        tree = visit(node)
        name = self.fresh()
        self.run(f"CREATE OR REPLACE TEMP TABLE {quote(name)} AS {tree.sql('duckdb')}")
        cols = [r[0] for r in self.run(f"DESCRIBE {quote(name)}").fetchall()]
        return Relation(name, label, {
            c: removes or next((u for u in column if isinstance(u, Unknown)), ROWID)
            for c, column in zip(cols, zip(*parts))}, {"rowid": label}, built_on=built_on)

    def union_column(self, rel, col, label):
        terms = rel.cols[col]
        if isinstance(terms, Unknown):
            return terms
        for term in terms:
            if "rowid" not in term and not any(self.appears_once(rel, c) for c in term):
                what = " and ".join(sorted({rel.ids[c] for c in term}))
                return Unknown(f"{label} already repeats {what} rows before its UNION")
        return ROWID

    def appears_once(self, rel, col) -> bool:
        n, distinct = self.run(f"SELECT count({quote(col)}), count(DISTINCT {quote(col)}) "
                               f"FROM {quote(rel.name)}").fetchone()
        return n == distinct


def outer_queries(node) -> list:
    """The queries directly inside an expression, not the ones inside those."""
    if isinstance(node, (exp.Query, exp.Subquery)):
        return [node]
    return [q for child in node.iter_expressions() for q in outer_queries(child)]


def came_from(scope: Scope) -> list:
    return scope.built_on + ([scope] if scope.has_totals else [])


def plain(node) -> str:
    """SQL as a person would write it, without the quotes added on the way."""
    node = node.copy()
    for i in node.find_all(exp.Identifier):
        if i.name.replace("_", "a").isalnum():
            i.set("quoted", False)
    return node.sql("duckdb")
