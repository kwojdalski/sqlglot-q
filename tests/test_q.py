"""The q text each construct becomes, in the Validator style sqlglot's own
dialect tests (and its plugins') use. These pin the text; whether the text
does what the SQL does is tests/integration's question."""

from __future__ import annotations

import unittest

import pytest
import sqlglot
from sqlglot import ErrorLevel
from sqlglot.errors import UnsupportedError

from sqlglot_q import Q


class Validator(unittest.TestCase):
    dialect = "q"

    def validate(self, sql: str, q: str, read: str | None = None, **opts) -> None:
        self.assertEqual(sqlglot.transpile(sql, read=read, write=self.dialect, **opts)[0], q)

    read: str | None = None

    def refuses(self, sql: str, message: str) -> None:
        with pytest.raises(UnsupportedError, match=message):
            sqlglot.transpile(sql, read=self.read, write=self.dialect)


class TestRegistration(Validator):
    def test_entry_points(self):
        # Both names come from the package's entry points, not from an import.
        for name in ("q", "kdb"):
            self.assertIs(sqlglot.Dialect.get_or_raise(name).__class__, Q)

    def test_reading_qsql(self):
        # The reader is tests/test_roundtrip.py's subject; this is the hookup.
        self.assertEqual(sqlglot.parse_one("select a from t", read="q").sql(), "SELECT a FROM t")
        with pytest.raises(sqlglot.errors.ParseError):
            sqlglot.parse_one("{x+1}", read="q")


class TestSelect(Validator):
    def test_projection(self):
        self.validate("SELECT * FROM t", "select from t")
        self.validate("SELECT a, b AS c FROM t", "select a, c:b from t")
        self.validate("SELECT t.a FROM t", "select a from t")
        self.validate("SELECT DISTINCT b FROM t", "select distinct b from t")

    def test_where_splits_top_level_and(self):
        self.validate("SELECT a FROM t WHERE a > 1 AND b = 2", "select a from t where a>1, b=2")
        self.validate(
            "SELECT a FROM t WHERE a > 1 AND (b = 2 OR c = 3)",
            "select a from t where a>1, (b=2)|(c=3)",
        )

    def test_operands_are_parenthesised(self):
        # q has no precedence: a*b+c would be a*(b+c).
        self.validate("SELECT a * b + c FROM t", "select (a*b)+c from t")
        self.validate("SELECT a - (b - c) FROM t", "select a-(b-c) from t")
        self.validate("SELECT a / b FROM t", "select a%b from t")
        # SQL's % takes the dividend's sign; q's mod floors.
        self.validate("SELECT a % b FROM t", "select {x-y*signum[x%y]*floor abs x%y}[a;b] from t")

    def test_literals(self):
        self.validate("SELECT a, 'abc', 'a b', '' FROM t", 'select a, `abc, `$("a b"), ` from t')
        # A string is a list of characters: spread as one value per row.
        from sqlglot_q.generator import TEXT_SPREAD

        self.validate(
            "SELECT a, 'abc' FROM t",
            f'select a, {TEXT_SPREAD}[i;"abc"] from t',
            string_literals="string",
        )
        self.validate(
            "SELECT a, 'a' FROM t",
            f'select a, {TEXT_SPREAD}[i;enlist "a"] from t',
            string_literals="string",
        )
        self.validate("SELECT a, TRUE, FALSE, NULL FROM t", "select a, 1b, 0b, 0N from t")
        # q refuses 1E3 and 1.5E+3; it reads 1000f and 1500.0.
        self.validate("SELECT a, 1E3, 1.5E+3, 0.5E0 FROM t", "select a, 1000.0, 1500.0, 0.5 from t")
        self.validate("SELECT a, -1.5 FROM t", "select a, -1.5 from t")

    def test_string_equality_in_string_mode(self):
        self.validate(
            "SELECT a FROM t WHERE b = 'xy'",
            'select a from t where b~\\:"xy"',
            string_literals="string",
        )

    def test_predicates(self):
        self.validate("SELECT a FROM t WHERE b IN ('x', 'y')", "select a from t where b in `x`y")
        self.validate("SELECT a FROM t WHERE a IN (1, 2)", "select a from t where a in 1 2")
        self.validate("SELECT a FROM t WHERE a IN (1)", "select a from t where a in enlist 1")
        self.validate(
            "SELECT a FROM t WHERE a BETWEEN 1 AND 3", "select a from t where a within 1 3"
        )
        self.validate("SELECT a FROM t WHERE d IS NULL", "select a from t where null d")
        self.validate("SELECT a FROM t WHERE d IS NOT NULL", "select a from t where not null d")
        self.validate(
            "SELECT a FROM t WHERE b LIKE 'a%_*'", 'select a from t where b like "a*?[*]"'
        )

    def test_aggregates(self):
        self.validate("SELECT COUNT(*) FROM t", "select count i from t")
        self.validate("SELECT COUNT(d) FROM t", "select count d where not null d from t")
        self.validate(
            "SELECT COUNT(DISTINCT d) FROM t",
            "select count distinct d where not null d from t",
        )
        self.validate(
            "SELECT SUM(a), AVG(b) FROM t", "select sum {$[all null x;x 0N;x]} a, avg b from t"
        )

    def test_group_by(self):
        self.validate(
            "SELECT b, SUM(a) FROM t GROUP BY b",
            "0!select sum {$[all null x;x 0N;x]} a by b from t",
        )
        self.validate(
            "SELECT SUM(a) AS s, b FROM t GROUP BY b",
            "select s, b from (0!select s:sum {$[all null x;x 0N;x]} a by b from t)",
        )
        self.validate(
            "SELECT b, COUNT(*) AS n FROM t GROUP BY b HAVING COUNT(*) > 1",
            "select from (0!select n:count i by b from t) where n>1",
        )
        self.validate(
            "SELECT b FROM t GROUP BY b HAVING SUM(a) > 6",
            "select b from (0!select h0:sum {$[all null x;x 0N;x]} a by b from t) where h0>6",
        )

    def test_order_and_limit(self):
        self.validate("SELECT a FROM t ORDER BY a DESC", "`a xdesc (select a from t)")
        self.validate(
            "SELECT a, b FROM t ORDER BY b, a DESC", "`b xasc (`a xdesc (select a, b from t))"
        )
        self.validate("SELECT a FROM t ORDER BY c", "select a from (`c xasc t)")
        self.validate("SELECT a FROM t LIMIT 2", "2 sublist (select a from t)")
        self.validate("SELECT a FROM t LIMIT 2 OFFSET 3", "(3;2) sublist (select a from t)")

    def test_joins(self):
        self.validate(
            "SELECT * FROM t JOIN u USING (k)",
            "select from ej[`k;(select from t where not null k);u]",
        )
        # SQL's * has t.k and u.k; the joined q table has one k.
        self.refuses("SELECT * FROM t JOIN u ON t.k = u.k", "has both k columns")
        self.validate(
            "SELECT * FROM t JOIN u USING (k, j)",
            "select from ej[`k`j;(select from t where not null k, not null j);u]",
        )
        self.validate(
            "SELECT * FROM t LEFT JOIN u USING (k)",
            "select from {k:(),x;ej[k;y;z] uj y where not (k#y) in k#z}"
            "[`k;t;(select from u where not null k)]",
        )
        self.refuses("SELECT * FROM t LEFT JOIN u ON t.k = u.k", "has both k columns")
        self.validate("SELECT * FROM t CROSS JOIN u", "select from t cross u")

    def test_subqueries(self):
        self.validate(
            "SELECT a FROM t WHERE a > (SELECT AVG(a) FROM t)",
            "select a from t where (not null (first exec x from (select x:avg a from t)))"
            "&a>(first exec x from (select x:avg a from t))",
        )
        self.validate("SELECT s FROM (SELECT a AS s FROM t)", "select s from (select s:a from t)")

    def test_constant_columns_get_a_value_per_row(self):
        # q refuses a select whose columns are all atoms ('rank).
        self.validate("SELECT 1 AS one FROM t", "select one:{(count x)#y}[i;1] from t")
        self.validate("SELECT 1 AS one, a FROM t", "select one:1, a from t")

    def test_union_order_and_limit(self):
        self.validate(
            "SELECT a FROM t UNION ALL SELECT a FROM u ORDER BY a LIMIT 2",
            "2 sublist (`a xasc ((select a from t),(select a from u)))",
        )

    def test_ctes_are_inlined(self):
        self.validate(
            "WITH w AS (SELECT a FROM t) SELECT a FROM w",
            "select a from (select a from t)",
        )

    def test_unnameable_output_columns_are_renamed(self):
        # orbital names its outputs output_probability.0; q cannot write that
        # in a select phrase, but xcol takes any symbol.
        self.validate(
            'SELECT a AS "p.0", b AS c FROM t',
            "`p.0`c xcol (select c0:a, c:b from t)",
        )


class TestFunctions(Validator):
    def test_case(self):
        self.validate(
            "SELECT CASE WHEN a > 1 THEN 1 WHEN a > 0 THEN 2 ELSE 3 END FROM t",
            "select ?[a>1;1;?[a>0;2;3]] from t",
        )
        self.validate("SELECT CASE b WHEN 1 THEN 2 ELSE 3 END FROM t", "select ?[b=1;2;3] from t")

    def test_casts(self):
        self.validate("SELECT CAST(a AS DOUBLE) FROM t", "select `float$a from t")
        self.validate(
            "SELECT CAST(a AS BIGINT) FROM t",
            "select `long${f:floor x+0.5;f-(x=f-0.5)&1=f mod 2} a from t",
        )
        from sqlglot_q.generator import TEXT_OF

        self.validate("SELECT CAST(a AS VARCHAR) FROM t", f"select `${TEXT_OF} a from t")

    def test_scalars(self):
        self.validate("SELECT COALESCE(a, b, 0) FROM t", "select 0^b^a from t")
        self.validate(
            "SELECT EXP(-a), LN(a), ABS(a) FROM t", "select exp neg a, log a, abs a from t"
        )


class TestTemporal(Validator):
    read = "duckdb"

    def validate(self, sql: str, q: str, **opts) -> None:
        super().validate(sql, q, read="duckdb", **opts)

    def test_literals(self):
        self.validate(
            "SELECT a FROM t WHERE d = DATE '2024-01-15'", "select a from t where d=2024.01.15"
        )
        self.validate(
            "SELECT a FROM t WHERE ts > TIMESTAMP '2024-01-15 09:30:00.5'",
            "select a from t where ts>2024.01.15D09:30:00.500000000",
        )
        self.validate(
            "SELECT a FROM t WHERE tm < TIME '09:30:00'",
            "select a from t where (not null tm)&tm<09:30:00.000",
        )

    def test_intervals_are_timespans(self):
        self.validate(
            "SELECT ts + INTERVAL 90 SECOND AS x FROM t",
            "select x:ts+0D00:01:30.000000000 from t",
        )
        self.refuses("SELECT d + INTERVAL '1.5' MONTH FROM t", "fixed intervals")

    def test_parts(self):
        self.validate(
            "SELECT EXTRACT(year FROM ts) AS y, MONTH(d) AS m, EXTRACT(minute FROM ts) AS u FROM t",
            "select y:`year$ts, m:`mm$d, u:`uu$ts from t",
        )

    def test_buckets_are_xbar(self):
        self.validate(
            "SELECT TIME_BUCKET(INTERVAL '5 minutes', ts) AS b FROM t",
            "select b:{$[14h=abs type y;y;x xbar y]}[0D00:05:00.000000000;ts] from t",
        )
        self.validate(
            "SELECT DATE_TRUNC('hour', ts) AS h FROM t",
            # A timestamp first: a timespan xbar of a date is no hour.
            "select h:0D01:00:00.000000000 xbar `timestamp$ts from t",
        )
        self.validate("SELECT FLOOR(a / 5) * 5 AS b FROM t", "select b:5 xbar a from t")
        # q counts buckets from 2000.01.01, DuckDB from 2000-01-03.
        self.refuses("SELECT TIME_BUCKET(INTERVAL '7 minutes', ts) FROM t", "divide a day")

    def test_forms_duckdb_does_not_have(self):
        # Postgres' LIKE ANY (...), MySQL's COUNT(DISTINCT a, b) (the distinct
        # pairs with no null part).
        q = sqlglot.transpile(
            "SELECT a FROM t WHERE b LIKE ANY ('x%', 'y%')", read="postgres", write="q"
        )
        self.assertEqual(q[0], 'select a from t where (b like "x*")|(b like "y*")')
        q = sqlglot.transpile("SELECT COUNT(DISTINCT a, b) FROM t", read="mysql", write="q")[0]
        self.assertIn("count distinct (flip x) where not max n each x", q)
        self.validate(
            "SELECT a FROM t WHERE b IS NOT DISTINCT FROM NULL", "select a from t where null b"
        )
        self.validate(
            "SELECT a FROM t WHERE b IS DISTINCT FROM NULL", "select a from t where not null b"
        )

    def test_mysql_date_sub_and_current_time(self):
        # MySQL's DATE_SUB(d, INTERVAL ...), which DuckDB has no form of.
        q = sqlglot.transpile("SELECT DATE_SUB(d, INTERVAL 2 DAY) FROM t", read="mysql", write="q")
        self.assertEqual(q[0], "select d-2D00:00:00.000000000 from t")
        self.validate("SELECT CURRENT_TIME > tm FROM t", "select .z.T>tm from t")

    def test_asof_join_is_aj(self):
        q = "select from aj[`sym`time;t;`sym`time xasc q]"
        self.validate("SELECT * FROM t ASOF LEFT JOIN q USING (sym, time)", q)
        self.validate(
            "SELECT t.sym, t.time, px FROM t ASOF LEFT JOIN q"
            " ON t.sym = q.sym AND t.time >= q.time",
            "select sym, time, px from aj[`sym`time;t;`sym`time xasc q]",
        )
        self.refuses(
            "SELECT * FROM t ASOF LEFT JOIN q ON t.sym = q.sym AND t.time >= q.time", "both sym"
        )
        self.refuses("SELECT * FROM t ASOF JOIN q USING (sym, time)", "ASOF LEFT JOIN")


class TestWindows(Validator):
    read = "duckdb"

    def validate(self, sql: str, q: str, **opts) -> None:
        super().validate(sql, q, read="duckdb", **opts)

    def test_whole_partition_is_the_aggregate(self):
        self.validate(
            "SELECT g, SUM(x) OVER (PARTITION BY g) AS s FROM t",
            "select g, s from (update s:sum {$[all null x;x 0N;x]} x by g from t)",
        )

    def test_running_rows_and_range(self):
        rows = "ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW"
        self.validate(
            f"SELECT SUM(x) OVER (PARTITION BY g ORDER BY o {rows}) AS s FROM t",
            # sums of a leading run of nulls is 0; SQL's running SUM is NULL.
            "select s from (update s:{?[0=sums not null x;x 0N;sums x]} x by g from "
            "({x iasc null x`o} (`o xasc t)))",
        )
        # The default frame is RANGE: rows tied on o share the last value.
        # DuckDB sorts o's nulls last, q first: {x iasc null x`o} moves them.
        self.validate(
            "SELECT SUM(x) OVER (PARTITION BY g ORDER BY o NULLS FIRST) AS s FROM t",
            "select s from (update s:last s by g,o from (update s:{?[0=sums not null x;x 0N;"
            "sums x]} x by g from (`o xasc t)))",
        )

    def test_ranking_offsets_and_moving(self):
        self.validate(
            "SELECT ROW_NUMBER() OVER (PARTITION BY g ORDER BY o NULLS FIRST) AS n FROM t",
            "select n from (update n:1+til count i by g from (`o xasc t))",
        )
        self.validate(
            "SELECT RANK() OVER (ORDER BY o DESC) AS r FROM t",
            "select r from (update r:1+o?o from (`o xdesc t))",
        )
        self.validate(
            "SELECT LEAD(x, 2) OVER (ORDER BY o NULLS FIRST) AS n FROM t",
            "select n from (update n:-2 xprev x from (`o xasc t))",
        )
        self.validate(
            "SELECT AVG(x) OVER (ORDER BY o NULLS FIRST ROWS BETWEEN 2 PRECEDING AND CURRENT ROW) "
            "AS m FROM t",
            "select m from (update m:3 mavg x from (`o xasc t))",
        )

    def test_where_runs_first(self):
        self.validate(
            "SELECT SUM(x) OVER (PARTITION BY g) AS s FROM t WHERE x > 1",
            "select s from (update s:sum {$[all null x;x 0N;x]} x by g from "
            "(select from t where x>1))",
        )

    def test_reading_back(self):
        # q's sums of nothing but nulls so far is 0, SQL's running SUM NULL.
        sql = sqlglot.parse_one("update s:sums x by g from `o xasc t", read="q").sql("duckdb")
        self.assertEqual(
            sql,
            "SELECT *, COALESCE(SUM(x) OVER (PARTITION BY g ORDER BY o ASC NULLS FIRST "
            "ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW), 0) AS s FROM t",
        )

    def test_refusals(self):
        self.refuses("SELECT LAG(x, o) OVER (ORDER BY o) FROM t", "literal offset")
        self.refuses(
            "SELECT SUM(x) OVER (ORDER BY o RANGE BETWEEN 1 PRECEDING AND 1 FOLLOWING) FROM t",
            "RANGE frame",
        )


class TestStatements(Validator):
    def test_insert(self):
        # A number is cast to its column's type, as SQL's INSERT casts it.
        from sqlglot_q.generator import TYPED_COLUMNS, TYPED_ROW

        self.validate("INSERT INTO t VALUES (1, 'x')", f"`t insert {TYPED_ROW}[`t;(1;`x)]")
        self.validate(
            "INSERT INTO t VALUES (1, 'x'), (2, 'y')", f"`t insert {TYPED_ROW}[`t;(1 2;`x`y)]"
        )
        self.validate(
            "INSERT INTO t (a, b) VALUES (1, 'x'), (2, 'y')",
            f"`t insert {TYPED_COLUMNS}[`t;([] a:1 2;b:`x`y)]",
        )
        self.validate("INSERT INTO t VALUES ('x', 'y')", "`t insert (`x;`y)")

    def test_update_and_delete(self):
        self.validate("UPDATE t SET a = 1", "update a:(type a)$1 from `t")
        self.validate("UPDATE t SET a = 1 WHERE b = 2", "update a:(type a)$1 from `t where b=2")
        self.validate("DELETE FROM t WHERE a = 1", "delete from `t where a=1")

    def test_ddl(self):
        self.validate(
            "CREATE TABLE t (a INT, b VARCHAR, c DOUBLE)",
            "t:([] a:`int$();b:`symbol$();c:`float$())",
        )
        self.validate("DROP TABLE t", "delete t from `.")


class TestRefusals(Validator):
    def test_unsupported_constructs_raise_by_default(self):
        self.refuses("SELECT a FROM t FULL JOIN u ON t.k = u.j", "FULL JOIN")
        self.refuses("SELECT a FROM t JOIN u ON k = j", "told apart")
        self.refuses("SELECT NTH_VALUE(a, b) OVER (ORDER BY a) FROM t", "literal position")
        self.refuses("SELECT count FROM t", "q keyword")
        self.refuses("SELECT a FROM db.t", "qualified table")
        self.refuses("SELECT DISTINCT a FROM t ORDER BY a + 1", "ORDER BY")
        self.refuses("SELECT a FROM t WHERE d = NULL", "IS NULL")

    def test_ignore_level_still_emits_q_that_refuses(self):
        q = sqlglot.transpile(
            "SELECT a FROM t FULL JOIN u ON t.k = u.j",
            write="q",
            unsupported_level=ErrorLevel.IGNORE,
        )[0]
        self.assertIn("'unsupported", q)


class TestSixthSweep(Validator):
    read = "duckdb"

    def test_aggregate_of_a_constant_is_per_row(self):
        self.validate(
            "SELECT SUM(2) FROM t", "select sum {$[all null x;x 0N;x]} ({(count x)#y}[i;2]) from t"
        )
        self.validate(
            "SELECT COUNT('x') AS a FROM t",
            "select a:count ({(count x)#y}[i;`x]) where not null ({(count x)#y}[i;`x]) from t",
        )
        # PERCENTILE_CONT's this is its fraction; FIRST is the same either way.
        self.validate(
            "SELECT 1 AS a, MAX(n) AS m FROM t",
            "select a:first 1, m:last asc n from t",
        )

    def test_ilike_writes_lower_as_lower_does(self):
        self.validate(
            "SELECT o FROM t WHERE 'b' || 'a' ILIKE 'B%'",
            'select o from t where (lower `$((enlist "b"),(enlist "a"))) like "b*"',
        )

    def test_least_fold_is_parenthesised_as_nested(self):
        self.validate(
            "SELECT LEAST(o, n, 2) AS a FROM t",
            "select a:?[null (?[null o;n;?[null n;o;o&n]]);2;"
            "?[null 2;(?[null o;n;?[null n;o;o&n]]);(?[null o;n;?[null n;o;o&n]])&2]] from t",
        )

    def test_two_constant_strings_match_whole(self):
        string = "q, string_literals=string"
        self.assertEqual(
            sqlglot.transpile("SELECT 'a' = 'abc' AS z FROM t", write=string)[0],
            'select z:{(count x)#enlist y}[i;(enlist "a")~"abc"] from t',
        )
        self.assertEqual(
            sqlglot.transpile("SELECT NOT 'abc' = 'abc' AS z FROM t", write=string)[0],
            'select z:{(count x)#enlist y}[i;not ("abc"~"abc")] from t',
        )

    def test_decimal_cast_is_refused(self):
        with self.assertRaises(sqlglot.errors.UnsupportedError):
            sqlglot.transpile(
                "SELECT CAST(x AS DECIMAL(10, 2)) AS c FROM t",
                write="q",
                unsupported_level=sqlglot.ErrorLevel.RAISE,
            )

    def test_star_qualify_drops_the_window_column(self):
        self.validate(
            "SELECT * FROM t QUALIFY o = MAX(o) OVER (PARTITION BY g)",
            "delete q_w from (select from (update q_w:last asc o by g from t)"
            " where (not null o)&o=q_w)",
        )

    def test_having_aggregate_keeps_its_filter(self):
        self.validate(
            "SELECT g, COUNT(*) AS c FROM t GROUP BY g HAVING SUM(o) FILTER (WHERE n > 1) > 1",
            "select g, c from (0!select c:count i, h0:sum {$[all null x;x 0N;x]} o where n>1"
            " by g from t) where h0>1",
        )

    def test_coalesce_of_an_unknown_condition(self):
        self.validate(
            "SELECT COALESCE(n > 2, o > 2) AS z FROM t", "select z:?[null n;o>2;n>2] from t"
        )

    def test_constant_group_key_is_spread(self):
        self.validate(
            "SELECT COUNT(*) AS c FROM t GROUP BY 'Ab', g",
            "select c from (0!select c:count i by k0:{(count x)#y}[i;`Ab], g from t)",
        )

    def test_null_boolean_is_one_token(self):
        self.validate("SELECT CAST(NULL AS BOOLEAN) AS u", "([] u:enlist 0b)")
        self.validate(
            "SELECT COALESCE(CAST(NULL AS BOOLEAN), NULL) AS z FROM t",
            "select z:{(count x)#y}[i;0b] from t",
        )

    def test_constant_filter(self):
        self.validate(
            "SELECT SUM(o) FILTER (WHERE TRUE) AS a FROM t",
            "select a:sum {$[all null x;x 0N;x]} o where ({(count x)#y}[i;1b]) from t",
            read="duckdb",
        )
        self.validate(
            "SELECT COUNT('x') FILTER (WHERE o > 1) AS a FROM t",
            "select a:count (?[o>1;`x;(enlist `x) 0N]) "
            "where not null (?[o>1;`x;(enlist `x) 0N]) from t",
            read="duckdb",
        )

    def test_if_is_case(self):
        self.validate(
            "SELECT IF(o > 1, g, NULL) AS z FROM t", "select z:?[o>1;g;g 0N] from t", read="duckdb"
        )

    def test_comparison_as_value_keeps_unknown(self):
        self.validate("SELECT (n < 3) IS NULL AS z FROM t", "select z:null n from t", read="duckdb")
        self.validate(
            "SELECT o FROM t WHERE (n < 3) = TRUE",
            "select o from t where (not null n)&n<3",
            read="duckdb",
        )
        self.validate(
            "SELECT CAST(n < 3 AS INT) AS z FROM t",
            "select z:?[null n;(`int${f:floor x+0.5;f-(x=f-0.5)&1=f mod 2} ((not null n)&n<3)) 0N;"
            "`int${f:floor x+0.5;f-(x=f-0.5)&1=f mod 2} ((not null n)&n<3)] from t",
            read="duckdb",
        )
        self.validate(
            "SELECT COUNT(n < 3) AS z FROM t",
            "select z:count i where not null n from t",
            read="duckdb",
        )

    def test_null_condition_is_never_true(self):
        self.validate(
            "SELECT o FROM t WHERE CAST(NULL AS BOOLEAN)", "select o from t where 0b", read="duckdb"
        )
        self.validate(
            "SELECT o FROM t WHERE NOT CAST(NULL AS BOOLEAN)",
            "select o from t where 0b",
            read="duckdb",
        )

    def test_in_a_column_is_row_by_row(self):
        self.validate(
            "SELECT o FROM t WHERE o IN (n, 3)",
            "select o from t where ((not null o)&o=n)|(o=3)",
            read="duckdb",
        )

    def test_typed_null_of_a_temporal_literal_is_enlisted(self):
        self.validate(
            "SELECT CASE WHEN o > 1 THEN DATE '2024-01-01' END AS z FROM t",
            "select z:?[o>1;2024.01.01;(enlist 2024.01.01) 0N] from t",
            read="duckdb",
        )

    def test_window_named_as_a_column_read_after(self):
        self.validate(
            "SELECT ROW_NUMBER() OVER (ORDER BY o) AS n, n + 1 AS m FROM t",
            "select n:w0, m:n+1 from "
            "(update w0:1+til count i from ({x iasc null x`o} (`o xasc t)))",
            read="duckdb",
        )

    def test_group_by_constants_only(self):
        self.validate(
            "SELECT 'b' AS z FROM t GROUP BY 1",
            "select distinct z:{(count x)#y}[i;`b] from t",
            read="duckdb",
        )

    def test_refusal_inside_an_aggregate_of_a_constant_raises(self):
        self.refuses("SELECT MAX(STRPOS(NULL, REVERSE(''))) AS a FROM t", "STRPOSITION")

    def test_star_replace_is_update(self):
        self.validate("SELECT * REPLACE (COALESCE(n, 0) AS n) FROM t", "update n:0^n from t")
        self.validate(
            "SELECT t.* REPLACE (n + 1 AS n) FROM t WHERE o > 1",
            "update n:n+1 from (select from t where o>1)",
        )
        self.validate("SELECT t.* EXCLUDE (n) FROM t", "delete n from (select from t)")

    def test_clauses_no_handler_reads_are_refused(self):
        self.refuses("SELECT * FROM t USING SAMPLE 50%", "SAMPLE")
        self.refuses("SELECT o FROM t LIMIT 10 PERCENT", "PERCENT")
        self.refuses("SELECT * FROM t PIVOT (SUM(o) FOR g IN ('a', 'b'))", "PIVOTS")
        self.refuses(
            "SELECT SUM(o) OVER (ORDER BY o ROWS UNBOUNDED PRECEDING EXCLUDE CURRENT ROW) FROM t",
            "EXCLUDE",
        )
        for dialect, sql, word in [
            ("oracle", "SELECT o FROM t START WITH o = 1 CONNECT BY PRIOR o = n", "CONNECT"),
            ("postgres", "SELECT o INTO z FROM t", "INTO"),
            ("tsql", "SELECT TOP 2 WITH TIES o FROM t ORDER BY o", "WITH TIES"),
            ("clickhouse", "SELECT o FROM t LIMIT 1 BY g", "BY"),
            ("bigquery", "SELECT AS STRUCT o FROM t", "KIND"),
        ]:
            with self.assertRaisesRegex(sqlglot.errors.UnsupportedError, word):
                sqlglot.transpile(sql, read=dialect, write="q")

    def test_null_limit_and_table_column_aliases(self):
        self.validate("SELECT o FROM t LIMIT NULL", "select o from t")
        self.validate("SELECT * FROM t AS a(p, q)", "select from (`p`q xcol t)")

    def test_not_of_unknowns_and_negations_fold(self):
        self.validate(
            "SELECT NOT CAST(NULL AS BOOLEAN) AS c FROM t", "select c:{(count x)#y}[i;0b] from t"
        )
        self.validate("SELECT NOT g NOT LIKE 'a%' AS c FROM t", 'select c:g like "a*" from t')
        self.validate("SELECT COALESCE((NULL), d) AS c FROM t", "select c:d from t")
        self.refuses("SELECT o FROM t WHERE n BETWEEN 0 AND NULL", "NULL")

    def test_string_mode_settles(self):
        string = "q, string_literals=string"
        for sql in (
            "SELECT NULLIF(-o, o) AS c FROM t",
            "SELECT o IS DISTINCT FROM n AS c FROM t",
            "SELECT GREATEST(GREATEST(o, 1), o) AS c FROM t",
        ):
            q1 = sqlglot.transpile(sql, write=string)[0]
            back = sqlglot.parse_one(q1, read="q").sql("duckdb")
            self.assertEqual(sqlglot.transpile(back, read="duckdb", write=string)[0], q1, back)
        back = sqlglot.parse_one(
            sqlglot.transpile("SELECT NULLIF(-o, o) AS c FROM t", write=string)[0], read="q"
        )
        self.assertEqual(back.sql("duckdb"), "SELECT NULLIF(-o, o) AS c FROM t")

    def test_negative_lengths_and_positions(self):
        # q's # and _ take a negative count from the end; SQL's is none.
        self.validate(
            "SELECT LPAD(s, n, '*') AS z FROM t",
            'select z:{?[null x;`;`${$[y<1;"";y<=count x;y#x;((y-count x)#z),x]}'
            '[;y;(),z] each string x]}[s;n;enlist "*"] from t',
        )
        self.validate(
            "SELECT REPEAT(s, n) AS z FROM t",
            'select z:{`${"",raze (0|y)#enlist x}[;y] each string x}[s;n] from t',
        )
        self.validate(
            "SELECT SUBSTRING(s, n, 2) AS z FROM t",
            "select z:{`${(a;0|(y+z-1)-a:0|y-1) sublist x}[;y;z] each string x}[s;n;2] from t",
        )
        self.validate(
            "SELECT SUBSTRING(s, n) AS z FROM t", "select z:{`$(0|y-1)_' string x}[s;n] from t"
        )
        self.refuses("SELECT SUBSTRING(s, -2) AS z FROM t", "negative start")
        self.refuses("SELECT SUBSTRING(s, 2, -1) AS z FROM t", "negative length")

    def test_atan2_on_the_negative_x_axis(self):
        self.validate(
            "SELECT ATAN2(n, o) AS z FROM t",
            "select z:{?[(x=0)&y=0;0f;?[(x=0)&y<0;3.141592653589793;"
            "2*atan x%(sqrt (x*x)+y*y)+y]]}[n;o] from t",
        )

    def test_star_rename_and_duplicate_names_refused(self):
        self.refuses("SELECT * RENAME (n AS m) FROM t", "RENAME")
        self.refuses("SELECT * EXCLUDE (o) REPLACE (1 AS n) FROM t", "EXCLUDE")
        self.refuses("SELECT *, n + 1 AS n FROM t", "two columns named")


class TestSixthSweepReading(unittest.TestCase):
    def read(self, q: str) -> str:
        return sqlglot.parse_one(q, read="q").sql("duckdb")

    def test_string_spread_and_string_key(self):
        self.assertEqual(
            self.read('select c:count i by k0:{(count x)#enlist y}[i;"ab"] from t'),
            "SELECT 'ab' AS k0, COUNT(*) AS c FROM t GROUP BY 'ab'",
        )
        # A string key with no aggregate beside it: read, not a crash.
        self.assertEqual(
            self.read('select o by k0:"ab" from t'),
            "SELECT 'ab' AS k0, ARRAY_AGG(o) AS o FROM t GROUP BY 'ab'",
        )

    def test_comparison_with_a_null_is_a_null_test(self):
        self.assertEqual(self.read("select from t where 0n>=x"), "SELECT * FROM t WHERE x IS NULL")
        self.assertEqual(
            self.read("select from t where 0n<x"), "SELECT * FROM t WHERE NOT x IS NULL"
        )
        self.assertEqual(self.read("select from t where x>=0n"), "SELECT * FROM t WHERE TRUE")
        self.assertEqual(
            self.read("select from t where 0N<>neg n"), "SELECT * FROM t WHERE NOT (-n) IS NULL"
        )

    def test_min_is_one_case(self):
        self.assertEqual(
            self.read("select c:o&n from t"),
            "SELECT CASE WHEN (o IS NULL) OR (n IS NULL) THEN NULL"
            " ELSE LEAST(o, n) END AS c FROM t",
        )

    def test_fill_with_null_and_mixed_fill(self):
        self.assertEqual(self.read("select c:0n^neg n from t"), "SELECT -n AS c FROM t")
        with self.assertRaises(sqlglot.errors.ParseError):
            self.read("select from t where `abc^`abc=`abc")
        with self.assertRaises(sqlglot.errors.ParseError):
            self.read("select c:1+n>2 from t")

    def test_two_nullable_sides_compare_as_q_does(self):
        self.assertEqual(
            self.read("select from t where o>n"),
            "SELECT * FROM t WHERE (o > n) OR ((n IS NULL) AND (NOT o IS NULL))",
        )
        self.assertEqual(
            self.read("select from t where o<=n"), "SELECT * FROM t WHERE (o <= n) OR (o IS NULL)"
        )

    def test_cast_types_read(self):
        self.assertEqual(
            self.read("select c:`float$n from t"), "SELECT CAST(n AS DOUBLE) AS c FROM t"
        )
        self.assertEqual(
            self.read("select c:`short$n from t"), "SELECT CAST(ROUND(n) AS SMALLINT) AS c FROM t"
        )

    def test_rollup_reads_back(self):
        self.assertEqual(
            self.read(
                "(0!select c:sum {$[all null x;x 0N;x]} o by g from t),"
                "(select g:first 0#g, c:sum {$[all null x;x 0N;x]} o from t)"
            ),
            "SELECT g, SUM(o) AS c FROM t GROUP BY g"
            " UNION ALL SELECT NULL AS g, SUM(o) AS c FROM t",
        )

    def test_reader_refuses_what_sql_cannot_say(self):
        for q in ("-2 sublist select from t", "first select from t"):
            with self.assertRaises(sqlglot.errors.ParseError):
                self.read(q)

    def test_days_added_to_a_date_literal(self):
        # Not cast: o may be a time (a timestamp in q), and the writer would
        # write the cast back as `int$, which does not settle.
        self.assertEqual(
            self.read("select c:2024.01.01+o from t"),
            "SELECT CAST('2024-01-01' AS DATE) + o AS c FROM t",
        )

    def test_distinct_union_and_aj_sort(self):
        self.assertEqual(
            self.read("distinct (select g from t),(select g from u)"),
            "SELECT g FROM t UNION SELECT g FROM u",
        )
        self.assertEqual(
            self.read("aj[`g`o;select g, o from t;`g`o xasc (select g, o, v:o*10 from t)]"),
            "SELECT * FROM (SELECT g, o FROM t) ASOF LEFT JOIN"
            " (SELECT g, o, o * 10 AS v FROM t) USING (g, o)",
        )

    def test_fby_reads_as_the_writers_qualify(self):
        self.assertEqual(
            self.read("select from t where o=(max;o) fby g"),
            "SELECT * EXCLUDE (q_w) FROM (SELECT *, MAX(o) OVER (PARTITION BY g) AS q_w FROM t)"
            " WHERE o IS NOT DISTINCT FROM q_w",
        )

    def test_sort_on_returned_columns(self):
        self.assertEqual(
            self.read("`o xdesc select sum o by g from t"),
            "SELECT g, COALESCE(SUM(o), 0) AS o FROM t GROUP BY g ORDER BY o DESC",
        )
        with self.assertRaises(sqlglot.errors.ParseError):
            self.read("`g xasc select c:o from t")

    def test_spellings_the_writer_does_not_keep(self):
        self.assertEqual(
            self.read("select from t where not not 7<>o"),
            "SELECT * FROM t WHERE 7 IS DISTINCT FROM o",
        )
        self.assertEqual(
            self.read("select a:last ?[1>=n;1;0n] from t"),
            "SELECT LAST(CASE WHEN (1 >= n) OR (n IS NULL) THEN 1 END) AS a FROM t",
        )
        self.assertEqual(self.read("select c:x^0n from t"), "SELECT x AS c FROM t")
        self.assertEqual(
            self.read("select from t where (s in `a`b)|not x<0n"),
            "SELECT * FROM t WHERE (s IN ('a', 'b')) OR TRUE",
        )
        with self.assertRaises(sqlglot.errors.ParseError):
            self.read("select from t where (floor n)|-1<>o")

    def test_string_match_unguarded_is_null_safe(self):
        self.assertEqual(
            self.read("select g from t where not (g~'s)"),
            "SELECT g FROM t WHERE g IS DISTINCT FROM s",
        )
        self.assertEqual(
            self.read('select from t where (enlist "a")~"abc"'), "SELECT * FROM t WHERE 'a' = 'abc'"
        )

    def test_comparison_under_a_value_in_where_is_two_valued(self):
        self.assertEqual(
            self.read("select o from t where (`int$n>3)=0"),
            "SELECT o FROM t WHERE CAST(COALESCE(n > 3, FALSE) AS INT) = 0",
        )
        self.assertEqual(
            self.read("select o from t where (n>3)=0b"),
            "SELECT o FROM t WHERE COALESCE(n > 3, FALSE) = FALSE",
        )

    def test_half_even_cast_of_a_float_literal_is_a_double(self):
        self.assertEqual(
            self.read(
                "select z:{(count x)#y}[i;`long${f:floor x+0.5;f-(x=f-0.5)&1=f mod 2} 2.5] from t"
            ),
            "SELECT CAST(2.5e0 AS BIGINT) AS z FROM t",
        )

    def test_long_cast_rounds_half_away(self):
        self.assertEqual(
            self.read("select z:`long$x from t"), "SELECT CAST(ROUND(x) AS BIGINT) AS z FROM t"
        )

    def test_lower_like_an_upper_pattern_is_not_ilike(self):
        self.assertEqual(
            self.read('select from t where (lower g) like "A*"'),
            "SELECT * FROM t WHERE LOWER(g) LIKE 'A%'",
        )

    def test_filtered_aggregate_of_no_q_word(self):
        self.assertEqual(
            self.read("select a:count ((g where o>1)) where not null ((g where o>1)) from t"),
            "SELECT COUNT(g) FILTER(WHERE o > 1) AS a FROM t",
        )

    def test_update_of_a_column_it_reads_replaces_it(self):
        self.assertEqual(
            self.read("update n:0^n from t"), "SELECT * REPLACE (COALESCE(n, 0) AS n) FROM t"
        )
        self.assertEqual(self.read("update z:o+1 from t"), "SELECT *, o + 1 AS z FROM t")

    def test_like_with_a_class_of_characters_refused(self):
        for q in ('select from t where s like "*[ab]*"', 'select from t where s like "[^a]*"'):
            with self.assertRaises(sqlglot.errors.ParseError):
                self.read(q)
        self.assertEqual(
            self.read('select from t where s like "a[*]*"'), "SELECT * FROM t WHERE s LIKE 'a*%'"
        )

    def test_within_a_bound_that_can_be_null(self):
        self.assertEqual(
            self.read("select from t where n within (0N;5)"),
            "SELECT * FROM t WHERE (n <= 5) OR (n IS NULL)",
        )
        self.assertEqual(
            self.read("select from t where n within (o;5)"),
            "SELECT * FROM t WHERE ((o <= n) OR (o IS NULL)) AND ((n <= 5) OR (n IS NULL))",
        )
        self.assertEqual(
            self.read("select from t where n within 1 5"),
            "SELECT * FROM t WHERE n BETWEEN 1 AND 5",
        )

    def test_q_boolean_as_a_number_is_never_null(self):
        self.assertEqual(
            self.read("select c:`long$x>n from t"),
            "SELECT CAST(COALESCE(x > n, FALSE) OR ((n IS NULL) AND (NOT x IS NULL)) AS BIGINT)"
            " AS c FROM t",
        )
        self.assertEqual(self.read("select c:not o<n from t"), "SELECT NOT o < n AS c FROM t")

    def test_where_not_or_is_a_list_and_one_case(self):
        self.assertEqual(
            self.read("select from t where not (n>2)|o>2"),
            "SELECT * FROM t WHERE (NOT COALESCE(n > 2, FALSE)) AND (NOT COALESCE(o > 2, FALSE))",
        )
        self.assertEqual(self.read("select from t where not 2<>o"), "SELECT * FROM t WHERE 2 = o")
        self.assertEqual(
            self.read("select c:?[n>2;1;?[o>1;2;3]] from t"),
            "SELECT CASE WHEN n > 2 THEN 1 WHEN o > 1 THEN 2 ELSE 3 END AS c FROM t",
        )
        self.assertEqual(
            self.read("select z from (update z:0 xprev o from (`o xasc t))"),
            "SELECT LAG(o, 0) OVER (ORDER BY o ASC NULLS FIRST) AS z FROM t",
        )


class TestEighthSweep(Validator):
    def test_concat_with_a_constant_that_can_be_null(self):
        # 'b' || NULLIF('a', s) is NULL where NULLIF is: guarded as a column.
        q = sqlglot.transpile("SELECT g || NULLIF('a', s) AS c FROM t", write="q")[0]
        self.assertTrue(q.startswith("select c:?[(null g)|(null ?[`a=s;(enlist `a) 0N;`a]);`;"))
        self.refuses("SELECT NULLIF('a', 'a') || 'b' AS c FROM t", "constants that can be NULL")
        string = "q, string_literals=string"
        for sql in ["SELECT g || NULLIF('a', s) AS c FROM t", "SELECT LEFT(NULL, 2) || g FROM t"]:
            q = sqlglot.transpile(sql, read="duckdb", write=string)[0]
            back = sqlglot.parse_one(q, read=string).sql("duckdb")
            self.assertIn("||", back)

    def test_one_spelling_of_constant_conditions(self):
        self.validate(
            "SELECT 1 AS c FROM t WHERE '' ILIKE 'A%'",
            'select c:{(count x)#y}[i;1] from t where (first (lower (enlist `)) like "a*")',
        )
        self.validate(
            "SELECT 1 AS c FROM t WHERE NOT COALESCE(n IS NULL, FALSE)",
            "select c:{(count x)#y}[i;1] from t where not null n",
        )
        self.validate("SELECT COALESCE(NULL, NULL, n) AS c FROM t", "select c:n from t")
        self.validate(
            "SELECT COALESCE(CAST(NULL AS BOOLEAN) OR n = 1, FALSE) AS c FROM t",
            "select c:0b|(n=1) from t",
        )
        self.validate(
            "SELECT SUM(o) FILTER (WHERE FALSE) AS a FROM t GROUP BY g",
            "select a from (0!select a:sum {$[all null x;x 0N;x]} o where 0b by g from t)",
        )
        self.validate(
            "SELECT CASE WHEN LOWER(NULL) LIKE 'a%' THEN 1 ELSE o END AS c FROM t",
            "select c:?[0b;1;o] from t",
        )
        self.validate("SELECT n IS DISTINCT FROM NULL AS c FROM t", "select c:not null n from t")

    def test_coalesce_false_of_a_test_q_finds_true_on_a_null(self):
        # 0N within (0N;1), ` like "*" and 0N in (...;0N) are true in q.
        self.validate(
            "SELECT COALESCE(n BETWEEN o AND 1, FALSE) AS c FROM t",
            "select c:(not null o)&(not null n)&n within (o;1) from t",
        )
        self.validate(
            "SELECT COALESCE(s LIKE '%', FALSE) AS c FROM t",
            'select c:(not null s)&s like enlist "*" from t',
        )

    def test_in_a_constant_that_can_be_null(self):
        self.validate(
            "SELECT 1 AS c FROM t WHERE n IN (NULLIF(1, 1), 2)",
            "select c:{(count x)#y}[i;1] from t where"
            " ((not null n)&n=(?[1=1;(enlist 1) 0N;1]))|(n=2)",
        )


class TestEighthSweepReading(unittest.TestCase):
    def read(self, q: str) -> str:
        return sqlglot.parse_one(q, read="q").sql("duckdb")

    def test_in_constants_null_within_and_not_equal_null(self):
        self.assertEqual(
            self.read("select c:o in (abs -3;2) from t"),
            "SELECT COALESCE(o IN (ABS(-3), 2), FALSE) AS c FROM t",
        )
        self.assertEqual(
            self.read("select from t where 0N within (o;3)"), "SELECT * FROM t WHERE o IS NULL"
        )
        self.assertEqual(
            self.read("select from t where n<>0N"), "SELECT * FROM t WHERE NOT n IS NULL"
        )


class TestEighthSweepMore(Validator):
    def test_null_tests_and_nested_rewrites(self):
        # ` like "*" is 1b: LIKE '%' is true on a null there.
        self.validate("SELECT g LIKE '%' AS c FROM t", 'select c:g like enlist "*" from t')
        self.validate(
            "SELECT NOT (ABS(v) IS NOT DISTINCT FROM v) AS c FROM u", "select c:(abs v)<>v from u"
        )
        # A rewrite's own children are rewritten: the IN's COALESCE(.., NULL).
        self.validate(
            "SELECT n IN (COALESCE(o - o, NULL), 1) AS c FROM t", "select c:(n=(o-o))|(n=1) from t"
        )
        self.validate(
            "SELECT COALESCE(x, CAST(CAST(NULL AS BOOLEAN) AS INT)) AS c FROM t",
            "select c:x from t",
        )

    def test_one_character_string_as_an_operand(self):
        # enlist "b" in ... is enlist ("b" in ...), read right to left.
        q = sqlglot.transpile(
            "SELECT 'b' IN ('', 'b') AS c FROM u", write="q, string_literals=string"
        )[0]
        self.assertEqual(
            q, 'select c:{(count x)#enlist y}[i;(enlist "b") in ("";enlist "b")] from u'
        )


class TestEighthSweepStringReading(unittest.TestCase):
    dialect = "q, string_literals=string"

    def round(self, sql: str) -> str:
        q = sqlglot.transpile(sql, read="duckdb", write=self.dialect)[0]
        return sqlglot.parse_one(q, read=self.dialect).sql("duckdb")

    def test_constants_matched_whole_and_first_of_a_constant(self):
        sql = "SELECT 1 AS c FROM t WHERE 'b' IS DISTINCT FROM SUBSTRING('Ab', 2)"
        self.assertEqual(self.round(sql), sql)
        self.assertEqual(
            self.round("SELECT NULLIF('abc', 'z') IS NOT DISTINCT FROM UPPER(g) AS c FROM t"),
            "SELECT CASE WHEN 'abc' = 'z' THEN NULL ELSE 'abc' END IS NOT DISTINCT FROM UPPER(g)"
            " AS c FROM t",
        )
        self.assertEqual(
            self.round("SELECT 'b' IN ('', 'b') AS c FROM u"), "SELECT 'b' IN ('', 'b') AS c FROM u"
        )


class TestEighthSweepNullReading(unittest.TestCase):
    def read(self, q: str) -> str:
        return sqlglot.parse_one(q, read="q").sql("duckdb")

    def test_q_nulls_in_within_like_and_nested_comparisons(self):
        self.assertEqual(
            self.read("select from t where 0n>=?[1>=0n;1;o]"),
            "SELECT * FROM t WHERE CASE WHEN TRUE THEN 1 ELSE o END IS NULL",
        )
        self.assertEqual(
            self.read("select c:`long$2 within (o;2) from t"),
            "SELECT CAST(COALESCE(o <= 2, TRUE) AND (2 <= 2) AS BIGINT) AS c FROM t",
        )
        self.assertEqual(
            self.read("select c:o within (n;3) from t"), "SELECT o BETWEEN n AND 3 AS c FROM t"
        )
        self.assertEqual(
            self.read('select c:s like "*" from t'), "SELECT COALESCE(s LIKE '%', TRUE) AS c FROM t"
        )
        self.assertEqual(
            self.read('select from t where s like "*"'),
            "SELECT * FROM t WHERE (s LIKE '%') OR (s IS NULL)",
        )
        self.assertEqual(
            self.read("select from t where 2>=7%?[`abc=`b;2;0N]"),
            "SELECT * FROM t WHERE (2 >= (7 / CASE WHEN 'abc' = 'b' THEN 2 END))"
            " OR ((7 / CASE WHEN 'abc' = 'b' THEN 2 END) IS NULL)",
        )


class TestEighthSweepSettling(unittest.TestCase):
    """q -> SQL -> q lands on the same q text."""

    def settles(self, sql: str, write: str = "q") -> str:
        q1 = sqlglot.transpile(sql, write=write)[0]
        back = sqlglot.parse_one(q1, read=write).sql()
        self.assertEqual(sqlglot.transpile(back, write=write)[0], q1)
        return back

    def test_repeated_not_and_negated_constant_settle(self):
        self.assertEqual(
            self.settles("SELECT NOT NOT NOT TRUE AS c FROM t"), "SELECT FALSE AS c FROM t"
        )
        self.assertEqual(
            self.settles("SELECT * FROM t WHERE (NOT FALSE) OR n > 1"),
            "SELECT * FROM t WHERE TRUE OR (n > 1)",
        )

    def test_running_count_reads_back_as_count(self):
        self.assertEqual(
            self.settles(
                "SELECT COUNT(o) OVER (ORDER BY n ROWS BETWEEN UNBOUNDED PRECEDING"
                " AND CURRENT ROW) AS c FROM t"
            ),
            "SELECT COUNT(o) OVER (ORDER BY n ASC ROWS BETWEEN UNBOUNDED PRECEDING"
            " AND CURRENT ROW) AS c FROM t",
        )

    def test_groups_frame_takes_peers(self):
        self.assertEqual(
            self.settles(
                "SELECT SUM(n) OVER (ORDER BY n GROUPS BETWEEN UNBOUNDED PRECEDING"
                " AND CURRENT ROW) AS c FROM t"
            ),
            "SELECT SUM(n) OVER (ORDER BY n ASC) AS c FROM t",
        )
        with self.assertRaises(UnsupportedError):
            sqlglot.transpile(
                "SELECT SUM(n) OVER (ORDER BY n GROUPS BETWEEN 1 PRECEDING AND CURRENT ROW) FROM t",
                write="q",
                unsupported_level=ErrorLevel.RAISE,
            )

    def test_string_mode_constant_select_keeps_whole_strings(self):
        w = "q, string_literals=string"
        self.assertEqual(
            sqlglot.transpile("SELECT 'Ab' AS x, 'a' AS y FROM s", write=w)[0],
            'select x:{(count x)#enlist y}[i;"Ab"], y:{(count x)#enlist y}[i;enlist "a"] from s',
        )
        self.settles("SELECT 'Ab' AS x, 'a' AS y FROM s", w)

    def test_nested_simple_case_and_nullif_settle(self):
        self.assertEqual(
            self.settles(
                "SELECT CASE n WHEN 1 THEN 2 ELSE CASE o WHEN 3 THEN 4 END END AS c FROM t"
            ),
            "SELECT CASE WHEN n = 1 THEN 2 WHEN o = 3 THEN 4 END AS c FROM t",
        )
        self.settles("SELECT NULLIF(NULLIF(n, 1), 2) AS c FROM t")

    def test_null_tests_of_parenthesised_values(self):
        self.assertEqual(
            sqlglot.transpile("SELECT * FROM t WHERE (n) IS NULL", write="q")[0],
            "select from t where null n",
        )
        self.settles("SELECT * FROM t WHERE NOT (n > 1 AND o < 2)")

    def test_string_mode_concat_of_a_cast_settles(self):
        w = "q, string_literals=string"
        self.assertEqual(
            self.settles("SELECT 'b' || CAST(-a AS VARCHAR) AS c FROM t2", w),
            "SELECT 'b' || CAST(-a AS VARCHAR) AS c FROM t2",
        )


class TestNinthSweep(unittest.TestCase):
    def q(self, sql: str, write: str = "q") -> str:
        return sqlglot.transpile(sql, write=write)[0]

    def settles(self, sql: str, write: str = "q") -> str:
        q1 = self.q(sql, write)
        back = sqlglot.parse_one(q1, read=write).sql()
        self.assertEqual(self.q(back, write), q1)
        return back

    def test_count_distinct_of_a_condition_skips_its_unknowns(self):
        # q's n>1 is 0b on a null: counted as a distinct value it would be one.
        self.assertEqual(
            self.settles("SELECT COUNT(DISTINCT n > 1) AS c FROM t"),
            "SELECT COUNT(DISTINCT CASE WHEN n IS NULL THEN NULL"
            " ELSE CAST(COALESCE(n > 1, FALSE) AS INT) END) AS c FROM t",
        )
        self.assertEqual(
            self.settles("SELECT COUNT(DISTINCT CAST(NULL AS BOOLEAN)) AS c FROM t"),
            "SELECT COUNT(DISTINCT CAST(NULL AS INT)) AS c FROM t",
        )

    def test_not_of_equality_is_inequality(self):
        self.assertEqual(self.q("SELECT NOT x = n AS c FROM t"), "select c:x<>n from t")
        self.settles("SELECT NOT x = n AS c FROM t")
        self.settles("SELECT NOT x <> n AS c FROM t")

    def test_concatenation_settles_in_symbol_mode(self):
        for sql in (
            "SELECT g || s AS c FROM t",
            "SELECT 'a' || g AS c FROM t",
            "SELECT CONCAT(g, s) AS c FROM t",
            "SELECT CONCAT(COALESCE(g, ''), n) AS c FROM t",
            "SELECT * FROM t WHERE g || g = 'a'",
        ):
            self.settles(sql)

    def test_string_inequality_of_constants_settles(self):
        w = "q, string_literals=string"
        self.assertEqual(
            self.q("SELECT 'abc' <> 'abc' AS z FROM t", w),
            'select z:{(count x)#enlist y}[i;not ("abc"~"abc")] from t',
        )
        self.settles("SELECT 'abc' <> 'abc' AS z FROM t", w)
        self.settles("SELECT g <> 'a' AS z FROM t", w)

    def test_within_with_a_nullable_high_bound_as_a_value(self):
        read = lambda q: sqlglot.parse_one(q, read="q").sql()  # noqa: E731
        # 0 within (0;0N) is 0b, where 0 BETWEEN 0 AND NULL is NULL.
        self.assertEqual(
            read("select c:`long$0 within (0;n) from t"),
            "SELECT CAST(COALESCE(0 BETWEEN 0 AND n, FALSE) AS BIGINT) AS c FROM t",
        )
        self.assertEqual(
            read("select from t where 0 within (0;n)"),
            "SELECT * FROM t WHERE 0 BETWEEN 0 AND n",
        )
        self.settles("SELECT CAST(0 BETWEEN 0 AND n AS INT) AS c FROM t")

    def test_cast_of_a_constant_comparison_is_lifted_whole(self):
        self.settles("SELECT CAST(UPPER('ab') <> 'x' AS INT) AS c FROM t")
        self.settles("SELECT CAST(REPLACE('it''s', 'Ab', 'b') <> 'x_y' AS INT) AS c FROM t")

    def test_ilike_of_a_constant_is_never_unknown(self):
        self.assertEqual(
            self.settles("SELECT CAST('Ab' ILIKE 'A%' AS INT) AS c FROM t"),
            "SELECT CAST('Ab' ILIKE 'a%' AS INT) AS c FROM t",
        )

    def test_cast_within_under_not_in_a_filter(self):
        # not `long$x within ..: 0 on a null x, so not keeps the row; SQL's
        # NOT CAST(NULL AS BIGINT) would not.
        self.assertEqual(
            sqlglot.parse_one(
                "select from t where not `long$x within (ceiling 1;n+7)", read="q"
            ).sql(),
            "SELECT * FROM t WHERE NOT CAST((COALESCE(CEIL(1) <= x, FALSE) OR (CEIL(1) IS NULL))"
            " AND (COALESCE(x <= (n + 7), FALSE) OR (x IS NULL)) AS BIGINT)",
        )


class TestNinthSweepAggregates(unittest.TestCase):
    """Aggregates over a condition skip the rows where it is unknown; q's
    boolean has them as 0b."""

    def q(self, sql: str) -> str:
        return sqlglot.transpile(sql, write="q")[0]

    def read(self, q: str) -> str:
        return sqlglot.parse_one(q, read="q").sql()

    def settles(self, sql: str) -> str:
        q1 = self.q(sql)
        back = self.read(q1)
        self.assertEqual(self.q(back), q1)
        return back

    def test_first_of_an_expression_keeps_the_stage_sort(self):
        self.assertEqual(
            self.read("select c from (update c:first (x+1) from (`n xasc t))"),
            "SELECT FIRST_VALUE(x + 1) OVER (ORDER BY n ASC) AS c FROM t",
        )
        self.assertEqual(
            self.read("select c:first (x+1) from t"), "SELECT FIRST(x + 1) AS c FROM t"
        )

    def test_min_and_max_of_a_condition_are_bool_and_or(self):
        self.assertEqual(
            self.settles("SELECT MIN(n > 1) AS c FROM t"), "SELECT LOGICAL_AND(n > 1) AS c FROM t"
        )
        self.assertEqual(
            self.settles("SELECT MAX(DISTINCT n > 1) AS c FROM t"),
            "SELECT LOGICAL_OR(n > 1) AS c FROM t",
        )

    def test_windowed_and_filtered_count_of_a_condition(self):
        for sql in (
            "SELECT COUNT(n > 1) OVER (PARTITION BY g) AS c FROM t",
            "SELECT COUNT(n > 1) FILTER (WHERE o > 1) AS c FROM t",
        ):
            self.assertIn("CAST(COALESCE(n > 1, FALSE) AS INT)", self.read(self.q(sql)))

    def test_mode_any_value_and_arg_min_skip_unknowns(self):
        self.assertEqual(
            self.settles("SELECT MODE(n > 1) AS c FROM t"),
            "SELECT MODE(COALESCE(n > 1, FALSE)) FILTER(WHERE NOT n IS NULL) AS c FROM t",
        )
        self.assertEqual(
            self.settles("SELECT ANY_VALUE(n > 1) AS c FROM t"),
            "SELECT ANY_VALUE(COALESCE(n > 1, FALSE)) FILTER(WHERE NOT n IS NULL) AS c FROM t",
        )
        self.assertEqual(
            self.settles("SELECT ARG_MIN(g, n > 1) AS c FROM t"),
            "SELECT ARG_MIN(g, COALESCE(n > 1, FALSE)) FILTER(WHERE NOT n IS NULL) AS c FROM t",
        )

    def test_text_cast_of_a_condition_is_null_where_unknown(self):
        self.assertEqual(
            self.settles("SELECT CAST(n > 1 AS VARCHAR) AS c FROM t"),
            "SELECT CASE WHEN n IS NULL THEN NULL"
            " ELSE CAST(COALESCE(n > 1, FALSE) AS VARCHAR) END AS c FROM t",
        )

    def test_group_by_a_condition_that_can_be_unknown_is_refused(self):
        # SQL has a group for the unknown rows; q's boolean has no null.
        with self.assertRaises(UnsupportedError):
            sqlglot.transpile(
                "SELECT COUNT(*) AS c FROM t GROUP BY n > 1",
                write="q",
                unsupported_level=ErrorLevel.RAISE,
            )

    def test_order_by_a_condition_sorts_unknowns_as_nulls(self):
        self.assertEqual(
            self.settles("SELECT n, o FROM t ORDER BY n > 1, n, o"),
            "SELECT n, o FROM t ORDER BY CASE WHEN n IS NULL THEN NULL"
            " ELSE CAST(COALESCE(n > 1, FALSE) AS INT) END ASC, n ASC, o ASC",
        )

    def test_null_is_true_folds_under_not(self):
        self.assertEqual(self.q("SELECT * FROM t WHERE NOT NULL IS TRUE"), "select from t where 1b")

    def test_starts_with_is_written_as_the_like_read_back(self):
        self.assertEqual(
            self.settles("SELECT * FROM t WHERE STARTS_WITH(s, 'a_')"),
            "SELECT * FROM t WHERE s LIKE 'a\\_%' ESCAPE '\\'",
        )
        self.assertEqual(
            sqlglot.transpile(
                "SELECT CASE WHEN STARTS_WITH(s, 'a') THEN s END AS c FROM t",
                write="q, string_literals=string",
            )[0],
            sqlglot.transpile(
                "SELECT CASE WHEN s LIKE 'a%' THEN s END AS c FROM t",
                write="q, string_literals=string",
            )[0],
        )

    def test_not_of_an_or_with_a_constant_reads_folded(self):
        self.assertEqual(
            self.read("select from t where not (0N>7)|n>1"),
            "SELECT * FROM t WHERE TRUE AND (NOT COALESCE(n > 1, FALSE))",
        )

    def test_unguarded_in_of_a_nullable_subquery_is_refused_in_a_filter(self):
        # q's 0N in 10 20 0N is 1b; SQL's NULL IN (..., NULL) never holds.
        for q in (
            "select from t where n in exec a from t2",
            "select from t where not n in exec a from t2",
        ):
            with self.assertRaises(sqlglot.errors.ParseError):
                self.read(q)
        # The generator's guarded forms read as before.
        self.assertEqual(
            self.read(self.q("SELECT * FROM t WHERE n IN (SELECT a FROM t2)")),
            "SELECT * FROM t WHERE n IN (SELECT a FROM t2)",
        )
        self.assertEqual(
            self.read("select from t where n in exec a from t2 where not null a"),
            "SELECT * FROM t WHERE n IN (SELECT a FROM t2 WHERE NOT a IS NULL)",
        )

    def test_sum_or_first_of_an_atom_is_the_atom(self):
        self.assertEqual(
            self.read("select c:sum 1 by g from t"), "SELECT g, 1 AS c FROM t GROUP BY g"
        )
        self.assertEqual(
            self.read("select m:max n, c:sum 2 from t"), "SELECT MAX(n) AS m, 2 AS c FROM t"
        )
        self.assertEqual(
            self.read("select m:max n, c:first 2 from t"), "SELECT MAX(n) AS m, 2 AS c FROM t"
        )
        # The generator's spread is a value per row: SUM(2).
        self.assertEqual(
            self.read("select c:sum {(count x)#y}[i;2] from t"),
            "SELECT COALESCE(SUM(2), 0) AS c FROM t",
        )

    def test_sum_of_a_condition_reads_as_count_i_where_does(self):
        self.assertEqual(
            self.read("select c:sum n>1 from t"), self.read("select c:count i where n>1 from t")
        )

    def test_avg_of_a_condition_is_of_its_integer(self):
        self.assertEqual(
            self.read("select c:avg n>1 from t"),
            "SELECT AVG(CAST(COALESCE(n > 1, FALSE) AS INT)) AS c FROM t",
        )

    def test_a_comparison_group_key_has_no_unknown_group(self):
        # q's x>n is 0b or 1b on every row: SQL's x > n would group its NULLs.
        self.assertEqual(
            self.read("select c:count i by k:x>n from t"),
            "SELECT COALESCE(x > n, FALSE) OR ((n IS NULL) AND (NOT x IS NULL)) AS k,"
            " COUNT(*) AS c FROM t GROUP BY COALESCE(x > n, FALSE)"
            " OR ((n IS NULL) AND (NOT x IS NULL))",
        )

    def test_distinct_of_a_condition(self):
        # SQL keeps a row for the unknowns; q's boolean has none.
        with self.assertRaises(UnsupportedError):
            sqlglot.transpile(
                "SELECT DISTINCT n > 1 AS k FROM t", write="q", unsupported_level=ErrorLevel.RAISE
            )
        self.assertEqual(
            self.read("select distinct k:x>n from t"),
            "SELECT DISTINCT COALESCE(x > n, FALSE) OR ((n IS NULL) AND (NOT x IS NULL)) AS k"
            " FROM t",
        )

    def test_set_operations_of_a_condition_are_refused(self):
        for sql in (
            "SELECT n > 1 AS k FROM t UNION SELECT o > 1 FROM t",
            "SELECT n > 1 AS k FROM t INTERSECT SELECT x > 1 FROM t",
            "SELECT n > 1 AS k FROM t EXCEPT ALL SELECT o > 5 FROM t",
        ):
            with self.assertRaises(UnsupportedError):
                sqlglot.transpile(sql, write="q", unsupported_level=ErrorLevel.RAISE)
        self.assertEqual(
            self.q("SELECT n > 1 AS k FROM t UNION ALL SELECT o > 1 FROM t"),
            "(select k:n>1 from t),(select k:o>1 from t)",
        )

    def test_count_distinct_of_several_with_a_condition(self):
        back = self.settles("SELECT COUNT(DISTINCT g, n > 1) AS c FROM t")
        self.assertIn("CASE WHEN n IS NULL THEN NULL", back)

    def test_coalesce_true_of_a_condition_settles_in_a_filter(self):
        for sql in (
            "SELECT n FROM t WHERE COALESCE(n > 1, TRUE) AND o > 1",
            "SELECT n FROM t WHERE COALESCE(n > 1 AND o < 3, TRUE)",
            "SELECT n FROM t WHERE NOT COALESCE(n > 1, TRUE)",
        ):
            self.settles(sql)
        self.assertEqual(
            self.q("SELECT n FROM t WHERE NOT COALESCE(n > 1, TRUE)"),
            "select n from t where (not null n)&n<=1",
        )

    def test_is_distinct_from_of_conditions_in_a_filter_settles(self):
        self.assertEqual(
            self.q("SELECT n FROM t WHERE (n > 1) IS DISTINCT FROM (o > 1)"),
            "select n from t where not ((n>1)&(o>1)),"
            " not (((not null n)&n<=1)&((not null o)&o<=1)), not ((null n)&(null o))",
        )
        self.settles("SELECT n FROM t WHERE (n > 1) IS DISTINCT FROM (o > 1)")

    def test_grouped_filter_naming_the_key(self):
        self.assertEqual(
            self.q("SELECT g, COUNT(*) FILTER (WHERE g = 'a') AS h FROM t GROUP BY g"),
            "0!select h:count i where g=`a by g from t",
        )
        self.settles("SELECT g FROM t GROUP BY g HAVING SUM(n) FILTER (WHERE UPPER(g) = 'A') > 1")

    def test_nested_coalesce_of_a_boolean_folds(self):
        self.assertEqual(
            self.q(
                "SELECT COALESCE(COALESCE(CAST(NULL AS BOOLEAN), FALSE), FALSE) AND g = 'a'"
                " AS c FROM t"
            ),
            self.q("SELECT FALSE AND g = 'a' AS c FROM t"),
        )

    def test_three_part_concat_guard_settles(self):
        self.settles("SELECT g || s || CAST(o AS VARCHAR) AS c FROM t")
        self.assertIn(
            "?[(null g)|((null s)|(null o));`;",
            self.q("SELECT g || s || o AS c FROM t"),
        )

    def test_nullif_of_a_concat_settles(self):
        self.settles("SELECT NULLIF(s || 'x', g) AS c FROM t")

    def test_concat_ws_parts(self):
        with self.assertRaises(UnsupportedError):
            sqlglot.transpile(
                "SELECT CONCAT_WS('-', '', g) AS c FROM t",
                write="q",
                unsupported_level=ErrorLevel.RAISE,
            )
        w = "q, string_literals=string"
        q1 = sqlglot.transpile("SELECT a, CONCAT_WS('-', w, v) AS c FROM s", write=w)[0]
        back = sqlglot.parse_one(q1, read=w).sql()
        self.assertEqual(sqlglot.transpile(back, write=w)[0], q1)

    def test_string_mode_case_of_text_valued_branches_picks_row_by_row(self):
        w = "q, string_literals=string"
        self.assertEqual(
            sqlglot.transpile("SELECT a, CASE WHEN a > 2 THEN UPPER(w) END AS c FROM s", write=w)[
                0
            ],
            'select a, c:{$[x;y;z]}\'[a>2;(upper w);(count i)#enlist ""] from s',
        )
        q1 = sqlglot.transpile("SELECT a, NULLIF(w || v, 'x') AS c FROM s", write=w)[0]
        back = sqlglot.parse_one(q1, read=w).sql()
        self.assertEqual(sqlglot.transpile(back, write=w)[0], q1)

    def test_string_mode_coalesce_of_three_never_uses_fill(self):
        w = "q, string_literals=string"
        q1 = sqlglot.transpile("SELECT COALESCE(w, v, UPPER(w)) AS c FROM s", write=w)[0]
        self.assertNotIn("^", q1)
        q2 = sqlglot.transpile("SELECT COALESCE(w, v, a) AS c FROM s", write=w)[0]
        self.assertNotIn(")^", q2)
        back = sqlglot.parse_one(q2, read=w).sql()
        self.assertEqual(sqlglot.transpile(back, write=w)[0], q2)

    def test_one_row_insert_with_columns_reads_back(self):
        q1 = self.q("INSERT INTO t (g, n) VALUES ('z', 9)")
        self.assertEqual(self.read(q1), "INSERT INTO t (g, n) VALUES ('z', 9)")

    def test_integer_casts_of_decimal_arithmetic(self):
        self.assertEqual(
            self.q("SELECT CAST(1.5 + 1 AS BIGINT) AS c FROM t"),
            "select c:{(count x)#y}[i;`long$(1.5+1)] from t",
        )
        with self.assertRaises(UnsupportedError):
            sqlglot.transpile(
                "SELECT CAST(o * 1.5 AS INT) AS c FROM t",
                write="q",
                unsupported_level=ErrorLevel.RAISE,
            )
        self.assertEqual(
            self.read(self.q("SELECT CAST(1.5e0 + 1 AS BIGINT) AS c FROM t")),
            "SELECT CAST(1.5e0 + 1 AS BIGINT) AS c FROM t",
        )

    def test_update_rounds_a_float_into_an_integer_half_even(self):
        q1 = self.q("UPDATE t SET n = x, o = 2.5")
        self.assertIn("(type x)${f:floor x+0.5;f-(x=f-0.5)&1=f mod 2} y", q1)
        self.assertIn("o:(type o)$2.5", q1)
        self.assertEqual(self.read(q1), "UPDATE t SET n = x, o = 2.5")

    def test_a_constant_is_true_folds(self):
        self.assertEqual(
            self.q("SELECT CAST((FALSE) IS TRUE AS INT) AS c FROM t"),
            self.q("SELECT CAST(FALSE AS INT) AS c FROM t"),
        )

    def test_a_join_after_an_inner_join_reads_back(self):
        self.assertEqual(
            self.settles("SELECT t.g, u.v, t2.w FROM t JOIN u ON t.g = u.g JOIN t2 ON t.o = t2.w"),
            "SELECT g, u.v, t2.w FROM t JOIN u USING (g) JOIN t2 ON o = t2.w",
        )

    def test_a_join_on_a_key_from_an_earlier_join(self):
        self.assertEqual(
            self.settles("SELECT t.g, u.v, t2.w FROM t JOIN u ON t.g = u.g JOIN t2 ON u.v = t2.a"),
            "SELECT g, u.v, t2.w FROM t JOIN u USING (g) JOIN t2 ON v = t2.a",
        )

    def test_a_self_join_reads_back_named_apart(self):
        self.assertEqual(
            self.settles("SELECT a.g, b.s FROM t a JOIN t b ON a.o = b.n"),
            "SELECT t.g, q_t1.s FROM t JOIN t AS q_t1 ON t.o = q_t1.n",
        )

    def test_a_window_over_a_join_keeps_whose_columns(self):
        self.assertEqual(
            self.settles(
                "SELECT t.g, u.v, ROW_NUMBER() OVER (PARTITION BY t.g ORDER BY t.n) AS r"
                " FROM t JOIN u ON t.g = u.g"
            ),
            "SELECT g, u.v, ROW_NUMBER() OVER (PARTITION BY g ORDER BY t.n ASC) AS r"
            " FROM t JOIN u USING (g)",
        )

    def test_subquery_in_as_a_value_is_guarded(self):
        q1 = self.q("SELECT n, n IN (SELECT a FROM t2) AS f FROM t")
        self.assertTrue(q1.startswith("select n, f:(not null n)&"))
        q2 = self.q("SELECT n, n NOT IN (SELECT a FROM t2) AS f FROM t")
        self.assertIn("&not any null (exec x from (select x:a from t2))", q2)
        self.settles("SELECT n, n NOT IN (SELECT a FROM t2) AS f FROM t")
        with self.assertRaises(sqlglot.errors.ParseError):
            self.read("select n, f:n in exec a from t2 from t")

    def test_a_key_under_by_is_the_groups_list(self):
        self.assertEqual(
            self.read("select k:g, c:count i by g from t"),
            "SELECT g, ARRAY_AGG(g) AS k, COUNT(*) AS c FROM t GROUP BY g",
        )
        with self.assertRaises(sqlglot.errors.ParseError):
            self.read("select g, c:count i by g from t")

    def test_a_column_named_as_a_group_key_is_refused(self):
        for sql in (
            "SELECT g, COUNT(*) AS g FROM t GROUP BY g",
            "SELECT g AS k, SUM(n) AS k FROM t GROUP BY g",
        ):
            with self.assertRaises(UnsupportedError):
                sqlglot.transpile(sql, write="q", unsupported_level=ErrorLevel.RAISE)

    def test_not_of_is_true_of_a_two_valued_condition_settles(self):
        for sql in (
            "SELECT n FROM t WHERE NOT ((n IS NULL) IS TRUE)",
            "SELECT n FROM t WHERE NOT ((STARTS_WITH('abc', 'a')) IS TRUE)",
            "SELECT n FROM t WHERE NOT ((n IS NOT NULL) IS TRUE)",
            "SELECT n FROM t WHERE NOT ((NOT n IS NULL) IS FALSE)",
        ):
            self.settles(sql)
        self.assertEqual(
            self.q("SELECT n FROM t WHERE NOT ((n IS NULL) IS TRUE)"),
            "select n from t where not null n",
        )

    def test_not_of_a_guarded_not_keeps_the_null_rows(self):
        self.assertEqual(
            self.read('select from t where not ((not null s)&not s like "a*")'),
            "SELECT * FROM t WHERE NOT COALESCE(NOT s LIKE 'a%', FALSE)",
        )
        self.settles("SELECT n FROM t WHERE NOT ((NOT (s LIKE 'a%')) IS TRUE)")

    def test_a_filter_condition_keeps_its_nesting(self):
        self.assertEqual(
            self.read("select last asc o where (n>1)&((o>1)&(x>1)) from t"),
            "SELECT MAX(o) FILTER(WHERE (n > 1) AND ((o > 1) AND (x > 1))) FROM t",
        )
        self.settles("SELECT MAX(o) FILTER (WHERE n>1 AND (o>1 AND x>1)) FROM t")
        self.settles("SELECT MAX(o) FILTER (WHERE FALSE AND (FALSE AND TRUE)) FROM t")

    def test_a_never_true_constant_filter_is_0b(self):
        sql = "SELECT COUNT(d) FILTER (WHERE COALESCE(CAST(NULL AS BOOLEAN), FALSE) IS TRUE) FROM t"
        self.assertEqual(
            self.q(sql), "select count ((d where 0b)) where not null ((d where 0b)) from t"
        )
        self.settles(sql)

    def test_coalesce_of_not_of_a_literal_folds(self):
        sql = "SELECT (s LIKE 'a%' OR COALESCE(NOT (TRUE), FALSE)) AS c0 FROM t"
        self.assertEqual(self.q(sql), 'select c0:(s like "a*")|0b from t')
        self.settles(sql)

    def test_not_of_a_never_unknown_and_settles(self):
        for q in ("select from t where not (7>n)&2i=3.5", "select from t where not (7>n)&g=`a"):
            sql = self.read(q)
            self.assertEqual(self.read(self.q(sql)), sql)

    def test_two_nullable_sides_under_not_in_a_filter_keep_null_rows(self):
        self.assertEqual(
            self.read("select from t where not (o>=n)&1b"),
            "SELECT * FROM t WHERE NOT ((COALESCE(o >= n, FALSE) OR (n IS NULL)) AND TRUE)",
        )
        for q in (
            "select from t where not (o>=n)|g=`a",
            "select from t where not (o>n)|(n<o)|g=`a",
        ):
            sql = self.read(q)
            self.assertEqual(self.read(self.q(sql)), sql)

    def test_within_of_a_computed_constant_low_bound_settles(self):
        q = "select from t where `long$3.5 within (?[3.5>=2i;3.5;-1];4.5)"
        sql = self.read(q)
        self.assertEqual(
            sql,
            "SELECT * FROM t WHERE CAST(COALESCE(CASE WHEN 3.5 >= 2 THEN 3.5 ELSE -1 END <= 3.5,"
            " TRUE) AND (3.5 <= 4.5) AS BIGINT)",
        )
        # A constant bound that is null, under not in a filter: q keeps
        # the rows where 7<=n is false.
        self.assertEqual(
            self.read("select from t where not 7 within (neg 0N;n)"),
            "SELECT * FROM t WHERE NOT (COALESCE((-NULL) <= 7, TRUE) AND COALESCE(7 <= n, FALSE))",
        )
        for q in (
            "select c:v within (?[1>2;3.5;-1];4.5) from u",
            "select c:not o within (abs 1;n) from t",
        ):
            sql = self.read(q)
            self.assertEqual(self.read(self.q(sql)), sql)
        self.assertEqual(self.read(self.q(sql)), sql)

    def test_the_guard_of_a_twice_cased_column_reads_back(self):
        sql = "SELECT o FROM t WHERE UPPER(UPPER(g)) NOT LIKE '%z'"
        self.assertEqual(
            self.read(self.q(sql)), "SELECT o FROM t WHERE NOT UPPER(UPPER(g)) LIKE '%z'"
        )
        self.settles(sql)

    def test_coalesce_of_a_never_unknown_not_folds(self):
        sql = "SELECT o FROM t2 WHERE NOT (COALESCE('b' NOT IN ('x', 'y'), FALSE))"
        self.assertEqual(self.q(sql), "select o from t2 where `b in `x`y")
        self.settles(sql)

    def test_the_guard_of_a_lifted_constant_reads_back(self):
        sql = "SELECT a FROM t2 WHERE CAST(LENGTH('a') AS VARCHAR) NOT LIKE 'a%'"
        self.assertEqual(
            self.read(self.q(sql)),
            "SELECT a FROM t2 WHERE NOT CAST(LENGTH('a') AS VARCHAR) LIKE 'a%'",
        )
        self.settles(sql)

    def test_coalesce_of_a_never_unknown_condition_folds(self):
        self.settles("SELECT a FROM u WHERE NOT (COALESCE(STARTS_WITH('x_y', 'a'), FALSE))")
        self.assertEqual(
            self.q("SELECT a FROM u WHERE COALESCE(1 > 2, TRUE)"), "select a from u where 1>2"
        )

    def test_set_to_null_reads_back_as_an_assignment(self):
        self.assertEqual(
            self.read(self.q("UPDATE t SET n = NULL WHERE n < 2")),
            "UPDATE t SET n = NULL WHERE n < 2",
        )

    def test_not_of_a_literal_comparison_reads_flipped(self):
        self.assertEqual(
            self.read("select a0:sum o where not 3.5>=-1 from t"),
            "SELECT COALESCE(SUM(o) FILTER(WHERE 3.5 < -1), 0) AS a0 FROM t",
        )
        for q in (
            "exec x from t where not 2=7, 3.5<>abs n",
            "exec abs `long$n from t where not (2i<1)|null 0n",
            "select a1:min x by o from t where (null n^2)|not 7=7",
        ):
            sql = self.read(q)
            self.assertEqual(self.read(self.q(sql)), sql)

    def test_a_text_function_compared_as_a_symbol_reads_back(self):
        string = "q, string_literals=string"
        sql = "SELECT 'ab' <= LEFT(s, 2) AS c0 FROM t"
        q = sqlglot.transpile(sql, write=string)[0]
        back = sqlglot.parse_one(q, read=string).sql()
        self.assertEqual(back, "SELECT COALESCE('ab' <= LEFT(s, 2), FALSE) AS c0 FROM t")
        self.assertEqual(sqlglot.transpile(back, write=string)[0], q)

    def test_a_shared_key_beside_a_renamed_one_is_qualified(self):
        sql = "SELECT a.g, b.v FROM t a JOIN u b ON a.o = b.v AND a.g = b.g"
        back = self.read(self.q(sql))
        self.assertEqual(back, "SELECT t.g, u.v FROM t JOIN u ON (t.o = u.v) AND (t.g = u.g)")
        self.assertEqual(self.read(self.q(back)), back)

    def test_having_and_is_a_where_list(self):
        sql = "SELECT g, MAX(x) AS m FROM t GROUP BY g HAVING MIN(o) < 3 AND MAX(x) > 0"
        self.assertEqual(
            self.q(sql),
            "select g, m from (0!select m:last asc x, h0:first asc {x where not null x} o by g"
            " from t) where (not null h0)&h0<3, m>0",
        )
        self.settles(sql)

    def test_a_boolean_cast_of_a_nullable_value_is_unknown_on_null(self):
        # `boolean$0N is 1b: q would keep the null rows SQL's WHERE drops.
        self.assertEqual(
            self.q("SELECT g, n FROM t WHERE CAST(n AS BOOLEAN)"),
            "select g, n from t where (not null n)&n<>0",
        )
        self.assertEqual(
            self.q("SELECT g, CASE WHEN CAST(n AS BOOLEAN) THEN 1 ELSE 0 END AS c FROM t"),
            "select g, c:?[(not null n)&n<>0;1;0] from t",
        )
        self.assertEqual(
            self.q("SELECT CAST(1 AS BOOLEAN) AS c FROM t"),
            "select c:{(count x)#y}[i;`boolean$1] from t",
        )
        self.settles("SELECT COUNT(*) FILTER (WHERE CAST(n AS BOOLEAN)) AS c FROM t")

    def test_a_boolean_cast_read_from_q_is_true_on_null(self):
        self.assertEqual(
            self.read("select from t where `boolean$n"),
            "SELECT * FROM t WHERE n IS DISTINCT FROM 0",
        )

    def test_is_true_of_a_never_unknown_condition_folds_in_a_select_list(self):
        for sql in (
            "SELECT NOT ((n IS DISTINCT FROM 1) IS TRUE) AS c FROM t",
            "SELECT NOT ((n IS NOT DISTINCT FROM o) IS TRUE) AS c FROM t",
            "SELECT ((n IS NULL) IS FALSE) AS c FROM t",
        ):
            self.settles(sql)
        self.assertEqual(
            self.q("SELECT NOT ((n IS DISTINCT FROM 1) IS TRUE) AS c FROM t"), "select c:n=1 from t"
        )

    def test_an_inner_joins_right_side_column_is_that_sides(self):
        # ej/ij take the right side's columns: n here is u's v, not t's n.
        sql = self.read("select g, n from ej[`g;t;(select g, n:v from u)]")
        self.assertEqual(
            sql, "SELECT g, q_s1.n FROM t JOIN (SELECT g, v AS n FROM u) AS q_s1 USING (g)"
        )
        self.assertEqual(self.read(self.q(sql)), sql)
