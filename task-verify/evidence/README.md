Evidence captured with the CaDiCaL-only Release build in build/ and the
z3 5.5.0 Python environment (/tmp/uid43-work/venv, not part of the repo):

- verify-baseline.log / verify-fixed.log: task-verify/verify_model_output.py
  against the pristine e01ab1e5 baseline binary
  (/tmp/uid43-work/btor-base/build/bin/boolector, separate worktree) and the
  fixed build/build/bin/boolector. Baseline misses `unused_array` in the
  single-round fixture and `orphan_a` in the second block of
  second_check_coverage.smt2; fixed passes all gates including z3 semantics.
- gtest-modelgensmt2.log / gtest-modelgen.log: the 27 SMT2 and 27 BTOR
  model-generation gtests (each model is additionally checked by the
  repository's contrib/btorcheckmodelsmt2.sh / btorcheckmodel.py).
- gtest-inc.log: incremental lifecycle tests (18).
- gtest-parseerror.log: parse-error compatibility tests (171).
- ctest-summary.txt: full `ctest -j16` result for build-test (966 tests).
