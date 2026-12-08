"""Reject the Rule 1 rewrite unless both columns are schema NOT NULL.

SCORECARD.md already gives the two counterexamples. `NOT IN` to `NOT EXISTS`
diverges when the subquery contains NULL (`L = [1, 2, 3]`, `R = [2, NULL]`)
and when the outer column is NULL even if the subquery column is NOT NULL
(`L = [NULL]`, `R = [2]`). This gate blocks those schemas. It does not try to
decide any other SQL rewrite.
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass

_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


@dataclass(frozen=True)
class GateDecision:
    allowed: bool
    reason: str


def _notnull_flag(conn: sqlite3.Connection, table: str, column: str) -> int | None:
    if _IDENT.fullmatch(table) is None or _IDENT.fullmatch(column) is None:
        raise ValueError(f"Invalid identifier {table}.{column}")
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    for row in rows:
        if row[1] == column:
            return int(row[3])
    return None


def allow_not_in_to_not_exists(
    conn: sqlite3.Connection,
    outer_table: str,
    outer_column: str,
    inner_table: str,
    inner_column: str,
) -> GateDecision:
    """Allow `NOT IN` to `NOT EXISTS` only when both columns are NOT NULL."""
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
    return GateDecision(True, "Allowed: both columns are NOT NULL.")
