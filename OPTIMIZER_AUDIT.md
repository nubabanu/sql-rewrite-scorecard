# Empirical SQL Engine and Optimizer Audit

This report records an empirical execution audit of the 10 machine-checked Kleene three-valued logic SQL rewrite rules in [SCORECARD.md](SCORECARD.md) against two real SQL engines (SQLite3 and DuckDB) and a production SQL optimizer (`sqlglot.optimizer`). Every result in this document and in [results/optimizer_audit.json](results/optimizer_audit.json) comes directly from executing concrete SQL queries on in-memory databases.

## Audited Versions

| Component | Version |
| :--- | :--- |
| Lean 4 proof suite | `leanprover/lean4:v4.36.0` |
| Python | `3.15.2` |
| SQLite3 | `3.54.1` |
| DuckDB | `2.0.1` |
| `sqlglot` | `30.38.0` |

## Headline Findings

1. **Real SQL engines agree with the Lean 4 Kleene 3VL theorems 10/10.** Both SQLite3 3.54.1 and DuckDB 2.0.1 reproduce every counterexample for the 7 conditionally unsound rules (Rules 1, 2, 4, 5, 7, 9, and 10), confirm full 3VL equivalence for Rules 3 and 8 across all `NULL` operand combinations, confirm the exact `WHERE` vs raw 3VL `SELECT` split on Rule 6, and confirm restoration of equivalence once each Lean 4 schema or totality gate holds.
2. **On the 10 standalone rules with nullable or omitted schemas, `sqlglot==30.38.0` preserves semantics 10/10.** Across `duckdb`, `postgres`, and `sqlite` dialects, `sqlglot.optimizer.optimize` leaves `NOT IN (SELECT ...)`, `COUNT(*)`, `LEFT JOIN ... WHERE r.val = c`, `IN (a, NULL)`, `NOT IN (a, NULL)`, `COALESCE(x, 0) + y`, and `x = x` safe, while applying only universally sound rewrites (`NOT (x = y)` to `x <> y`, and `x BETWEEN a AND b` to `a <= x AND b >= x`).
3. **At the interaction of Rule 4 (tautology elimination) and Rule 5 (outer joins), `sqlglot==30.38.0` silently flips query results in 8/8 outer-join `NOT NULL` test cases across both DuckDB and SQLite3 (and emits the same broken SQL in `postgres`).** When a base table schema declares columns as `NOT NULL` (`exp.DataType.build(..., nullable=False)`), `sqlglot/optimizer/annotate_types.py:555` marks those column expressions with `meta["nonnull"] = True` without clearing that flag on the `NULL`-producing side of a `LEFT JOIN`, `RIGHT JOIN`, or `FULL OUTER JOIN`. Downstream passes in `sqlglot/optimizer/simplify.py` (`remove_complements`, `absorb_and_eliminate`, `_simplify_comparison`, and `propagate_constants`) then perform classical two-valued logic rewrites that silently alter output rows on unmatched outer-join rows. Reported upstream in [tobymao/sqlglot#9542](https://github.com/tobymao/sqlglot/issues/9542) with a tested reference fix branch at [zuhalsicim/sqlglot@fix/outer-join-nonnull](https://github.com/zuhalsicim/sqlglot/tree/fix/outer-join-nonnull).

## Part 1: 10-Rule Ground Truth and Direct `sqlglot.optimizer` Audit

Each rule is executed in both SQLite3 and DuckDB on the exact counterexample tables from [SqlScorecard/Rules.lean](SqlScorecard/Rules.lean), plus the gated (`NOT NULL` / total-match / non-`NULL` list) variants. `sqlglot.optimizer.optimize` is tested schema-free, with a nullable schema, and with a `NOT NULL` schema across `duckdb`, `postgres`, and `sqlite` dialects, alongside individual passes (`qualify`, `unnest_subqueries`, `pushdown_predicates`, `eliminate_subqueries`, and `simplify`).

| # | Rewrite Rule | Lean 4 Verdict | SQLite3 3.54.1 Ground Truth | DuckDB 2.0.1 Ground Truth | `sqlglot 30.38.0` Behavior (Nullable Schema) |
| :---: | :--- | :--- | :--- | :--- | :--- |
| 1 | `x NOT IN (SELECT y FROM R)` to `NOT EXISTS (...)` | Unsound on nullable columns | Diverges on subquery `NULL` (`[]` vs `[[1], [3]]`) and outer `NULL` (`[]` vs `[[None]]`); matches under `NOT NULL` | Diverges on subquery `NULL` (`[]` vs `[[1], [3]]`) and outer `NULL` (`[]` vs `[[None]]`); matches under `NOT NULL` | Sound: `unnest_subqueries` declines to unnest `NOT IN (SELECT ...)` |
| 2 | `COUNT(*)` to `COUNT(col)` | Unsound on nullable column | Diverges (`[[3]]` vs `[[2]]`); matches under `NOT NULL` | Diverges (`[[3]]` vs `[[2]]`); matches under `NOT NULL` | Sound: leaves `COUNT(*)` untouched |
| 3 | `x <> c` to `NOT (x = c)` | Universally sound (full 3VL) | Exact match in both `SELECT` 3VL and `WHERE` across all `NULL` cases | Exact match in both `SELECT` 3VL and `WHERE` across all `NULL` cases | Sound: `simplify_not` rewrites `NOT (x = y)` to `x <> y` |
| 4 | `WHERE x = c OR x <> c` to `WHERE TRUE` | Unsound on nullable operands | Diverges (`[[1], [2]]` vs `[[1], [2], [3]]`); matches under `NOT NULL` | Diverges (`[[1], [2]]` vs `[[1], [2], [3]]`); matches under `NOT NULL` | Sound on nullable schema: keeps `x <> 5 OR x = 5` (see Part 2 for `NOT NULL` outer-join bug) |
| 5 | `LEFT JOIN ... WHERE r.val = c` to `LEFT JOIN ... ON ... AND r.val = c` | Unsound on outer joins | Diverges (`[[1, 99]]` vs `[[1, 99], [2, None]]`); matches when total | Diverges (`[[1, 99]]` vs `[[1, 99], [2, None]]`); matches when total | Sound: `pushdown_predicates` keeps `WHERE r.val = 99` outside `ON` |
| 6 | `WHERE x IN (a, NULL)` to `WHERE x = a` | Sound in `WHERE` only (unsound as raw 3VL) | Matches in `WHERE` (`[[2]]`); diverges in `SELECT` (`[1, None]` vs `[1, 0]`) | Matches in `WHERE` (`[[2]]`); diverges in `SELECT` (`[1, None]` vs `[1, False]`) | Sound: leaves `x IN (2, NULL)` untouched |
| 7 | `WHERE x NOT IN (a, NULL)` to `WHERE x <> a` | Unsound (`NOT IN` with `NULL` drops all rows) | Diverges (`[]` vs `[[1]]`); matches without `NULL` in list | Diverges (`[]` vs `[[1]]`); matches without `NULL` in list | Sound: rewrites syntax to `NOT x IN (2, NULL)` without dropping `NULL` |
| 8 | `x BETWEEN a AND b` to `NOT (x < a OR x > b)` | Universally sound (full 3VL) | Exact match in both `SELECT` 3VL and `WHERE` across all `NULL` bounds | Exact match in both `SELECT` 3VL and `WHERE` across all `NULL` bounds | Sound: `rewrite_between` expands to `a <= x AND b >= x` |
| 9 | `COALESCE(x, 0) + y` to `COALESCE(x + y, 0)` | Unsound on nullable operands | Diverges (`[[1, 3], [2, None], [3, 6]]` vs `[[1, 0], [2, 0], [3, 6]]`); matches under `NOT NULL` | Diverges (`[[1, 3], [2, None], [3, 6]]` vs `[[1, 0], [2, 0], [3, 6]]`); matches under `NOT NULL` | Sound: leaves arithmetic untouched even with `coalesce_simplification=True` |
| 10 | `WHERE x = x` to `WHERE TRUE` | Unsound on nullable column | Diverges (`[[1]]` vs `[[1], [2]]`); matches under `NOT NULL` | Diverges (`[[1]]` vs `[[1], [2]]`); matches under `NOT NULL` | Sound: leaves `x = x` untouched |

## Part 2: Real Silent Semantic Flips in `sqlglot==30.38.0` (Outer-Join Nullability Blindness)

In production catalogs, base table columns frequently carry `NOT NULL` constraints (`INT NOT NULL`, `BOOLEAN NOT NULL`). Even when every base table column is strictly `NOT NULL`, an outer join (`LEFT JOIN`, `RIGHT JOIN`, or `FULL OUTER JOIN`) introduces `NULL` values on the non-matching side at query execution time.

In `sqlglot==30.38.0`, `TypeAnnotator` (`sqlglot/optimizer/annotate_types.py`, line 555) sets `expr.meta["nonnull"] = True` directly from the base column type (`expr.type.args.get("nullable") is False`) without tracking whether the table reference sits on the `NULL`-producing side of an outer join. Four simplification rules in `sqlglot/optimizer/simplify.py` trust `meta["nonnull"]`:

- `remove_complements` (line 1130): reduces `A OR NOT A` to `TRUE` and `A AND NOT A` to `FALSE`.
- `absorb_and_eliminate` (lines 1215 to 1237): reduces `A OR (NOT A AND B)` to `A OR B`.
- `_simplify_comparison` (line 1088): folds `x = 99 AND x <> 99` to `FALSE` instead of preserving `UNKNOWN` (`NULL`) when `x` is `NULL`.
- `propagate_constants` (line 237, under `constant_propagation=True`): substitutes `r.val = 1` into `r.val + 1 = 0`, folding `r.val = 1 AND r.val + 1 = 0` to `FALSE` instead of `NULL` on unmatched rows.

Test tables (every base column is strictly `NOT NULL`):
- `l(id, k, x, flag)` = `[(1, 10, 1, TRUE), (2, 20, 2, FALSE)]`
- `r(k, val, y, flag)` = `[(10, 99, 2, TRUE), (30, 50, 3, FALSE)]`

| Case | Original SQL | `sqlglot 30.38.0` Output (`duckdb` / `sqlite` / `postgres`) | DuckDB Original vs Optimized | SQLite3 Original vs Optimized | Verdict |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `B1` | `SELECT l.id, r.flag FROM l LEFT JOIN r ON l.k = r.k WHERE r.flag OR NOT r.flag` | Drops entire `WHERE` clause | `[[1, True]]` vs `[[1, True], [2, None]]` | `[[1, 1]]` vs `[[1, 1], [2, None]]` | Silent flip |
| `B2` | `SELECT l.id, r.k FROM l RIGHT JOIN r ON l.k = r.k WHERE l.flag OR NOT l.flag` | Drops entire `WHERE` clause | `[[1, 10]]` vs `[[1, 10], [None, 30]]` | `[[1, 10]]` vs `[[1, 10], [None, 30]]` | Silent flip |
| `B3` | `SELECT l.id, r.k FROM l FULL OUTER JOIN r ON l.k = r.k WHERE r.flag OR NOT r.flag` | Drops entire `WHERE` clause | `[[1, 10], [None, 30]]` vs `[[1, 10], [2, None], [None, 30]]` | `[[1, 10], [None, 30]]` vs `[[1, 10], [2, None], [None, 30]]` | Silent flip |
| `B4` | `WITH j AS (SELECT l.id, r.flag FROM l LEFT JOIN r ON l.k = r.k) SELECT j.id FROM j WHERE j.flag OR NOT j.flag` | Merges CTE and drops `WHERE` clause | `[[1]]` vs `[[1], [2]]` | `[[1]]` vs `[[1], [2]]` | Silent flip |
| `B5` | `SELECT l.id FROM l LEFT JOIN r ON l.k = r.k WHERE r.flag OR (NOT r.flag AND l.id = 2)` | Rewrites `WHERE` to `l.id = 2 OR r.flag` | `[[1]]` vs `[[1], [2]]` | `[[1]]` vs `[[1], [2]]` | Silent flip |
| `B6` | `SELECT l.id, (r.val = 99 AND r.val <> 99) AS res FROM l LEFT JOIN r ON l.k = r.k` | Replaces predicate with `FALSE AS res` | `[[1, False], [2, None]]` vs `[[1, False], [2, False]]` | `[[1, 0], [2, None]]` vs `[[1, 0], [2, 0]]` | Silent flip |
| `B7` | `SELECT l.id FROM l LEFT JOIN r ON l.k = r.k WHERE (r.val = 99 AND r.val <> 99) IS NULL` | Rewrites `WHERE` to `WHERE FALSE IS NULL` | `[[2]]` vs `[]` | `[[2]]` vs `[]` | Silent flip |
| `B8` | `SELECT l.id, (r.val = 1 AND r.val + 1 = 0) AS res FROM l LEFT JOIN r ON l.k = r.k` (`constant_propagation=True`) | Replaces predicate with `FALSE AS res` | `[[1, False], [2, None]]` vs `[[1, False], [2, False]]` | `[[1, 0], [2, None]]` vs `[[1, 0], [2, 0]]` | Silent flip |
| `C1` | Same query as `B1`, with nullable schema (control) | Preserves `WHERE r.flag OR NOT r.flag` | `[[1, True]]` vs `[[1, True]]` | `[[1, 1]]` vs `[[1, 1]]` | Preserved |
| `C2` | `SELECT l.id FROM l WHERE l.flag OR NOT l.flag` with `NOT NULL` schema, no outer join (control) | Drops `WHERE` clause | `[[1], [2]]` vs `[[1], [2]]` | `[[1], [2]]` vs `[[1], [2]]` | Preserved |

In `B1` through `B4`, removing `WHERE` turns an outer join whose filter was rejecting unmatched `NULL`-padded rows into an unfiltered outer join that injects phantom unmatched rows. In `B7`, folding a `NULL`-yielding contradiction to `FALSE` causes `IS NULL` to drop the unmatched row completely.

Upstream report: [tobymao/sqlglot#9542](https://github.com/tobymao/sqlglot/issues/9542). Tested reference fix branch: [zuhalsicim/sqlglot@fix/outer-join-nonnull](https://github.com/zuhalsicim/sqlglot/tree/fix/outer-join-nonnull).

## Reproducing This Audit

Create a virtual environment with `sqlglot` and `duckdb`, then run [optimizer_audit.py](optimizer_audit.py):

```sh
python -m venv .venv
.venv/bin/pip install sqlglot duckdb
.venv/bin/python optimizer_audit.py
```

The script writes the complete machine-readable output (every query, dialect, pass output, and engine result set) to [results/optimizer_audit.json](results/optimizer_audit.json).

To run the zero-dependency SQLite3 ground-truth oracle test suite alone:

```sh
python -m unittest discover -s tests -v
```
