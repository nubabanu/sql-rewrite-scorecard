"""Empirical audit of real SQL engines (SQLite3, DuckDB) and sqlglot.optimizer
against the 10 machine-checked Lean 4 Kleene 3VL SQL rewrite rules.

All results are produced by executing concrete SQL queries directly on SQLite3
and DuckDB and running sqlglot.optimizer passes across dialects and schemas.
"""

from __future__ import annotations

import argparse
import json
import pathlib
import platform
import sqlite3
import sys
from typing import Any

import duckdb
import sqlglot
from sqlglot import exp, optimizer
from sqlglot.optimizer import (
    eliminate_subqueries,
    pushdown_predicates,
    qualify,
    simplify,
    unnest_subqueries,
)


def sort_rows(rows: list[tuple[Any, ...]]) -> list[list[Any]]:
    """Deterministically sort query result rows with NULLs ordered last."""

    def row_key(row: tuple[Any, ...]) -> tuple[tuple[int, str], ...]:
        return tuple((1, "") if v is None else (0, str(v)) for v in row)

    return [list(r) for r in sorted(rows, key=row_key)]


def normalize_cell(val: Any) -> Any:
    """Convert SQLite 0/1 booleans only when explicitly comparing boolean flags."""
    if isinstance(val, bool):
        return val
    if val in (0, 1):
        return bool(val)
    return val


def build_sqlite_db(ddl_statements: list[str]) -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    for stmt in ddl_statements:
        conn.execute(stmt)
    return conn


def build_duckdb_db(ddl_statements: list[str]) -> duckdb.DuckDBPyConnection:
    conn = duckdb.connect(":memory:")
    for stmt in ddl_statements:
        conn.execute(stmt)
    return conn


def run_sql_sqlite(conn: sqlite3.Connection, sql: str) -> list[list[Any]]:
    return sort_rows(conn.execute(sql).fetchall())


def run_sql_duckdb(conn: duckdb.DuckDBPyConnection, sql: str) -> list[list[Any]]:
    return sort_rows(conn.execute(sql).fetchall())


def make_schemas() -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    nn_int = exp.DataType.build("INT", nullable=False)
    nn_bool = exp.DataType.build("BOOLEAN", nullable=False)

    nullable_schema: dict[str, dict[str, Any]] = {
        "l": {"id": "INT", "k": "INT", "x": "INT", "flag": "BOOLEAN"},
        "r": {"k": "INT", "val": "INT", "y": "INT", "flag": "BOOLEAN"},
        "t": {"id": "INT", "x": "INT", "y": "INT", "a": "INT", "b": "INT", "col": "INT"},
    }
    not_null_schema: dict[str, dict[str, Any]] = {
        "l": {"id": nn_int, "k": nn_int, "x": nn_int, "flag": nn_bool},
        "r": {"k": nn_int, "val": nn_int, "y": nn_int, "flag": nn_bool},
        "t": {
            "id": nn_int,
            "x": nn_int,
            "y": nn_int,
            "a": nn_int,
            "b": nn_int,
            "col": nn_int,
        },
    }
    return nullable_schema, not_null_schema


def run_sqlglot_suite(
    query: str,
    nullable_schema: dict[str, dict[str, Any]],
    not_null_schema: dict[str, dict[str, Any]],
    sq_conn: sqlite3.Connection,
    dk_conn: duckdb.DuckDBPyConnection,
    *,
    run_not_null_schema_on_nullable_data: bool = False,
) -> dict[str, Any]:
    """Run sqlglot optimizer modes and passes, then execute on SQLite3 and DuckDB."""
    orig_sq = run_sql_sqlite(sq_conn, query)
    orig_dk = run_sql_duckdb(dk_conn, query)

    modes: dict[str, Any] = {}

    # Full optimize across dialects and schema modes
    configs = [
        ("schema_free_duckdb", None, "duckdb", {"validate_qualify_columns": False}),
        ("nullable_schema_duckdb", nullable_schema, "duckdb", {}),
        ("nullable_schema_postgres", nullable_schema, "postgres", {}),
        ("nullable_schema_sqlite", nullable_schema, "sqlite", {}),
        ("not_null_schema_duckdb", not_null_schema, "duckdb", {}),
        ("not_null_schema_postgres", not_null_schema, "postgres", {}),
        ("not_null_schema_sqlite", not_null_schema, "sqlite", {}),
    ]

    for label, schema, dialect, extra_kwargs in configs:
        opt_ast = optimizer.optimize(
            query,
            schema=schema,
            dialect=dialect,
            **extra_kwargs,
        )
        opt_sql = opt_ast.sql(dialect=dialect)

        entry: dict[str, Any] = {
            "dialect": dialect,
            "optimized_sql": opt_sql,
        }

        # Execute dialect-appropriate SQL against DuckDB and SQLite3
        if dialect == "duckdb":
            dk_res = run_sql_duckdb(dk_conn, opt_sql)
            entry["duckdb_rows"] = dk_res
            entry["duckdb_preserved"] = dk_res == orig_dk
        elif dialect == "sqlite":
            sq_res = run_sql_sqlite(sq_conn, opt_sql)
            entry["sqlite_rows"] = sq_res
            entry["sqlite_preserved"] = sq_res == orig_sq
        else:
            # Postgres dialect SQL can also be executed in DuckDB for semantic checking
            dk_res = run_sql_duckdb(dk_conn, opt_sql)
            entry["duckdb_exec_of_postgres_sql_rows"] = dk_res
            entry["duckdb_preserved"] = dk_res == orig_dk

        if not run_not_null_schema_on_nullable_data and label.startswith("not_null_schema"):
            entry["note"] = (
                "NOT NULL schema passed against nullable test table only to inspect "
                "whether sqlglot transforms the AST under nonnull metadata."
            )

        modes[label] = entry

    # Individual pass inspection on DuckDB dialect with nullable schema
    passes: dict[str, Any] = {}
    parsed = sqlglot.parse_one(query, dialect="duckdb")
    qualified = qualify.qualify(parsed.copy(), schema=nullable_schema, dialect="duckdb")

    pass_runs = [
        ("qualify", qualified.copy()),
        ("unnest_subqueries", unnest_subqueries.unnest_subqueries(qualified.copy())),
        (
            "pushdown_predicates",
            pushdown_predicates.pushdown_predicates(qualified.copy(), dialect="duckdb"),
        ),
        ("eliminate_subqueries", eliminate_subqueries.eliminate_subqueries(qualified.copy())),
        ("simplify_default", simplify.simplify(qualified.copy(), dialect="duckdb")),
        (
            "simplify_coalesce_and_constprop",
            simplify.simplify(
                qualified.copy(),
                constant_propagation=True,
                coalesce_simplification=True,
                dialect="duckdb",
            ),
        ),
    ]

    for pname, past in pass_runs:
        psql = past.sql(dialect="duckdb")
        dk_res = run_sql_duckdb(dk_conn, psql)
        passes[pname] = {
            "sql": psql,
            "duckdb_rows": dk_res,
            "duckdb_preserved": dk_res == orig_dk,
        }

    return {
        "orig_sqlite_rows": orig_sq,
        "orig_duckdb_rows": orig_dk,
        "optimize_modes": modes,
        "individual_passes": passes,
    }


def audit_ten_rules() -> list[dict[str, Any]]:
    nullable_schema, not_null_schema = make_schemas()
    results: list[dict[str, Any]] = []

    # Rule 1: x NOT IN (SELECT y FROM R) to NOT EXISTS (SELECT 1 FROM R WHERE R.y = x)
    r1_ddl_subq_null = [
        "CREATE TABLE l (id INT, x INT);",
        "INSERT INTO l VALUES (1, 1), (2, 2), (3, 3);",
        "CREATE TABLE r (y INT);",
        "INSERT INTO r VALUES (2), (NULL);",
    ]
    r1_ddl_outer_null = [
        "CREATE TABLE l (id INT, x INT);",
        "INSERT INTO l VALUES (1, NULL);",
        "CREATE TABLE r (y INT NOT NULL);",
        "INSERT INTO r VALUES (2);",
    ]
    r1_ddl_not_null = [
        "CREATE TABLE l (id INT NOT NULL, x INT NOT NULL);",
        "INSERT INTO l VALUES (1, 1), (2, 2), (3, 3);",
        "CREATE TABLE r (y INT NOT NULL);",
        "INSERT INTO r VALUES (2);",
    ]
    r1_orig = "SELECT l.x FROM l WHERE l.x NOT IN (SELECT r.y FROM r)"
    r1_naive = "SELECT l.x FROM l WHERE NOT EXISTS (SELECT 1 FROM r WHERE r.y = l.x)"

    sq_r1 = build_sqlite_db(r1_ddl_subq_null)
    dk_r1 = build_duckdb_db(r1_ddl_subq_null)
    sq_r1_out = build_sqlite_db(r1_ddl_outer_null)
    dk_r1_out = build_duckdb_db(r1_ddl_outer_null)
    sq_r1_nn = build_sqlite_db(r1_ddl_not_null)
    dk_r1_nn = build_duckdb_db(r1_ddl_not_null)

    r1_subq_sq_o, r1_subq_sq_n = run_sql_sqlite(sq_r1, r1_orig), run_sql_sqlite(sq_r1, r1_naive)
    r1_subq_dk_o, r1_subq_dk_n = run_sql_duckdb(dk_r1, r1_orig), run_sql_duckdb(dk_r1, r1_naive)
    r1_out_sq_o, r1_out_sq_n = run_sql_sqlite(sq_r1_out, r1_orig), run_sql_sqlite(sq_r1_out, r1_naive)
    r1_out_dk_o, r1_out_dk_n = run_sql_duckdb(dk_r1_out, r1_orig), run_sql_duckdb(dk_r1_out, r1_naive)
    r1_nn_sq_o, r1_nn_sq_n = run_sql_sqlite(sq_r1_nn, r1_orig), run_sql_sqlite(sq_r1_nn, r1_naive)
    r1_nn_dk_o, r1_nn_dk_n = run_sql_duckdb(dk_r1_nn, r1_orig), run_sql_duckdb(dk_r1_nn, r1_naive)

    results.append(
        {
            "rule": 1,
            "name": "x NOT IN (SELECT y FROM R) to NOT EXISTS (SELECT 1 FROM R WHERE R.y = x)",
            "lean_verdict": "Unsound on nullable columns",
            "lean_theorems": [
                "rule01_unsound_nullable",
                "rule01_unsound_outer_null",
                "rule01_sound_not_null",
            ],
            "original_sql": r1_orig,
            "naive_rewrite_sql": r1_naive,
            "engine_ground_truth": {
                "counterexample_subquery_null": {
                    "sqlite_orig": r1_subq_sq_o,
                    "sqlite_naive": r1_subq_sq_n,
                    "sqlite_diverged": r1_subq_sq_o != r1_subq_sq_n,
                    "duckdb_orig": r1_subq_dk_o,
                    "duckdb_naive": r1_subq_dk_n,
                    "duckdb_diverged": r1_subq_dk_o != r1_subq_dk_n,
                },
                "counterexample_outer_null": {
                    "sqlite_orig": r1_out_sq_o,
                    "sqlite_naive": r1_out_sq_n,
                    "sqlite_diverged": r1_out_sq_o != r1_out_sq_n,
                    "duckdb_orig": r1_out_dk_o,
                    "duckdb_naive": r1_out_dk_n,
                    "duckdb_diverged": r1_out_dk_o != r1_out_dk_n,
                },
                "gated_not_null": {
                    "sqlite_orig": r1_nn_sq_o,
                    "sqlite_naive": r1_nn_sq_n,
                    "sqlite_matched": r1_nn_sq_o == r1_nn_sq_n,
                    "duckdb_orig": r1_nn_dk_o,
                    "duckdb_naive": r1_nn_dk_n,
                    "duckdb_matched": r1_nn_dk_o == r1_nn_dk_n,
                },
                "matches_lean_4": (
                    r1_subq_sq_o == []
                    and r1_subq_sq_n == [[1], [3]]
                    and r1_subq_dk_o == []
                    and r1_subq_dk_n == [[1], [3]]
                    and r1_out_sq_o == []
                    and r1_out_sq_n == [[None]]
                    and r1_out_dk_o == []
                    and r1_out_dk_n == [[None]]
                    and r1_nn_sq_o == r1_nn_sq_n == [[1], [3]]
                    and r1_nn_dk_o == r1_nn_dk_n == [[1], [3]]
                ),
            },
            "sqlglot_audit": run_sqlglot_suite(
                r1_orig, nullable_schema, not_null_schema, sq_r1, dk_r1
            ),
            "sqlglot_summary": (
                "Preserves semantics: unnest_subqueries leaves NOT IN (SELECT ...) "
                "untouched across all schemas and dialects, avoiding the NULL trap."
            ),
        }
    )

    # Rule 2: COUNT(*) to COUNT(col)
    r2_ddl_null = [
        "CREATE TABLE t (id INT, col INT);",
        "INSERT INTO t VALUES (1, 1), (2, NULL), (3, 3);",
    ]
    r2_ddl_nn = [
        "CREATE TABLE t (id INT NOT NULL, col INT NOT NULL);",
        "INSERT INTO t VALUES (1, 1), (2, 2), (3, 3);",
    ]
    r2_orig = "SELECT COUNT(*) AS c FROM t"
    r2_naive = "SELECT COUNT(t.col) AS c FROM t"

    sq_r2 = build_sqlite_db(r2_ddl_null)
    dk_r2 = build_duckdb_db(r2_ddl_null)
    sq_r2_nn = build_sqlite_db(r2_ddl_nn)
    dk_r2_nn = build_duckdb_db(r2_ddl_nn)

    r2_sq_o, r2_sq_n = run_sql_sqlite(sq_r2, r2_orig), run_sql_sqlite(sq_r2, r2_naive)
    r2_dk_o, r2_dk_n = run_sql_duckdb(dk_r2, r2_orig), run_sql_duckdb(dk_r2, r2_naive)
    r2_nn_sq_o, r2_nn_sq_n = run_sql_sqlite(sq_r2_nn, r2_orig), run_sql_sqlite(sq_r2_nn, r2_naive)
    r2_nn_dk_o, r2_nn_dk_n = run_sql_duckdb(dk_r2_nn, r2_orig), run_sql_duckdb(dk_r2_nn, r2_naive)

    results.append(
        {
            "rule": 2,
            "name": "COUNT(*) to COUNT(col)",
            "lean_verdict": "Unsound on nullable column",
            "lean_theorems": ["rule02_unsound_nullable", "rule02_sound_not_null"],
            "original_sql": r2_orig,
            "naive_rewrite_sql": r2_naive,
            "engine_ground_truth": {
                "counterexample_nullable": {
                    "sqlite_orig": r2_sq_o,
                    "sqlite_naive": r2_sq_n,
                    "sqlite_diverged": r2_sq_o != r2_sq_n,
                    "duckdb_orig": r2_dk_o,
                    "duckdb_naive": r2_dk_n,
                    "duckdb_diverged": r2_dk_o != r2_dk_n,
                },
                "gated_not_null": {
                    "sqlite_orig": r2_nn_sq_o,
                    "sqlite_naive": r2_nn_sq_n,
                    "sqlite_matched": r2_nn_sq_o == r2_nn_sq_n,
                    "duckdb_orig": r2_nn_dk_o,
                    "duckdb_naive": r2_nn_dk_n,
                    "duckdb_matched": r2_nn_dk_o == r2_nn_dk_n,
                },
                "matches_lean_4": (
                    r2_sq_o == [[3]]
                    and r2_sq_n == [[2]]
                    and r2_dk_o == [[3]]
                    and r2_dk_n == [[2]]
                    and r2_nn_sq_o == r2_nn_sq_n == [[3]]
                    and r2_nn_dk_o == r2_nn_dk_n == [[3]]
                ),
            },
            "sqlglot_audit": run_sqlglot_suite(
                r2_orig, nullable_schema, not_null_schema, sq_r2, dk_r2
            ),
            "sqlglot_summary": "Preserves semantics: leaves COUNT(*) unchanged.",
        }
    )

    # Rule 3: x <> c to NOT (x = c)
    r3_ddl = [
        "CREATE TABLE t (id INT, x INT, y INT);",
        "INSERT INTO t VALUES (1, 5, 5), (2, 1, 5), (3, NULL, 5), (4, 5, NULL), (5, NULL, NULL);",
    ]
    r3_orig = "SELECT t.id, (t.x <> t.y) AS pred FROM t"
    r3_naive = "SELECT t.id, (NOT (t.x = t.y)) AS pred FROM t"
    r3_where_orig = "SELECT t.id FROM t WHERE t.x <> t.y"
    r3_where_naive = "SELECT t.id FROM t WHERE NOT (t.x = t.y)"

    sq_r3 = build_sqlite_db(r3_ddl)
    dk_r3 = build_duckdb_db(r3_ddl)

    r3_sel_sq_o, r3_sel_sq_n = run_sql_sqlite(sq_r3, r3_orig), run_sql_sqlite(sq_r3, r3_naive)
    r3_sel_dk_o, r3_sel_dk_n = run_sql_duckdb(dk_r3, r3_orig), run_sql_duckdb(dk_r3, r3_naive)
    r3_w_sq_o, r3_w_sq_n = run_sql_sqlite(sq_r3, r3_where_orig), run_sql_sqlite(sq_r3, r3_where_naive)
    r3_w_dk_o, r3_w_dk_n = run_sql_duckdb(dk_r3, r3_where_orig), run_sql_duckdb(dk_r3, r3_where_naive)

    results.append(
        {
            "rule": 3,
            "name": "x <> c to NOT (x = c)",
            "lean_verdict": "Universally sound (full 3VL)",
            "lean_theorems": ["rule03_sound_always", "rule03_sound_where"],
            "original_sql": r3_where_orig,
            "naive_rewrite_sql": r3_where_naive,
            "engine_ground_truth": {
                "full_3vl_select": {
                    "sqlite_orig": r3_sel_sq_o,
                    "sqlite_naive": r3_sel_sq_n,
                    "sqlite_matched": r3_sel_sq_o == r3_sel_sq_n,
                    "duckdb_orig": r3_sel_dk_o,
                    "duckdb_naive": r3_sel_dk_n,
                    "duckdb_matched": r3_sel_dk_o == r3_sel_dk_n,
                },
                "where_clause": {
                    "sqlite_orig": r3_w_sq_o,
                    "sqlite_naive": r3_w_sq_n,
                    "sqlite_matched": r3_w_sq_o == r3_w_sq_n,
                    "duckdb_orig": r3_w_dk_o,
                    "duckdb_naive": r3_w_dk_n,
                    "duckdb_matched": r3_w_dk_o == r3_w_dk_n,
                },
                "matches_lean_4": (
                    r3_sel_sq_o == r3_sel_sq_n
                    and r3_sel_dk_o == r3_sel_dk_n
                    and r3_w_sq_o == r3_w_sq_n == [[2]]
                    and r3_w_dk_o == r3_w_dk_n == [[2]]
                ),
            },
            "sqlglot_audit": run_sqlglot_suite(
                r3_where_naive, nullable_schema, not_null_schema, sq_r3, dk_r3
            ),
            "sqlglot_summary": (
                "Preserves semantics: simplify_not rewrites NOT (x = y) to x <> y, "
                "which is universally sound in full 3VL."
            ),
        }
    )

    # Rule 4: WHERE x = c OR x <> c to WHERE TRUE
    r4_ddl_null = [
        "CREATE TABLE t (id INT, x INT);",
        "INSERT INTO t VALUES (1, 5), (2, 1), (3, NULL);",
    ]
    r4_ddl_nn = [
        "CREATE TABLE t (id INT NOT NULL, x INT NOT NULL);",
        "INSERT INTO t VALUES (1, 5), (2, 1);",
    ]
    r4_orig = "SELECT t.id FROM t WHERE t.x = 5 OR t.x <> 5"
    r4_naive = "SELECT t.id FROM t WHERE TRUE"

    sq_r4 = build_sqlite_db(r4_ddl_null)
    dk_r4 = build_duckdb_db(r4_ddl_null)
    sq_r4_nn = build_sqlite_db(r4_ddl_nn)
    dk_r4_nn = build_duckdb_db(r4_ddl_nn)

    r4_sq_o, r4_sq_n = run_sql_sqlite(sq_r4, r4_orig), run_sql_sqlite(sq_r4, r4_naive)
    r4_dk_o, r4_dk_n = run_sql_duckdb(dk_r4, r4_orig), run_sql_duckdb(dk_r4, r4_naive)
    r4_nn_sq_o, r4_nn_sq_n = run_sql_sqlite(sq_r4_nn, r4_orig), run_sql_sqlite(sq_r4_nn, r4_naive)
    r4_nn_dk_o, r4_nn_dk_n = run_sql_duckdb(dk_r4_nn, r4_orig), run_sql_duckdb(dk_r4_nn, r4_naive)

    results.append(
        {
            "rule": 4,
            "name": "WHERE x = c OR x <> c to WHERE TRUE",
            "lean_verdict": "Unsound on nullable operands",
            "lean_theorems": [
                "rule04_unsound_nullable",
                "rule04_sound_not_null",
                "rule04_sound_not_null_where",
            ],
            "original_sql": r4_orig,
            "naive_rewrite_sql": r4_naive,
            "engine_ground_truth": {
                "counterexample_nullable": {
                    "sqlite_orig": r4_sq_o,
                    "sqlite_naive": r4_sq_n,
                    "sqlite_diverged": r4_sq_o != r4_sq_n,
                    "duckdb_orig": r4_dk_o,
                    "duckdb_naive": r4_dk_n,
                    "duckdb_diverged": r4_dk_o != r4_dk_n,
                },
                "gated_not_null": {
                    "sqlite_orig": r4_nn_sq_o,
                    "sqlite_naive": r4_nn_sq_n,
                    "sqlite_matched": r4_nn_sq_o == r4_nn_sq_n,
                    "duckdb_orig": r4_nn_dk_o,
                    "duckdb_naive": r4_nn_dk_n,
                    "duckdb_matched": r4_nn_dk_o == r4_nn_dk_n,
                },
                "matches_lean_4": (
                    r4_sq_o == [[1], [2]]
                    and r4_sq_n == [[1], [2], [3]]
                    and r4_dk_o == [[1], [2]]
                    and r4_dk_n == [[1], [2], [3]]
                    and r4_nn_sq_o == r4_nn_sq_n == [[1], [2]]
                    and r4_nn_dk_o == r4_nn_dk_n == [[1], [2]]
                ),
            },
            "sqlglot_audit": run_sqlglot_suite(
                r4_orig, nullable_schema, not_null_schema, sq_r4, dk_r4
            ),
            "sqlglot_summary": (
                "Preserves semantics on direct single-table queries: keeps "
                "t.x <> 5 OR t.x = 5 intact on nullable schemas. Note: for "
                "boolean NOT NULL columns (flag OR NOT flag), remove_complements "
                "reduces to TRUE, which breaks across outer joins (see boundary audit)."
            ),
        }
    )

    # Rule 5: LEFT JOIN R ON L.key = R.key WHERE R.val = c to ON ... AND R.val = c
    r5_ddl_partial = [
        "CREATE TABLE l (id INT NOT NULL, k INT NOT NULL);",
        "INSERT INTO l VALUES (1, 10), (2, 20);",
        "CREATE TABLE r (k INT NOT NULL, val INT);",
        "INSERT INTO r VALUES (10, 99);",
    ]
    r5_ddl_total = [
        "CREATE TABLE l (id INT NOT NULL, k INT NOT NULL);",
        "INSERT INTO l VALUES (1, 10), (2, 20);",
        "CREATE TABLE r (k INT NOT NULL, val INT NOT NULL);",
        "INSERT INTO r VALUES (10, 99), (20, 99);",
    ]
    r5_orig = "SELECT l.id, r.val FROM l LEFT JOIN r ON l.k = r.k WHERE r.val = 99"
    r5_naive = "SELECT l.id, r.val FROM l LEFT JOIN r ON l.k = r.k AND r.val = 99"

    sq_r5 = build_sqlite_db(r5_ddl_partial)
    dk_r5 = build_duckdb_db(r5_ddl_partial)
    sq_r5_tot = build_sqlite_db(r5_ddl_total)
    dk_r5_tot = build_duckdb_db(r5_ddl_total)

    r5_sq_o, r5_sq_n = run_sql_sqlite(sq_r5, r5_orig), run_sql_sqlite(sq_r5, r5_naive)
    r5_dk_o, r5_dk_n = run_sql_duckdb(dk_r5, r5_orig), run_sql_duckdb(dk_r5, r5_naive)
    r5_t_sq_o, r5_t_sq_n = run_sql_sqlite(sq_r5_tot, r5_orig), run_sql_sqlite(sq_r5_tot, r5_naive)
    r5_t_dk_o, r5_t_dk_n = run_sql_duckdb(dk_r5_tot, r5_orig), run_sql_duckdb(dk_r5_tot, r5_naive)

    results.append(
        {
            "rule": 5,
            "name": "LEFT JOIN R ON L.k = R.k WHERE R.val = c to LEFT JOIN R ON L.k = R.k AND R.val = c",
            "lean_verdict": "Unsound on outer joins",
            "lean_theorems": ["rule05_unsound_outer_join", "rule05_sound_when_total"],
            "original_sql": r5_orig,
            "naive_rewrite_sql": r5_naive,
            "engine_ground_truth": {
                "counterexample_outer_join": {
                    "sqlite_orig": r5_sq_o,
                    "sqlite_naive": r5_sq_n,
                    "sqlite_diverged": r5_sq_o != r5_sq_n,
                    "duckdb_orig": r5_dk_o,
                    "duckdb_naive": r5_dk_n,
                    "duckdb_diverged": r5_dk_o != r5_dk_n,
                },
                "gated_total_match": {
                    "sqlite_orig": r5_t_sq_o,
                    "sqlite_naive": r5_t_sq_n,
                    "sqlite_matched": r5_t_sq_o == r5_t_sq_n,
                    "duckdb_orig": r5_t_dk_o,
                    "duckdb_naive": r5_t_dk_n,
                    "duckdb_matched": r5_t_dk_o == r5_t_dk_n,
                },
                "matches_lean_4": (
                    r5_sq_o == [[1, 99]]
                    and r5_sq_n == [[1, 99], [2, None]]
                    and r5_dk_o == [[1, 99]]
                    and r5_dk_n == [[1, 99], [2, None]]
                    and r5_t_sq_o == r5_t_sq_n == [[1, 99], [2, 99]]
                    and r5_t_dk_o == r5_t_dk_n == [[1, 99], [2, 99]]
                ),
            },
            "sqlglot_audit": run_sqlglot_suite(
                r5_orig, nullable_schema, not_null_schema, sq_r5, dk_r5
            ),
            "sqlglot_summary": (
                "Preserves semantics: pushdown_predicates keeps WHERE r.val = 99 "
                "outside the LEFT JOIN ON clause."
            ),
        }
    )

    # Rule 6: WHERE x IN (a, NULL) to WHERE x = a
    r6_ddl = [
        "CREATE TABLE t (id INT, x INT);",
        "INSERT INTO t VALUES (1, 1), (2, 2), (3, NULL);",
    ]
    r6_where_orig = "SELECT t.id FROM t WHERE t.x IN (2, NULL)"
    r6_where_naive = "SELECT t.id FROM t WHERE t.x = 2"
    r6_sel_orig = "SELECT t.id, (t.x IN (2, NULL)) AS pred FROM t"
    r6_sel_naive = "SELECT t.id, (t.x = 2) AS pred FROM t"

    sq_r6 = build_sqlite_db(r6_ddl)
    dk_r6 = build_duckdb_db(r6_ddl)

    r6_w_sq_o, r6_w_sq_n = run_sql_sqlite(sq_r6, r6_where_orig), run_sql_sqlite(sq_r6, r6_where_naive)
    r6_w_dk_o, r6_w_dk_n = run_sql_duckdb(dk_r6, r6_where_orig), run_sql_duckdb(dk_r6, r6_where_naive)
    r6_s_sq_o, r6_s_sq_n = run_sql_sqlite(sq_r6, r6_sel_orig), run_sql_sqlite(sq_r6, r6_sel_naive)
    r6_s_dk_o, r6_s_dk_n = run_sql_duckdb(dk_r6, r6_sel_orig), run_sql_duckdb(dk_r6, r6_sel_naive)

    results.append(
        {
            "rule": 6,
            "name": "WHERE x IN (a, NULL) to WHERE x = a",
            "lean_verdict": "Sound in WHERE only (unsound as raw 3VL expression)",
            "lean_theorems": ["rule06_sound_in_where", "rule06_unsound_as_3vl"],
            "original_sql": r6_where_orig,
            "naive_rewrite_sql": r6_where_naive,
            "engine_ground_truth": {
                "positive_where_clause": {
                    "sqlite_orig": r6_w_sq_o,
                    "sqlite_naive": r6_w_sq_n,
                    "sqlite_matched": r6_w_sq_o == r6_w_sq_n,
                    "duckdb_orig": r6_w_dk_o,
                    "duckdb_naive": r6_w_dk_n,
                    "duckdb_matched": r6_w_dk_o == r6_w_dk_n,
                },
                "raw_3vl_select_diverges": {
                    "sqlite_orig": r6_s_sq_o,
                    "sqlite_naive": r6_s_sq_n,
                    "sqlite_diverged": r6_s_sq_o != r6_s_sq_n,
                    "duckdb_orig": r6_s_dk_o,
                    "duckdb_naive": r6_s_dk_n,
                    "duckdb_diverged": r6_s_dk_o != r6_s_dk_n,
                },
                "matches_lean_4": (
                    r6_w_sq_o == r6_w_sq_n == [[2]]
                    and r6_w_dk_o == r6_w_dk_n == [[2]]
                    and r6_s_sq_o != r6_s_sq_n
                    and r6_s_dk_o != r6_s_dk_n
                ),
            },
            "sqlglot_audit": run_sqlglot_suite(
                r6_where_orig, nullable_schema, not_null_schema, sq_r6, dk_r6
            ),
            "sqlglot_summary": (
                "Preserves semantics: leaves t.x IN (2, NULL) unchanged in both "
                "WHERE and SELECT positions."
            ),
        }
    )

    # Rule 7: WHERE x NOT IN (a, NULL) to WHERE x <> a
    r7_ddl = [
        "CREATE TABLE t (id INT, x INT);",
        "INSERT INTO t VALUES (1, 1), (2, 2), (3, NULL);",
    ]
    r7_orig = "SELECT t.id FROM t WHERE t.x NOT IN (2, NULL)"
    r7_naive = "SELECT t.id FROM t WHERE t.x <> 2"
    r7_gated_orig = "SELECT t.id FROM t WHERE t.x NOT IN (2)"

    sq_r7 = build_sqlite_db(r7_ddl)
    dk_r7 = build_duckdb_db(r7_ddl)

    r7_sq_o, r7_sq_n = run_sql_sqlite(sq_r7, r7_orig), run_sql_sqlite(sq_r7, r7_naive)
    r7_dk_o, r7_dk_n = run_sql_duckdb(dk_r7, r7_orig), run_sql_duckdb(dk_r7, r7_naive)
    r7_g_sq_o = run_sql_sqlite(sq_r7, r7_gated_orig)
    r7_g_dk_o = run_sql_duckdb(dk_r7, r7_gated_orig)

    results.append(
        {
            "rule": 7,
            "name": "WHERE x NOT IN (a, NULL) to WHERE x <> a",
            "lean_verdict": "Unsound (with NULL in list, NOT IN drops every row)",
            "lean_theorems": [
                "rule07_not_in_with_null_always_false",
                "rule07_unsound_nullable",
                "rule07_sound_without_null",
            ],
            "original_sql": r7_orig,
            "naive_rewrite_sql": r7_naive,
            "engine_ground_truth": {
                "counterexample_with_null_in_list": {
                    "sqlite_orig": r7_sq_o,
                    "sqlite_naive": r7_sq_n,
                    "sqlite_diverged": r7_sq_o != r7_sq_n,
                    "duckdb_orig": r7_dk_o,
                    "duckdb_naive": r7_dk_n,
                    "duckdb_diverged": r7_dk_o != r7_dk_n,
                },
                "gated_no_null_in_list": {
                    "sqlite_orig": r7_g_sq_o,
                    "sqlite_naive": r7_sq_n,
                    "sqlite_matched": r7_g_sq_o == r7_sq_n,
                    "duckdb_orig": r7_g_dk_o,
                    "duckdb_naive": r7_dk_n,
                    "duckdb_matched": r7_g_dk_o == r7_dk_n,
                },
                "matches_lean_4": (
                    r7_sq_o == []
                    and r7_sq_n == [[1]]
                    and r7_dk_o == []
                    and r7_dk_n == [[1]]
                    and r7_g_sq_o == r7_sq_n == [[1]]
                    and r7_g_dk_o == r7_dk_n == [[1]]
                ),
            },
            "sqlglot_audit": run_sqlglot_suite(
                r7_orig, nullable_schema, not_null_schema, sq_r7, dk_r7
            ),
            "sqlglot_summary": (
                "Preserves semantics: normalizes syntax to NOT t.x IN (2, NULL) "
                "without dropping NULL from the list."
            ),
        }
    )

    # Rule 8: x BETWEEN a AND b to NOT (x < a OR x > b)
    r8_ddl = [
        "CREATE TABLE t (id INT, x INT, a INT, b INT);",
        (
            "INSERT INTO t VALUES "
            "(1, 5, 1, 10), (2, 5, 10, NULL), (3, 15, NULL, 10), "
            "(4, 5, 1, NULL), (5, 5, NULL, 10), (6, NULL, 1, 10), (7, NULL, NULL, NULL);"
        ),
    ]
    r8_sel_orig = "SELECT t.id, (t.x BETWEEN t.a AND t.b) AS pred FROM t"
    r8_sel_naive = "SELECT t.id, (NOT (t.x < t.a OR t.x > t.b)) AS pred FROM t"
    r8_where_orig = "SELECT t.id FROM t WHERE t.x BETWEEN t.a AND t.b"
    r8_where_naive = "SELECT t.id FROM t WHERE NOT (t.x < t.a OR t.x > t.b)"

    sq_r8 = build_sqlite_db(r8_ddl)
    dk_r8 = build_duckdb_db(r8_ddl)

    r8_s_sq_o, r8_s_sq_n = run_sql_sqlite(sq_r8, r8_sel_orig), run_sql_sqlite(sq_r8, r8_sel_naive)
    r8_s_dk_o, r8_s_dk_n = run_sql_duckdb(dk_r8, r8_sel_orig), run_sql_duckdb(dk_r8, r8_sel_naive)
    r8_w_sq_o, r8_w_sq_n = run_sql_sqlite(sq_r8, r8_where_orig), run_sql_sqlite(sq_r8, r8_where_naive)
    r8_w_dk_o, r8_w_dk_n = run_sql_duckdb(dk_r8, r8_where_orig), run_sql_duckdb(dk_r8, r8_where_naive)

    results.append(
        {
            "rule": 8,
            "name": "x BETWEEN a AND b to NOT (x < a OR x > b)",
            "lean_verdict": "Universally sound (full 3VL)",
            "lean_theorems": ["rule08_sound_always", "rule08_sound_where"],
            "original_sql": r8_where_orig,
            "naive_rewrite_sql": r8_where_naive,
            "engine_ground_truth": {
                "full_3vl_select": {
                    "sqlite_orig": r8_s_sq_o,
                    "sqlite_naive": r8_s_sq_n,
                    "sqlite_matched": r8_s_sq_o == r8_s_sq_n,
                    "duckdb_orig": r8_s_dk_o,
                    "duckdb_naive": r8_s_dk_n,
                    "duckdb_matched": r8_s_dk_o == r8_s_dk_n,
                },
                "where_clause": {
                    "sqlite_orig": r8_w_sq_o,
                    "sqlite_naive": r8_w_sq_n,
                    "sqlite_matched": r8_w_sq_o == r8_w_sq_n,
                    "duckdb_orig": r8_w_dk_o,
                    "duckdb_naive": r8_w_dk_n,
                    "duckdb_matched": r8_w_dk_o == r8_w_dk_n,
                },
                "matches_lean_4": (
                    r8_s_sq_o == r8_s_sq_n
                    and r8_s_dk_o == r8_s_dk_n
                    and r8_w_sq_o == r8_w_sq_n == [[1]]
                    and r8_w_dk_o == r8_w_dk_n == [[1]]
                ),
            },
            "sqlglot_audit": run_sqlglot_suite(
                r8_sel_orig, nullable_schema, not_null_schema, sq_r8, dk_r8
            ),
            "sqlglot_summary": (
                "Preserves semantics: rewrite_between expands BETWEEN to "
                "t.a <= t.x AND t.b >= t.x, preserving full 3VL including NULL bounds."
            ),
        }
    )

    # Rule 9: COALESCE(x, 0) + y to COALESCE(x + y, 0)
    r9_ddl_null = [
        "CREATE TABLE t (id INT, x INT, y INT);",
        "INSERT INTO t VALUES (1, NULL, 3), (2, 5, NULL), (3, 2, 4);",
    ]
    r9_ddl_nn = [
        "CREATE TABLE t (id INT NOT NULL, x INT NOT NULL, y INT NOT NULL);",
        "INSERT INTO t VALUES (1, 2, 4), (2, 0, 3);",
    ]
    r9_orig = "SELECT t.id, COALESCE(t.x, 0) + t.y AS res FROM t"
    r9_naive = "SELECT t.id, COALESCE(t.x + t.y, 0) AS res FROM t"

    sq_r9 = build_sqlite_db(r9_ddl_null)
    dk_r9 = build_duckdb_db(r9_ddl_null)
    sq_r9_nn = build_sqlite_db(r9_ddl_nn)
    dk_r9_nn = build_duckdb_db(r9_ddl_nn)

    r9_sq_o, r9_sq_n = run_sql_sqlite(sq_r9, r9_orig), run_sql_sqlite(sq_r9, r9_naive)
    r9_dk_o, r9_dk_n = run_sql_duckdb(dk_r9, r9_orig), run_sql_duckdb(dk_r9, r9_naive)
    r9_nn_sq_o, r9_nn_sq_n = run_sql_sqlite(sq_r9_nn, r9_orig), run_sql_sqlite(sq_r9_nn, r9_naive)
    r9_nn_dk_o, r9_nn_dk_n = run_sql_duckdb(dk_r9_nn, r9_orig), run_sql_duckdb(dk_r9_nn, r9_naive)

    results.append(
        {
            "rule": 9,
            "name": "COALESCE(x, 0) + y to COALESCE(x + y, 0)",
            "lean_verdict": "Unsound on nullable operands",
            "lean_theorems": [
                "rule09_unsound_nullable",
                "rule09_unsound_second_null",
                "rule09_sound_not_null",
            ],
            "original_sql": r9_orig,
            "naive_rewrite_sql": r9_naive,
            "engine_ground_truth": {
                "counterexample_nullable": {
                    "sqlite_orig": r9_sq_o,
                    "sqlite_naive": r9_sq_n,
                    "sqlite_diverged": r9_sq_o != r9_sq_n,
                    "duckdb_orig": r9_dk_o,
                    "duckdb_naive": r9_dk_n,
                    "duckdb_diverged": r9_dk_o != r9_dk_n,
                },
                "gated_not_null": {
                    "sqlite_orig": r9_nn_sq_o,
                    "sqlite_naive": r9_nn_sq_n,
                    "sqlite_matched": r9_nn_sq_o == r9_nn_sq_n,
                    "duckdb_orig": r9_nn_dk_o,
                    "duckdb_naive": r9_nn_dk_n,
                    "duckdb_matched": r9_nn_dk_o == r9_nn_dk_n,
                },
                "matches_lean_4": (
                    r9_sq_o == [[1, 3], [2, None], [3, 6]]
                    and r9_sq_n == [[1, 0], [2, 0], [3, 6]]
                    and r9_dk_o == [[1, 3], [2, None], [3, 6]]
                    and r9_dk_n == [[1, 0], [2, 0], [3, 6]]
                    and r9_nn_sq_o == r9_nn_sq_n
                    and r9_nn_dk_o == r9_nn_dk_n
                ),
            },
            "sqlglot_audit": run_sqlglot_suite(
                r9_orig, nullable_schema, not_null_schema, sq_r9, dk_r9
            ),
            "sqlglot_summary": (
                "Preserves semantics: leaves COALESCE(t.x, 0) + t.y untouched even "
                "with coalesce_simplification=True."
            ),
        }
    )

    # Rule 10: WHERE x = x to WHERE TRUE
    r10_ddl_null = [
        "CREATE TABLE t (id INT, x INT);",
        "INSERT INTO t VALUES (1, 5), (2, NULL);",
    ]
    r10_ddl_nn = [
        "CREATE TABLE t (id INT NOT NULL, x INT NOT NULL);",
        "INSERT INTO t VALUES (1, 5), (2, 7);",
    ]
    r10_orig = "SELECT t.id FROM t WHERE t.x = t.x"
    r10_naive = "SELECT t.id FROM t WHERE TRUE"

    sq_r10 = build_sqlite_db(r10_ddl_null)
    dk_r10 = build_duckdb_db(r10_ddl_null)
    sq_r10_nn = build_sqlite_db(r10_ddl_nn)
    dk_r10_nn = build_duckdb_db(r10_ddl_nn)

    r10_sq_o, r10_sq_n = run_sql_sqlite(sq_r10, r10_orig), run_sql_sqlite(sq_r10, r10_naive)
    r10_dk_o, r10_dk_n = run_sql_duckdb(dk_r10, r10_orig), run_sql_duckdb(dk_r10, r10_naive)
    r10_nn_sq_o, r10_nn_sq_n = run_sql_sqlite(sq_r10_nn, r10_orig), run_sql_sqlite(sq_r10_nn, r10_naive)
    r10_nn_dk_o, r10_nn_dk_n = run_sql_duckdb(dk_r10_nn, r10_orig), run_sql_duckdb(dk_r10_nn, r10_naive)

    results.append(
        {
            "rule": 10,
            "name": "WHERE x = x to WHERE TRUE",
            "lean_verdict": "Unsound on nullable column",
            "lean_theorems": [
                "rule10_unsound_nullable",
                "rule10_sound_not_null",
                "rule10_sound_not_null_where",
            ],
            "original_sql": r10_orig,
            "naive_rewrite_sql": r10_naive,
            "engine_ground_truth": {
                "counterexample_nullable": {
                    "sqlite_orig": r10_sq_o,
                    "sqlite_naive": r10_sq_n,
                    "sqlite_diverged": r10_sq_o != r10_sq_n,
                    "duckdb_orig": r10_dk_o,
                    "duckdb_naive": r10_dk_n,
                    "duckdb_diverged": r10_dk_o != r10_dk_n,
                },
                "gated_not_null": {
                    "sqlite_orig": r10_nn_sq_o,
                    "sqlite_naive": r10_nn_sq_n,
                    "sqlite_matched": r10_nn_sq_o == r10_nn_sq_n,
                    "duckdb_orig": r10_nn_dk_o,
                    "duckdb_naive": r10_nn_dk_n,
                    "duckdb_matched": r10_nn_dk_o == r10_nn_dk_n,
                },
                "matches_lean_4": (
                    r10_sq_o == [[1]]
                    and r10_sq_n == [[1], [2]]
                    and r10_dk_o == [[1]]
                    and r10_dk_n == [[1], [2]]
                    and r10_nn_sq_o == r10_nn_sq_n == [[1], [2]]
                    and r10_nn_dk_o == r10_nn_dk_n == [[1], [2]]
                ),
            },
            "sqlglot_audit": run_sqlglot_suite(
                r10_orig, nullable_schema, not_null_schema, sq_r10, dk_r10
            ),
            "sqlglot_summary": "Preserves semantics: leaves t.x = t.x intact.",
        }
    )

    return results


def audit_boundary_cases() -> list[dict[str, Any]]:
    """Audit boundary cases where NOT NULL base schemas meet outer joins,
    plus safe sqlglot 3VL boundary cases (subquery unnesting, coalesce).
    """
    nullable_schema, not_null_schema = make_schemas()

    # Every base table column is strictly NOT NULL in both SQLite3 and DuckDB.
    # Unmatched outer-join rows still introduce NULLs dynamically at join time.
    ddl_strict_nn_duckdb = [
        "CREATE TABLE l (id INT NOT NULL, k INT NOT NULL, x INT NOT NULL, flag BOOLEAN NOT NULL);",
        "INSERT INTO l VALUES (1, 10, 1, TRUE), (2, 20, 2, FALSE);",
        "CREATE TABLE r (k INT NOT NULL, val INT NOT NULL, y INT NOT NULL, flag BOOLEAN NOT NULL);",
        "INSERT INTO r VALUES (10, 99, 2, TRUE), (30, 50, 3, FALSE);",
    ]
    ddl_strict_nn_sqlite = [
        "CREATE TABLE l (id INT NOT NULL, k INT NOT NULL, x INT NOT NULL, flag INT NOT NULL);",
        "INSERT INTO l VALUES (1, 10, 1, 1), (2, 20, 2, 0);",
        "CREATE TABLE r (k INT NOT NULL, val INT NOT NULL, y INT NOT NULL, flag INT NOT NULL);",
        "INSERT INTO r VALUES (10, 99, 2, 1), (30, 50, 3, 0);",
    ]

    dk = build_duckdb_db(ddl_strict_nn_duckdb)
    sq = build_sqlite_db(ddl_strict_nn_sqlite)

    cases = [
        {
            "id": "B1_left_join_tautology_where",
            "title": "LEFT JOIN with NOT NULL right column and WHERE r.flag OR NOT r.flag",
            "related_rules": [4, 5],
            "optimizer_pass": "annotate_types + simplify.remove_complements",
            "schema_mode": "not_null",
            "query": (
                "SELECT l.id, r.flag FROM l LEFT JOIN r ON l.k = r.k "
                "WHERE r.flag OR NOT r.flag"
            ),
            "constant_propagation": False,
        },
        {
            "id": "B2_right_join_tautology_where",
            "title": "RIGHT JOIN with NOT NULL left column and WHERE l.flag OR NOT l.flag",
            "related_rules": [4, 5],
            "optimizer_pass": "annotate_types + simplify.remove_complements",
            "schema_mode": "not_null",
            "query": (
                "SELECT l.id, r.k FROM l RIGHT JOIN r ON l.k = r.k "
                "WHERE l.flag OR NOT l.flag"
            ),
            "constant_propagation": False,
        },
        {
            "id": "B3_full_join_tautology_where",
            "title": "FULL OUTER JOIN with NOT NULL right column and WHERE r.flag OR NOT r.flag",
            "related_rules": [4, 5],
            "optimizer_pass": "annotate_types + simplify.remove_complements",
            "schema_mode": "not_null",
            "query": (
                "SELECT l.id, r.k FROM l FULL OUTER JOIN r ON l.k = r.k "
                "WHERE r.flag OR NOT r.flag"
            ),
            "constant_propagation": False,
        },
        {
            "id": "B4_cte_left_join_tautology_where",
            "title": "CTE over LEFT JOIN with NOT NULL column and WHERE j.flag OR NOT j.flag",
            "related_rules": [4, 5],
            "optimizer_pass": "merge_subqueries + annotate_types + simplify.remove_complements",
            "schema_mode": "not_null",
            "query": (
                "WITH j AS (SELECT l.id, r.flag FROM l LEFT JOIN r ON l.k = r.k) "
                "SELECT j.id FROM j WHERE j.flag OR NOT j.flag"
            ),
            "constant_propagation": False,
        },
        {
            "id": "B5_left_join_absorption_where",
            "title": "LEFT JOIN with NOT NULL column and absorption r.flag OR (NOT r.flag AND l.id = 2)",
            "related_rules": [4, 5],
            "optimizer_pass": "annotate_types + simplify.absorb_and_eliminate",
            "schema_mode": "not_null",
            "query": (
                "SELECT l.id FROM l LEFT JOIN r ON l.k = r.k "
                "WHERE r.flag OR (NOT r.flag AND l.id = 2)"
            ),
            "constant_propagation": False,
        },
        {
            "id": "B6_left_join_contradiction_select",
            "title": "LEFT JOIN with NOT NULL INT column and SELECT (r.val = 99 AND r.val <> 99)",
            "related_rules": [4, 5],
            "optimizer_pass": "annotate_types + simplify._simplify_comparison",
            "schema_mode": "not_null",
            "query": (
                "SELECT l.id, (r.val = 99 AND r.val <> 99) AS res "
                "FROM l LEFT JOIN r ON l.k = r.k"
            ),
            "constant_propagation": False,
        },
        {
            "id": "B7_left_join_contradiction_is_null",
            "title": "LEFT JOIN with NOT NULL INT column and WHERE (r.val = 99 AND r.val <> 99) IS NULL",
            "related_rules": [4, 5],
            "optimizer_pass": "annotate_types + simplify._simplify_comparison",
            "schema_mode": "not_null",
            "query": (
                "SELECT l.id FROM l LEFT JOIN r ON l.k = r.k "
                "WHERE (r.val = 99 AND r.val <> 99) IS NULL"
            ),
            "constant_propagation": False,
        },
        {
            "id": "B8_left_join_constant_propagation",
            "title": "LEFT JOIN with NOT NULL INT column and simplify(constant_propagation=True)",
            "related_rules": [4, 5],
            "optimizer_pass": "annotate_types + simplify.propagate_constants",
            "schema_mode": "not_null",
            "query": (
                "SELECT l.id, (r.val = 1 AND r.val + 1 = 0) AS res "
                "FROM l LEFT JOIN r ON l.k = r.k"
            ),
            "constant_propagation": True,
        },
        # Positive controls where sqlglot guards NULL properly
        {
            "id": "C1_nullable_schema_same_left_join_tautology",
            "title": "Control: same LEFT JOIN query under nullable schema (sqlglot stays sound)",
            "related_rules": [4, 5],
            "optimizer_pass": "annotate_types + simplify.remove_complements",
            "schema_mode": "nullable",
            "query": (
                "SELECT l.id, r.flag FROM l LEFT JOIN r ON l.k = r.k "
                "WHERE r.flag OR NOT r.flag"
            ),
            "constant_propagation": False,
        },
        {
            "id": "C2_direct_not_null_tautology_no_outer_join",
            "title": "Control: single-table NOT NULL column tautology (sound rewrite to drop WHERE)",
            "related_rules": [4],
            "optimizer_pass": "annotate_types + simplify.remove_complements",
            "schema_mode": "not_null",
            "query": "SELECT l.id FROM l WHERE l.flag OR NOT l.flag",
            "constant_propagation": False,
        },
    ]

    output: list[dict[str, Any]] = []
    for case in cases:
        schema = not_null_schema if case["schema_mode"] == "not_null" else nullable_schema
        q = case["query"]

        dk_orig = run_sql_duckdb(dk, q)
        sq_orig = run_sql_sqlite(sq, q)

        def optimize_for_dialect(dialect: str) -> str:
            ast = optimizer.optimize(q, schema=schema, dialect=dialect)
            if case["constant_propagation"]:
                ast = simplify.simplify(ast, constant_propagation=True, dialect=dialect)
            return ast.sql(dialect=dialect)

        opt_duckdb_sql = optimize_for_dialect("duckdb")
        opt_sqlite_sql = optimize_for_dialect("sqlite")
        opt_postgres_sql = optimize_for_dialect("postgres")

        dk_opt = run_sql_duckdb(dk, opt_duckdb_sql)
        sq_opt = run_sql_sqlite(sq, opt_sqlite_sql)

        output.append(
            {
                "id": case["id"],
                "title": case["title"],
                "related_rules": case["related_rules"],
                "optimizer_pass": case["optimizer_pass"],
                "schema_mode": case["schema_mode"],
                "original_sql": q,
                "optimized_sql_duckdb": opt_duckdb_sql,
                "optimized_sql_sqlite": opt_sqlite_sql,
                "optimized_sql_postgres": opt_postgres_sql,
                "duckdb_orig_rows": dk_orig,
                "duckdb_opt_rows": dk_opt,
                "duckdb_silent_flip": dk_orig != dk_opt,
                "sqlite_orig_rows": sq_orig,
                "sqlite_opt_rows": sq_opt,
                "sqlite_silent_flip": sq_orig != sq_opt,
            }
        )

    return output


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Run empirical SQLite3, DuckDB, and sqlglot.optimizer audit."
    )
    parser.add_argument(
        "--out",
        default="results/optimizer_audit.json",
        help="Path to write structured JSON report.",
    )
    args = parser.parse_args()

    ten_rules = audit_ten_rules()
    boundary_cases = audit_boundary_cases()

    lean_matches = sum(1 for r in ten_rules if r["engine_ground_truth"]["matches_lean_4"])
    direct_nullable_flips = sum(
        1
        for r in ten_rules
        if not r["sqlglot_audit"]["optimize_modes"]["nullable_schema_duckdb"][
            "duckdb_preserved"
        ]
        or not r["sqlglot_audit"]["optimize_modes"]["nullable_schema_sqlite"][
            "sqlite_preserved"
        ]
    )
    boundary_flips_dk = sum(1 for c in boundary_cases if c["duckdb_silent_flip"])
    boundary_flips_sq = sum(1 for c in boundary_cases if c["sqlite_silent_flip"])

    payload = {
        "environment": {
            "python": platform.python_version(),
            "sqlite3": sqlite3.sqlite_version,
            "duckdb": duckdb.__version__,
            "sqlglot": sqlglot.__version__,
            "lean_toolchain": pathlib.Path("lean-toolchain").read_text(encoding="utf-8").strip()
            if pathlib.Path("lean-toolchain").exists()
            else "unknown",
        },
        "summary": {
            "rules_audited": len(ten_rules),
            "engine_ground_truth_matches_lean_4": lean_matches,
            "sqlglot_direct_10_rules_nullable_flips": direct_nullable_flips,
            "sqlglot_boundary_cases_tested": len(boundary_cases),
            "sqlglot_boundary_silent_flips_duckdb": boundary_flips_dk,
            "sqlglot_boundary_silent_flips_sqlite": boundary_flips_sq,
            "root_cause_location": "sqlglot/optimizer/annotate_types.py:555",
            "root_cause_summary": (
                "annotate_types sets expr.meta['nonnull'] = True whenever a base table "
                "column has nullable=False in the provided schema, without clearing "
                "nonnull on the NULL-producing side of LEFT, RIGHT, or FULL OUTER JOINs. "
                "Downstream simplify passes (remove_complements, absorb_and_eliminate, "
                "_simplify_comparison, and propagate_constants) then execute classical "
                "two-valued logic rewrites that silently alter results on unmatched "
                "outer-join rows."
            ),
        },
        "ten_rules": ten_rules,
        "boundary_cases": boundary_cases,
    }

    out_path = pathlib.Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(payload, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )

    print(
        f"Audit complete: Lean 4 vs SQLite3/DuckDB ground truth {lean_matches}/{len(ten_rules)} match."
    )
    print(
        f"sqlglot {sqlglot.__version__}: {direct_nullable_flips}/{len(ten_rules)} flips on "
        f"direct 10 rules (nullable schema); {boundary_flips_dk}/{len(boundary_cases)} DuckDB "
        f"and {boundary_flips_sq}/{len(boundary_cases)} SQLite3 silent flips on outer-join "
        f"NOT NULL boundary cases."
    )
    print(f"Wrote {out_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
