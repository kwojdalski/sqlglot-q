"""Rewrites of a SQL tree before it is written as q, in the shape of
sqlglot's own (sqlglot.transforms): each takes an expression and returns one,
so QGenerator.TRANSFORMS chains them with transforms.preprocess."""

from __future__ import annotations

from sqlglot import exp


def expand_group_by_all(expression: exp.Expr) -> exp.Expr:
    """GROUP BY ALL (DuckDB) as GROUP BY each select item that is not an
    aggregate, which is what DuckDB groups by."""
    if not isinstance(expression, exp.Select):
        return expression
    group = expression.args.get("group")
    if group is None or not group.args.get("all"):
        return expression
    keys = [
        item.this.copy() if isinstance(item, exp.Alias) else item.copy()
        for item in expression.expressions
        if not item.find(exp.AggFunc)
    ]
    expression = expression.copy()
    expression.set("group", exp.Group(expressions=keys))
    return expression


def hidden_star(expression: exp.Expr) -> exp.Expr:
    """SELECT * over the subquery sqlglot's QUALIFY and DISTINCT ON rewrites
    make: its * would return the window column they add (_w, _row_number),
    which the query never had."""
    if not isinstance(expression, exp.Select) or len(expression.expressions) != 1:
        return expression
    star = expression.expressions[0]
    source = expression.args.get("from_") or expression.args.get("from")
    if not isinstance(star, exp.Star) or star.args.get("except_") or source is None:
        return expression
    sub = source.this
    if not isinstance(sub, exp.Subquery) or not isinstance(sub.this, exp.Select):
        return expression
    inner = sub.this.expressions
    if not any(isinstance(i, exp.Star) for i in inner):
        return expression
    added = [i.alias for i in inner if isinstance(i, exp.Alias) and i.alias.startswith("_")]
    if not added:
        return expression
    expression = expression.copy()
    expression.expressions[0].set("except_", [exp.column(n) for n in added])
    return expression


def q_names(expression: exp.Expr) -> exp.Expr:
    """sqlglot's rewrites name what they add _w, _row_number, _t; a q name
    cannot start with an underscore, so those become q_w, q_row_number."""
    if not isinstance(expression, exp.Select):
        return expression
    # eliminate_distinct_on projects bare identifiers; a parser makes columns.
    if any(isinstance(i, exp.Identifier) for i in expression.expressions):
        expression = expression.copy()
        expression.set(
            "expressions",
            [
                exp.column(i.name) if isinstance(i, exp.Identifier) else i
                for i in expression.expressions
            ],
        )
    hidden = {i.name for i in expression.find_all(exp.Identifier) if i.name.startswith("_")}
    if not hidden:
        return expression

    def rename(node: exp.Expr) -> exp.Expr:
        if isinstance(node, exp.Identifier) and node.name in hidden:
            return exp.to_identifier(f"q{node.name}")
        return node

    return expression.transform(rename)


def quantified_in(expression: exp.Expr) -> exp.Expr:
    """x = ANY (SELECT ...) is x IN (SELECT ...), and x <> ALL (SELECT ...)
    is x NOT IN (SELECT ...), NULLs and all; both already have a q form."""
    if not isinstance(expression, exp.Select):
        return expression

    def rewrite(node: exp.Expr) -> exp.Expr:
        if isinstance(node, (exp.EQ, exp.NEQ)) and isinstance(node.expression, (exp.Any, exp.All)):
            quantifier = node.expression
            query = quantifier.this
            if not isinstance(query, (exp.Subquery, exp.Select)):
                return node
            wanted = exp.Any if isinstance(node, exp.EQ) else exp.All
            if not isinstance(quantifier, wanted):
                return node
            found = exp.In(this=node.this.copy(), query=query.copy())
            return found if isinstance(node, exp.EQ) else exp.Not(this=found)
        return node

    expression = expression.transform(rewrite)
    for key in ("where", "having"):
        clause = expression.args.get(key)
        if clause is not None:
            clause.set("this", ordered_quantified(clause.this))
    return expression


ORDERED = (exp.GT, exp.GTE, exp.LT, exp.LTE)


def ordered_quantified(cond: exp.Expr) -> exp.Expr:
    """x > ANY (SELECT v ...) as x > (SELECT MIN(v) ...), and x > ALL as x
    above the MAX, with no NULL among the values and nothing above an empty
    set. The two agree on where the condition is true, so this is done only
    where nothing but that matters: down a WHERE's ANDs and ORs, not under a
    NOT, where a false and an unknown part."""
    if isinstance(cond, (exp.And, exp.Or)):
        return cond.__class__(
            this=ordered_quantified(cond.this), expression=ordered_quantified(cond.expression)
        )
    if isinstance(cond, exp.Paren):
        return exp.Paren(this=ordered_quantified(cond.this))
    if not (isinstance(cond, ORDERED) and isinstance(cond.expression, (exp.Any, exp.All))):
        return cond
    quantifier = cond.expression
    query = quantifier.this
    query = query.this if isinstance(query, exp.Subquery) else query
    if not isinstance(query, exp.Select) or len(query.expressions) != 1:
        return cond
    if any(query.args.get(k) for k in ("group", "having", "limit", "offset", "order")):
        return cond
    value = query.expressions[0]
    value = value.this if isinstance(value, exp.Alias) else value
    above = isinstance(cond, (exp.GT, exp.GTE))
    every = isinstance(quantifier, exp.All)
    # Above ANY value is above the least; above ALL is above the greatest.
    agg = exp.Max if above == every else exp.Min

    def scalar(item: exp.Expr) -> exp.Expr:
        sub = query.copy()
        sub.set("distinct", None)
        sub.set("expressions", [exp.alias_(item, "q_v")])
        return exp.Subquery(this=sub)

    compared = cond.__class__(this=cond.this.copy(), expression=scalar(agg(this=value.copy())))
    if not every:
        return compared
    count = exp.Count(this=exp.Star())
    no_nulls = exp.EQ(
        this=scalar(exp.Sub(this=count.copy(), expression=exp.Count(this=value.copy()))),
        expression=exp.Literal.number(0),
    )
    empty = exp.EQ(this=scalar(count), expression=exp.Literal.number(0))
    return exp.Paren(this=exp.and_(no_nulls, exp.Paren(this=exp.or_(compared, empty)), copy=False))


def join_conditions(expression: exp.Expr) -> exp.Expr:
    """An inner join's condition split into what q's ej joins on and what it
    filters: FROM t JOIN u ON t.k = u.k AND t.n > 2 is the join on k, WHERE
    t.n > 2, which for an inner join is the same rows. And FROM t, u WHERE
    t.k = u.k is that join written the old way."""
    if not isinstance(expression, exp.Select) or not expression.args.get("joins"):
        return expression
    expression = expression.copy()
    from_ = expression.args.get("from_")
    seen = {from_.this.alias_or_name} if from_ else set()
    moved: list[exp.Expr] = []
    where = expression.args.get("where")
    remaining = conjuncts(where.this) if where is not None else []
    for join in expression.args["joins"]:
        name = join.this.alias_or_name
        side = (join.args.get("side") or "").upper()
        kind = (join.args.get("kind") or "").upper()
        inner = not side and kind in ("", "INNER") and not join.args.get("method")
        on = join.args.get("on")
        if inner and on is not None and not join.args.get("using"):
            keys = [c for c in conjuncts(on) if key_pair(c, seen, name)]
            rest = [c for c in conjuncts(on) if not key_pair(c, seen, name)]
            if keys and rest:
                join.set("on", exp.and_(*keys, copy=False))
                moved.extend(rest)
        elif side == "LEFT" and on is not None and isinstance(join.this, exp.Table):
            # A left join's condition on the right side alone picks which of
            # its rows can match: FROM t LEFT JOIN (SELECT * FROM u WHERE
            # u.v > 15) AS u ON t.k = u.k, the same rows.
            keys = [c for c in conjuncts(on) if key_pair(c, seen, name)]
            rest = [c for c in conjuncts(on) if not key_pair(c, seen, name)]
            cols = [c for r in rest for c in r.find_all(exp.Column)]
            own = all(c.table == name for c in cols) and not any(
                r.find(exp.Subquery, exp.AggFunc, exp.Window) for r in rest
            )
            if keys and rest and cols and own:
                inner_select = exp.select("*").from_(join.this.copy()).where(*rest)
                join.set(
                    "this",
                    exp.Subquery(
                        this=inner_select, alias=exp.TableAlias(this=exp.to_identifier(name))
                    ),
                )
                join.set("on", exp.and_(*(k.copy() for k in keys), copy=False))
        elif inner and on is None and not join.args.get("using") and kind != "CROSS":
            keys = [c for c in remaining if key_pair(c, seen, name)]
            if keys:
                join.set("on", exp.and_(*(k.copy() for k in keys), copy=False))
                remaining = [c for c in remaining if not any(c is k for k in keys)]
        seen.add(name)
    if remaining != (conjuncts(where.this) if where is not None else []) or moved:
        conds = [*remaining, *moved]
        expression.set("where", exp.Where(this=exp.and_(*conds, copy=False)) if conds else None)
    return expression


def having_alone(expression: exp.Expr) -> exp.Expr:
    """HAVING without GROUP BY filters the one row of the aggregates:

        SELECT COUNT(*) AS c FROM t HAVING COUNT(*) > 3
        SELECT c FROM (SELECT COUNT(*) AS c, COUNT(*) AS q_h0 FROM t) WHERE q_h0 > 3

    each aggregate of the HAVING a hidden column of the aggregate row."""
    if not isinstance(expression, exp.Select) or expression.args.get("group"):
        return expression
    having = expression.args.get("having")
    if having is None or not expression.args.get("from_"):
        return expression
    items = expression.expressions
    if not all(isinstance(i, exp.Alias) or isinstance(i, exp.Column) for i in items):
        return expression  # the outer select names each item; refused
    if having.this.find(exp.Window, exp.Subquery):
        return expression
    hidden: list[exp.Expr] = []

    def swap(node: exp.Expr) -> exp.Expr:
        if isinstance(node, exp.AggFunc) or (
            isinstance(node, exp.Filter) and isinstance(node.this, exp.AggFunc)
        ):
            name = f"q_h{len(hidden)}"
            hidden.append(exp.alias_(node.copy(), name))
            return exp.column(name)
        return node

    cond = having.this.copy().transform(swap)
    if cond.find(exp.Column) and any(
        c.name not in {h.alias for h in hidden} for c in cond.find_all(exp.Column)
    ):
        return expression  # a column outside an aggregate: q's would be a list
    inner = expression.copy()
    inner.set("having", None)
    for key in ("order", "limit", "offset"):
        inner.set(key, None)
    inner.set("expressions", [i.copy() for i in items] + hidden)
    outer = exp.Select(expressions=[exp.column(i.alias_or_name) for i in items])
    outer = outer.from_(exp.Subquery(this=inner), copy=False).where(cond, copy=False)
    for key in ("order", "limit", "offset"):
        if expression.args.get(key):
            outer.set(key, expression.args[key].copy())
    return outer


def semi_joins(expression: exp.Expr) -> exp.Expr:
    """SEMI and ANTI JOIN, as the EXISTS and NOT EXISTS they are: the left
    rows with (without) a match, once each, of the left side's columns. A
    null key matches nothing, so ANTI keeps its row, as NOT EXISTS does."""
    if not isinstance(expression, exp.Select) or not expression.args.get("joins"):
        return expression
    joins = expression.args["joins"]
    kinds = [(j.args.get("kind") or "").upper() for j in joins]
    if not any(k in ("SEMI", "ANTI") for k in kinds):
        return expression
    from_ = expression.args.get("from_")
    if len(joins) != 1 or from_ is None or not isinstance(from_.this, exp.Table):
        return expression  # left as it is, and refused
    join, left = joins[0], from_.this.alias_or_name
    if join.args.get("side") or join.args.get("method"):
        return expression
    name = join.this.alias_or_name
    using = join.args.get("using") or []
    conds = [
        exp.EQ(this=exp.column(u.name, table=left), expression=exp.column(u.name, table=name))
        for u in using
    ]
    if join.args.get("on") is not None:
        conds.append(join.args["on"].copy())
    if not conds:
        return expression
    test = exp.Exists(this=exp.select("1").from_(join.this.copy()).where(*conds))
    expression = expression.copy()
    expression.set("joins", None)
    return expression.where(exp.Not(this=test) if kinds[0] == "ANTI" else test, copy=False)


def conjuncts(node: exp.Expr) -> list[exp.Expr]:
    """The parts of an AND, through any parentheses around them."""
    node = node.unnest()
    if not isinstance(node, exp.And):
        return [node]
    return [part for side in (node.this, node.expression) for part in conjuncts(side)]


def key_pair(cond: exp.Expr, left: set[str], right: str) -> bool:
    """cond is left.a = right.b, a table already joined against the new one."""
    if not (
        isinstance(cond, exp.EQ)
        and isinstance(cond.this, exp.Column)
        and isinstance(cond.expression, exp.Column)
    ):
        return False
    tables = {cond.this.table, cond.expression.table}
    return right in tables and len(tables) == 2 and bool(tables - {right} <= left)


def regex_like(expression: exp.Expr) -> exp.Expr:
    """A regular expression LIKE can state, as that LIKE: q has no regex
    engine, and its like is LIKE's. REGEXP_MATCHES searches the text, and
    SIMILAR TO and ~ (REGEXP_FULL_MATCH) match the whole of it. Anything
    else is left, and refused."""
    if not isinstance(expression, exp.Select):
        return expression

    def rewrite(node: exp.Expr) -> exp.Expr:
        full = isinstance(node, (exp.SimilarTo, exp.RegexpFullMatch))
        if not (full or isinstance(node, exp.RegexpLike)):
            return node
        pattern, flag = node.expression, node.args.get("flag")
        if not (isinstance(pattern, exp.Literal) and pattern.is_string):
            return node
        if node.args.get("escape") or (flag is not None and flag.name != "i"):
            return node
        if isinstance(node, exp.SimilarTo) and any(c in pattern.this for c in "%_.*+?|()[]{}\\"):
            # SIMILAR TO is a regex in DuckDB and LIKE's wildcards with regex
            # repetition in Postgres, where . is itself: which this is is not
            # known, so only a pattern of plain text is translated.
            return node
        like = like_of_regex(pattern.this, full)
        if like is None:
            return node
        kind = exp.ILike if flag is not None else exp.Like
        test = kind(this=node.this.copy(), expression=exp.Literal.string(like))
        if "\\" in like:
            return exp.Escape(this=test, expression=exp.Literal.string("\\"))
        return test

    return expression.transform(rewrite)


def like_of_regex(regex: str, full: bool) -> str | None:
    """The LIKE pattern matching what regex matches, or None: literal text,
    . and .*, ^ and $, and escaped characters."""
    start = full or regex.startswith("^")
    end = full or (regex.endswith("$") and not regex.endswith("\\$"))
    body = regex[1 if regex.startswith("^") else 0 :]
    body = body[:-1] if regex.endswith("$") and not regex.endswith("\\$") else body
    out, i = [], 0
    while i < len(body):
        ch = body[i]
        if ch == "\\":
            if i + 1 == len(body) or body[i + 1].isalnum():
                return None  # \d, \w, \b: classes and anchors LIKE has no form for
            ch, i = body[i + 1], i + 1
            out.append("\\" + ch if ch in "%_\\" else ch)
        elif body.startswith(".*", i):
            out.append("%")
            i += 1
        elif ch == ".":
            out.append("_")
        elif ch in "*+?{}()[]|^$":
            return None
        elif ch in "%_":
            out.append("\\" + ch)
        else:
            out.append(ch)
        i += 1
    text = "".join(out)
    return ("" if start else "%") + text + ("" if end else "%")


def order_by_expression(expression: exp.Expr) -> exp.Expr:
    """ORDER BY an expression the select does not have, as a column of a
    subquery that the outer select sorts on and leaves out:

        SELECT g FROM t ORDER BY ABS(n)
        SELECT g FROM (SELECT *, ABS(n) AS q_o0 FROM t) ORDER BY q_o0

    and with GROUP BY, the expression is an item of the grouped subquery."""
    if not isinstance(expression, exp.Select):
        return expression
    order = expression.args.get("order")
    if order is None or expression.args.get("distinct") or expression.args.get("joins"):
        return expression
    items = expression.expressions
    if any(i.find(exp.Window) for i in items) or not expression.args.get("from_"):
        return expression
    plain = [i.this if isinstance(i, exp.Alias) else i for i in items]
    aliases = {i.alias for i in items if isinstance(i, exp.Alias)}

    def wanted(term: exp.Expr) -> bool:
        target = term.this
        if isinstance(target, exp.Literal) or isinstance(target, exp.Column):
            return False  # a position, a column or an alias
        return target not in plain and not (
            isinstance(target, exp.Identifier) and target.name in aliases
        )

    if not any(wanted(o) for o in order.expressions):
        return expression
    grouped = expression.args.get("group") is not None
    if grouped and not all(isinstance(i, (exp.Alias, exp.Column)) for i in items):
        return expression  # the outer select names each item
    inner = expression.copy()
    for key in ("order", "limit", "offset"):
        inner.set(key, None)
    hidden, terms = [], []
    for term in order.expressions:
        if wanted(term):
            name = f"q_o{len(hidden)}"
            hidden.append(exp.alias_(term.this.copy(), name))
            term = term.copy()
            term.set("this", exp.column(name))
        terms.append(term.copy())
    if grouped:
        inner.set("expressions", [i.copy() for i in items] + hidden)
        outer_items = [exp.column(i.alias_or_name) for i in items]
    else:
        inner.set("expressions", [exp.Star(), *hidden])

        def unqualified(node: exp.Expr) -> exp.Expr:
            if isinstance(node, exp.Column) and node.table:
                return exp.column(node.name)
            return node

        outer_items = [i.copy().transform(unqualified) for i in items]
    outer = exp.Select(expressions=outer_items).from_(exp.Subquery(this=inner), copy=False)
    outer.set("order", exp.Order(expressions=terms))
    for key in ("limit", "offset"):
        if expression.args.get(key):
            outer.set(key, expression.args[key].copy())
    return outer


def correlated_scalars(expression: exp.Expr) -> exp.Expr:
    """A scalar subquery correlated on one key, as a grouped join: q
    evaluates a subquery once, so the per-row value comes from joining the
    subquery's aggregate by its key.

        SELECT g, n FROM t AS a WHERE n > (SELECT AVG(n) FROM t AS b WHERE b.g = a.g)
        SELECT g, n FROM t AS a LEFT JOIN
          (SELECT b.g AS q_k0, AVG(n) AS q_c0 FROM t AS b GROUP BY b.g) AS q_s0
          ON a.g = q_s0.q_k0 WHERE n > q_c0

    No row for the key is NULL, as the subquery over no rows; COUNT's 0."""
    if not isinstance(expression, exp.Select) or not expression.args.get("from_"):
        return expression
    from sqlglot_q.correlated import outer_columns, semi_join

    expression = expression.copy()
    joins = []
    for sub in list(expression.find_all(exp.Subquery)):
        if sub.find_ancestor(exp.Select) is not expression:
            continue
        if isinstance(sub.parent, (exp.From, exp.Join, exp.In, exp.Exists)):
            continue
        query = sub.this
        if not isinstance(query, exp.Select) or not outer_columns(query):
            continue
        found = semi_join(query)
        if found is None or len(query.expressions) != 1 or query.args.get("distinct"):
            continue
        outer, inner, rest = found
        value = query.expressions[0]
        value = value.this if isinstance(value, exp.Alias) else value
        if not isinstance(value.find(exp.AggFunc), exp.AggFunc):
            continue
        bare = [c for c in value.find_all(exp.Column) if c.find_ancestor(exp.AggFunc) is None]
        if bare:
            continue  # a column outside the aggregate: one value per row
        n = len(joins)
        key, column, alias = f"q_k{n}", f"q_c{n}", f"q_s{n}"
        grouped = exp.Select(
            expressions=[exp.alias_(inner.copy(), key), exp.alias_(value.copy(), column)]
        ).from_(query.args["from_"].this.copy(), copy=False)
        if rest:
            grouped.set("where", exp.Where(this=exp.and_(*(c.copy() for c in rest), copy=False)))
        grouped.set("group", exp.Group(expressions=[inner.copy()]))
        joins.append(
            exp.Join(
                this=exp.Subquery(
                    this=grouped, alias=exp.TableAlias(this=exp.to_identifier(alias))
                ),
                side="LEFT",
                on=exp.EQ(this=outer.copy(), expression=exp.column(key, table=alias)),
            )
        )
        result = exp.column(column, table=alias)
        if isinstance(value, exp.Count):
            result = exp.Coalesce(this=result, expressions=[exp.Literal.number(0)])
        sub.replace(result)
    if joins:
        expression.set("joins", [*(expression.args.get("joins") or []), *joins])
    return expression


def table_star(expression: exp.Expr) -> exp.Expr:
    """SELECT t.* FROM t is SELECT * FROM t. (Over a join, t.* is one side's
    columns, which q's joined table does not keep apart: refused.)"""
    if not isinstance(expression, exp.Select) or expression.args.get("joins"):
        return expression
    from_ = expression.args.get("from_")
    if from_ is None:
        return expression
    name = from_.this.alias_or_name
    items = expression.expressions
    if not any(isinstance(i, exp.Column) and isinstance(i.this, exp.Star) for i in items):
        return expression
    expression = expression.copy()
    expression.set(
        "expressions",
        [
            i.this.copy()
            if isinstance(i, exp.Column) and isinstance(i.this, exp.Star) and i.table == name
            else i
            for i in expression.expressions
        ],
    )
    return expression


def named_windows(expression: exp.Expr) -> exp.Expr:
    """WINDOW w AS (PARTITION BY g ORDER BY o) ... OVER w: each OVER w with
    w's definition written in (and an OVER (w ORDER BY x) with w's partition
    and its own order)."""
    if not isinstance(expression, exp.Select) or not expression.args.get("windows"):
        return expression
    expression = expression.copy()
    named = {w.name: w for w in expression.args["windows"]}

    def inline(node: exp.Expr) -> exp.Expr:
        # (transform works on a detached copy of each item: a window of a
        # subquery has its select above it there.)
        if not isinstance(node, exp.Window) or node.find_ancestor(exp.Select) is not None:
            return node
        alias = node.args.get("alias")
        if alias is None or alias.name not in named:
            return node
        base = named[alias.name]
        node = node.copy()
        node.set("alias", None)
        for key in ("partition_by", "order", "spec"):
            if not node.args.get(key) and base.args.get(key):
                value = base.args[key]
                copied = [v.copy() for v in value] if isinstance(value, list) else value.copy()
                node.set(key, copied)
        return node

    expression.set("expressions", [e.transform(inline) for e in expression.expressions])
    expression.set("windows", None)
    return expression


def window_over_group(expression: exp.Expr) -> exp.Expr:
    """Windows over a grouped result, SQL's order of evaluation made a
    subquery: the grouping with each aggregate a column, the windows over it.

        SELECT g, SUM(n) AS s, SUM(SUM(n)) OVER () AS w FROM t GROUP BY g
        SELECT g, s, SUM(q_a1) OVER () AS w
          FROM (SELECT g, SUM(n) AS s, SUM(n) AS q_a1 FROM t GROUP BY g)"""
    if not isinstance(expression, exp.Select) or not expression.args.get("group"):
        return expression
    if not any(i.find(exp.Window) for i in expression.expressions):
        return expression
    group = expression.args["group"].expressions
    if not all(isinstance(k, exp.Column) for k in group):
        return expression
    inner_items: list[exp.Expr] = [exp.column(k.name) for k in group]
    hoisted: dict[str, str] = {}

    def hoist(node: exp.Expr) -> exp.Expr:
        if isinstance(node, exp.AggFunc) and not isinstance(node.parent, exp.Window):
            key = node.sql()
            if key not in hoisted:
                hoisted[key] = f"q_a{len(hoisted)}"
                inner_items.append(exp.alias_(node.copy(), hoisted[key]))
            return exp.column(hoisted[key])
        if isinstance(node, exp.Column) and not node.table:
            return node
        return node

    outer_items = []
    for item in expression.expressions:
        name = item.alias if isinstance(item, exp.Alias) else None
        body = item.this if isinstance(item, exp.Alias) else item
        new = body.copy().transform(hoist)
        if isinstance(body, exp.Column) and body.name in {k.name for k in group}:
            outer_items.append(exp.column(body.name))
            continue
        outer_items.append(exp.alias_(new, name) if name else new)
    inner = exp.Select(expressions=inner_items)
    for key in ("from_", "joins", "where", "group", "having"):
        if expression.args.get(key):
            inner.set(key, expression.args[key].copy())
    outer = exp.Select(expressions=outer_items).from_(exp.Subquery(this=inner), copy=False)
    for key in ("order", "limit", "offset"):
        if expression.args.get(key):
            outer.set(key, expression.args[key].copy().transform(hoist))
    return outer


class NullOf(exp.Expression):
    """The null of a column's type: a key a grouping set leaves out."""

    arg_types = {"this": True}


def grouping_sets(expression: exp.Expr) -> exp.Expr:
    """GROUP BY ROLLUP (a, b), CUBE (a, b) or GROUPING SETS (...): a UNION
    ALL of one grouped select per set, the keys it leaves out NULL."""
    if not isinstance(expression, exp.Select) or not expression.args.get("group"):
        return expression
    node = expression.args["group"]
    # sqlglot before 30.x keeps ROLLUP, CUBE and GROUPING SETS apart from
    # the plain keys.
    group = list(node.expressions)
    for key in ("rollup", "cube", "grouping_sets"):
        group += list(node.args.get(key) or [])
    if len(group) != 1 or not isinstance(group[0], (exp.Rollup, exp.Cube, exp.GroupingSets)):
        return expression
    spec = group[0]
    keys = list(spec.expressions)
    if isinstance(spec, exp.Rollup):
        sets = [keys[:n] for n in range(len(keys), -1, -1)]
    elif isinstance(spec, exp.Cube):
        from itertools import combinations

        sets = [list(c) for n in range(len(keys), -1, -1) for c in combinations(keys, n)]
    else:
        sets = []
        for item in keys:
            inner = item.this if isinstance(item, exp.Paren) else item
            sets.append(list(inner.expressions) if isinstance(inner, exp.Tuple) else [inner])
        keys = []
        for s in sets:
            keys += [k for k in s if k not in keys]
    if not all(isinstance(k, exp.Column) for k in keys):
        return expression
    selects = []
    for grouped in sets:
        names = {k.name for k in grouped}
        missing = {k.name for k in keys} - names

        def blank(node: exp.Expr, missing: set[str] = missing) -> exp.Expr:
            if (
                isinstance(node, exp.Column)
                and node.name in missing
                and node.find_ancestor(exp.AggFunc) is None
            ):
                return NullOf(this=exp.column(node.name))
            return node

        select = expression.copy()
        items = []
        for item in select.expressions:
            name = item.alias_or_name
            body = item.this if isinstance(item, exp.Alias) else item
            items.append(exp.alias_(body.transform(blank), name))
        select.set("expressions", items)
        select.set("order", None)
        select.set("limit", None)
        select.set("group", exp.Group(expressions=[k.copy() for k in grouped]) if grouped else None)
        selects.append(select)
    union = selects[0]
    for select in selects[1:]:
        union = exp.Union(this=union, expression=select, distinct=False)
    node = union
    for key in ("order", "limit", "offset"):
        if expression.args.get(key):
            node.set(key, expression.args[key].copy())
    return node


def unnest_list(expression: exp.Expr) -> exp.Expr:
    """SELECT UNNEST([1, 2, 3]) AS x, with no FROM: the rows of the list,
    SELECT x FROM (VALUES (1), (2), (3)) AS q_u(x)."""
    if not isinstance(expression, exp.Select) or expression.args.get("from_"):
        return expression
    if len(expression.expressions) != 1:
        return expression
    item = expression.expressions[0]
    value = item.this if isinstance(item, exp.Alias) else item
    if not (isinstance(value, exp.Explode) and isinstance(value.this, exp.Array)):
        return expression
    name = item.alias if isinstance(item, exp.Alias) else "unnest"
    rows = [exp.Tuple(expressions=[v.copy()]) for v in value.this.expressions]
    if not rows:
        return expression
    alias = exp.TableAlias(this=exp.to_identifier("q_u"), columns=[exp.to_identifier(name)])
    source = exp.Values(expressions=rows, alias=alias)
    node = exp.Select(expressions=[exp.column(name)]).from_(source, copy=False)
    for key in ("where", "order", "limit", "offset", "distinct"):
        if expression.args.get(key):
            node.set(key, expression.args[key].copy())
    return node


def like_any(expression: exp.Expr) -> exp.Expr:
    """s LIKE ANY ('a%', 'b%'): s LIKE 'a%' OR s LIKE 'b%'."""
    if not isinstance(expression, exp.Select):
        return expression

    def rewrite(node: exp.Expr) -> exp.Expr:
        if not isinstance(node, (exp.Like, exp.ILike)):
            return node
        pattern = node.expression
        if not (isinstance(pattern, exp.Any) and isinstance(pattern.this, exp.Tuple)):
            return node
        tests = [
            type(node)(this=node.this.copy(), expression=p.copy()) for p in pattern.this.expressions
        ]
        either = tests[0]
        for test in tests[1:]:
            either = exp.Or(this=either, expression=test)
        return exp.Paren(this=either)

    return expression.transform(rewrite)


def row_values(expression: exp.Expr) -> exp.Expr:
    """(a, b) = (x, y) as a = x AND b = y, <> as an OR of <>s, and (a, b)
    IN ((x, y), ...) as an OR of those: SQL's own three-valued reading. And
    an ORDER BY term that is a constant (a subquery of no column of the row)
    sorts nothing, and goes."""
    if not isinstance(expression, exp.Select):
        return expression

    def pairs(left: exp.Tuple, right: exp.Tuple, kind) -> list[exp.Expr] | None:
        if len(left.expressions) != len(right.expressions):
            return None
        return [
            kind(this=a.copy(), expression=b.copy())
            for a, b in zip(left.expressions, right.expressions, strict=True)
        ]

    def rewrite(node: exp.Expr) -> exp.Expr:
        if isinstance(node, (exp.EQ, exp.NEQ)) and all(
            isinstance(x, exp.Tuple) for x in (node.this, node.expression)
        ):
            parts = pairs(node.this, node.expression, type(node))
            if parts is None:
                return node
            joined = exp.and_(*parts) if isinstance(node, exp.EQ) else exp.or_(*parts)
            return exp.Paren(this=joined)
        if (
            isinstance(node, exp.In)
            and isinstance(node.this, exp.Tuple)
            and not node.args.get("query")
            and node.expressions
            and all(isinstance(v, exp.Tuple) for v in node.expressions)
        ):
            rows = [pairs(node.this, v, exp.EQ) for v in node.expressions]
            if any(r is None for r in rows):
                return node
            return exp.Paren(this=exp.or_(*(exp.and_(*r) for r in rows)))
        return node

    expression = expression.transform(rewrite)
    order = expression.args.get("order")
    if order is not None:
        # A position (ORDER BY 1) stays; a scalar subquery is one value.
        kept = [o for o in order.expressions if not isinstance(o.this, exp.Subquery)]
        if len(kept) != len(order.expressions):
            expression = expression.copy()
            expression.set("order", exp.Order(expressions=kept) if kept else None)
    return expression
