#!/usr/bin/env bash
# One-command acceptance gate for UID 41: nested push/pop level lifecycle of
# the Boolector SMT2 incremental session.
#
# The platform's replay calls exactly:
#   bash verification/uid41_incremental_lifecycle/run.sh
#
# A warm build tree (build/) is expected from the delivery session; this
# script performs an incremental target build (no-op when up to date) and
# then runs the stdlib-only Python gate. z3 is used automatically when the
# interpreter running gate.py can import it (pass PYTHON=/path/to/python
# with z3 installed for the independent semantic oracle).
#
# Overrides:
#   BOOLECTOR_BIN   path to the fixed boolector binary
#   BASELINE_BIN    pristine baseline binary for the byte-compat check
#   GATE_BUILD_DIR  CMake build directory (default: <repo>/build)
#   GATE_CMAKE      cmake executable (default: cmake on PATH)
#   GATE_JOBS       parallel build jobs (default: nproc, capped at 8)
#   GATE_WORKDIR    gate scratch directory (default: /tmp/uid41-lifecycle-gate)
#   PYTHON          python interpreter for gate.py (default: python3)
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
BUILD_DIR="${GATE_BUILD_DIR:-${REPO_ROOT}/build}"
CMAKE_BIN="${GATE_CMAKE:-cmake}"
JOBS="${GATE_JOBS:-$(nproc 2>/dev/null || echo 4)}"
if (( JOBS > 8 )); then JOBS=8; fi

export BOOLECTOR_BIN="${BOOLECTOR_BIN:-${BUILD_DIR}/bin/boolector}"
export BASELINE_BIN="${BASELINE_BIN:-/tmp/uid41-base/build/bin/boolector}"
export GATE_WORKDIR="${GATE_WORKDIR:-/tmp/uid41-lifecycle-gate}"
PYTHON_BIN="${PYTHON:-python3}"

if [[ ! -x "${BOOLECTOR_BIN}" ]]; then
  if [[ -f "${BUILD_DIR}/CMakeCache.txt" ]]; then
    "${CMAKE_BIN}" --build "${BUILD_DIR}" --target boolector-bin -j"${JOBS}"
  else
    echo "run.sh: ${BOOLECTOR_BIN} missing and ${BUILD_DIR} is not configured" >&2
    echo "run.sh: configure once, e.g.:" >&2
    echo "  cmake -S '${REPO_ROOT}' -B '${BUILD_DIR}' -DCMAKE_POLICY_VERSION_MINIMUM=3.5 \\" >&2
    echo "    -DCMAKE_BUILD_TYPE=Debug -DTESTING=OFF -DPYTHON=OFF -DONLY_CADICAL=ON \\" >&2
    echo "    -DBtor2Tools_INCLUDE_DIR=<deps>/include \\" >&2
    echo "    -DBtor2Tools_LIBRARIES=<deps>/lib/libbtor2parser.a \\" >&2
    echo "    -DCaDiCaL_INCLUDE_DIR=<deps>/include \\" >&2
    echo "    -DCaDiCaL_LIBRARIES=<deps>/lib/libcadical.a" >&2
    exit 3
  fi
fi

# Keep the binary current with the delivered sources (incremental, seconds).
if [[ -f "${BUILD_DIR}/CMakeCache.txt" ]]; then
  "${CMAKE_BIN}" --build "${BUILD_DIR}" --target boolector-bin -j"${JOBS}" >/tmp/uid41-gate-build.log 2>&1 || {
    echo "run.sh: incremental build failed; tail of /tmp/uid41-gate-build.log:" >&2
    tail -40 /tmp/uid41-gate-build.log >&2
    exit 4
  }
fi

echo "run.sh: using ${BOOLECTOR_BIN} (python: ${PYTHON_BIN})"
exec "${PYTHON_BIN}" -I "${SCRIPT_DIR}/gate.py" "$@"
