#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""UID41 acceptance gate — incremental push/pop level lifecycle for Boolector.

Executable form of the two core acceptance gates from the task brief:

Gate 1 (functional correctness & compatibility)
  * A fixed nested lifecycle script (outer / inner / deepest push, pops and
    re-assert) produces one status line and one model block per check-sat;
    every block covers exactly the symbols active at that checkpoint, with
    the level-specific values (exact table for bit-vector fixtures) and no
    symbols from popped scopes, no mangled ``BTOR_<n>@`` names and no stale
    pre-pop assignments.
  * An illegal ``(pop N)`` (more scopes than open) is reported on stderr in
    the usual file:line:column form but terminates only that command: the
    full later sequence is still emitted with the correct level state.
  * A session ending with unclosed pushes reports the exact number of open
    levels on stderr.
  * An ordinary non-incremental single-round file keeps the historical
    output (and, when --baseline-btor is given, is byte-identical to the
    pristine baseline binary).
  * When z3 is importable, every model block is independently checked against
    the constraints active at its checkpoint.

Gate 2 (state lifecycle & determinism)
  * Repeated runs with the same --seed return the identical complete sequence
    (byte-identical stdout and identical per-block canonical entries).
  * The default file invocation and the explicit ``-i`` invocation agree.

Exit code 0 only when every check passes. Writes a JSON summary to
$GATE_WORKDIR/gate-result.json.

Environment overrides:
  BOOLECTOR_BIN   path to the fixed boolector binary
  BASELINE_BIN    optional pristine baseline binary for compatibility diff
  GATE_WORKDIR    scratch directory (default /tmp/uid41-lifecycle-gate)
  GATE_RUNS       repeat count (default 5)
  GATE_SEED       random seed passed to boolector (default 7)
"""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
FIXTURES = HERE / "fixtures"
REPO_ROOT = HERE.parents[1]

# ---------------------------------------------------------------------------
# Minimal S-expression parser (comments and quoted symbols aware enough for
# the gate fixtures).
# ---------------------------------------------------------------------------

def tokenize(s):
    toks, i, n = [], 0, len(s)
    while i < n:
        c = s[i]
        if c.isspace():
            i += 1
        elif c == ";":
            while i < n and s[i] != "\n":
                i += 1
        elif c in "()":
            toks.append(c)
            i += 1
        elif c == "|":
            j = i + 1
            buf = "|"
            while j < n and s[j] != "|":
                buf += s[j]
                j += 1
            if j < n:
                buf += "|"
                j += 1
            toks.append(buf)
            i = j
        elif c == '"':
            j = i + 1
            buf = '"'
            while j < n and s[j] != '"':
                if s[j] == "\\" and j + 1 < n:
                    buf += s[j:j + 2]
                    j += 2
                else:
                    buf += s[j]
                    j += 1
            if j < n:
                buf += '"'
                j += 1
            toks.append(buf)
            i = j
        else:
            j = i
            while j < n and not s[j].isspace() and s[j] not in "()" and s[j] != ";":
                j += 1
            toks.append(s[i:j])
            i = j
    return toks


def parse_sexpr(s):
    toks = tokenize(s)
    pos = 0

    def rd():
        nonlocal pos
        t = toks[pos]
        pos += 1
        if t == "(":
            lst = []
            while toks[pos] != ")":
                lst.append(rd())
            pos += 1
            return lst
        return t

    out = []
    while pos < len(toks):
        out.append(rd())
    return out


def canon(t):
    if isinstance(t, list):
        return "(" + " ".join(canon(x) for x in t) + ")"
    return str(t)


# ---------------------------------------------------------------------------
# Command / scope simulation
# ---------------------------------------------------------------------------

def top_commands(formula):
    return [c for c in parse_sexpr(formula) if isinstance(c, list) and c and isinstance(c[0], str)]


def level_arg(c, default=1):
    try:
        return int(c[1])
    except (IndexError, TypeError, ValueError):
        return default


def declared_name(c):
    # (declare-fun NAME (args...) ret) / (declare-const NAME sort)
    try:
        return c[1].strip("|")
    except IndexError:
        return None


def simulate_checkpoints(commands):
    """Return a list with one entry per (get-model) command: the ordered set
    of symbols declared at the active push/pop level at that point.

    Mirrors the fixed solver's lifecycle: a ``pop n`` with more levels than
    are open is an illegal command that is reported and rejected wholesale
    (no scope is removed), so the depth/declaration stack is unchanged.
    """
    # Each stack entry is the list of declaration names introduced at that
    # push level. Depth 0 declarations live in base.
    base_decls = []
    levels = []  # list[list[str]]
    checkpoints = []
    for c in commands:
        head = c[0]
        if head == "push":
            for _ in range(max(level_arg(c), 0)):
                levels.append([])
        elif head == "pop":
            n = max(level_arg(c), 0)
            if n <= len(levels):
                for _ in range(n):
                    levels.pop()
            # illegal pop (n > open levels): rejected, state unchanged
        elif head in ("declare-fun", "declare-const"):
            name = declared_name(c)
            if name is not None:
                if levels:
                    levels[-1].append(name)
                else:
                    base_decls.append(name)
        elif head == "get-model":
            active = list(base_decls)
            for lv in levels:
                active.extend(lv)
            checkpoints.append(active)
    return checkpoints


# ---------------------------------------------------------------------------
# Output extraction
# ---------------------------------------------------------------------------

def extract_output(out):
    statuses = [ln.strip() for ln in out.splitlines()
                if ln.strip() in ("sat", "unsat", "unknown")]
    blocks = []
    for top in parse_sexpr(out):
        if not isinstance(top, list):
            continue
        forms = []
        if top and top[0] == "define-fun":
            forms = [top]
        else:
            forms = [f for f in top
                     if isinstance(f, list) and f and f[0] == "define-fun"]
        if forms:
            blocks.append(forms)
    return statuses, blocks


def form_name(form):
    return form[1].strip("|")


def scalar_value(form):
    # (define-fun name () sort body) -> body is form[4]
    if len(form) >= 5 and form[2] == []:
        return canon(form[4])
    return None


def block_map(forms):
    return {form_name(f): f for f in forms}


def canonical_block(forms):
    return {form_name(f): canon(f) for f in forms}


# ---------------------------------------------------------------------------
# Exact expectations for the deterministic bit-vector fixtures
# ---------------------------------------------------------------------------

EXPECTED = {
    "lifecycle_main.smt2": {
        "statuses": ["sat"] * 6,
        "blocks": [
            {"a": "#b00000001", "b": "#b00010000"},
            {"a": "#b00000001", "b": "#b00010000", "c": "#b00100000"},
            {"a": "#b00000001", "b": "#b00010000", "c": "#b00100000",
             "d": "#b00110000"},
            {"a": "#b00000001", "b": "#b00010000", "c": "#b00100000"},
            {"a": "#b00000001", "b": "#b00010000"},
            {"a": "#b00000001", "e": "#b01000000"},
        ],
    },
    "level_error_recovery.smt2": {
        "statuses": ["sat"] * 4,
        "blocks": [
            {"r0": "#b00000001", "r1": "#b00010001", "r2": "#b00100010"},
            {"r0": "#b00000001", "r1": "#b00010001"},
            {"r0": "#b00000001", "r1": "#b00010001"},
            {"r0": "#b00000001", "r3": "#b00110011"},
        ],
        "stderr_contains": "popping more scopes (2) than created via push (1)",
    },
    "illegal_pop_at_root.smt2": {
        "statuses": ["sat"] * 2,
        "blocks": [
            {"q": "#b01111110"},
            {"q": "#b01111110"},
        ],
        "stderr_contains": "popping more scopes (1) than created via push (0)",
    },
    "unclosed_levels.smt2": {
        "statuses": ["sat"] * 3,
        "blocks": [
            {"u0": "#b00000001"},
            {"u0": "#b00000001", "u1": "#b00010001"},
            {"u0": "#b00000001", "u1": "#b00010001", "u2": "#b00100010"},
        ],
        "stderr_regex": r"(\d+) unclosed push scope\(s\) at end",
        "unclosed_count": 2,
    },
    "noninc_compat.smt2": {
        "statuses": ["sat"],
        # Scalar values only; array bodies are checked semantically / by the
        # baseline byte-compare.
        "scalars": {"c0": "#b00101010", "c1": "#b0000000000101011",
                    "flag": "true"},
        "must_contain": ["c0", "c1", "flag", "tab", "idx"],
    },
    "array_levels.smt2": {
        "statuses": ["sat"] * 6,
        "scalar_blocks": [
            {"gv": "#b00000001"},
            {"gv": "#b00000001", "lv": "#b00100000"},
            {"gv": "#b00000001", "lv": "#b00100000", "dv": "#b00110000"},
            {"gv": "#b00000001", "lv": "#b00100000"},
            {"gv": "#b00000001"},
            {"gv": "#b00000001", "ev": "#b01000000"},
        ],
        "must_contain_per_block": [
            ["gv", "ga"],
            ["gv", "ga", "lv", "la"],
            ["gv", "ga", "lv", "la", "dv", "da"],
            ["gv", "ga", "lv", "la"],
            ["gv", "ga"],
            ["gv", "ga", "ev"],
        ],
    },
}

# Fixtures that exercise push/pop and therefore use the scope-aware printer.
SCOPE_FIXTURES = {
    "lifecycle_main.smt2",
    "level_error_recovery.smt2",
    "illegal_pop_at_root.smt2",
    "unclosed_levels.smt2",
    "array_levels.smt2",
}


# ---------------------------------------------------------------------------
# Optional independent z3 semantic check
# ---------------------------------------------------------------------------

def z3_available():
    try:
        import z3  # noqa: F401
        return True
    except Exception:
        return False


def z3_check_block(active_commands, forms):
    import z3
    model = block_map(forms)
    script = []
    for c in active_commands:
        if c[0] in ("check-sat", "exit", "get-model", "set-option", "set-info"):
            continue
        script.append(canon(c))
    for name, form in model.items():
        params = form[2]
        body = form[4] if len(form) > 4 else form[3]
        if not params:
            script.append("(assert (= %s %s))" % (name, canon(body)))
            continue
        qvars, qnames, renamed = [], [], canon(body)
        for p in params:
            pname, psort = p[0], canon(p[1])
            qn = "q_" + pname
            qvars.append("(%s %s)" % (qn, psort))
            qnames.append(qn)
            renamed = re.sub(r"\b" + re.escape(pname) + r"\b", qn, renamed)
        is_array = isinstance(form[3], list) and form[3] and form[3][0] == "Array"
        if is_array:
            app = "(select %s %s)" % (name, " ".join(qnames))
        else:
            app = "(%s %s)" % (name, " ".join(qnames))
        script.append("(assert (forall (%s) (= %s %s)))"
                      % (" ".join(qvars), app, renamed))
    verify = "\n".join(script) + "\n(check-sat)\n"
    asts = z3.parse_smt2_string(verify)
    solver = z3.Solver()
    for a in asts:
        solver.add(a)
    return solver.check() == z3.sat


def active_prefix_for_checkpoint(commands, checkpoint_index):
    """Commands active at the k-th get-model, with popped scopes removed
    (assertions and declarations introduced in popped levels discarded).
    An illegal pop exceeding the open depth is rejected by the solver and
    therefore removes nothing."""
    active = []
    checkpoints = []  # stack of len(active) marks per open push level
    gm_seen = -1
    for c in commands:
        head = c[0]
        if head == "push":
            for _ in range(max(level_arg(c), 0)):
                checkpoints.append(len(active))
            continue
        if head == "pop":
            n = max(level_arg(c), 0)
            if n <= len(checkpoints):
                for _ in range(n):
                    if checkpoints:
                        del active[checkpoints.pop():]
            # illegal pop: rejected, no rollback
            continue
        if head == "get-model":
            gm_seen += 1
            if gm_seen == checkpoint_index:
                return active
            # The get-model command itself is not a constraint; do not append.
            continue
        active.append(c)
    return active


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------

def run_once(btor, fixture, seed, extra_args=None, timeout=180):
    cmd = [btor, "--seed=%d" % seed]
    if extra_args:
        cmd.extend(extra_args)
    cmd.append(str(fixture))
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          timeout=timeout)
    return proc.returncode, proc.stdout.decode("utf-8", "replace"), \
        proc.stderr.decode("utf-8", "replace"), cmd


def check_fixture(fx_path, btor, runs, seed, use_z3, baseline_btor, workdir):
    errors, notes = [], []
    fname = fx_path.name
    formula = fx_path.read_text(encoding="utf-8")
    commands = top_commands(formula)
    spec = EXPECTED.get(fname)
    if spec is None:
        errors.append("no expectation table for fixture %s" % fname)
        return errors, notes

    n_gm = sum(1 for c in commands if c[0] == "get-model")
    checkpoints = simulate_checkpoints(commands)

    # ---- repeated deterministic runs (default invocation) ----------------
    run_outputs = []
    for r in range(runs):
        try:
            rc, out, err, cmd = run_once(btor, fx_path, seed)
        except subprocess.TimeoutExpired:
            errors.append("%s: run %d timed out" % (fname, r))
            return errors, notes
        if rc not in (0, 10, 20):
            errors.append("%s: run %d unexpected rc=%s stderr=%s"
                          % (fname, r, rc, err[:400]))
            return errors, notes
        statuses, blocks = extract_output(out)
        run_outputs.append((rc, out, err, statuses, blocks))

    rc0, out0, err0, statuses0, blocks0 = run_outputs[0]

    # byte-identical + canonical item-wise determinism
    raw_hashes = {hashlib.sha256(o.encode()).hexdigest() for _, o, _, _, _ in run_outputs}
    if len(raw_hashes) != 1:
        errors.append("%s: stdout not byte-identical across %d runs" % (fname, runs))
    canon_runs = [[canonical_block(b) for b in blks] for _, _, _, _, blks in run_outputs]
    for r in range(1, runs):
        if canon_runs[r] != canon_runs[0]:
            errors.append("%s: run %d model entries differ item-by-item" % (fname, r))
            break

    # ---- status sequence -------------------------------------------------
    if statuses0 != spec["statuses"]:
        errors.append("%s: status sequence %s != expected %s"
                      % (fname, statuses0, spec["statuses"]))
    if len(blocks0) != n_gm:
        errors.append("%s: %d model block(s) for %d get-model command(s); stderr=%s"
                      % (fname, len(blocks0), n_gm, err0[:300]))

    # ---- block correspondence with active levels ------------------------
    for bi, forms in enumerate(blocks0):
        names = [form_name(f) for f in forms]
        dup = sorted({n for n in names if names.count(n) > 1})
        if dup:
            errors.append("%s block %d: duplicate define-fun names %s" % (fname, bi, dup))
        mangled = [n for n in names if re.match(r"^BTOR_\d+@", n)]
        if mangled:
            errors.append("%s block %d: mangled solver symbol names %s" % (fname, bi, mangled))
        if bi < len(checkpoints):
            expected_active = checkpoints[bi]
            if sorted(names) != sorted(expected_active):
                missing = [n for n in expected_active if n not in names]
                extra = [n for n in names if n not in expected_active]
                errors.append(
                    "%s block %d: level mismatch vs active declarations "
                    "(at checkpoint): missing=%s extra=%s; got=%s expected=%s"
                    % (fname, bi, missing, extra, names, expected_active))

        # exact scalar value table
        if "blocks" in spec and bi < len(spec["blocks"]):
            for name, want in spec["blocks"][bi].items():
                f = block_map(forms).get(name)
                got = scalar_value(f) if f else None
                if got != want:
                    errors.append("%s block %d: %s = %s, expected %s"
                                  % (fname, bi, name, got, want))
        if "scalars" in spec:
            for name, want in spec["scalars"].items():
                f = block_map(forms).get(name)
                got = scalar_value(f) if f else None
                if got != want:
                    errors.append("%s block %d: scalar %s = %s, expected %s"
                                  % (fname, bi, name, got, want))
        if "scalar_blocks" in spec and bi < len(spec["scalar_blocks"]):
            for name, want in spec["scalar_blocks"][bi].items():
                f = block_map(forms).get(name)
                got = scalar_value(f) if f else None
                if got != want:
                    errors.append("%s block %d: scalar %s = %s, expected %s"
                                  % (fname, bi, name, got, want))
        if "must_contain" in spec:
            for name in spec["must_contain"]:
                if name not in block_map(forms):
                    errors.append("%s block %d: missing symbol %s" % (fname, bi, name))
        if "must_contain_per_block" in spec and bi < len(spec["must_contain_per_block"]):
            for name in spec["must_contain_per_block"][bi]:
                if name not in block_map(forms):
                    errors.append("%s block %d: missing symbol %s" % (fname, bi, name))

    # ---- stderr lifecycle expectations -----------------------------------
    if "stderr_contains" in spec and spec["stderr_contains"] not in err0:
        errors.append("%s: stderr missing %r; stderr=%r"
                      % (fname, spec["stderr_contains"], err0[:500]))
    if "stderr_regex" in spec:
        m = re.search(spec["stderr_regex"], err0)
        if not m:
            errors.append("%s: stderr missing unclosed-level report; stderr=%r"
                          % (fname, err0[:500]))
        elif "unclosed_count" in spec and int(m.group(1)) != spec["unclosed_count"]:
            errors.append("%s: reported %s unclosed levels, expected %s"
                          % (fname, m.group(1), spec["unclosed_count"]))

    # Repeated error runs must report the same diagnostic (determinism).
    for r in range(1, runs):
        if run_outputs[r][2] != err0:
            errors.append("%s: stderr differs across runs" % fname)
            break

    # ---- explicit -i invocation must agree for scope fixtures -------------
    if fname in SCOPE_FIXTURES:
        try:
            rc_i, out_i, err_i, _ = run_once(btor, fx_path, seed, extra_args=["-i"])
            _, blocks_i = extract_output(out_i)
            if out_i != out0:
                errors.append("%s: default and -i stdout differ" % fname)
            elif [canonical_block(b) for b in blocks_i] != canon_runs[0]:
                errors.append("%s: -i model sequence differs" % fname)
            if "stderr_contains" in spec and spec["stderr_contains"] not in err_i:
                errors.append("%s: -i run lost the level diagnostic" % fname)
        except subprocess.TimeoutExpired:
            errors.append("%s: -i run timed out" % fname)

    # ---- optional independent z3 semantic verification ------------------
    if use_z3:
        if z3_available():
            if len(blocks0) == n_gm:
                for bi, forms in enumerate(blocks0):
                    active = active_prefix_for_checkpoint(commands, bi)
                    try:
                        ok = z3_check_block(active, forms)
                    except Exception as exc:
                        errors.append("%s block %d: z3 check error: %s"
                                      % (fname, bi, exc))
                        ok = False
                    if not ok:
                        errors.append("%s block %d: independent z3 verification failed"
                                      % (fname, bi))
            notes.append("z3 semantic check: %d block(s)" % len(blocks0))
        else:
            notes.append("z3 not importable; semantic oracle skipped")
    else:
        notes.append("z3 semantic check disabled")

    notes.append("runs=%d seed=%d rc=%s statuses=%s blocks=%d raw_unique=%d"
                 % (runs, seed, rc0, statuses0, len(blocks0), len(raw_hashes)))
    return errors, notes


def check_compat_baseline(fx_path, btor, baseline_btor, seed):
    """Byte-compare the non-incremental fixture against the pristine binary."""
    errors, notes = [], []
    if not baseline_btor or not Path(baseline_btor).exists():
        notes.append("baseline binary not provided; skipping byte-compare")
        return errors, notes
    _, out_f, err_f, _ = run_once(btor, fx_path, seed)
    _, out_b, err_b, _ = run_once(baseline_btor, fx_path, seed)
    if out_f != out_b:
        errors.append("non-incremental stdout differs from pristine baseline")
    if err_f != err_b:
        errors.append("non-incremental stderr differs from pristine baseline")
    if not errors:
        notes.append("non-incremental output byte-identical to pristine baseline")
    return errors, notes


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--btor", default=os.environ.get("BOOLECTOR_BIN",
                                                    str(REPO_ROOT / "build" / "bin" / "boolector")))
    ap.add_argument("--baseline-btor", default=os.environ.get("BASELINE_BIN", ""))
    ap.add_argument("--runs", type=int, default=int(os.environ.get("GATE_RUNS", "5")))
    ap.add_argument("--seed", type=int, default=int(os.environ.get("GATE_SEED", "7")))
    ap.add_argument("--z3", dest="z3", action="store_true", default=True)
    ap.add_argument("--no-z3", dest="z3", action="store_false")
    ap.add_argument("--workdir", default=os.environ.get("GATE_WORKDIR", "/tmp/uid41-lifecycle-gate"))
    ap.add_argument("fixtures", nargs="*")
    args = ap.parse_args()

    btor = os.path.abspath(args.btor)
    if not Path(btor).exists():
        print("ERROR: boolector binary not found: %s" % btor, file=sys.stderr)
        return 2
    workdir = Path(args.workdir)
    workdir.mkdir(parents=True, exist_ok=True)

    if args.fixtures:
        fx_paths = [Path(f).resolve() for f in args.fixtures]
    else:
        fx_paths = sorted(FIXTURES.glob("*.smt2"))

    summary = {"btor": btor, "baseline": args.baseline_btor, "runs": args.runs,
               "seed": args.seed, "fixtures": {}, "errors": []}
    total_errors = 0
    for fx in fx_paths:
        print("== %s" % fx.name)
        errors, notes = check_fixture(fx, btor, args.runs, args.seed,
                                      args.z3, args.baseline_btor, workdir)
        if fx.name == "noninc_compat.smt2":
            be, bn = check_compat_baseline(fx, btor, args.baseline_btor, args.seed)
            errors.extend(be)
            notes.extend(bn)
        for n in notes:
            print("   note: %s" % n)
        summary["fixtures"][fx.name] = {"errors": errors, "notes": notes}
        if errors:
            total_errors += len(errors)
            summary["errors"].extend("%s: %s" % (fx.name, e) for e in errors)
            for e in errors:
                print("   FAIL: %s" % e)
        else:
            print("   PASS")

    summary["ok"] = total_errors == 0
    (workdir / "gate-result.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2))
    print()
    if total_errors:
        print("RESULT: FAIL (%d problem(s)); summary at %s" % (total_errors, workdir / "gate-result.json"))
        return 1
    print("RESULT: PASS (all UID41 lifecycle gates satisfied)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
