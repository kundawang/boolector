#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""UID45 acceptance gate: bounded input + fixed-point slice cancel/resume.

This driver is the executable form of the two core acceptance gates in the
task statement.  It drives the real `boolector` single-command entry point
and the opt-in `--slice-session` protocol implemented in src/btorslice.c.

Gate 1 (functional correctness / compatibility):
  * A fixed ~10 KiB deterministic SMT-LIB2 file of repeated bit-vector
    assertions is solved once by the ordinary entry (`boolector -m`).
  * The same formula is processed through fixed slice points, canceled at
    each point from a separate process, and resumed from a disk checkpoint in
    a fresh process; the final SAT line and model are compared byte-for-byte
    with the whole-file run (plus an independent semantic model check).
  * Every fixed point is resolved twice (Python byte bookkeeping and the C
    scanner) and repeated scans agree, so cancel positions are reproducible.
  * A truncated syntax error reports the exact unconfirmed fragment boundary
    and leaves the checkpoint at the last clean boundary; the next problem
    (plain single-command entry on a small legal file and a fresh slice
    session) starts from a clean boundary.
  * `boolector --version` and the ordinary CLI on small legal inputs keep
    working.

Gate 2 (bounded run quality):
  * The instrumented uncommitted read window never exceeds 4096 bytes on the
    fixed high-density input (and on a ~200 KiB scale probe), while every
    assertion is retained (journal is a verbatim prefix of the fixture).
  * Each resume process starts exactly at the previous checkpoint boundary;
    segment spans are contiguous and disjoint, so confirmed assertions are
    not re-read/replayed from the original input.

Exit code 0 only when every check passes.  Writes a JSON summary to
$GATE_WORKDIR/gate-result.json.  Environment overrides:
  BOOLECTOR_BIN   path to the boolector binary
  GATE_WORKDIR    scratch/session directory (default /tmp/uid45-slice-gate)
  GATE_SKIP_SCALE=1  skip the larger memory-scale probe
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_BIN = REPO_ROOT / "build" / "bin" / "boolector"

# Fixed workload and fixed slice points (assertion ordinals, 1-based).
N_ASSERTS = 150          # -> 10380 bytes for the canonical layout
FIXED_POINTS = [30, 60, 90, 120]
BAD_CUT_AFTER_ASSERT = 72   # truncation damages the next assertion (73)
BUFFER_CAP = 4096
CANCEL_RC = 75  # BTOR_SLICE_CANCELED_EXIT in src/btorslice.h
SCALE_N = 3000

MODEL_RE = re.compile(
    r"\(define-fun\s+(\S+)\s+\(\)\s+\(_\s+BitVec\s+(\d+)\)\s+"
    r"(#b[01]+|#x[0-9a-fA-F]+)\)"
)


class GateFailure(Exception):
    pass


def fail(msg):
    print(f"[FAIL] {msg}", file=sys.stderr)
    raise GateFailure(msg)


def pass_line(msg):
    print(f"[PASS] {msg}")


class Proc:
    def __init__(self, rc, out, err, argv):
        self.rc = rc
        self.out = out
        self.err = err
        self.argv = argv


def run_bin(binpath, args, timeout=120, expect_rc=None):
    argv = [str(binpath)] + [str(a) for a in args]
    try:
        p = subprocess.run(
            argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        fail(f"command timed out after {timeout}s: {' '.join(argv)}")
    proc = Proc(p.returncode, p.stdout, p.stderr, argv)
    if expect_rc is not None and p.returncode not in expect_rc:
        fail(
            f"command {' '.join(argv)} returned {p.returncode}, "
            f"expected {expect_rc}\nstdout:\n{p.stdout[:2000]}\nstderr:\n"
            f"{p.stderr[:2000]}"
        )
    return proc


def run_json(binpath, args, expect_rc=(0,)):
    proc = run_bin(binpath, args, expect_rc=expect_rc)
    try:
        return json.loads(proc.out), proc
    except json.JSONDecodeError as exc:
        fail(
            f"expected JSON from {' '.join(proc.argv)} but got "
            f"{exc}\nstdout:\n{proc.out[:2000]}\nstderr:\n{proc.err[:2000]}"
        )


def parse_model(text):
    model = []
    for m in MODEL_RE.finditer(text):
        name, width, lit = m.group(1), int(m.group(2)), m.group(3)
        value = int(lit[2:], 2) if lit.startswith("#b") else int(lit[2:], 16)
        model.append((name, width, value))
    return model


def build_fixture(path: Path, n: int):
    """Deterministic dense BV fixture.

    Layout (one command per line):
      line 0:                 (set-logic QF_BV)
      block k (1..n):         declare bv{k:04d} ; assert (= bv{k:04d} #x{k:08x})
      final line:             (check-sat)
    Each asserted variable is pinned to the constant equal to its index, so
    the SAT model is fully determined and independently checkable.
    Returns (bytes, assert_end_offset_by_k).
    """
    lines = ["(set-logic QF_BV)"]
    for i in range(1, n + 1):
        lines.append(f"(declare-fun bv{i:04d} () (_ BitVec 32))")
        lines.append(f"(assert (= bv{i:04d} #x{i:08x}))")
    lines.append("(check-sat)")
    data = ("\n".join(lines) + "\n").encode("utf-8")

    assert_end = {}
    off = 0
    for idx, line in enumerate(lines):
        lb = line.encode("utf-8")
        if idx >= 2 and idx % 2 == 0:  # assert line for k = idx // 2
            k = idx // 2
            assert_end[k] = off + len(lb)  # offset right after the closing ')'
        off += len(lb) + 1               # account for the '\n'
    path.write_bytes(data)
    return data, assert_end


def load_state(session: Path):
    state = {}
    for line in (session / "checkpoint.state").read_text().splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            state[k] = v
    return state


def check_model_expected(model, n, label):
    if len(model) != n:
        fail(f"{label}: model has {len(model)} variables, expected {n}")
    by_name = {name: (width, value) for name, width, value in model}
    for k in range(1, n + 1):
        name = f"bv{k:04d}"
        if name not in by_name:
            fail(f"{label}: model missing {name}")
        width, value = by_name[name]
        if width != 32 or value != k:
            fail(f"{label}: {name} model is {width}bits=0x{value:x}, "
                 f"expected 32bits=0x{k:x}")
    pass_line(f"{label}: all {n} pinned BV model values verified")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--bin", default=os.environ.get("BOOLECTOR_BIN", ""))
    parser.add_argument("--workdir",
                        default=os.environ.get("GATE_WORKDIR",
                                              "/tmp/uid45-slice-gate"))
    parser.add_argument("--skip-scale",
                        default=os.environ.get("GATE_SKIP_SCALE", "") == "1",
                        action="store_true")
    args = parser.parse_args()

    binpath = Path(args.bin) if args.bin else DEFAULT_BIN
    if not binpath.is_file() or not os.access(binpath, os.X_OK):
        fail(f"boolector binary not executable at {binpath}; run "
             f"verification/uid45_bounded_input/run.sh first (it builds)")

    work = Path(args.workdir)
    if work.exists():
        shutil.rmtree(work)
    (work / "sessions").mkdir(parents=True)
    print(f"== UID45 bounded slice gate ==")
    print(f"binary : {binpath}")
    print(f"workdir: {work}")

    version = run_bin(binpath, ["--version"], expect_rc=(0,))
    mver = re.search(r"\d+\.\d+(?:\.\d+)?", version.out)
    if not mver:
        fail(f"--version output unrecognized: {version.out!r}")
    pass_line(f"single-command entry --version reports {mver.group(0)}")

    summary = {"binary": str(binpath), "workdir": str(work), "checks": []}

    def record(name, ok, detail=""):
        summary["checks"].append({"name": name, "ok": bool(ok), "detail": detail})
        if not ok:
            fail(f"{name}: {detail}")

    # ------------------------------------------------------------------ G1
    fixture = work / "gate-high-density.smt2"
    data, assert_end = build_fixture(fixture, N_ASSERTS)
    if not (9000 <= len(data) <= 11000):
        fail(f"fixed workload size {len(data)} outside ~10KiB window")
    pass_line(f"fixed high-density fixture: {fixture.name} "
              f"{len(data)} bytes, {N_ASSERTS} repeated BV assertion blocks")
    record("fixed-workload-size", True, f"{len(data)} bytes")

    base = run_bin(binpath, ["-m", str(fixture)], expect_rc=(0, 10))
    if not base.out.startswith("sat\n"):
        fail(f"baseline whole-file run did not return sat:\n{base.out[:500]}\n"
             f"{base.err[:500]}")
    base_model = parse_model(base.out)
    check_model_expected(base_model, N_ASSERTS, "baseline whole-file model")
    base_payload = base.out
    record("baseline-sat-and-model", True,
           f"rc={base.rc}, model_vars={len(base_model)}")

    # Plain entry without -m on the dense file must still print sat and keep
    # the historical Boolector SAT exit code (exit-codes default on -> 10).
    plain = run_bin(binpath, [str(fixture)], expect_rc=(0, 10))
    if not plain.out.startswith("sat\n"):
        fail("plain `boolector FILE` compatibility run did not print sat")
    if plain.rc != 10:
        fail(f"plain entry SAT exit code regressed to {plain.rc} (want 10)")
    pass_line("plain single-command entry keeps historical SAT exit code 10")

    # ------------------------------------------------------------------ G2
    scan_args = ["--slice-session", "scan", "--input", str(fixture),
                 "--buffer", str(BUFFER_CAP),
                 "--points", ",".join(str(k) for k in FIXED_POINTS)]
    scan1, scan_proc = run_json(binpath, scan_args)
    scan2, _ = run_json(binpath, scan_args)
    for key in ("ok",):
        if not scan1.get(key):
            fail(f"scan failed: {scan1}")
    if scan1["points"] != scan2["points"]:
        fail("slice points not reproducible across repeated scans")
    pass_line("fixed slice points identical across repeated scans")

    if scan1["uncommitted_buffer_max"] > BUFFER_CAP:
        fail(f"uncommitted buffer high-water {scan1['uncommitted_buffer_max']} "
             f"> {BUFFER_CAP}")
    if scan1["fragment_max"] > BUFFER_CAP:
        fail(f"largest command fragment {scan1['fragment_max']} > {BUFFER_CAP}")
    pass_line(f"bounded reader high-water "
              f"{scan1['uncommitted_buffer_max']} <= {BUFFER_CAP} bytes "
              f"(largest fragment {scan1['fragment_max']} bytes)")
    record("buffer-cap-fixed-input",
           scan1["uncommitted_buffer_max"] <= BUFFER_CAP,
           f"high_water={scan1['uncommitted_buffer_max']}")

    for p in scan1["points"]:
        k = p["assert"]
        if p["end_offset"] != assert_end[k]:
            fail(f"point assert#{k}: C scanner end {p['end_offset']} != "
                 f"Python bookkeeping {assert_end[k]}")
        if p["ordinal"] != 2 * k + 1 or p["line"] != 2 * k + 1:
            fail(f"point assert#{k}: unexpected ordinal/line {p}")
        if k not in FIXED_POINTS:
            fail("scan returned an unrequested point")
    pass_line("every fixed point matches independent byte/line bookkeeping "
              "(reproducible cancellation coordinates)")
    record("fixed-point-coordinates", True,
           json.dumps(scan1["points"], sort_keys=True))

    if not args.skip_scale:
        big = work / "gate-scale.smt2"
        t0 = time.time()
        big_data, big_end = build_fixture(big, SCALE_N)
        dscan, _ = run_json(binpath, ["--slice-session", "scan",
                                      "--input", str(big),
                                      "--buffer", str(BUFFER_CAP)])
        dt = time.time() - t0
        if dscan["uncommitted_buffer_max"] > BUFFER_CAP:
            fail(f"scale probe buffer {dscan['uncommitted_buffer_max']} > 4096")
        if dscan["asserts"] != SCALE_N or dscan["commands"] != 1 + 2 * SCALE_N + 1:
            fail(f"scale probe command counts wrong: {dscan['commands']}/"
                 f"{dscan['asserts']}")
        pass_line(f"scale probe {len(big_data)} bytes / {SCALE_N} asserts: "
                  f"buffer high-water stays {dscan['uncommitted_buffer_max']} "
                  f"({dt:.2f}s) - buffering is independent of file size")
        record("buffer-scale-independence", True,
               f"bytes={len(big_data)} high_water="
               f"{dscan['uncommitted_buffer_max']}")

    # ----------------------------------------- G3: chained cancel/resume ---
    sess = work / "sessions" / "chain"
    init, _init_proc = run_json(binpath, ["--slice-session", "init",
                              "--input", str(fixture), "--dir", str(sess),
                              "--buffer", str(BUFFER_CAP)], expect_rc=(0,))
    if not init.get("ok") or init["buffer_limit"] != BUFFER_CAP:
        fail(f"init envelope wrong: {init}")
    pass_line(f"session initialized at {sess} (checkpoint + journal on disk)")

    prev_end = 0
    seen_pids = []
    for k in FIXED_POINTS:
        proc = run_bin(
            binpath,
            ["--slice-session", "advance", "--dir", str(sess),
             "--stop-assert", str(k), "--cancel"],
            expect_rc=(CANCEL_RC,),
        )
        try:
            env = json.loads(proc.out)
        except json.JSONDecodeError:
            fail(f"cancel step assert#{k} emitted no JSON: {proc.out!r} "
                 f"{proc.err!r}")
        seen_pids.append("new-process")  # each run_bin is a fresh subprocess
        if not env.get("ok") or not env.get("canceled"):
            fail(f"cancel at assert#{k} envelope wrong: {env}")
        if env["asserts"] != k or env["end_offset"] != assert_end[k]:
            fail(f"cancel at assert#{k} boundary mismatch: {env}")
        if env["start_offset"] != prev_end:
            fail(f"resume at assert#{k} started at {env['start_offset']}, "
                 f"previous boundary was {prev_end} (replay/overlap)")
        if env["segment_bytes"] != env["end_offset"] - env["start_offset"]:
            fail(f"segment byte accounting wrong at assert#{k}: {env}")
        if env["uncommitted_buffer_max"] > BUFFER_CAP:
            fail(f"cancel step assert#{k} buffer exceeded 4KiB: {env}")
        if env["fragment_max"] > BUFFER_CAP:
            fail(f"cancel step assert#{k} fragment exceeded 4KiB: {env}")
        prev_end = env["end_offset"]
        pass_line(f"cancel at fixed point assert#{k}: boundary bytes "
                  f"[{env['start_offset']},{env['end_offset']}) via fresh "
                  f"process rc=75; uncommitted max "
                  f"{env['uncommitted_buffer_max']}")

    state = load_state(sess)
    if state.get("offset") != str(prev_end) or state.get("asserts") != str(FIXED_POINTS[-1]):
        fail(f"checkpoint state after chain wrong: {state}")
    if state.get("status") != "canceled":
        fail(f"checkpoint status should be canceled, got {state.get('status')}")

    journal_lines = (sess / "committed.smt2").read_text().splitlines()
    expected_journal_len = 1 + 2 * FIXED_POINTS[-1]  # set-logic + blocks up to P
    if len(journal_lines) != expected_journal_len:
        fail(f"journal has {len(journal_lines)} lines, expected "
             f"{expected_journal_len} (assertions dropped?)")
    fixture_lines = data.decode().splitlines()
    for i, jline in enumerate(journal_lines):
        if jline != fixture_lines[i]:
            fail(f"journal line {i + 1} is not verbatim fixture command: "
                 f"{jline!r} vs {fixture_lines[i]!r}")
    pass_line(f"journal retains all {len(journal_lines)} committed commands "
              f"verbatim as a prefix of the fixed input (nothing dropped)")
    record("no-assertion-drop", True, f"journal_lines={len(journal_lines)}")
    record("contiguous-no-replay-segments", True,
           f"boundaries={[assert_end[k] for k in FIXED_POINTS]}")

    fin = run_bin(binpath, ["--slice-session", "finalize", "--dir", str(sess)],
                  expect_rc=(0,))
    if not fin.out.startswith("sat\n"):
        fail(f"chained finalize did not return sat:\n{fin.out[:800]}\n"
             f"{fin.err[:800]}")
    final_json = json.loads((sess / "final.json").read_text())
    if not final_json.get("ok") or final_json.get("result") != "sat":
        fail(f"final.json wrong: {final_json}")
    if fin.out != base_payload:
        # Strong gate: byte-for-byte parity of the solver conclusion + model.
        slice_model = parse_model(fin.out)
        if parse_model(base_payload) == slice_model:
            fail("sliced and whole outputs differ textually but models match; "
                 "normalization drift:\n"
                 f"--- base ---\n{base_payload[:1200]}\n--- slice ---\n"
                 f"{fin.out[:1200]}")
        fail("sliced final output does not match whole-file run:\n"
             f"--- base ---\n{base_payload[:1500]}\n--- slice ---\n"
             f"{fin.out[:1500]}\nstderr: {fin.err[:800]}")
    pass_line("chained slice/cancel/resume final stdout is byte-identical "
              "to the non-sliced run (SAT conclusion + full model)")
    check_model_expected(parse_model(fin.out), N_ASSERTS,
                         "chained sliced final model")
    record("chained-parity", True, "byte-identical stdout")

    # ----------------------------- G4: every fixed point independently ---
    for k in FIXED_POINTS:
        s = work / "sessions" / f"point-{k}"
        run_json(binpath, ["--slice-session", "init", "--input", str(fixture),
                           "--dir", str(s)], expect_rc=(0,))
        cproc = run_bin(binpath,
                        ["--slice-session", "advance", "--dir", str(s),
                         "--stop-assert", str(k), "--cancel"],
                        expect_rc=(75,))
        cen = json.loads(cproc.out)
        if cen["end_offset"] != assert_end[k]:
            fail(f"standalone point {k} boundary mismatch: {cen}")
        fproc = run_bin(binpath, ["--slice-session", "finalize", "--dir", str(s)],
                        expect_rc=(0,))
        if fproc.out != base_payload:
            fail(f"independent cancel@assert#{k} + resume finalize output "
                 f"differs from baseline")
        pass_line(f"independent cancel@fixed-point assert#{k} in a fresh "
                  f"session then cross-process resume -> identical SAT/model")
    record("all-fixed-points-recoverable", True,
           ",".join(str(k) for k in FIXED_POINTS))

    # ----------------------------- G5: syntax failure boundary -----------
    bad = work / "bad-truncated.smt2"
    prefix_end = assert_end[BAD_CUT_AFTER_ASSERT] + 1  # include line newline
    partial = f"(assert (= bv{BAD_CUT_AFTER_ASSERT + 1:04d} " \
              f"#x{BAD_CUT_AFTER_ASSERT + 1:08x}".encode()
    bad_data = data[:prefix_end] + partial
    bad.write_bytes(bad_data)
    frag_start = prefix_end
    frag_end = len(bad_data)
    bad_sha_before = hashlib_sha256(bad)

    sbad = work / "sessions" / "bad"
    run_json(binpath, ["--slice-session", "init", "--input", str(bad),
                        "--dir", str(sbad)], expect_rc=(0,))
    p72 = run_bin(binpath,
                  ["--slice-session", "advance", "--dir", str(sbad),
                   "--stop-assert", str(BAD_CUT_AFTER_ASSERT), "--cancel"],
                  expect_rc=(75,))
    p72j = json.loads(p72.out)
    if p72j["end_offset"] != assert_end[BAD_CUT_AFTER_ASSERT]:
        fail(f"bad-session clean prefix boundary wrong: {p72j}")

    fail_proc = run_bin(binpath,
                         ["--slice-session", "advance", "--dir", str(sbad),
                          "--stop-assert", "999"],
                         expect_rc=(1,))
    try:
        err_env = json.loads(fail_proc.out)
    except json.JSONDecodeError:
        fail(f"syntax failure did not emit boundary JSON: {fail_proc.out!r} "
             f"{fail_proc.err!r}")
    if err_env.get("ok") is not False or "unconfirmed_fragment" not in err_env:
        fail(f"syntax failure envelope missing boundary: {err_env}")
    uf = err_env["unconfirmed_fragment"]
    if uf["start_offset"] != frag_start or uf["end_offset"] != frag_end \
            or uf["bytes"] != frag_end - frag_start:
        fail(f"unconfirmed fragment boundary wrong: {uf} vs expected "
             f"[{frag_start},{frag_end})")
    expected_line = 2 * BAD_CUT_AFTER_ASSERT + 2  # partial is next source line
    if uf["start_line"] != expected_line:
        fail(f"unconfirmed fragment line {uf['start_line']} != "
             f"{expected_line}")
    pass_line(f"syntax failure summary names unconfirmed fragment "
              f"[{frag_start},{frag_end}) line {expected_line} "
              f"({uf['bytes']} bytes)")
    record("error-boundary-report", True, json.dumps(uf))

    bstate = load_state(sbad)
    if bstate.get("offset") != str(assert_end[BAD_CUT_AFTER_ASSERT]) \
            or bstate.get("asserts") != str(BAD_CUT_AFTER_ASSERT):
        fail(f"checkpoint advanced past the damaged fragment: {bstate}")
    bjournal = (sbad / "committed.smt2").read_text().splitlines()
    if len(bjournal) != 1 + 2 * BAD_CUT_AFTER_ASSERT:
        fail(f"bad session journal length {len(bjournal)} unexpected")
    if hashlib_sha256(bad) != bad_sha_before:
        fail("input fixture was modified by the solver pipeline")
    pass_line("after syntax failure the checkpoint and journal stay at the "
              "last clean boundary; input file untouched")
    record("error-keeps-clean-boundary", True)

    # Next problem after the error: plain single-command entry on a small,
    # legal file (also the compatibility fixture).
    small = work / "small-legal.smt2"
    small.write_text(
        "(set-logic QF_BV)\n"
        "(declare-fun a () (_ BitVec 4))\n"
        "(assert (= a #b1010))\n"
        "(check-sat)\n",
        encoding="utf-8",
    )
    srun = run_bin(binpath, ["-m", str(small)], expect_rc=(0, 10))
    smodel = parse_model(srun.out)
    if srun.out[0:3] != "sat" or smodel != [("a", 4, 10)]:
        fail(f"small-file compatibility run wrong:\n{srun.out}")
    pass_line("next problem after error via plain `boolector -m small.smt2` "
              "starts from a clean boundary and yields sat a=#b1010")
    record("small-file-compat", True)

    # A fresh slice session on the good fixture after the failed session must
    # be fully independent (directory isolation + disk checkpoint only).
    safter = work / "sessions" / "after-error"
    run_json(binpath, ["--slice-session", "init", "--input", str(fixture),
                        "--dir", str(safter)], expect_rc=(0,))
    run_bin(binpath, ["--slice-session", "advance", "--dir", str(safter),
                      "--stop-assert", "30", "--cancel"], expect_rc=(75,))
    af = run_bin(binpath, ["--slice-session", "finalize", "--dir", str(safter)],
                 expect_rc=(0,))
    if af.out != base_payload:
        fail("fresh post-error slice session did not reproduce baseline")
    pass_line("fresh slice session after the error reproduces the baseline "
              "(no cross-problem state leakage)")
    record("post-error-clean-restart", True)

    # ------------------------------------------------- G6 repo smoke -----
    # Curated cases from the repository's own regression corpus
    # (test/log, driven by test/run-test-case.py in CI).  These exercise the
    # unchanged single-command entry point on real SMT-LIB2 inputs, including
    # a parse/type-error case with the historical exit code and message.
    repo_smoke = [
        ("test/log/smttrue.smt2", "sat", (0, 10), None),
        ("test/log/smtrepeat.smt2", "sat", (0, 10), None),
        ("test/log/smtaxiombvxor64.smt2", "unsat", (0, 20), None),
        ("test/log/smtaxiombvule1.smt2", "unsat", (0, 20), None),
        ("test/log/smt2perr078.smt2", "parse-error", (1,),
         "first argument of '=' is bit-vector of width 2"),
    ]
    checked_repo_cases = 0
    for rel, kind, rc_allowed, err_needle in repo_smoke:
        case = REPO_ROOT / rel
        if not case.is_file():
            fail(f"repository regression case missing: {rel}")
        p = run_bin(binpath, [str(case)], timeout=30, expect_rc=rc_allowed)
        if kind == "parse-error":
            if err_needle not in p.err:
                fail(f"{rel}: expected stderr containing {err_needle!r}, "
                     f"got {p.err[:400]!r}")
        else:
            token = kind
            if not re.search(rf"(?m)^{token}\s*$", p.out):
                fail(f"{rel}: expected {token} line, got stdout {p.out[:300]!r} "
                     f"stderr {p.err[:300]!r}")
        checked_repo_cases += 1
        pass_line(f"repository regression {rel}: {kind} (rc={p.rc})")
    pass_line(f"repository regression smoke checked: {checked_repo_cases}")
    record("repo-regression-smoke", True, f"checked={checked_repo_cases}")

    result_path = work / "gate-result.json"
    result_path.write_text(json.dumps(
        {"passed": True, "n_asserts": N_ASSERTS, "fixture_bytes": len(data),
         "fixed_points": FIXED_POINTS, "buffer_cap": BUFFER_CAP,
         "checks": summary["checks"]}, indent=2, ensure_ascii=False),
        encoding="utf-8")
    print(f"\nGate summary written to {result_path}")
    print("ALL CHECKS PASSED: uid45 bounded-input slice/cancel-resume gate")
    return 0


def hashlib_sha256(path: Path) -> str:
    import hashlib
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except GateFailure as exc:
        print(f"GATE FAILED: {exc}", file=sys.stderr)
        sys.exit(1)
    except Exception as exc:  # noqa: BLE001 - top-level gate reporting
        print(f"GATE ERROR (unexpected): {type(exc).__name__}: {exc}",
              file=sys.stderr)
        raise
