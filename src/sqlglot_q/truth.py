"""SQL's three-valued logic, in q, wherever SQL keeps rows on a condition.

In SQL a comparison with NULL is unknown, and WHERE, HAVING, CASE WHEN and
FILTER keep a row only where the condition is true. q has no unknown: a null
is the smallest value of its type, so 0N<3 is true, 0N<>3 is true and 0N=0N
is true, and `not` turns a false into a true. So in those places a condition
is written as what makes it *definitely true* (`holds`), and a NOT as what
makes its operand *definitely false* (`fails`):

    a < 3          (not null a)&a<3        a null row is not kept
    NOT (a > 2)    (not null a)&a<=2
    a > 3          a>3                     a null is already not > 3
    a <> b         (not null a)&(not null b)&a<>b

A guard is only added on a side that can be null and would make q say yes;
literals cannot be null. parser.py strips these guards when reading q back.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlglot import exp

if TYPE_CHECKING:
    from sqlglot_q.generator import QGenerator

# Text tests, all q's like: a null symbol is ` and matches "*".
TEXT_TESTS = (exp.Like, exp.ILike, exp.StartsWith, exp.EndsWith, exp.Contains)

NEGATED = {
    exp.EQ: exp.NEQ,
    exp.NEQ: exp.EQ,
    exp.GT: exp.LTE,
    exp.GTE: exp.LT,
    exp.LT: exp.GTE,
    exp.LTE: exp.GT,
}


def escaped(node: exp.Escape) -> exp.Expr:
    """The LIKE an ESCAPE qualifies."""
    test = node.this
    while isinstance(test, (exp.Paren, exp.Not)):
        test = test.this
    return test


def nullable(node: exp.Expr) -> bool:
    """Whether a value can be null: a literal cannot."""
    while isinstance(node, (exp.Paren, exp.Lower, exp.Upper)):
        node = node.this  # LOWER('Ab'), as x ILIKE is written, is no null
    if isinstance(node, (exp.Literal, exp.Boolean, exp.Interval)):
        return False
    if isinstance(node, exp.Neg) and isinstance(node.this, exp.Literal):
        return False
    return not (isinstance(node, exp.Cast) and isinstance(node.this, exp.Literal))


def guarded(gen: QGenerator, sides: list[exp.Expr], text: str) -> str:
    seen, guards = [], []
    for side in sides:
        while isinstance(side, (exp.Lower, exp.Upper)) and nullable(side.this):
            # LOWER(g) is null exactly where g is: guarded as g, as the
            # reader's g ILIKE is.
            side = side.this
        if nullable(side) and side not in seen:
            seen.append(side)
            guards.append(f"(not {gen.is_null(gen.operand(side))})")
    return "&".join([*guards, text]) if guards else text


def comparison_guards(node: exp.Expr) -> list[exp.Expr]:
    """The sides whose null would make q's comparison true: the right side of
    > and >= (x>0N), the left of < and <= (0N<x), both of <> and, for =,
    one side when both can be null (0N=0N)."""
    a, b = node.this, node.expression
    if isinstance(node, (exp.GT, exp.GTE)):
        return [b]
    if isinstance(node, (exp.LT, exp.LTE)):
        return [a]
    if isinstance(node, exp.NEQ):
        return [a, b]
    return [a] if nullable(a) and nullable(b) else []


def null_condition(node: exp.Expr) -> bool:
    """NULL or CAST(NULL AS BOOLEAN): a condition that is always unknown."""
    if isinstance(node, exp.Cast) and node.to.this == exp.DataType.Type.BOOLEAN:
        node = node.this
    return isinstance(node, exp.Null)


def par(text: str) -> str:
    """A side of & or |, parenthesised unless a boolean literal, as the
    generator writes 0b and 1b bare."""
    return text if text in ("0b", "1b") else f"({text})"


def holds(gen: QGenerator, node: exp.Expr) -> str:
    """q true exactly where the SQL condition is true."""
    if isinstance(node, exp.Paren):
        return holds(gen, node.this)
    if null_condition(node):
        return "0b"  # unknown: neither kept nor, under NOT, kept either
    if isinstance(node, (exp.NullSafeEQ, exp.NullSafeNEQ)):
        return gen.sql(node)  # q's = and <> are null-safe already
    if isinstance(node, (exp.EQ, exp.NEQ)) and (
        three_valued(node.this) or three_valued(node.expression)
    ):
        # (n < 3) = TRUE: unknown where n is null, so not kept; q's n<3 is 1b.
        same = same_truth(gen, node.this, node.expression)
        return same if isinstance(node, exp.EQ) else differ(gen, node.this, node.expression)
    if isinstance(node, tuple(NEGATED)):
        return guarded(gen, comparison_guards(node), gen.sql(node))
    if isinstance(node, exp.Not):
        inner = node.this.unnest() if isinstance(node.this, exp.Paren) else node.this
        if isinstance(inner, exp.Connector) and not three_valued(inner):
            # Never unknown: q's own not of its value, as unknown() writes
            # it, rather than pushed in by De Morgan, so the two spellings
            # settle; the reader reads what is under a not as values.
            return f"not ({gen.sql(inner)})"
        return fails(gen, node.this)
    if isinstance(node, (exp.And, exp.Or)):
        glyph = "&" if isinstance(node, exp.And) else "|"
        from sqlglot_q.generator import condition_like

        if not all(condition_like(x) for x in (node.this, node.expression)):
            # A boolean column a side: q's and/or, as the reader takes a
            # column beside them for a condition (f|x reads as GREATEST).
            glyph = " and " if isinstance(node, exp.And) else " or "
        return f"{par(holds(gen, node.this))}{glyph}{par(holds(gen, node.expression))}"
    if isinstance(node, exp.Is):
        return gen.sql(node)
    if (
        isinstance(node, exp.Coalesce)
        and len(node.expressions) == 1
        and isinstance(node.expressions[0], exp.Boolean)
        and node.expressions[0].this
        and three_valued(node.this)
    ):
        # COALESCE(c, TRUE) kept where c is not false: not of all of it,
        # parenthesised as the NOT COALESCE(.., FALSE) it reads back as is.
        return f"not ({fails(gen, node.this)})"
    if isinstance(node, exp.In):
        if node.args.get("query") is None:
            values = [v for v in node.expressions if not isinstance(v, exp.Null)]
            if not values:
                return "0b"
            node = node.copy()
            node.set("expressions", values)
            # A null is in no list without a null: 0N in 1 2 is false.
            return gen.sql(node)
        if isinstance(node.this, exp.Tuple):
            return gen.sql(node)  # TUPLE_IN keeps nulls out itself
        # A subquery can hold a null, and 0N in (...;0N) is true.
        return guarded(gen, [node.this], gen.in_sql(node, raw=True))
    if isinstance(node, exp.Between):
        # x within (lo;hi) is x>=lo & x<=hi: a null lo makes x>=lo true,
        # and then a null x too; a null x or hi alone already fails.
        low = node.args["low"]
        sides = [low, node.this] if nullable(low) else []
        return guarded(gen, sides, gen.sql(node))
    if isinstance(node, exp.Escape):
        return guarded(gen, [escaped(node).this], gen.sql(node))
    if isinstance(node, TEXT_TESTS):
        # A null symbol is ` , the empty one: only a pattern that matches
        # the empty text ('%', '') matches it, and only those need a guard.
        pattern = node.expression
        if isinstance(pattern, exp.Literal) and pattern.is_string:
            if isinstance(node, (exp.Like, exp.ILike)) and pattern.this.replace("%", ""):
                return gen.sql(node)
            if not isinstance(node, (exp.Like, exp.ILike)) and pattern.this:
                return gen.sql(node)
        return guarded(gen, [node.this], gen.sql(node))
    return gen.sql(node)


def three_valued(node: exp.Expr) -> bool:
    """A condition SQL can find unknown, where q's boolean says true or false:
    a comparison or test over a value that can be null, or a connective or
    NOT of one. IS, IS DISTINCT FROM, EXISTS and literals are never unknown."""
    from sqlglot_q.generator import condition_like

    while isinstance(node, exp.Paren):
        node = node.this
    if not condition_like(node) or isinstance(
        node, (exp.Boolean, exp.Is, exp.NullSafeEQ, exp.NullSafeNEQ, exp.Exists, exp.Coalesce)
    ):
        return False  # COALESCE(p, FALSE) has its unknown decided
    if isinstance(node, exp.Not):
        return three_valued(node.this)
    if isinstance(node, exp.Connector):
        return three_valued(node.this) or three_valued(node.expression)
    return any(nullable(v) for v in node.iter_expressions() if not isinstance(v, exp.Boolean))


def unknown_sides(node: exp.Expr) -> list[exp.Expr] | None:
    """The values whose null makes a comparison (or NOT of one) unknown;
    None for anything else."""
    while isinstance(node, (exp.Paren, exp.Not)):
        node = node.this
    if type(node) not in NEGATED or not three_valued(node):
        return None
    return [s for s in (node.this, node.expression) if nullable(s)]


def unknown(gen: QGenerator, node: exp.Expr) -> str:
    """q true exactly where the SQL condition is unknown (NULL)."""
    while isinstance(node, exp.Paren):
        node = node.this
    if not three_valued(node):
        return "0b"
    if isinstance(node, exp.Not):
        return unknown(gen, node.this)
    if type(node) in NEGATED:
        # A comparison is unknown exactly where a side is null.
        tests = [gen.is_null(gen.sql(s)) for s in (node.this, node.expression) if nullable(s)]
        return tests[0] if len(tests) == 1 else "|".join(f"({t})" for t in tests)
    return f"not (({holds(gen, node)})|({fails(gen, node)}))"


def same_truth(gen: QGenerator, a: exp.Expr, b: exp.Expr) -> str | None:
    """a IS NOT DISTINCT FROM b where a side is a condition SQL can find
    unknown: q's = of its two-valued boolean would call an unknown true or
    false. Against TRUE or FALSE it is where a holds or fails; otherwise both
    hold, both fail, or both are unknown. None when neither side is one."""
    if three_valued(b) and not three_valued(a):
        a, b = b, a
    if not three_valued(a):
        return None
    if isinstance(b, exp.Boolean):
        return holds(gen, a) if b.this else fails(gen, a)
    if three_valued(b):
        both = [
            f"({holds(gen, a)})&({holds(gen, b)})",
            f"({fails(gen, a)})&({fails(gen, b)})",
            f"({unknown(gen, a)})&({unknown(gen, b)})",
        ]
        # Nested as the reader reads a|b|c (right to left), so it settles.
        return f"({both[0]})|(({both[1]})|({both[2]}))"
    # b a two-valued boolean (a q boolean column is never null).
    value = gen.operand(b)
    return f"(({holds(gen, a)})&{value})|(({fails(gen, a)})&not {value})"


def differ(gen: QGenerator, a: exp.Expr, b: exp.Expr) -> str:
    """a <> b definitely true, a side a condition SQL can find unknown: one
    holds and the other fails."""
    if three_valued(b) and not three_valued(a):
        a, b = b, a
    if isinstance(b, exp.Boolean):
        return fails(gen, a) if b.this else holds(gen, a)
    if three_valued(b):
        return f"(({holds(gen, a)})&({fails(gen, b)}))|(({fails(gen, a)})&({holds(gen, b)}))"
    value = gen.operand(b)
    return f"(({holds(gen, a)})&not {value})|(({fails(gen, a)})&{value})"


def fails(gen: QGenerator, node: exp.Expr) -> str:
    """q true exactly where the SQL condition is false (not unknown)."""
    if isinstance(node, exp.Paren):
        return fails(gen, node.this)
    if null_condition(node):
        return "0b"
    if isinstance(node, exp.NullSafeEQ):
        return gen.sql(exp.NullSafeNEQ(this=node.this.copy(), expression=node.expression.copy()))
    if isinstance(node, exp.NullSafeNEQ):
        return gen.sql(exp.NullSafeEQ(this=node.this.copy(), expression=node.expression.copy()))
    if type(node) in NEGATED:
        flipped = NEGATED[type(node)](this=node.this.copy(), expression=node.expression.copy())
        return holds(gen, flipped)
    if isinstance(node, exp.Not):
        return holds(gen, node.this)
    if isinstance(node, exp.And):
        return f"{par(fails(gen, node.this))}|{par(fails(gen, node.expression))}"
    if isinstance(node, exp.Or):
        return f"{par(fails(gen, node.this))}&{par(fails(gen, node.expression))}"
    if isinstance(node, exp.Is):
        if isinstance(node.expression, exp.Boolean):
            inner = node.this
            while isinstance(inner, exp.Paren):
                inner = inner.this
            value = bool(node.expression.this)
            if isinstance(inner, exp.And if value else exp.Or):
                # (p AND q) IS NOT TRUE: p or q is not true. De Morgan, as
                # the reader's NOT (COALESCE(p, FALSE) AND ...) is written.
                sides = [
                    exp.Not(
                        this=exp.Is(
                            this=exp.Paren(this=x.copy()), expression=node.expression.copy()
                        )
                    )
                    for x in (inner.this, inner.expression)
                ]
                return holds(gen, exp.Or(this=sides[0], expression=sides[1]))
            # c IS TRUE is never unknown. A null test or a text already
            # parenthesised takes q's not bare, as NOT c is read back.
            from sqlglot_q.query import enclosed

            if not three_valued(inner):
                # c never unknown: c IS TRUE fails where c does, IS FALSE
                # where c holds, written as NOT c and c are.
                return fails(gen, inner) if value else holds(gen, inner)
            text = gen.sql(node)
            if isinstance(inner, exp.Is) or enclosed(text):
                return f"not {text}"
            return f"not ({text})"
        return f"not {gen.sql(node)}"
    if isinstance(node, exp.In):
        query = node.args.get("query")
        if query is None:
            if any(isinstance(v, exp.Null) for v in node.expressions):
                return "0b"  # x NOT IN (..., NULL) is never true
            return guarded(gen, [node.this], f"not {gen.sql(node)}")
        if isinstance(node.this, exp.Tuple):
            return gen.refuse("(a, b) NOT IN (SELECT ...) has no q translation here")
        # x NOT IN (SELECT ...) is never true once the subquery has a null.
        text = gen.in_sql(node, raw=True)
        if text.startswith("'"):
            return text  # refused
        values = gen.in_values(node)
        return guarded(gen, [node.this], f"(not {text})&not any null {values}")
    if isinstance(node, exp.Between):
        sides = [node.this, node.args["low"], node.args["high"]]
        return guarded(gen, sides, f"not {gen.sql(node)}")
    if isinstance(node, TEXT_TESTS):
        return guarded(gen, [node.this], f"not {gen.sql(node)}")
    if isinstance(node, exp.Escape):
        return guarded(gen, [escaped(node).this], f"not {gen.sql(node)}")
    if isinstance(node, exp.Boolean):
        return "0b" if node.this else "1b"
    if isinstance(node, exp.Exists):
        from sqlglot_q.correlated import exists

        query = node.this.this if isinstance(node.this, exp.Subquery) else node.this
        correlated = exists(gen, query, negated=True)
        if correlated is not None:
            return correlated
    return f"not {gen.operand(node)}"
