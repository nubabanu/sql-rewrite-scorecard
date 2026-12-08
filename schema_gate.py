"""Reject the Rule 1 rewrite unless both columns are schema NOT NULL and share a collation.

SCORECARD.md already gives the two NULL counterexamples. `NOT IN` to `NOT EXISTS`
diverges when the subquery contains NULL (`L = [1, 2, 3]`, `R = [2, NULL]`)
and when the outer column is NULL even if the subquery column is NOT NULL
(`L = [NULL]`, `R = [2]`). In SQLite, rewriting `l.x NOT IN (SELECT y FROM r)`
to `NOT EXISTS (SELECT 1 FROM r WHERE r.y = l.x)` also swaps which column sits
on the left of `=`, so mismatched column collations (such as `BINARY` vs
`NOCASE`) can change query results even when both columns are `NOT NULL`.
This gate blocks those schemas. It does not try to decide any other SQL rewrite.
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass

_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_COLL_ENC = re.compile(r"-(?:8|16le|16be)$", re.IGNORECASE)


@dataclass(frozen=True)
class GateDecision:
    allowed: bool
    reason: str


def _validate_identifiers(table: str, column: str) -> None:
    if _IDENT.fullmatch(table) is None or _IDENT.fullmatch(column) is None:
        raise ValueError(f"Invalid identifier {table}.{column}")


def _notnull_flag(conn: sqlite3.Connection, table: str, column: str) -> int | None:
    _validate_identifiers(table, column)
    rows = conn.execute(
        'SELECT name, "notnull" FROM pragma_table_info(?)', (table,)
    ).fetchall()
    target = column.lower()
    for name, notnull in rows:
        if str(name).lower() == target:
            return int(notnull)
    return None


def _column_collation(conn: sqlite3.Connection, table: str, column: str) -> str | None:
    _validate_identifiers(table, column)
    plan = conn.execute(
        'EXPLAIN SELECT "' + column + '" = ? FROM "' + table + '"', ("",)
    ).fetchall()
    result_idx = next(
        (idx for idx, row in enumerate(plan) if row[1] == "ResultRow"), len(plan)
    )
    for row in reversed(plan[:result_idx]):
        if row[1] == "Eq":
            raw = row[5]
            if not raw:
                return "BINARY"
            return _COLL_ENC.sub("", str(raw)).upper()
    return None


def allow_not_in_to_not_exists(
    conn: sqlite3.Connection,
    outer_table: str,
    outer_column: str,
    inner_table: str,
    inner_column: str,
) -> GateDecision:
    """Allow `NOT IN` to `NOT EXISTS` only when both columns are NOT NULL with matching collation."""
    missing: list[str] = []
    nullable: list[str] = []
    for table, column in ((outer_table, outer_column), (inner_table, inner_column)):
        flag = _notnull_flag(conn, table, column)
        qualified = f"{table}.{column}"
        if flag is None:
            missing.append(qualified)
        elif flag != 1:
            nullable.append(qualified)
    if missing:
        return GateDecision(False, "Blocked: missing column " + ", ".join(missing) + ".")
    if nullable:
        return GateDecision(
            False,
            "Blocked: "
            + ", ".join(nullable)
            + " is nullable; NOT IN to NOT EXISTS is unsound under SQL three-valued logic.",
        )
    outer_collation = _column_collation(conn, outer_table, outer_column)
    inner_collation = _column_collation(conn, inner_table, inner_column)
    if outer_collation is None or inner_collation is None:
        return GateDecision(
            False,
            "Blocked: could not determine column collation for comparison safety check.",
        )
    if outer_collation != inner_collation:
        return GateDecision(
            False,
            f"Blocked: collation mismatch ({outer_table}.{outer_column} is {outer_collation}, "
            f"{inner_table}.{inner_column} is {inner_collation}); "
            "NOT IN and NOT EXISTS apply different collation precedence.",
        )
    return GateDecision(
        True, "Allowed: both columns are NOT NULL with matching collation."
    )
