---
applyTo: "tests/acceptance/**"
---

# Acceptance PR review checklist (bdd-acceptor)

Acceptance PRs come from `accept/<issue>-<slug>` branches. Each new row has a derivation record in
`tests/acceptance/derivations/<issue>.yaml`. Check every item and report each one that fails:

1. Quote present: each row's `sources` entry has a precise locator (publication, section, page or
   table), a verbatim quote and a retrieval date.
2. Arithmetic adds up: recompute each row's `arithmetic` from the quoted rule and the `inputs`;
   the result equals `expected`.
3. Assumptions listed: any rule the quotes do not settle appears under `assumptions`.
4. Glue asserts frozen values: Then steps take the value from the step text (a `parsers.parse`
   placeholder) and compare engine output to it directly. No expected value is written in Python,
   no arithmetic is done on it, and no domain formula is re-implemented in the glue.
5. Codex agreement: `codex.quote_agree` and `codex.value_agree` are true, or `dispute.status` is
   `ruled` with the owner's comment URL.
6. Spec rows match the record: scenario names start with the row ID, and the Then-step values
   are the record's `expected` (plus any `probes`).
7. Synthetic data only: no real names, account numbers or household figures.
