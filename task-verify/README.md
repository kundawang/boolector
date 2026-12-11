# Model output determinism — acceptance verification

This directory contains a self-contained end-to-end check for the model-output
fix. It drives the built `boolector` CLI on SMT-LIB2 scripts that combine
bit-vectors, arrays and multi-level selects, and verifies the two acceptance
gates from the task brief:

1. **Functional correctness & compatibility** — every symbol declared before a
   `(get-model)` appears exactly once in the corresponding model block; there
   are no missing assignments, no duplicate `define-fun` names and no
   undeclared symbols. When `z3` is available the emitted model is checked
   independently against the constraints active at that round. The existing
   SAT/`unsat` status lines and the SMT-LIB2 model text format are unchanged.
2. **State lifecycle & determinism** — a script with two consecutive
   check/get-model rounds (including a newly declared, unconstrained array in
   the second round) yields a complete model for the second round; repeated
   runs with the same input and `--seed` produce item-by-item identical
   canonical entries and byte-identical output. Model state from a previous
   check is reset by the solver before each new check.

## Fixtures

- `fixtures/det_nested_array.smt2` — rich single-round formula with BV vars,
  Bool, arrays and nested `select` through an index array.
- `fixtures/unused_array.smt2` — a declared but never constrained array must
  still be emitted with a valid default value.
- `fixtures/second_check_coverage.smt2` — two incremental rounds; the second
  round declares `orphan_a`; the second model block must cover it.
- `fixtures/after_failed_check.smt2` — SAT round, then a contradictory check
  inside `push` that returns `unsat`, then `pop` and a fresh SAT round; the
  final model must be complete and must not inherit the popped contradiction.

`evidence/` contains the before/after harness logs and the native test/ctest
results from the verification run.

## Run

Build Boolector first (the script defaults to `build/bin/boolector`):

```sh
./configure.sh --only-cadical --path <dir-with-cadical-and-btor2tools>
make -C build -j$(nproc) boolector-bin
```

Then:

```sh
python3 task-verify/verify_model_output.py
```

For the independent semantic check, install z3 in the running interpreter
(`python3 -m pip install z3-solver`) or use a venv that has it; the harness
automatically uses it when importable and reports the semantic check used.

Useful options: `--btor /path/to/boolector`, `--runs 10`, `--seed 7`,
`--no-z3`, and pass fixture paths explicitly.

The harness exits non-zero on the first violated gate and prints the exact
symbol/block responsible.
