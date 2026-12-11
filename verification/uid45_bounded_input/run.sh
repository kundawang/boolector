#!/usr/bin/env bash
# One-command acceptance gate for UID 45:
# bounded (~4 KiB uncommitted) SMT-LIB2 input with fixed-point slice
# cancellation and cross-process checkpoint resume, parity with the whole
# run, error-fragment boundaries, and small-file / single-command
# compatibility.
#
# The platform's generated B-run script calls exactly:
#   bash verification/uid45_bounded_input/run.sh
# A warm build tree (build/) is expected from the delivery session; this
# script performs an incremental target build (no-op when up to date) and
# then runs the stdlib-only Python gate.
#
# Overrides:
#   BOOLECTOR_BIN   path to the boolector binary
#   GATE_BUILD_DIR  CMake build directory (default: <repo>/build)
#   GATE_CMAKE      cmake executable (default: cmake on PATH)
#   GATE_BUILD_JOBS parallel build jobs (default: nproc, capped at 8)
#   GATE_WORKDIR    gate scratch directory (default: /tmp/uid45-slice-gate)
#   GATE_SKIP_SCALE=1 skip the larger buffer-scale probe
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
BUILD_DIR="${GATE_BUILD_DIR:-${REPO_ROOT}/build}"
CMAKE_BIN="${GATE_CMAKE:-cmake}"
JOBS="${GATE_BUILD_JOBS:-$(nproc 2>/dev/null || echo 4)}"
if (( JOBS > 8 )); then JOBS=8; fi

export BOOLECTOR_BIN="${BOOLECTOR_BIN:-${BUILD_DIR}/bin/boolector}"
export GATE_WORKDIR="${GATE_WORKDIR:-/tmp/uid45-slice-gate}"

if [[ ! -x "${BOOLECTOR_BIN}" ]]; then
  if [[ -f "${BUILD_DIR}/CMakeCache.txt" ]]; then
    "${CMAKE_BIN}" --build "${BUILD_DIR}" --target boolector-bin -j"${JOBS}"
  else
    echo "run.sh: ${BOOLECTOR_BIN} missing and ${BUILD_DIR} is not configured" >&2
    echo "run.sh: configure once, e.g.:" >&2
    echo "  cmake -S '${REPO_ROOT}' -B '${BUILD_DIR}' -G Ninja \\" >&2
    echo "    -DCMAKE_POLICY_VERSION_MINIMUM=3.5 -DCMAKE_BUILD_TYPE=Release \\" >&2
    echo "    -DTESTING=OFF -DPYTHON=OFF -DUSE_LINGELING=OFF -DUSE_CADICAL=ON \\" >&2
    echo "    -DBtor2Tools_INCLUDE_DIR='${REPO_ROOT}/deps/install/include' \\" >&2
    echo "    -DBtor2Tools_LIBRARIES='${REPO_ROOT}/deps/install/lib/libbtor2parser.a' \\" >&2
    echo "    -DCaDiCaL_LIBRARIES='${REPO_ROOT}/deps/install/lib/libcadical.a'" >&2
    exit 3
  fi
fi

# Keep the binary current with the delivered sources (incremental, seconds).
if [[ -f "${BUILD_DIR}/CMakeCache.txt" ]]; then
  "${CMAKE_BIN}" --build "${BUILD_DIR}" --target boolector-bin -j"${JOBS}" >/tmp/uid45-gate-build.log 2>&1 || {
    echo "run.sh: incremental build failed; tail of /tmp/uid45-gate-build.log:" >&2
    tail -40 /tmp/uid45-gate-build.log >&2
    exit 4
  }
fi

echo "run.sh: using ${BOOLECTOR_BIN}"
exec python3 -I "${SCRIPT_DIR}/gate.py" "$@"
