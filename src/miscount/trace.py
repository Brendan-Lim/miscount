"""Follow every row from the data files to the query's totals.

A total is wrong in two common ways: a join repeats a row, so its value is added
again, or a join drops a row, so its value is never added. Neither can be seen in
the SQL alone. Both can be measured if each row keeps an identity on its way
through WITH blocks, subqueries and joins. That is what this file does.

- A `Relation` is a table, or the stored result of a WITH block or subquery.
- An identity (`Rid`) is a column that says which source row a row came from.
- `Trace.cols` maps each output column to the identities its value came from,
  or to an `Unknown` with the reason why it cannot be followed.
"""
from __future__ import annotations

import itertools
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
    cols: dict               # output column -> frozenset of identity columns, or Unknown
    ids: dict                # identity column -> label of the rows it identifies
    mixed: set = field(default_factory=set)  # columns whose identities were added together
    scope: "Scope | None" = None             # the SELECT that made it, if rows passed through
    inner: dict = field(default_factory=dict)  # identity column -> Rid inside that scope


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

    def relation(self, alias: str) -> Relation | None:
        return next((s.relation for s in self.sources if s.alias == alias), None)

    def index(self, alias: str) -> int:
        return next(i for i, s in enumerate(self.sources) if s.alias == alias)

    def label_of(self, rid: Rid) -> str:
        return self.relation(rid.alias).ids[rid.column]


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


def aggregates(node):
    """Aggregates that work on this SELECT's groups: outermost only, no window functions."""
    out, todo = [], [node]
    while todo:
        n = todo.pop(0)
        if isinstance(n, (exp.Window, exp.Query, exp.Subquery)):
            if isinstance(n, exp.Window):  # SUM(SUM(x)) OVER (...) has a real SUM(x) inside
                todo.extend(c for a in n.this.iter_expressions() for c in [a])
            continue
        if isinstance(n, exp.Filter) and isinstance(n.this, exp.AggFunc):
            out.append(n)
            continue
        if isinstance(n, exp.AggFunc):
            out.append(n)
            continue
        todo.extend(n.iter_expressions())
    return out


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
        for table, columns in schema.items():
            rid = frozenset(["rowid"])
            self.base[table] = Relation(table, table, {c: rid for c in columns}, {"rowid": table})

    # -- plumbing ---------------------------------------------------------------

    def run(self, sql: str):
        try:
            return self.con.execute(sql)
        except duckdb.Error as e:
            raise Problem(f"The database could not run this query: {str(e).splitlines()[0]}") from e

    def fresh(self) -> str:
        return f"__miscount_{next(self.count)}"

    def prepare(self, tree):
        """Give every column its table name, expand *, and turn USING into ON."""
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
                body = exp.select("*").from_(exp.to_table(cte.alias, quoted=True))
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
        name = self.fresh()
        self.run(f"CREATE TEMP TABLE {quote(name)} AS {self.rename(node.copy(), env).sql('duckdb')}")
        cols = [r[0] for r in self.run(f"DESCRIBE {quote(name)}").fetchall()]
        return Relation(name, label, {c: Unknown(f"{why} ({label})") for c in cols}, {"rowid": label})

    def rename(self, node, env):
        """Point table names inside leftover subqueries (WHERE x IN (SELECT ...)) at stored results."""
        inner = {c.alias for w in node.find_all(exp.With) for c in w.expressions}
        for t in list(node.find_all(exp.Table)):
            if t.name in env and t.name not in inner and not t.db:
                alias = t.alias or t.name
                new = exp.to_table(env[t.name].name, quoted=True)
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
        # Anything still pointing at a WITH block sits in a WHERE, SELECT or HAVING subquery.
        self.rename(select, env)
        scope = Scope(select, sources, label)
        if any(aggregates(e) for e in select.expressions):
            self.scopes.append(scope)
        return scope

    def source(self, node, join, env, label) -> Source:
        alias = node.alias_or_name
        lateral = isinstance(node, (exp.Lateral, exp.Unnest)) or not isinstance(node, (exp.Table, exp.Subquery))
        if lateral or (isinstance(node, exp.Table) and not isinstance(node.this, exp.Identifier)):
            return Source(alias, None, join)
        if isinstance(node, exp.Table):
            rel = env.get(node.name) if not node.db else None
            rel = rel or self.base.get(node.name)
            if rel is None:
                raise Problem(f"The query uses the table {node.name}, but there is no file with that name.")
            extra = node.args.get("pivots") or node.args.get("sample")
        else:
            inner = f"{label} > {alias}" if label else alias
            outer_names = {s for s in [alias]}
            if self.is_correlated(node.this, outer_names):
                return Source(alias, None, join)
            rel = self.store(node.this, env, inner)
            extra = node.args.get("pivots") or node.args.get("sample")
        if extra:
            return Source(alias, None, join)
        table = exp.to_table(rel.name, quoted=True)
        table.set("alias", exp.TableAlias(this=exp.to_identifier(alias, quoted=True)))
        node.replace(table)
        return Source(alias, rel, join)

    @staticmethod
    def is_correlated(query, _names) -> bool:
        known = {t.alias_or_name for t in query.find_all(exp.Table, exp.Subquery, exp.Unnest, exp.Lateral)}
        known |= {c.alias for c in query.find_all(exp.CTE)}
        return any(c.table and c.table not in known for c in query.find_all(exp.Column))

    # -- where a value comes from -----------------------------------------------

    def origin(self, scope: Scope, node):
        """(identities, mixed) for a value, or Unknown.

        `mixed` is False when several identities only multiply or divide each other, as in
        quantity * price. There, one repeated side is normal. In a sum of both it is not.
        """
        if isinstance(node, exp.Column):
            rel = scope.relation(node.table)
            if rel is None:
                return Unknown(f"{plain(node)} does not come from a table Miscount can follow")
            got = rel.cols.get(node.name)
            if got is None:
                return Unknown(f"{plain(node)} could not be followed")
            if isinstance(got, Unknown):
                return got
            return frozenset(Rid(node.table, c) for c in got), node.name in rel.mixed
        if isinstance(node, (exp.Query, exp.Subquery)):
            return Unknown("it uses a subquery as a value")
        if isinstance(node, exp.Window):
            return Unknown("it uses a window function")
        ids, mixed, sides = frozenset(), False, 0
        for part in value_parts(node):
            got = self.origin(scope, part)
            if isinstance(got, Unknown):
                return got
            sides += bool(got[0])
            ids |= got[0]
            mixed |= got[1]
        product = isinstance(node, (exp.Mul, exp.Div))
        return ids, mixed or (sides > 1 and len(ids) > 1 and not product)

    # -- storing results with identities ----------------------------------------

    def store_select(self, select, env, label) -> Relation:
        scope = self.open_scope(select, env, label)
        select = scope.select
        group = select.args.get("group")
        grouped = group is not None or any(aggregates(e) for e in select.expressions)
        distinct = select.args.get("distinct")
        special = (group is not None and any(group.args.get(k) for k in ("rollup", "cube", "grouping_sets")))
        if special or (distinct is not None and (distinct.args.get("on") or grouped or select.args.get("limit"))):
            return self.finish_whole(select, scope, label)

        keyed = grouped or distinct is not None  # several rows become one
        wanted: dict[Rid, str] = {}
        cols, mixed = {}, set()
        for e in select.expressions:
            name = e.alias_or_name
            if grouped and aggregates(e):
                cols[name] = frozenset(["rowid"])
                continue
            got = self.origin(scope, e)
            if isinstance(got, Unknown):
                cols[name] = got
                continue
            for rid in got[0]:
                wanted.setdefault(rid, f"__rid_{len(wanted)}")
            cols[name] = frozenset(wanted[r] for r in got[0])
            if got[1]:
                mixed.add(name)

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
        self.run(f"CREATE TEMP TABLE {quote(out)} AS {body.sql('duckdb')}")

        ids = {"rowid": label}
        for rid, col in wanted.items():
            ids[col] = scope.label_of(rid)
        if keyed:
            for rid, col in wanted.items():
                merged = self.run(f"SELECT max({quote(col + '_n')}) FROM {quote(out)}").fetchone()[0]
                if merged is not None and merged > 1:
                    how = "GROUP BY" if grouped else "DISTINCT"
                    why = Unknown(f"{label} merges several {ids[col]} rows into one ({how})")
                    cols = {n: (why if not isinstance(c, Unknown) and col in c else c) for n, c in cols.items()}
        return Relation(out, label, cols, ids, mixed, scope, {c: r for r, c in wanted.items()})

    def finish_whole(self, select, scope, label) -> Relation:
        name = self.fresh()
        self.run(f"CREATE TEMP TABLE {quote(name)} AS {select.sql('duckdb')}")
        cols = {}
        for e in select.expressions:
            summed = bool(aggregates(e)) and select.args.get("distinct") is None \
                and not own(select.args["group"], exp.Rollup, exp.Cube, exp.GroupingSets)
            cols[e.alias_or_name] = (frozenset(["rowid"]) if summed else
                                     Unknown(f"Miscount cannot follow rows through {label}"))
        return Relation(name, label, cols, {"rowid": label})

    def store_union(self, node, env, label) -> Relation:
        parts, trouble = [], None

        def visit(n):
            nonlocal trouble
            if isinstance(n, exp.SetOperation) and not (n.args.get("with_") or n.args.get("with")):
                left, right = visit(n.this), visit(n.expression)
                new = n.copy()
                new.set("this", left)
                new.set("expression", right)
                if not (isinstance(n, exp.Union) and not n.args.get("distinct")):
                    word = n.key.upper()
                    trouble = trouble or Unknown(f"{label} removes matching rows ({word})")
                return new
            if isinstance(n, exp.Subquery) and isinstance(n.this, exp.SetOperation):
                return exp.Subquery(this=visit(n.this))
            rel = self.store(n, env, label)
            parts.append(rel)
            for col in {c for v in rel.cols.values() if not isinstance(v, Unknown) for c in v} - {"rowid"}:
                rows, distinct = self.run(f"SELECT count({quote(col)}), count(DISTINCT {quote(col)}) "
                                          f"FROM {quote(rel.name)}").fetchone()
                if rows > distinct:
                    trouble = trouble or Unknown(f"{label} already repeats {rel.ids[col]} rows before its UNION")
            unknown = next((v for v in rel.cols.values() if isinstance(v, Unknown)), None)
            trouble = trouble or unknown
            names = ", ".join(quote(c) for c in rel.cols)
            return exp.maybe_parse(f"SELECT {names} FROM {quote(rel.name)}", dialect="duckdb")

        tree = visit(node)
        name = self.fresh()
        self.run(f"CREATE TEMP TABLE {quote(name)} AS {tree.sql('duckdb')}")
        cols = [r[0] for r in self.run(f"DESCRIBE {quote(name)}").fetchall()]
        return Relation(name, label, {c: trouble or frozenset(["rowid"]) for c in cols}, {"rowid": label})


def plain(node) -> str:
    """SQL as a person would write it, without the quotes added on the way."""
    node = node.copy()
    for i in node.find_all(exp.Identifier):
        if i.name.replace("_", "a").isalnum():
            i.set("quoted", False)
    return node.sql("duckdb")
