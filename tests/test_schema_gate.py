"""The Rule 1 schema gate must reject the counterexamples already in SCORECARD.md."""

from __future__ import annotations

import sqlite3
import unittest

from schema_gate import allow_not_in_to_not_exists


def _load(ddl: list[str]) -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    for stmt in ddl:
        conn.execute(stmt)
    return conn


def _rows(conn: sqlite3.Connection, query: str) -> list[tuple[object, ...]]:
    return conn.execute(query).fetchall()


NOT_IN = "SELECT x FROM l WHERE x NOT IN (SELECT y FROM r) ORDER BY x"
NOT_EXISTS = (
    "SELECT x FROM l WHERE NOT EXISTS (SELECT 1 FROM r WHERE r.y = l.x) ORDER BY x"
)


class TestRule1SchemaGate(unittest.TestCase):
    def test_subquery_null_counterexample_is_rejected_and_diverges(self) -> None:
        conn = _load(
            [
                "CREATE TABLE l (x INT);",
                "INSERT INTO l VALUES (1), (2), (3);",
                "CREATE TABLE r (y INT);",
                "INSERT INTO r VALUES (2), (NULL);",
            ]
        )
        try:
            decision = allow_not_in_to_not_exists(conn, "l", "x", "r", "y")
            self.assertFalse(decision.allowed)
            self.assertIn("r.y", decision.reason)
            self.assertEqual(_rows(conn, NOT_IN), [])
            self.assertEqual(_rows(conn, NOT_EXISTS), [(1,), (3,)])
        finally:
            conn.close()

    def test_outer_null_counterexample_is_rejected_and_diverges(self) -> None:
        conn = _load(
            [
                "CREATE TABLE l (x INT);",
                "INSERT INTO l VALUES (NULL);",
                "CREATE TABLE r (y INT NOT NULL);",
                "INSERT INTO r VALUES (2);",
            ]
        )
        try:
            decision = allow_not_in_to_not_exists(conn, "l", "x", "r", "y")
            self.assertFalse(decision.allowed)
            self.assertIn("l.x", decision.reason)
            self.assertNotIn("r.y", decision.reason)
            self.assertEqual(_rows(conn, NOT_IN), [])
            self.assertEqual(_rows(conn, NOT_EXISTS), [(None,)])
        finally:
            conn.close()

    def test_both_not_null_is_allowed_and_matches(self) -> None:
        conn = _load(
            [
                "CREATE TABLE l (x INT NOT NULL);",
                "INSERT INTO l VALUES (1), (2), (3);",
                "CREATE TABLE r (y INT NOT NULL);",
                "INSERT INTO r VALUES (2);",
            ]
        )
        try:
            decision = allow_not_in_to_not_exists(conn, "l", "x", "r", "y")
            self.assertTrue(decision.allowed)
            self.assertEqual(_rows(conn, NOT_IN), _rows(conn, NOT_EXISTS))
            self.assertEqual(_rows(conn, NOT_IN), [(1,), (3,)])
        finally:
            conn.close()

    def test_keyword_table_and_case_insensitive_column_names(self) -> None:
        conn = _load(
            [
                'CREATE TABLE "select" (X INT NOT NULL);',
                'INSERT INTO "select" VALUES (1), (2);',
                'CREATE TABLE "from" (Y INT NOT NULL);',
                'INSERT INTO "from" VALUES (2);',
            ]
        )
        try:
            decision = allow_not_in_to_not_exists(conn, "select", "x", "from", "y")
            self.assertTrue(decision.allowed)
        finally:
            conn.close()

    def test_mismatched_collation_is_rejected_and_diverges(self) -> None:
        conn = _load(
            [
                "CREATE TABLE l (x TEXT COLLATE BINARY NOT NULL);",
                "INSERT INTO l VALUES ('a');",
                "CREATE TABLE r (y TEXT COLLATE NOCASE NOT NULL);",
                "INSERT INTO r VALUES ('A');",
            ]
        )
        try:
            decision = allow_not_in_to_not_exists(conn, "l", "x", "r", "y")
            self.assertFalse(decision.allowed)
            self.assertIn("collation", decision.reason.lower())
            self.assertEqual(_rows(conn, NOT_IN), [("a",)])
            self.assertEqual(_rows(conn, NOT_EXISTS), [])
        finally:
            conn.close()

    def test_matching_nondefault_collation_is_allowed_and_matches(self) -> None:
        conn = _load(
            [
                "CREATE TABLE l (x TEXT COLLATE nocase NOT NULL);",
                "INSERT INTO l VALUES ('a'), ('b');",
                "CREATE TABLE r (y TEXT COLLATE NOCASE NOT NULL);",
                "INSERT INTO r VALUES ('A');",
            ]
        )
        try:
            decision = allow_not_in_to_not_exists(conn, "l", "x", "r", "y")
            self.assertTrue(decision.allowed)
            self.assertEqual(_rows(conn, NOT_IN), _rows(conn, NOT_EXISTS))
            self.assertEqual(_rows(conn, NOT_IN), [("b",)])
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
