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
    while isinstance(node, (exp.Paren, exp.Lower, exp.Upper)):
        node = node.this  # UPPER('a') is no null, as the writer has it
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
    if within_nullable(node, filter):
        # x within (lo;hi) with a low bound that can be null: lo<=x and x<=hi,
        # each with q's null below every value. (A null high bound is false
        # in q as in SQL, and a value's comparison of two columns is the
        # select list's convention, so those stay BETWEEN.)
        return expand_within(node, filter)
    if node.meta.get("guarded"):
        # The generator's guard: SQL's own comparison where SQL keeps rows on
        # it; as a value (and under NOT), false on a null, not unknown.
        return node if filter else exp.Coalesce(this=node, expressions=[exp.false()])
    if isinstance(node, (exp.And, exp.Or)):
        return type(node)(
            this=faithful(node.this, filter), expression=faithful(node.expression, filter)
        )
    # (As a value too: 0N in (..;0N) is 1b, where SQL's NULL IN ... is not.)
    unguarded_in(node)
    if isinstance(node, exp.Not):
        inner = node.this
        while isinstance(inner, exp.Paren):
            inner = inner.this
        unguarded_in(inner)
        flipped = flip_known(inner)
        if flipped is not None:
            return flipped
        # Where q keeps rows on it: as a value, two nullable sides are the
        # select list's convention, the comparison as it is.
        if filter and within_nullable(inner, False, negated=True):
            # not x within (o;5): false where q's within is true, nulls too.
            inner = expand_within(inner, filter=False)
        elif (
            filter
            and isinstance(inner, ORDERED)
            and not inner.meta.get("guarded")
            and null_result(inner) is None
        ):
            # not o>n keeps the rows q's o>n is false on, nulls and all.
            operands(inner)
            inner = both_nullable(inner, filter=False)
        else:
            if filter:
                # not (o>=n)&1b keeps the rows q's o>=n is false on, a null o
                # among them: each comparison of two nullable sides under the
                # and/or in its whole null form, not the select list's.
                for part in connected(inner):
                    if (
                        isinstance(part, ORDERED)
                        and not part.meta.get("guarded")
                        and null_result(part) is None
                    ):
                        part.meta["q_operand"] = True
            inner = faithful(node.this, filter=False)
        if isinstance(inner, exp.NullSafeEQ):
            # not w~'v: IS DISTINCT FROM, as the writer has it.
            return exp.NullSafeNEQ(this=inner.this, expression=inner.expression)
        if isinstance(inner, exp.NullSafeNEQ):
            # not 3.5<>o: 3.5 = o, read as q's = is, a literal side never null.
            same = exp.EQ(this=inner.this, expression=inner.expression)
            if null_result(same) is not None:
                return faithful(same, filter)
            return exp.NullSafeEQ(this=inner.this, expression=inner.expression)
        if inner.meta.get("both_nullable"):
            # NOT (a or b) as the writer's where list has it: not a, not b.
            return exp.and_(
                *(exp.Not(this=exp.Paren(this=x.unnest())) for x in (inner.this, inner.expression))
            )
        return exp.Not(this=exp.Paren(this=inner))
    if isinstance(node, (*ORDERED, exp.EQ)):
        result = null_result(node)
        if result is None:
            if isinstance(node, exp.EQ) or not (filter or node.meta.get("q_operand")):
                # = of two nullable sides is read as IS NOT DISTINCT FROM; as
                # a value, q's boolean is the select list's own convention.
                # (Cast or computed on, `long$x>n, it is a number q never
                # makes null: its whole null form.)
                return node
            return both_nullable(node, filter)
        if not (nullable(node.this) or nullable(node.expression)):
            return node  # 2=7: never unknown, nothing to decide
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
    if (
        isinstance(node, exp.Between)
        and nullable(node.this)
        and nullable(node.args["low"])
        and not filter
        and not node.meta.get("q_operand")
    ):
        # x within (lo;hi) with x and lo nullable: 0N within (0N;1) is 1b.
        # As a value, two nullable sides are the select list's convention.
        return node
    if isinstance(node, (exp.Like, exp.ILike)) and nullable(node.this):
        pattern = node.expression
        if isinstance(pattern, exp.Literal) and pattern.is_string and not pattern.this.strip("%"):
            # ` like "*" is 1b: the null symbol is the empty one.
            if filter:
                return exp.Or(
                    this=node, expression=exp.Is(this=node.this.copy(), expression=exp.Null())
                )
            return exp.Coalesce(this=node, expressions=[exp.true()])
    if isinstance(node, CONTAINS) and (
        nullable(node.this)
        or (
            isinstance(node, exp.Between)
            and nullable(node.args["high"])
            and not nullable(node.args["low"])
        )
    ):
        # 0N in 1 2 and 0N within 1 3 are false in q, NULL in SQL; so is
        # 0 within (0;0N), a null being below every value.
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
NEGATED_Q = {exp.LT: exp.GTE, exp.GTE: exp.LT, exp.GT: exp.LTE, exp.LTE: exp.GT}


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
        test = exp.Is(this=x.copy().transform(null_comparison), expression=exp.Null())
        return test if isinstance(node, exp.NullSafeEQ) else exp.Not(this=test)
    if type(node) not in AGAINST_NULL:
        return node
    if isinstance(node.parent, exp.Update) and node.arg_key == "expressions":
        return node  # SET n = NULL is an assignment, not a comparison
    x, other = node.this, node.expression
    kind = type(node)
    if isinstance(x, exp.Null) and not isinstance(other, exp.Null):
        x, other, kind = other, x, FLIPPED.get(kind, kind)
    if not isinstance(other, exp.Null):
        return node
    result = AGAINST_NULL[kind]
    if isinstance(result, bool):
        return exp.Boolean(this=result)
    # transform does not visit a replacement's children: x's own comparisons
    # with a null are read here.
    test = exp.Is(this=x.copy().transform(null_comparison), expression=exp.Null())
    return test if result == "null" else exp.Not(this=test)


def connected(node: exp.Expr):
    """The conditions an and/or (and not) is made of, itself if none."""
    while isinstance(node, exp.Paren):
        node = node.this
    if isinstance(node, (exp.And, exp.Or)):
        yield from connected(node.this)
        yield from connected(node.expression)
    elif isinstance(node, exp.Not):
        yield from connected(node.this)
    else:
        yield node


def unguarded_in(node: exp.Expr) -> None:
    """x in exec c from s kept as a filter: q's in finds a null x among c's
    nulls, where SQL's x IN (SELECT c ...) never holds on a null x, and NOT
    IN never on c's nulls. The generator guards both; unguarded it has no
    SQL condition here."""
    from sqlglot.errors import ParseError

    from sqlglot_q.generator import null_free

    node = unparen_(node)
    query = node.args.get("query") if isinstance(node, exp.In) else None
    if (
        query is not None
        and not node.meta.get("guarded")
        and not isinstance(node.this, exp.Tuple)
        and nullable(node.this)
        and not null_free(query)
    ):
        raise ParseError(
            "q: in of a value that can be null, among a column that can hold"
            " nulls, matches null with null where SQL's IN does not: guard it"
            " with (not null x)&"
        )


def unparen_(node: exp.Expr) -> exp.Expr:
    while isinstance(node, exp.Paren):
        node = node.this
    return node


def within_nullable(node: exp.Expr, filter: bool, negated: bool = False) -> bool:
    """q's within whose low bound, or any bound, makes SQL's BETWEEN differ."""
    if not (
        isinstance(node, exp.Between) and node.meta.get("q_within") and not node.meta.get("guarded")
    ):
        return False
    low, high = node.args["low"], node.args["high"]
    if any(isinstance(unparen_(x), exp.Null) for x in (node.this, low, high)):
        return True  # 0N within (lo;hi) too: a null is below every value
    # Under a cast or arithmetic q's boolean is a number, never null: the
    # full form too, as for a comparison there.
    either = filter or negated or node.meta.get("q_operand")
    if not low.find(exp.Column, exp.Subquery, exp.Select):
        # A computed constant bound, ?[c;3.5;-1]: null or not, the full form
        # says what q does, where the writer takes it as nullable. (In a
        # select list the writer keeps BETWEEN as q's within.)
        return bool(either) and nullable(low)
    return bool(either)


def expand_within(node: exp.Expr, filter: bool) -> exp.Expr:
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
    return exp.and_(*sides)


def operands(node: exp.Expr) -> None:
    """Read a comparison's sides as values, through a guard's NOT."""
    while isinstance(node, (exp.Not, exp.Paren)):
        node = node.this
    if isinstance(node, exp.Escape):
        node = node.this.this if isinstance(node.this, exp.Paren) else node.this
    if isinstance(node, (*ORDERED, exp.EQ, exp.NEQ, *CONTAINS)):
        walk(node)


def where_list(cond: exp.Expr) -> exp.Expr:
    """A WHERE's conjuncts with NOT (a OR b) as NOT a AND NOT b, the same in
    SQL's logic: the writer's where list, not (a), not (b)."""
    parts = list(bare_of(cond).flatten()) if isinstance(bare_of(cond), exp.And) else [cond]
    out, changed = [], False
    while parts:
        part = parts.pop(0)
        inner = bare_of(part.this) if isinstance(bare_of(part), exp.Not) else None
        if isinstance(inner, exp.Or):
            # Split again where a side is itself an or, as NOT (o >= n)'s
            # whole null form is: the writer lists each.
            sides = [negate(bare_of(x), True) for x in (inner.this, inner.expression)]
            parts[:0] = sides
            changed = True
        else:
            out.append(part)
    # Rebuilt flat, as the writer's list of conditions reads back.
    return exp.and_(*out) if changed or len(out) > 1 else cond


def flip_known(node: exp.Expr) -> exp.Expr | None:
    """NOT of a comparison of non-null values: not 3.5>=-1 is 3.5 < -1, as
    the writer folds it; not 2=7 is q's 2<>7. None for any other."""
    if (
        isinstance(node, (*ORDERED, exp.EQ))
        and not node.meta.get("guarded")
        and not (nullable(node.this) or nullable(node.expression))
    ):
        kind = exp.NullSafeNEQ if isinstance(node, exp.EQ) else NEGATED_Q[type(node)]
        return kind(this=node.this, expression=node.expression)
    return None


def negate(node: exp.Expr, filter: bool) -> exp.Expr:
    """NOT of a part already read: NOT NOT p is p, NOT IS DISTINCT FROM is
    IS NOT DISTINCT FROM (= against a literal), as the writer spells them."""
    if isinstance(node, exp.Not):
        return bare_of(node.this)
    if isinstance(node, exp.Boolean):
        return exp.Boolean(this=not node.this)  # NOT FALSE is TRUE, as written
    flipped = flip_known(node)
    if flipped is not None:
        return flipped
    if isinstance(node, exp.NullSafeEQ):
        return exp.NullSafeNEQ(this=node.this, expression=node.expression)
    if isinstance(node, exp.NullSafeNEQ):
        same = exp.EQ(this=node.this, expression=node.expression)
        if null_result(same) is not None:
            return faithful(same, filter)
        return exp.NullSafeEQ(this=node.this, expression=node.expression)
    return exp.Not(this=exp.Paren(this=node))


# Parents whose operand is a number, not a condition: a comparison there is
# q's 0b/1b, never unknown.
OPERAND_OF = (exp.Cast, exp.Add, exp.Sub, exp.Mul, exp.Div, exp.Mod, exp.Neg, exp.Abs)


def bare_of(node: exp.Expr) -> exp.Expr:
    while isinstance(node, exp.Paren):
        node = node.this
    return node


def walk(node: exp.Expr) -> exp.Expr:
    """Every child, a filter where SQL keeps rows on it and a value elsewhere."""
    if isinstance(node, exp.Select) and node.args.get("distinct"):
        # select distinct x>n: q's boolean has no unknown to keep a row for.
        for item in node.expressions:
            value = bare_of(item.this if isinstance(item, exp.Alias) else item)
            if isinstance(value, ORDERED):
                value.meta["q_operand"] = True
    group = node.args.get("group") if isinstance(node, exp.Select) else None
    if group is not None:
        # by k:x>n groups on q's boolean, which has no unknown: SQL's x > n
        # would make a group of the NULLs. Its whole null form, in GROUP BY
        # and in the select list alike, so the two stay one expression.
        keys = [bare_of(k) for k in group.expressions]
        for item in [*group.expressions, *node.expressions]:
            value = bare_of(item.this if isinstance(item, exp.Alias) else item)
            if value in keys and isinstance(value, ORDERED):
                value.meta["q_operand"] = True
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
                cond = faithful(value.this, filter=True)
                # A FILTER's WHERE is one q condition, not the writer's list.
                value.set("this", cond if isinstance(node, exp.Filter) else where_list(cond))
                continue
            if isinstance(node, exp.Join) and key == "on":
                node.set(key, faithful(value, filter=True))
                continue
            if isinstance(node, OPERAND_OF) and isinstance(bare_of(value), (*ORDERED, exp.Between)):
                bare_of(value).meta["q_operand"] = True
            node.set(key, faithful(value))
        elif isinstance(value, list):
            node.set(key, [faithful(v) if isinstance(v, exp.Expr) else v for v in value])
    return node
