"""The sixth sweep's queries, found by fuzzing both directions: each runs in
DuckDB as SQL and in q as its translation, and reads back to the same q
(tests/test_roundtrip.py, which also checks the SQL read back gives DuckDB
the same rows)."""

from __future__ import annotations

import pytest
import sqlglot

from tests.integration.harness import run_duckdb, run_q, same
from tests.integration.test_sql_more import DATA

QUERIES = [
    # An aggregate over a constant reads it once per row, as SQL does: q's
    # sum 2 is 2, and count `x where not null `x indexes an atom.
    "SELECT COUNT(1) AS a, SUM(2) AS b, COUNT(NULL) AS c FROM t",
    "SELECT g, COUNT('x') AS a, SUM(1) AS b FROM t GROUP BY g",
    "SELECT MEDIAN(2.5) AS m, COUNT(DISTINCT 7) AS d, STDDEV_SAMP(2.0) AS s FROM t",
    "SELECT MIN(2) AS a, AVG(3) AS b, SUM(4) AS c FROM t WHERE o > 100",
    "SELECT g, SUM(2) OVER (PARTITION BY g) AS a FROM t",
    # A constant FILTER keeps every row (o where 1b is the first only), and
    # a constant's FILTER is kept (it was dropped).
    "SELECT SUM(o) FILTER (WHERE TRUE) AS a, SUM(o) FILTER (WHERE FALSE) AS b FROM t",
    "SELECT COUNT('x') FILTER (WHERE o > 1) AS a, MEDIAN(2) FILTER (WHERE o > 1) AS m FROM t",
    "SELECT g, COUNT(2) FILTER (WHERE n > 2) AS a FROM t GROUP BY g",
    # COUNT and MEDIAN of an expression, and FILTER on them, read back.
    "SELECT COUNT(o + 1) AS a, MEDIAN(x + 1) AS m, COUNT(DISTINCT o + 1) AS d FROM t",
    "SELECT g, COUNT(UPPER(s)) AS a FROM t GROUP BY g",
    "SELECT COUNT(g) FILTER (WHERE o > 1) AS a, MEDIAN(x) FILTER (WHERE o > 1) AS m FROM t",
    "SELECT COUNT(DISTINCT g) FILTER (WHERE n < 3) AS a FROM t",
    "SELECT STRING_AGG(g, ',') FILTER (WHERE v > 10) AS a FROM u",
    # IF is CASE: a null of the other branch's type, not a long null.
    "SELECT IF(o > 1, g, NULL) AS z FROM t",
    "SELECT IF(o > 1, NULL, d) AS z FROM t",
    # A comparison as a value is unknown where SQL says so.
    "SELECT o FROM t WHERE (n < 3) = TRUE",
    "SELECT o FROM t WHERE (n < 3) <> FALSE",
    "SELECT o, (n < 3) IS NULL AS a, (n < x) IS NOT NULL AS b FROM t",
    "SELECT o, (n < 3) IS NOT DISTINCT FROM TRUE AS z FROM t",
    "SELECT o, (n < 3) IS DISTINCT FROM (o > 1) AS z FROM t",
    "SELECT SUM(CAST(n < 3 AS INT)) AS a FROM t",
    "SELECT o, CAST(n < 3 AS INT) AS a, CAST(n < 3 AS INT) IS NULL AS b FROM t",
    "SELECT COUNT(n < 3) AS a, COUNT(n < x) AS b FROM t",
    "SELECT o FROM t WHERE (n < 3) IS NULL",
    "SELECT o FROM t WHERE ((n < 3) AND (o > 1)) IS NULL",
    # NOT of IS TRUE / IS FALSE / COALESCE(p, FALSE) over a connective.
    "SELECT o FROM t WHERE NOT ((n < 3 OR o > 1) IS TRUE)",
    "SELECT o FROM t WHERE NOT COALESCE(n < 3 OR o > 1, FALSE)",
    "SELECT o FROM t WHERE (n < 3 OR o > 1) IS FALSE",
    "SELECT o FROM t WHERE NOT ((n < 3 AND o > 1) IS TRUE)",
    # A NULL condition is never true, NOT of it neither.
    "SELECT o FROM t WHERE CAST(NULL AS BOOLEAN)",
    "SELECT o FROM t WHERE NOT CAST(NULL AS BOOLEAN)",
    "SELECT o, CASE WHEN CAST(NULL AS BOOLEAN) THEN 1 ELSE 2 END AS z FROM t",
    "SELECT SUM(o) FILTER (WHERE NOT CAST(NULL AS BOOLEAN)) AS a FROM t",
    "SELECT o FROM t WHERE STARTS_WITH(NULL, 'a') OR o > 1",
    "SELECT COALESCE(NULL, n, 3) AS a, COALESCE(CAST(NULL AS DATE), d) AS b FROM t",
    # x IN (a column, ...) is x = a OR ..., row by row.
    "SELECT o FROM t WHERE o IN (n, 3)",
    "SELECT o FROM t WHERE o NOT IN (n, 3)",
    "SELECT o FROM t WHERE 3 IN (o, n)",
    "SELECT o FROM t WHERE g IN (s, 'a')",
    # A typed null of a temporal literal is enlisted: 2024.01.01 0N is a
    # list of two dates.
    "SELECT o, CASE WHEN o > 1 THEN DATE '2024-01-01' END AS z FROM t",
    "SELECT o, NULLIF(DATE '2024-01-31', d) AS z FROM t",
    "SELECT o, CASE WHEN o > 1 THEN INTERVAL 1 DAY END AS z FROM t",
    # A DOUBLE cast to an integer rounds half to even; reads back as one.
    "SELECT o, CAST(2.5e0 AS BIGINT) AS a, CAST(-2.5e0 AS INT) AS b FROM t",
    # A window named as a column the select also reads.
    "SELECT ROW_NUMBER() OVER (ORDER BY o, s) AS n, n + 1 AS m FROM t",
    "SELECT SUM(o) OVER (PARTITION BY g) AS n, n FROM t",
    # GROUP BY of constants only.
    "SELECT 'b' AS z FROM t GROUP BY 1",
    "SELECT 1 AS one FROM t WHERE o > 100 GROUP BY 1",
    # The guard under LOWER and UPPER.
    "SELECT n FROM t WHERE LOWER(s) NOT LIKE 'a%'",
    "SELECT n FROM t WHERE UPPER(s) NOT LIKE 'A%'",
    "SELECT n FROM t WHERE LOWER(s) LIKE 'A%'",
    "SELECT n FROM t WHERE LOWER(g) < 'b'",
    # A nested CASE or NULLIF takes its typed null from a branch that has a
    # type, and reads back flattened, so the round trip settles.
    "SELECT CASE WHEN o > 2 THEN NULL ELSE CASE WHEN n > 1 THEN NULL ELSE x END END AS z FROM t",
    "SELECT NULLIF(CASE WHEN o > 1 THEN NULL ELSE s END, 'a') AS z FROM t",
    # A day difference under + is parenthesised the same way both directions.
    "SELECT DATE_DIFF('day', d, DATE '2024-03-01') + 1 AS z FROM t",
    # A comparison under a CAST in WHERE: the guard and its reading settle.
    "SELECT o FROM t WHERE CAST(n < 3 AS INT) = 1",
    "SELECT o FROM t WHERE CAST(n > 3 AS INT) = 0",
    # A cast of a condition that may be unknown: its NOT stays q's not.
    "SELECT CAST((n > 1 AND x > 2) AS INT) AS a, CAST((n > 1 OR x > 2) AS INT) AS b FROM t",
    "SELECT CAST(s LIKE 'a%' AS INT) AS z FROM t",
    # ILIKE of a concatenation, written as LOWER(...) LIKE is.
    "SELECT o FROM t WHERE g || s ILIKE 'A%'",
    "SELECT o FROM t WHERE 'b' || 'a' ILIKE 'B%'",
    # LEAST of three, the same nested or flat.
    "SELECT LEAST(o, n, 2) AS a, LEAST(LEAST(1, o), x) AS b FROM t",
    "SELECT COUNT(*) AS c FROM t GROUP BY LEAST(LEAST(1, o), n)",
    # Every argument null, and a cast of a condition unknown on every row.
    "SELECT COALESCE(CAST(NULL AS INT), NULL) AS z FROM t",
    "SELECT CAST(NULL LIKE 'a' AS INT) AS z FROM t",
    # COALESCE of a condition SQL can find unknown: q's comparison is never
    # null, so ^ would never fill it.
    "SELECT o, n, COALESCE(n > 2, o > 2) AS z FROM t",
    "SELECT o FROM t WHERE COALESCE(n > 2, x > 2, o > 1)",
    # A HAVING aggregate's FILTER runs over the group's rows, inside the by.
    "SELECT g, COUNT(*) AS c FROM t GROUP BY g HAVING SUM(o) FILTER (WHERE n > 1) > 1",
    "SELECT g FROM t GROUP BY g HAVING COUNT(*) FILTER (WHERE x > 2) >= 1",
    # NOT of a constant: one spelling both ways.
    "SELECT x FROM t WHERE NOT (COALESCE(TRUE, FALSE))",
    "SELECT d, (NOT (FALSE) AND TRUE) AS c FROM t",
    # * over QUALIFY's and DISTINCT ON's subquery: not the window column.
    "SELECT * FROM t QUALIFY o = MAX(o) OVER (PARTITION BY g)",
    "SELECT DISTINCT ON (g) * FROM t ORDER BY g, o",
    # * REPLACE is q's update, which replaces the column where it stands.
    "SELECT * REPLACE (COALESCE(n, 0) AS n) FROM t",
    "SELECT t.* REPLACE (n * 2 AS n, o + 1 AS o) FROM t WHERE x > 0",
    "SELECT t.* EXCLUDE (n) FROM t",
    # A table's column list renames its first columns; LIMIT NULL is none.
    "SELECT * FROM t AS a(p, q)",
    "SELECT a.p, o FROM t AS a(p) WHERE p > 'a'",
    "SELECT o FROM t LIMIT NULL",
    # NOT of a comparison as a value is the select list's convention; NOT NOT
    # and NOT ... NOT LIKE fold; LAG by 0 is the value.
    "SELECT o, n, NOT (o < n) AS c FROM t WHERE NOT n IS NULL",
    "SELECT NOT g NOT LIKE 'a%' AS c FROM t",
    "SELECT o FROM t WHERE NOT NOT (n > 2)",
    "SELECT COALESCE((NULL), d) AS c FROM t",
    "SELECT o, LAG(o, 0) OVER (ORDER BY o, s) AS z FROM t",
    # A length or count below 1 is none, not counted from the end.
    "SELECT LPAD(s, CAST(n AS INT), '*') AS a, RPAD(s, -1, '*') AS b, REPEAT(s, n) AS c FROM t",
    "SELECT SUBSTRING(s, 0, 2) AS a, SUBSTRING(s, 0) AS b, SUBSTRING(s, n, 2) AS c FROM t",
    "SELECT ATAN2(0, -1) AS a, ATAN2(n, o) AS b FROM t",
    # A constant that can be NULL makes || NULL; COALESCE(.., FALSE) of a
    # test q finds true on a null; IN of a constant that can be NULL.
    "SELECT g, MAX(LEFT(NULL, 2) || UPPER(g)) AS a FROM t GROUP BY g",
    "SELECT g || NULLIF('a', s) AS c FROM t",
    "SELECT n, o, COALESCE(n BETWEEN o AND 1, FALSE) AS c FROM t",
    "SELECT s, COALESCE(s LIKE '%', FALSE) AS c FROM t",
    "SELECT n FROM t WHERE n IN (NULLIF(1, 1), 3)",
    "SELECT COUNT(*) FILTER (WHERE FALSE) AS a, SUM(o) FILTER (WHERE NULL) AS b FROM t",
    "SELECT n FROM t WHERE NOT COALESCE(n IS NULL, FALSE) AND '' ILIKE '%'",
    "SELECT s, s LIKE '%' AS a, s NOT LIKE '' AS b FROM t",
    "SELECT v, NOT (ABS(v) IS NOT DISTINCT FROM v) AS c FROM u",
    "SELECT n, o FROM t WHERE n IN (COALESCE(o - o, NULL), 1)",
    # GROUPS from UNBOUNDED PRECEDING takes the current row's peers; a
    # running COUNT; nested simple CASE and NULLIF.
    "SELECT n, SUM(o) OVER (ORDER BY n GROUPS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW)"
    " AS c FROM t",
    "SELECT n, COUNT(o) OVER (ORDER BY n ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW)"
    " AS c FROM t",
    "SELECT n, CASE n WHEN 1 THEN 2 ELSE CASE o WHEN 3 THEN 4 END END AS c FROM t",
    "SELECT n, NULLIF(NULLIF(n, 1), 2) AS c FROM t",
    "SELECT n FROM t WHERE (n) IS NULL OR NOT (n > 1 AND o < 2)",
    # COUNT(DISTINCT) of a condition; NOT =; || of symbols; a nullable
    # high bound; constant comparisons cast.
    "SELECT COUNT(DISTINCT n > 1) AS a, COUNT(DISTINCT CAST(NULL AS BOOLEAN)) AS b FROM t",
    "SELECT g, COUNT(DISTINCT x > 1) AS c FROM t GROUP BY g",
    "SELECT n FROM t WHERE NOT x = n",
    "SELECT g, s, g || s AS a, CONCAT(g, s) AS b FROM t",
    "SELECT n, CAST(0 BETWEEN 0 AND n AS INT) AS c FROM t",
    "SELECT n, CAST(UPPER('ab') <> 'x' AS INT) AS a, CAST('Ab' ILIKE 'A%' AS INT) AS b FROM t",
    # Aggregates and windows of a condition skip its unknowns.
    "SELECT MIN(n > 1) AS a, MAX(n > 1) AS b, MAX(DISTINCT n > 1) AS c FROM t",
    "SELECT g, MIN(x > 1) AS a, MAX(x > 1) AS b FROM t GROUP BY g",
    "SELECT n, MIN(n > 1) OVER (PARTITION BY g) AS a, COUNT(n > 1) OVER (PARTITION BY g) AS b"
    " FROM t",
    "SELECT COUNT(n > 1) FILTER (WHERE o > 1) AS c FROM t",
    "SELECT MODE(n > 1) AS a, ANY_VALUE(n > 1) AS b, ARG_MIN(g, n > 1) AS c FROM t",
    "SELECT n, FIRST_VALUE(x + 1) OVER (ORDER BY n) AS a, CAST(n > 1 AS VARCHAR) AS b FROM t",
    "SELECT n, o FROM t ORDER BY n > 1, n, o",
    "SELECT n, o FROM t ORDER BY n > 1 DESC NULLS FIRST, n, o",
    "SELECT n FROM t WHERE NOT NULL IS TRUE",
    "SELECT s, STARTS_WITH(s, 'a') AS a, ENDS_WITH(s, 'z') AS b FROM t",
    "SELECT s FROM t WHERE STARTS_WITH(s, 'a_') OR ENDS_WITH(s, '_x')",
    "SELECT n, o FROM t WHERE COALESCE(n > 1 AND x < 3, TRUE)",
    "SELECT n, o FROM t WHERE NOT COALESCE(n > 1, TRUE)",
    "SELECT n, o FROM t WHERE (n > 1) IS DISTINCT FROM (x > 1)",
    "SELECT g, COUNT(*) FILTER (WHERE g = 'a') AS h, SUM(n) FILTER (WHERE UPPER(g) = 'A') AS i"
    " FROM t GROUP BY g",
    "SELECT g FROM t GROUP BY g HAVING COUNT(n) FILTER (WHERE RIGHT(g, 2) NOT LIKE 'a%') > 1",
    "SELECT COALESCE(COALESCE(CAST(NULL AS BOOLEAN), FALSE), FALSE) OR g = 'a' AS c FROM t",
    "SELECT g || s || CAST(o AS VARCHAR) AS c, NULLIF(s || 'x', g) AS d FROM t",
    "SELECT CAST(1.5 + 1 AS BIGINT) AS a, CAST(1.5e0 + 1 AS BIGINT) AS b,"
    " CAST(o * 2.5e0 AS INT) AS c FROM t",
    "SELECT t.g, u.v, t2.w FROM t JOIN u ON t.g = u.g JOIN t2 ON t.o = t2.w",
    "SELECT t.g, u.v, t2.w FROM t JOIN u ON t.g = u.g JOIN t2 ON u.v = t2.a",
    "SELECT a.g, b.s FROM t a LEFT JOIN t b ON a.o = b.n",
    "SELECT n, COALESCE(n IN (SELECT a FROM t2), FALSE) AS f,"
    " COALESCE(n NOT IN (SELECT a FROM t2), FALSE) AS h FROM t",
    "SELECT t.g, t.n, u.v, SUM(u.v) OVER (PARTITION BY t.g ORDER BY t.n) AS r"
    " FROM t JOIN u ON t.g = u.g",
    "SELECT t.g, t.n, x.s FROM t JOIN t2 ON t.n = t2.w JOIN t x ON t2.w = x.o",
    "SELECT n FROM t WHERE NOT ((n IS NULL) IS TRUE)",
    "SELECT n, s FROM t WHERE NOT ((NOT (s LIKE 'a%')) IS TRUE)",
    "SELECT MAX(o) FILTER (WHERE n > 1 AND (o > 1 AND x > 1)) AS m FROM t",
    "SELECT COUNT(d) FILTER (WHERE COALESCE(CAST(NULL AS BOOLEAN), FALSE) IS TRUE) AS c FROM t",
    "SELECT (s LIKE 'a%' OR COALESCE(NOT (TRUE), FALSE)) AS c0 FROM t",
    "SELECT o FROM t WHERE UPPER(UPPER(g)) NOT LIKE '%Z'",
    "SELECT w FROM t2 WHERE NOT (COALESCE('b' NOT IN ('x', 'b'), FALSE))",
    "SELECT w FROM t2 WHERE CAST(LENGTH('a') AS VARCHAR) NOT LIKE '2%'",
    "SELECT w FROM t2 WHERE NOT (COALESCE(STARTS_WITH('x_y', 'a'), FALSE))",
    "SELECT a.g, b.v FROM t a JOIN u b ON a.o = b.v AND a.g = b.g",
    "SELECT g, MAX(x) AS m FROM t GROUP BY g HAVING MIN(o) < 3 AND MAX(x) > 0",
    "SELECT g, n FROM t WHERE CAST(n AS BOOLEAN)",
    "SELECT g, CASE WHEN CAST(n AS BOOLEAN) THEN 1 ELSE 0 END AS c FROM t",
    "SELECT COUNT(*) FILTER (WHERE CAST(n AS BOOLEAN)) AS c FROM t",
    "SELECT NOT ((n IS DISTINCT FROM 1) IS TRUE) AS c FROM t",
]

ONE_WAY: set[str] = set()


@pytest.fixture(scope="module")
def answers():
    qs = [sqlglot.transpile(sql, read="duckdb", write="q")[0] for sql in QUERIES]
    return dict(zip(QUERIES, zip(qs, run_q(DATA, qs), strict=True), strict=True))


@pytest.mark.parametrize("sql", QUERIES, ids=QUERIES)
def test_q_returns_what_duckdb_returns(answers, sql):
    q, got = answers[sql]
    expected = run_duckdb(DATA, sql)
    assert not isinstance(got, str), f"q refused {q}: {got}"
    ordered = bool(sqlglot.parse_one(sql, read="duckdb").args.get("order"))
    assert same(got, expected, ordered), f"{q}\nq:      {got}\nduckdb: {expected}"


# q read back: run in q and, as SQL, in DuckDB, the same rows.
READ_RUN = [
    "select distinct k:x>n from t",
    "select c:count i by k:x>n from t",
    "select c:sum 1 by g from t",
    "select m:max n, c:sum 2 from t",
    "select c:sum n>1 by g from t",
    "select c:avg n>1 by g from t",
    "select from t where not (0N>7)|n>1",
    # A nullable high bound, and a within cast under not in a filter.
    "select c:`long$0 within (0;n) from t",
    "select from t where not `long$x within (ceiling 1;n+7)",
    # q's `long$ rounds a float half away from zero: 2.5 is 3, as ROUND.
    "select z:`long$x+1 from t",
    "select z:`int$x*3 from t",
    # (lower s) like "A*" matches nothing: the lowered text has no A.
    'select from t where (lower s) like "A*"',
    'select from t where (lower s) like "a*"',
    "select a:count (n+1) where not null (n+1) from t",
    # n>3 under a cast is q's boolean, 0b on a null: four rows, not three.
    "select o from t where (`int$n>3)=0",
    "select o from t where (n>3)=0b",
    # A null is q's smallest value: x>=0n always, 0n<x where x is not null.
    "select o from t where 0n<x",
    "select o from t where 0n>=x",
    "select o from t where x>=0n",
    "select o from t where 0N<>neg n",
    # q's min is null where either side is.
    "select c:o&n from t",
    "select c:(o|1)&(7|n) from t",
    "select c:0n^neg abs n from t",
    "select c:x^0n from t",
    "select a:last ?[1>=n;1;0n] from t",
    "select from t where not not 7<>o",
    "select from t where (s in `a`b)|not x<0n",
    # Two nullable columns: o>0N is true in q, so the null-n row is kept.
    "select o, n from t where o>n",
    "select o, n from t where not o>n",
    "select o, n from t where o<=n",
    "select c:o<n from t",
    # sum o is named o by q, and the sort is on it, not on t's o.
    "`o xdesc select sum o by g from t",
    "distinct (select g from t),(select g from u)",
    "select from t where o=(max;o) fby g",
    "select g, o from t where n>(avg;n) fby g",
    # update of a column it reads replaces it; within a null bound.
    "update n:0^n from t",
    "select from t where n within (0N;5)",
    "select from t where n within (o;5)",
    "select from t where not n within (o;5)",
    "select o, c:n within (o;5) from t",
    'select from t where s like "a[_]*"',
    # q's boolean cast to a number is never null; NOT over OR splits; one CASE.
    "select o, n, c:`long$o>n from t",
    "select from t where not (n>2)|o>2",
    "select c:?[n>2;1;?[o>1;2;3]] from t",
    "select from t where not 2<>o",
    # in of constants, a null within, <> 0N.
    "select o, c:o in (abs -3;2) from t",
    "select from t where 0N within (o;3)",
    "select from t where n<>0N",
    # a comparison with a null inside one; within under a cast; like "*".
    "select from t where 0n>=?[1>=0n;1;o]",
    "select o, c:`long$2 within (o;2) from t",
    'select s, c:s like "*" from t',
    'select from t where s like "*"',
    # A key under by is the group's list of it.
    "select k:g, c:count i by g from t",
    # not of a guarded not keeps the rows its null side makes false.
    'select from t where not ((not null s)&not s like "a*")',
    "select m:last asc o where (n>1)&((o>1)&(x>1)) from t",
    # Two nullable sides under not in a filter: q keeps the null o rows.
    "select from t where not (o>=n)&1b",
    "select from t where not (o>=n)|g=`a",
    "select from t where not (7>n)&g=`a",
    "select o, c:`long$3.5 within (?[3.5>=2i;3.5;-1];4.5) from t",
    "select o from t where `boolean$n",
    # ej's columns are its right side's: n is u's v, though t has an n.
    "select g, n from ej[`g;t;(select g, n:v from u)]",
    "select from t where not 7 within (neg 0N;n)",
    "select a0:sum o where not 3.5>=-1 from t",
    "select o from t where not (2i<1)|null 0n",
    'select o from t where (not null g)&not (upper upper g) like "*Z"',
]


@pytest.mark.parametrize("q", READ_RUN, ids=READ_RUN)
def test_q_read_back_runs_the_same(q):
    got = run_q(DATA, [q])[0]
    assert not isinstance(got, str), got
    sql = sqlglot.transpile(q, read="q", write="duckdb")[0]
    assert same(got, run_duckdb(DATA, sql), False), sql
