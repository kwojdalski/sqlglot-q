"""One spelling of an expression's grouping, shared by reading and writing.

Both directions pass their tree through `canonical`, so a round trip lands on
the same text: SQL -> q -> SQL -> q gives the same q twice, and the SQL read
from q is parenthesised the same way whatever the q it came from wrote.
"""

from __future__ import annotations

from sqlglot import exp

# Operators whose operands SQL would misread without parentheses, and the
# operand slots that need them.
COMPOUND = (exp.Binary, exp.Not, exp.Is, exp.In, exp.Between, exp.Like, exp.ILike)
SLOTS = ("this", "expression", "low", "high")


def compound(node: exp.Expr) -> bool:
    if isinstance(node, exp.Neg):
        return not isinstance(node.this, exp.Literal)
    if isinstance(node, exp.DateDiff) and (node.text("unit") or "DAY").upper() in ("DAY", "DAYS"):
        # DATE_DIFF in days is q's subtraction of two dates, and is read
        # back as one: an operand parenthesised as a subtraction is.
        return True
    return isinstance(node, COMPOUND)


def canonical(node: exp.Expr) -> exp.Expr:
    """The tree with q's grouping and SQL's spelling of it: q's parentheses
    are dropped, since the tree already holds what they grouped, and every
    compound operand of an operator is parenthesised. sqlglot prints a tree
    without adding parentheses for precedence, so a*(b+c) read from q's
    a*b+c would otherwise print as a * b + c."""
    node = strip_parens(node)
    node = node.transform(unnegate).transform(one_case).transform(null_test)

    def wrap(n: exp.Expr) -> exp.Expr:
        if isinstance(n, (*COMPOUND, exp.Neg)):
            for slot in SLOTS:
                child = n.args.get(slot)
                if not isinstance(child, exp.Expr) or not compound(child):
                    continue
                if isinstance(n, exp.Escape) and slot == "this":
                    continue  # x LIKE p ESCAPE e is one operator
                if isinstance(n, exp.Not) and not isinstance(child, exp.Connector):
                    # SQL's NOT binds looser than everything but AND and OR:
                    # NOT b IN (...) is NOT (b IN (...)) already.
                    continue
                n.set(slot, exp.Paren(this=child))
        return n

    return node.transform(wrap)


def unnegate(node: exp.Expr) -> exp.Expr:
    """b NOT LIKE 'x%' arrives as Like(negate=True) from newer sqlglot; as
    NOT around a plain Like, nothing downstream can miss the NOT."""
    if node.args.get("negate"):
        node = node.copy()
        node.set("negate", None)
        return exp.Not(this=node)
    return node


def null_test(node: exp.Expr) -> exp.Expr:
    """x IS NOT DISTINCT FROM NULL is x IS NULL, and IS DISTINCT FROM NULL is
    NOT x IS NULL: q's x=0N and not null x, one spelling either way."""
    if not isinstance(node, (exp.NullSafeEQ, exp.NullSafeNEQ)):
        return node
    a, b = node.this, node.expression
    if isinstance(a, exp.Null):
        a, b = b, a
    if not isinstance(b, exp.Null):
        return node
    test = exp.Is(this=a.copy(), expression=exp.Null())
    return test if isinstance(node, exp.NullSafeEQ) else exp.Not(this=test)


def one_case(node: exp.Expr) -> exp.Expr:
    """CASE WHEN a THEN x ELSE CASE WHEN b THEN y ELSE z END END is one CASE,
    WHEN a ... WHEN b ... ELSE z: q's ?[a;x;?[b;y;z]] either way."""
    if not isinstance(node, exp.Case) or node.this is not None:
        return node
    inner = node.args.get("default")
    while isinstance(inner, exp.Paren):
        inner = inner.this
    if not (isinstance(inner, exp.Case) and inner.this is None):
        return node
    node = node.copy()
    inner = inner.copy()
    node.set("ifs", [*node.args["ifs"], *inner.args["ifs"]])
    node.set("default", inner.args.get("default"))
    return one_case(node)


def strip_parens(node: exp.Expr) -> exp.Expr:
    """Every Paren replaced by what it holds. sqlglot's transform does not
    descend into a node it has just replaced, so ((x)) would keep its inner
    parentheses; this removes them all."""
    while isinstance(node, exp.Paren):
        node = node.this
    for paren in list(node.find_all(exp.Paren)):
        inner = paren.this
        while isinstance(inner, exp.Paren):
            inner = inner.this
        paren.replace(inner)
    return node
