# UID 41 verification summary — incremental push/pop level lifecycle

All checks were run on this machine (Ubuntu 24.04.5 LTS, gcc 13, CMake 4.5,
16 cores) against the fixed working tree at baseline 43dae91c plus the
changes described in `../README.md`.

## Core acceptance gate (both gates)

* Command: `bash verification/uid41_incremental_lifecycle/run.sh`
  (system `python3`, stdlib-only) → exit 0,
  `RESULT: PASS (all UID41 lifecycle gates satisfied)` — see
  `gate-final-stdlib.log`.
* Same gate with a z3 5.5.0 interpreter (`PYTHON=/tmp/uid41-work/z3venv/bin/python`,
  `python -I`) → exit 0; **all 22 model blocks across 6 fixtures were
  independently verified by z3 against the active level prefix**; every
  fixture is byte-identical across 5 same-seed runs and the explicit `-i`
  invocation matches the default file invocation — see `gate-final.log`.
* The gate was also run against the clean Release build
  (`../../build-release/bin/boolector`, 3 runs) → PASS (`gate-release-build.log`)
  and under ASan+UBSan+LSan (`../../build-asan/bin/boolector`, 2 runs) →
  PASS with no sanitizer report (`/tmp/uid41-asan-gate/gate-result.json`
  and the gate run output).

## Regression / compatibility

* `ctest -L testcases -j 8` (file-based SMT2/BTOR/BTOR2 cases):
  **933/933 passed** — `ctest-testcases-933.log`. The only initial 11
  failures were existing fixtures (`issue200.smt2 -i`, ten
  `nondestr_subst*.smt2 -i --nondestr-subst -SE cadical`) that intentionally
  end with open push scopes; their stdout was already identical and the
  sole added stderr line was the new unclosed-level advisory. The repo
  comparator `test/run-test-case.py` now normalizes that one advisory line;
  no status/model comparison changed.
* Full `ctest -j 8` in `../../build-test` (33 gtest binaries registered +
  933 file cases): **966/966 passed** — `ctest-all.log`.
* Every one of the 33 `build-test/bin/tests/test*` gtest binaries passes
  directly, including `testmodelgensmt2` 27/27 (contrib model checker via
  the `python` shim), `testmodelgen` 27/27, `testparseerror` 171/171 and
  `testinc` 18/18.
* The non-incremental fixture `fixtures/noninc_compat.smt2` produces
  stdout **and** stderr byte-identical to the pristine baseline binary
  built from a clean git worktree at 43dae91c
  (`/tmp/uid41-base/build/bin/boolector`); the gate asserts this
  automatically.
* A clean Release configure/build with the project flags produced zero
  compiler warnings for the changed translation units.

## Fuzz / determinism

* `fuzz-fixed-100.log`: 100 randomized nested push/pop scripts with
  level-local BV variables, nested scopes, occasional illegal pops and
  repeat runs — every checkpoint's block symbol set equals exactly the
  active declarations (popped symbols absent, no `BTOR_n@` mangling), all
  constrained values match, repeat output is identical:
  `ALL FUZZ CASES PASSED`.
* `fuzz-asan-25.log`: 25 of the same cases under
  `ASAN_OPTIONS=detect_leaks=1:halt_on_error=1` → all pass with no
  AddressSanitizer/LeakSanitizer reports.
* `fuzz-baseline-contrast.log`: the same fuzzer against the pristine
  baseline reproduces the task symptoms — fatal abort on illegal levels
  (`rc=1`, prefix-only conclusions) and `BTOR_<n>@<name>` mangled symbols
  with wrong active sets.
* Hand campaigns: each gate fixture run 20× with the same seed is
  byte-stable; even varying `--seed` (20 distinct seeds) yields one unique
  output hash for the deterministic constraint fixtures.

## Before/after evidence

* `baseline-lifecycle-main.log` — baseline output for the canonical
  outer/inner/deep/pop/re-assert script: mangled names (`BTOR_1@b`, …),
  post-pop blocks still listing popped `c`/`d` with stale values, final
  block containing released-scope nodes as `#b11111111`.
* `baseline-error-recovery.log` — baseline aborts with rc=1 at the illegal
  `(pop 2)` after emitting only the prefix blocks.
* The fixed output for the same script is the exact six-checkpoint table
  documented in `README.md` (verified by `gate.py`).

## Build trees

* `../../build` — Debug, CaDiCaL + Btor2Tools static deps from
  `/home/life666/feedback/uid43/deps/install`; this is the binary used by
  `run.sh` and the default gate.
* `../../build-test` — `TESTING=ON`, prebuilt GTest 1.12.1 reused from
  `uid43/build-test/deps`; used for the 966-case ctest run.
* `../../build-release`, `../../build-asan` — clean Release / ASan+UBSan
  validation trees.
