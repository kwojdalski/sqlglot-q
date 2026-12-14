"""Reading q's comparisons as SQL that means the same, nulls included.

q has no unknown: a null is the smallest value of its type, so 0N<3 is
true, 0N>3 false, and every comparison is a plain boolean. SQL's is unknown
on a null. Read back naively, hand-written q's `where n<3` would drop the null
rows q keeps, and `select f:n>2` give NULL where q gives 0b. So each
comparison the generator did not guard is read as SQL that is never unknown
and agrees with q:

    q            in a filter (WHERE, HAVING, CASE WHEN)   as a value
    n<3          n < 3 OR n IS NULL                       COALESCE(n < 3, TRUE)
    n>3          n > 3                                    COALESCE(n > 3, FALSE)
    not n>2      NOT COALESCE(n > 2, FALSE)

The generator writes COALESCE(n > 3, FALSE) back as n>3, which is what q
computes, so a round trip settles.
"""

from __future__ import annotations

from sqlglot import exp

ORDERED = (exp.LT, exp.LTE, exp.GT, exp.GTE)
CONTAINS = (exp.In, exp.Between, exp.Like, exp.ILike)


def nullable(node: exp.Expr) -> bool:
    while isinstance(node, exp.Paren):
        node = node.this
    if isinstance(node, (exp.Literal, exp.Boolean, exp.Interval)):
        return False
    if isinstance(node, exp.Neg) and isinstance(node.this, exp.Literal):
        return False
    return not (isinstance(node, exp.Cast) and isinstance(node.this, exp.Literal))


def null_result(node: exp.Expr) -> bool | None:
    """What q's comparison gives when its one nullable side is null (a null
    is below every value), or None when both sides can be null."""
    a, b = nullable(node.this), nullable(node.expression)
    if a and b:
        return None
    if not (a or b):
        return False
    if isinstance(node, exp.EQ):
        return False
    small_left = isinstance(node, (exp.LT, exp.LTE))
    return small_left if a else not small_left


def both_nullable(node: exp.Expr, filter: bool) -> exp.Expr:
    """a < b with either side null, as q has it (a null is below every value,
    and equal to a null): a < b, or where a side is null what q says there.
    As a value a < b is COALESCEd, so the whole is never unknown."""
    a, b = node.this, node.expression

    def null(x, yes=True):
        test = exp.Is(this=x.copy(), expression=exp.Null())
        return test if yes else exp.Not(this=test)

    where_null = {
        exp.LT: exp.and_(null(a), null(b, False)),
        exp.GT: exp.and_(null(b), null(a, False)),
        exp.LTE: null(a),
        exp.GTE: null(b),
    }[type(node)]
    known = node if filter else exp.Coalesce(this=node, expressions=[exp.false()])
    either = exp.or_(exp.Paren(this=known), exp.Paren(this=where_null))
    either.meta["both_nullable"] = True
    return either


def faithful(node: exp.Expr, filter: bool = False) -> exp.Expr:
    """The tree with q's comparisons read as never-unknown SQL."""
    while isinstance(node, exp.Paren):
        node = node.this
    if isinstance(node, (*ORDERED, exp.EQ, exp.NEQ, exp.Escape, *CONTAINS)) or node.meta.get(
        "guarded"
    ):
        # Its operands are values, whatever the comparison is: CAST(n > 3
        # AS INT) = 0 compares q's boolean n>3, which is 0b on a null.
        operands(node)
    if isinstance(node, exp.EQ) and node.meta.get("match") and not node.meta.get("guarded"):
        # w~'v of strings: the empty string, q's null one, matches itself.
        return exp.NullSafeEQ(this=node.this, expression=node.expression)
    if isinstance(node, exp.Between) and node.meta.get("q_within") and not node.meta.get("guarded"):
        # x within (lo;hi) with a bound that can be null: lo<=x and x<=hi, each
        # with q's null below every value, as a value too.
        sides = []
        for test in (
            exp.LTE(this=node.args["low"], expression=node.this),
            exp.LTE(this=node.this.copy(), expression=node.args["high"]),
        ):
            test = null_comparison(test)  # a bound of 0N: TRUE, or x IS NULL
            if isinstance(test, exp.Boolean):
                if not test.this:
                    return exp.false()
                continue
            if not isinstance(test, exp.LTE):
                sides.append(test)
                continue
            operands(test)
            sides.append(
                both_nullable(test, filter) if null_result(test) is None else faithful(test, filter)
            )
        if not sides:
            return exp.true()
        return exp.and_(*(exp.Paren(this=s) for s in sides))
    if node.meta.get("guarded"):
        # The generator's guard: SQL's own comparison where SQL keeps rows on
        # it; as a value (and under NOT), false on a null, not unknown.
        return node if filter else exp.Coalesce(this=node, expressions=[exp.false()])
    if isinstance(node, (exp.And, exp.Or)):
        return type(node)(
            this=faithful(node.this, filter), expression=faithful(node.expression, filter)
        )
    if isinstance(node, exp.Not):
        inner = node.this
        while isinstance(inner, exp.Paren):
            inner = inner.this
        if isinstance(inner, ORDERED) and null_result(inner) is None:
            # not o>n keeps the rows q's o>n is false on, nulls and all.
            operands(inner)
            inner = both_nullable(inner, filter=False)
        else:
            inner = faithful(node.this, filter=False)
        if inner.meta.get("both_nullable"):
            # NOT (a or b) as the writer's where list has it: not a, not b.
            return exp.and_(
                *(exp.Not(this=exp.Paren(this=x.unnest())) for x in (inner.this, inner.expression))
            )
        return exp.Not(this=exp.Paren(this=inner))
    if isinstance(node, (*ORDERED, exp.EQ)):
        result = null_result(node)
        if result is None:
            if isinstance(node, exp.EQ) or not filter:
                # = of two nullable sides is read as IS NOT DISTINCT FROM; as
                # a value, q's boolean is the select list's own convention.
                return node
            return both_nullable(node, filter)
        if not result:
            return node if filter else exp.Coalesce(this=node, expressions=[exp.false()])
        if filter:
            side = node.this if nullable(node.this) else node.expression
            return exp.Or(this=node, expression=exp.Is(this=side.copy(), expression=exp.Null()))
        return exp.Coalesce(this=node, expressions=[exp.true()])
    if isinstance(node, exp.Escape):
        test = node.this.this if isinstance(node.this, exp.Paren) else node.this
        if nullable(test.this) and not filter:
            return exp.Coalesce(this=node, expressions=[exp.false()])
        return node
    if isinstance(node, CONTAINS) and nullable(node.this):
        # 0N in 1 2 and 0N within 1 3 are false in q, NULL in SQL
        return node if filter else exp.Coalesce(this=node, expressions=[exp.false()])
    return walk(node)


FILTERS = ("where", "having", "qualify")

# x <op> 0N in q, a null being below every value (and equal to a null).
AGAINST_NULL = {
    exp.EQ: "null",
    exp.NEQ: "not null",
    exp.LT: False,
    exp.LTE: "null",
    exp.GT: "not null",
    exp.GTE: True,
}
FLIPPED = {exp.LT: exp.GT, exp.GT: exp.LT, exp.LTE: exp.GTE, exp.GTE: exp.LTE}


def null_comparison(node: exp.Expr) -> exp.Expr:
    """x>0N and its kind: SQL's comparison with NULL is never true, q's is
    the test of x for a null, or a constant."""
    if isinstance(node, (exp.NullSafeEQ, exp.NullSafeNEQ)):
        x, other = node.this, node.expression
        if isinstance(x, exp.Null):
            x, other = other, x
        if not isinstance(other, exp.Null):
            return node
        if isinstance(x, exp.Null):
            return exp.Boolean(this=isinstance(node, exp.NullSafeEQ))  # 0N=0N
        test = exp.Is(this=x.copy(), expression=exp.Null())
        return test if isinstance(node, exp.NullSafeEQ) else exp.Not(this=test)
    if type(node) not in AGAINST_NULL:
        return node
    x, other = node.this, node.expression
    kind = type(node)
    if isinstance(x, exp.Null) and not isinstance(other, exp.Null):
        x, other, kind = other, x, FLIPPED.get(kind, kind)
    if not isinstance(other, exp.Null):
        return node
    result = AGAINST_NULL[kind]
    if isinstance(result, bool):
        return exp.Boolean(this=result)
    test = exp.Is(this=x.copy(), expression=exp.Null())
    return test if result == "null" else exp.Not(this=test)


def operands(node: exp.Expr) -> None:
    """Read a comparison's sides as values, through a guard's NOT."""
    while isinstance(node, (exp.Not, exp.Paren)):
        node = node.this
    if isinstance(node, exp.Escape):
        node = node.this.this if isinstance(node.this, exp.Paren) else node.this
    if isinstance(node, (*ORDERED, exp.EQ, exp.NEQ, *CONTAINS)):
        walk(node)


def walk(node: exp.Expr) -> exp.Expr:
    """Every child, a filter where SQL keeps rows on it and a value elsewhere."""
    for key, value in list(node.args.items()):
        if isinstance(node, exp.Update) and key == "expressions":
            # SET c = v: assignments, which sqlglot holds as EQ
            for assign in value:
                assign.set("expression", faithful(assign.expression))
            continue
        if isinstance(node, exp.Case) and key == "ifs":
            for when in value:
                when.set("this", faithful(when.this, filter=True))
                when.set("true", faithful(when.args["true"]))
            continue
        if isinstance(value, exp.Expr):
            if isinstance(node, (exp.LogicalAnd, exp.LogicalOr)):
                # BOOL_AND(c) reads c where it is true and where it is known.
                node.set(key, faithful(value, filter=True))
                continue
            if isinstance(value, (exp.Where, exp.Having)):
                value.set("this", faithful(value.this, filter=True))
                continue
            if isinstance(node, exp.Join) and key == "on":
                node.set(key, faithful(value, filter=True))
                continue
            node.set(key, faithful(value))
        elif isinstance(value, list):
            node.set(key, [faithful(v) if isinstance(v, exp.Expr) else v for v in value])
    return node
