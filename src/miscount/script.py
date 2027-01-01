"""Turn a script that makes tables before its one query into one query with a WITH block for each table.

Nothing in the script is run. Only the SELECT inside each CREATE is kept, so a statement that could change
what a table holds, or what a name means, has to stop here.
"""
from __future__ import annotations

from sqlglot import exp

from .load import Problem

# These say where or how a table is stored, not which rows it has.
STORAGE = (exp.TemporaryProperty, exp.TransientProperty, exp.MaterializedProperty, exp.FileFormatProperty,
           exp.PartitionedByProperty, exp.ClusterProperty, exp.LocationProperty, exp.SchemaCommentProperty,
           exp.EngineProperty)


def full_name(t: exp.Table) -> str:
    return ".".join(p.name for p in t.parts).lower()


def is_query(tree) -> bool:
    return isinstance(tree, (exp.Query, exp.Subquery))


def in_own_block(t: exp.Table) -> bool:
    """Is there a WITH block with this name that t can see? A block sees only the ones before it."""
    name, node = t.name.lower(), t
    while node.parent is not None:
        up = node.parent
        if isinstance(up, exp.With):
            seen = up.expressions if up.args.get("recursive") else up.expressions[:node.index]
            node = up.parent
        else:
            with_ = up.args.get("with_")
            seen = with_.expressions if with_ is not None else []
            node = up
        if any(c.alias.lower() == name for c in seen):
            return True
    return False


def created(tree: exp.Create, dropped: set) -> exp.Table:
    """The table a CREATE makes, if its rows are exactly the rows of its SELECT."""
    if tree.args["kind"] not in ("TABLE", "VIEW"):
        raise Problem(f"Miscount cannot follow CREATE {tree.args['kind']} in a script.")
    made = tree.this.find(exp.Table)
    what = f"CREATE {tree.args['kind']} {full_name(made)}"
    known = {"this", "kind", "expression", "properties", "replace", "exists"}
    if not isinstance(tree.this, exp.Table) or not is_query(tree.expression) or \
            any(v for k, v in tree.args.items() if k not in known):
        raise Problem(f"Miscount can only follow {what} when it is followed by AS and a SELECT.")
    body = tree.expression
    while isinstance(body, exp.Subquery):
        if any(v for k, v in body.args.items() if k != "this"):  # (SELECT ...) LIMIT 1
            raise Problem(f"Miscount cannot follow what comes after the brackets in {what}. Put it inside them.")
        body = body.this
    if tree.args.get("exists") and made.name.lower() not in dropped:
        raise Problem(f"{what} has IF NOT EXISTS, so Miscount cannot tell whether an older table is kept.")
    properties = tree.args.get("properties")
    for p in properties.expressions if properties is not None else []:
        if type(p) is not exp.Property and not isinstance(p, STORAGE):
            raise Problem(f"Miscount cannot tell what {p.sql()} does to the rows in {what}.")
    return made


def one_query(trees: list, translate) -> exp.Expression:
    for tree in trees:
        if not is_query(tree) and not isinstance(tree, (exp.Create, exp.Drop)):
            kind = tree.name if isinstance(tree, exp.Command) else tree.key
            raise Problem(f"Miscount only reads SELECT queries, and the tables made for them. "
                          f"It cannot follow {kind.upper()} in a script.")
    count = sum(map(is_query, trees))
    if count != 1:
        raise Problem(f"Expected one query, found {count}. A script can make tables first, and then needs one SELECT.")

    blocks: list = []
    made: dict = {}      # name -> the full name it was created with
    views: dict = {}     # view -> the tables it reads, each time it is used
    dropped: set = set()
    query = None

    def changes(name: str) -> None:
        for view, reads in views.items():
            if name in reads:
                raise Problem(f"The view {view} reads {name}, which the script changes later. "
                              "Miscount cannot tell which rows the view would have.")

    def read(tree):
        """Translate one SELECT, and check that its table names mean what they will mean in the WITH."""
        tree = translate(tree)
        names = []
        for t in tree.find_all(exp.Table):
            name, full = t.name.lower(), full_name(t)
            if in_own_block(t):
                if t.db and name in made:
                    raise Problem(f"The script uses both {full} and a WITH block called {name}. "
                                  "Miscount cannot tell them apart.")
                continue
            names.append((name, full))
            if name in dropped:
                raise Problem(f"The script reads {full} after it was dropped.")
            if name in made:
                if full != made[name]:
                    raise Problem(f"The script uses both {made[name]} and {full}. Miscount cannot tell them apart.")
                t.set("db", None)
                t.set("catalog", None)
        return tree, names

    for tree in trees:
        if is_query(tree):
            query, _ = read(tree)
        elif isinstance(tree, exp.Drop):
            if tree.args["kind"] not in ("TABLE", "VIEW"):
                raise Problem(f"Miscount cannot follow DROP {tree.args['kind']} in a script.")
            if query is None:  # after the query it is only tidying up
                for t in tree.find_all(exp.Table):
                    changes(t.name.lower())
                    dropped.add(t.name.lower())
        else:
            table = created(tree, dropped)
            name, full = table.name.lower(), full_name(table)
            if query is not None:
                raise Problem(f"The script creates {full} after its query. The query has to come last.")
            if name in made:
                raise Problem(f"The script creates {full} twice. Miscount cannot tell which one you mean."
                              if made[name] == full else
                              f"The script creates both {made[name]} and {full}. Miscount cannot tell them apart.")
            changes(name)
            body, names = read(tree.expression)
            if tree.args["kind"] == "VIEW":
                if (name, full) in names:
                    raise Problem(f"The view {full} reads {full}, which is itself.")
                views[name] = {n for n, _ in names}
            made[name] = full
            dropped.discard(name)
            blocks.append(exp.CTE(this=body.unnest(), alias=exp.TableAlias(this=table.this.copy())))
    if blocks:
        if query.args.get("with_") is not None:  # its own blocks may use the same names again
            query = exp.Subquery(this=query)
        query.set("with_", exp.With(expressions=blocks))
    return query
