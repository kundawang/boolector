# UID 41 — Incremental push/pop level lifecycle acceptance gate

This directory is the executable acceptance check for the UID-41 bugfix:
**nested `push`/`pop` sessions in SMT-LIB2 files must keep a correct level
lifecycle**, and every `check-sat`/`get-model` checkpoint must report the
result and model of exactly the level active at that point.

Run it with:

```sh
bash verification/uid41_incremental_lifecycle/run.sh
```

`run.sh` performs an incremental `boolector-bin` build in `../../build` (or
`GATE_BUILD_DIR`) and runs `gate.py` with the interpreter from `PYTHON`
(default `python3 -I`, stdlib only). When that interpreter can `import z3`,
every model block is additionally checked independently against the active
level formula. The evidence logs in `evidence/` were produced on this
machine (Ubuntu 24.04, gcc 13, CMake 4.5, CaDiCaL + Btor2Tools static
deps from the sibling `uid43/deps/install`).

## The defect (pristine baseline 43dae91c)

A fixed script with outer/inner/deep `push`, matching `pop`s and a
post-pop re-assert exposed four coupled lifecycle defects:

1. **Only the prefix of the sequence survived a level error.** An illegal
   `(pop N)` (`N` larger than the open depth) called the fatal parse-error
   path: the whole file parse aborted, so all later `check-sat` results were
   missing. A script whose illegal level appeared early therefore returned
   only the first conclusion; the same class of abort also made repeated
   runs appear to yield different numbers of conclusions when combined with
   crash/error paths.
2. **Model blocks were global over every input node ever created.**
   `get-model` printed `btor->inputs` (all declared variables, including
   symbols introduced in since-popped scopes), so blocks after a `pop` still
   contained popped symbols with stale assignments (and garbage defaults
   for released nodes in the deepest rounds). The model did not correspond
   to the immediately preceding checkpoint.
3. **Source symbol names were mangled for declarations made after any
   push/pop.** The C-API uniqueness prefix `BTOR_<num_push_pop>@<name>`
   (e.g. `BTOR_1@b`) leaked into SMT-LIB2 `define-fun` output, so the level
   a symbol belonged to could not be read from the output and independent
   consumers could not locate the declared symbol.
4. **Unclosed levels at end of file were silently torn down**, with no
   report of how many scopes remained open.

Additionally, a `push`/`pop` script without `-i` and without
`(set-option :incremental true)` died inside `boolector_push` because
incremental mode was off.

## The fix

* `src/parser/btorsmt2.c`
  * `get-model` in a session that used push/pop now prints the model from
    the parser's **live scope symbol table**
    (`print_active_model_smt2`): `close_current_scope` has already removed
    popped declarations, so each block contains exactly the active symbols,
    in declaration order, with their original SMT-LIB names and the freshly
    computed assignments. Scope-free (non-incremental) files keep the
    historical `boolector_print_model(..., "smt2", ...)` path byte-for-byte.
  * Illegal `pop` levels are now **recoverable command errors**
    (`report_smt2_command_error`): the same `file:line:column` diagnostic
    is written to stderr, `parser->error` is not set, the level/solver state
    is unchanged, and the parse loop continues with the next command.
  * The first non-trivial `push` lazily enables `BTOR_OPT_INCREMENTAL`
    (only before the first SAT call), so plain `boolector script.smt2` on
    an incremental file works without `-i` or a set-option.
  * At end of input, `report_unclosed_scopes_smt2` reports
    `boolector: warning: N unclosed push scope(s) at end of '<file>'`.
* `src/btorprintmodel.{c,h}`: added
  `btor_print_model_smt2_for_symbols()`, which renders an explicit ordered
  `(node, source-name)` list through the existing BV/function SMT2 model
  formatters; the formatters gained a name override (the legacy global
  enumeration path is unchanged).
* `src/btormodel.c`: a declared function/array input with no model entry
    (unconstrained or reset between checks) now gets an empty model so the
    printer emits its zero default instead of silently dropping the symbol
    (same proven change as UID-43).
* `test/run-test-case.py`: the exact out+err regression comparator now ignores
    the new intentional unclosed-scope advisory line (the compared
    status/model payload and all other stderr are unchanged).

## Fixtures

| fixture | shape | gate checks |
| --- | --- | --- |
| `lifecycle_main.smt2` | outer/inner/deep push, three pops, post-pop re-assert; 6 checkpoints | exact statuses, exact symbol sets and values per block; z3 semantic check; 5× determinism; `-i` equivalence; byte-compat path |
| `level_error_recovery.smt2` | nested levels + illegal `(pop 2)` at depth 1 + corrected pop + re-assert; 4 checkpoints | recovered diagnostic, full sequence, unchanged depth after rejection, exact tables, z3 |
| `illegal_pop_at_root.smt2` | illegal `(pop 1)` at depth 0 then another round | diagnostic `(1) than created via push (0)`, continuation |
| `unclosed_levels.smt2` | two open scopes at EOF; 3 checkpoints | complete sequence + stderr count `2`; determinism |
| `array_levels.smt2` | arrays + nested scopes + unconstrained deepest array + scoped global-array update; 6 checkpoints | exact active symbol sets, scalar values, array model blocks via z3 |
| `noninc_compat.smt2` | ordinary single-round BV/Bool/array file, no push/pop | historical format; **stdout+stderr byte-identical to pristine baseline** |

`gate.py` repeats every fixture `--runs` times with a fixed seed and
requires byte-identical stdout and item-wise identical canonical blocks;
scope-aware simulation in the gate models the same reject rule for illegal
pops.

## Evidence

* `gate-final.log` — full gate with the z3 oracle interpreter (all 22 model
  blocks independently verified; 5 repeats; `-i` cross-check; baseline
  byte-compare): `RESULT: PASS`.
* `gate-final-stdlib.log` — same gate with system `python3 -I` (z3 skipped).
* `ctest-testcases-933.log` — `ctest -L testcases`: **933/933 passed**.
* `ctest-all.log` — full ctest (33 gtest binaries registered + 933 file
  cases).
* gtest runs: `testmodelgensmt2` 27/27, `testmodelgen` 27/27,
  `testparseerror` 171/171, `testinc` 18/18; all 33 `test*` binaries pass.
* `baseline-lifecycle-main.log`, `baseline-error-recovery.log` — pristine
  baseline failures captured before the fix.
* A 100-case randomized nested-lifecycle fuzzer (exact symbol-set/value
  invariants + repeat determinism) passes on the fixed binary and 25 cases
  pass under ASan/UBSan/LSan; the same fuzzer against the pristine baseline
  reproduces the abort/mangled-name failures.
