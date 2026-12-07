# SQL Rewrite Soundness Scorecard

<p>
  <a href="https://github.com/zuhalsicim/sql-rewrite-scorecard/actions/workflows/ci.yml"><img src="https://github.com/zuhalsicim/sql-rewrite-scorecard/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="lean-toolchain"><img src="https://img.shields.io/badge/Lean-4.36.0-1B6B73.svg" alt="Lean 4.36.0"></a>
  <a href="SqlScorecard/AxiomsCheck.lean"><img src="https://img.shields.io/badge/sorry-0-1B6B73.svg" alt="0 sorry"></a>
  <a href="https://zuhalsicimkaradavut.com/sql-null/"><img src="https://img.shields.io/badge/Author-zuhalsicimkaradavut.com-2C3E50.svg" alt="zuhalsicimkaradavut.com"></a>
</p>

A standalone, machine-checked Lean 4.36.0 verification suite auditing 10 common SQL query rewrites under Kleene strong three-valued logic, nullable columns, and outer joins.

Query optimizers, engineers, and Text-to-SQL models routinely rewrite SQL predicates and joins using intuitions from classical two-valued logic. Under SQL three-valued logic (`TRUE`, `FALSE`, `UNKNOWN`), several familiar rewrites silently change query results unless specific schema constraints hold. Other rewrites remain universally sound even when `NULL` values appear.

Every soundness proof and counterexample in this repository is checked constructively by the Lean 4 kernel with zero external dependencies, zero `sorry`, zero custom `axiom` declarations, and zero `Classical.choice`.

## What Is Formalized

- [SqlScorecard/ThreeValued.lean](SqlScorecard/ThreeValued.lean): Kleene strong three-valued logic (`SQLBool` with `kNot`, `kAnd`, `kOr`), `WHERE` clause filtering (`whereAccepts`), nullable `Option Int` comparisons (`sqlEq`, `sqlNeq`, `sqlLt`, `sqlLe`, `sqlGt`, `sqlGe`, `sqlBetween`), set predicates (`sqlIn`, `sqlNotIn`, `sqlNotExists`), aggregates (`sqlCountStar`, `sqlCountCol`), nullable arithmetic (`sqlAdd`, `sqlCoalesce`), and `LEFT OUTER JOIN` (`sqlLeftJoin`).
- [SqlScorecard/Rules.lean](SqlScorecard/Rules.lean): Machine-checked theorems for all 10 rewrite rules, pairing concrete counterexamples for unsound rewrites with exact schema or totality gates that restore universal equivalence.
- [SqlScorecard/AxiomsCheck.lean](SqlScorecard/AxiomsCheck.lean): Constructive axiom audit printing `#print axioms` for every scorecard theorem.
- [SCORECARD.md](SCORECARD.md): Full 10-rule summary table with verdicts, concrete counterexamples, required schema gates, and Lean theorem names.

## Scorecard Summary

- **2 rules are universally sound in full three-valued logic:** Rule 3 (`x <> c` to `NOT (x = c)`) and Rule 8 (`x BETWEEN a AND b` to `NOT (x < a OR x > b)`).
- **1 rule is sound only in positive `WHERE` position:** Rule 6 (`WHERE x IN (a, NULL)` to `WHERE x = a`), because `WHERE` drops both `FALSE` and `UNKNOWN`. Outside `WHERE` (for example under `NOT`), the three-valued results diverge, which causes Rule 7 to fail.
- **7 rules are unsound without a schema or join-coverage gate:** Rules 1, 2, 4, 5, 7, 9, and 10 each have a machine-checked counterexample and a corresponding conditional soundness theorem stating the exact constraint required for equivalence.

## Build and Verify

Requires Lean 4.36.0 (`leanprover/lean4:v4.36.0`). Because the project uses only Lean core with no external packages, a full build finishes in a few seconds.

```sh
lake build
lake env lean SqlScorecard/AxiomsCheck.lean
```

The axiom audit confirms that every theorem depends at most on constructive core Lean axioms (`propext`, and `Quot.sound` in `rule05_sound_when_total`), with zero `sorryAx` and zero `Classical.choice`.

## Author

Zuhal Sicim Karadavut ([zuhalsicimkaradavut.com](https://zuhalsicimkaradavut.com), ORCID [0009-0008-0228-3282](https://orcid.org/0009-0008-0228-3282))

## License

MIT License. Copyright (c) 2026 Zuhal Karadavut.
