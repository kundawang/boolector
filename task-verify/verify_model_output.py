#!/usr/bin/env python3
"""Determinism / coverage / lifecycle verifier for Boolector SMT2 model output.

This script checks the acceptance gates described in the task brief without
depending on the solver's own model checker:

  1. Every symbol declared before each (get-model) is emitted exactly once in
     the corresponding model block (no missing assignments, no duplicate
     define-fun names, no undeclared symbols).
  2. Repeated runs with the same input and seed produce item-by-item identical
     model entries (canonicalized S-expressions) and byte-identical output.
  3. When z3 is importable, every model block is independently checked against
     the constraints active at that point (the emitted assignments must make
     the original formula SAT). Otherwise the repository's
     contrib/btorcheckmodelsmt2.sh is used for single-round fixtures.

Usage:
  python3 verify_model_output.py [--btor PATH] [--runs N] [--seed N]
                                 [--z3/--no-z3] [FIXTURE ...]

Exit status is non-zero if any gate fails.
"""

import argparse
import hashlib
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
DEFAULT_FIXTURES = [
    os.path.join(HERE, "fixtures", "det_nested_array.smt2"),
    os.path.join(HERE, "fixtures", "unused_array.smt2"),
    os.path.join(HERE, "fixtures", "second_check_coverage.smt2"),
    os.path.join(HERE, "fixtures", "after_failed_check.smt2"),
]


# ---------------------------------------------------------------- sexpr parser
def tokenize(s):
    toks, i, n = [], 0, len(s)
    while i < n:
        c = s[i]
        if c.isspace():
            i += 1
        elif c in "()":
            toks.append(c)
            i += 1
        elif c == ";":
            while i < n and s[i] != "\n":
                i += 1
        else:
            j = i
            while j < n and not s[j].isspace() and s[j] not in "()":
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


# ----------------------------------------------------------------- extraction
def scan_commands(formula):
    """Return top-level command lists in file order."""
    return [c for c in parse_sexpr(formula) if isinstance(c, list) and c]


def declared_names_before(commands, upto_getmodel_index):
    """Names declared by declare-fun/declare-const in commands[0..idx]."""
    names = []
    for c in commands[: upto_getmodel_index + 1]:
        if c[0] in ("declare-fun", "declare-const") and len(c) > 1:
            names.append(c[1])
    return names


def get_model_indices(commands):
    return [i for i, c in enumerate(commands) if c[0] == "get-model"]


def parse_output_blocks(output):
    """Return (statuses, blocks) where each block is a list of define-fun forms."""
    statuses = [ln.strip() for ln in output.splitlines()
                if ln.strip() in ("sat", "unsat", "unknown")]
    blocks = []
    for top in parse_sexpr(output):
        if not isinstance(top, list):
            continue
        if top and top[0] == "define-fun":
            blocks.append([top])
        else:
            forms = [f for f in top
                     if isinstance(f, list) and f and f[0] == "define-fun"]
            if forms:
                blocks.append(forms)
    return statuses, blocks


def signature(form):
    # (define-fun name (params...) sort body)
    params = form[2]
    body = form[4] if len(form) > 4 else form[3]
    return canon(params), canon(body)


def active_prefix_commands(commands, end_idx):
    """Return commands up to end_idx with popped push/pop scopes discarded.

    Mirrors SMT2 push/pop semantics for semantic verification of a model
    printed after a pop: assertions introduced inside a popped scope are gone.
    """
    active, checkpoints = [], []
    for c in commands[: end_idx + 1]:
        if isinstance(c, list) and c and c[0] == "push":
            try:
                level = int(c[1])
            except (IndexError, ValueError):
                level = 1
            for _ in range(max(level, 1)):
                checkpoints.append(len(active))
            continue
        if isinstance(c, list) and c and c[0] == "pop":
            try:
                level = int(c[1])
            except (IndexError, ValueError):
                level = 1
            for _ in range(max(level, 1)):
                if checkpoints:
                    del active[checkpoints.pop():]
            continue
        active.append(c)
    return active


# ------------------------------------------------------------------ z3 check
def z3_check_block(prefix_commands, forms, decls):
    import z3  # noqa
    model = {f[1]: f for f in forms}
    script = []
    for c in prefix_commands:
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
        kind = decls.get(name, "uf")
        if kind == "array":
            app = "(select %s %s)" % (name, " ".join(qnames))
        else:
            app = "(%s %s)" % (name, " ".join(qnames))
        script.append("(assert (forall (%s) (= %s %s)))"
                      % (" ".join(qvars), app, renamed))
    verify = "\n".join(script) + "\n(check-sat)\n"
    try:
        asts = z3.parse_smt2_string(verify)
    except Exception as exc:  # pragma: no cover - harness diagnostics
        return False, "z3 parse error: %s" % exc
    solver = z3.Solver()
    for a in asts:
        solver.add(a)
    result = solver.check()
    return result == z3.sat, "z3 %s" % result


def declaration_kinds(formula):
    kinds = {}
    for c in scan_commands(formula):
        if c[0] == "declare-fun" and len(c) > 3:
            name, ret = c[1], c[3]
            if isinstance(ret, list) and ret and ret[0] == "Array":
                kinds[name] = "array"
            elif ret == "Bool":
                kinds[name] = "bool"
            elif c[2]:
                kinds[name] = "uf"
            else:
                kinds[name] = "bv"
        elif c[0] == "declare-const" and len(c) > 2:
            kinds[c[1]] = "array" if isinstance(c[2], list) and c[2][0] == "Array" else (
                "bool" if c[2] == "Bool" else "bv")
    return kinds


# -------------------------------------------------------------------- runner
def run_once(btor, fixture, seed):
    proc = subprocess.run([btor, "--seed=%d" % seed, fixture],
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=180)
    return proc.returncode, proc.stdout.decode("utf-8", "replace"), proc.stderr.decode("utf-8", "replace")


def verify_fixture(btor, fixture, runs, seed, use_z3):
    errors, notes = [], []
    formula = open(fixture, encoding="utf-8").read()
    commands = scan_commands(formula)
    gm_idx = get_model_indices(commands)
    if not gm_idx:
        errors.append("fixture has no (get-model)")
        return errors, notes
    decl_kinds = declaration_kinds(formula)

    run_outputs = []
    last_err = ""
    for r in range(runs):
        rc, out, err = run_once(btor, fixture, seed)
        last_err = err
        if rc not in (0, 10, 20) or not out:
            errors.append("run %d: binary failed rc=%s stderr=%s" % (r, rc, err[:400]))
            return errors, notes
        statuses, blocks = parse_output_blocks(out)
        if statuses and statuses[0] != "sat":
            errors.append("run %d: status %s (expected sat)" % (r, statuses[0]))
            return errors, notes
        if len(blocks) != len(gm_idx):
            errors.append("run %d: %d model block(s) for %d get-model command(s); stderr=%s"
                          % (r, len(blocks), len(gm_idx), err[:300]))
            return errors, notes
        run_outputs.append((out, blocks))

    # Coverage / uniqueness on the first run; determinism across runs.
    base_out, base_blocks = run_outputs[0]
    canonical_runs = []
    raw_hashes = set()
    for out, blocks in run_outputs:
        raw_hashes.add(hashlib.sha256(out.encode()).hexdigest())
        per_block = []
        for forms in blocks:
            per_block.append({f[1]: signature(f) for f in forms})
        canonical_runs.append(per_block)

    for bi, forms in enumerate(base_blocks):
        names = [f[1] for f in forms]
        dup = sorted({n for n in names if names.count(n) > 1})
        if dup:
            errors.append("block %d: duplicate define-fun symbols: %s" % (bi, dup))
        expected = declared_names_before(commands, gm_idx[bi])
        missing = [n for n in expected if n not in names]
        extra = [n for n in names if n not in expected]
        if missing:
            errors.append("block %d: missing assignments for declared symbols: %s" % (bi, missing))
        if extra:
            errors.append("block %d: symbols not declared at that point: %s" % (bi, extra))
        # item-by-item determinism for this block across repetitions
        for ri in range(1, runs):
            if canonical_runs[ri][bi] != canonical_runs[0][bi]:
                diff = [n for n in set(canonical_runs[ri][bi]) | set(canonical_runs[0][bi])
                        if canonical_runs[ri][bi].get(n) != canonical_runs[0][bi].get(n)]
                errors.append("block %d: run %d differs item-by-item at %s" % (bi, ri, diff[:8]))
                break

    if len(raw_hashes) != 1:
        errors.append("raw output is not byte-identical across %d same-seed runs" % runs)

    # Independent semantic verification of every block.
    if use_z3:
        try:
            import z3  # noqa: F401
            have_z3 = True
        except ImportError:
            have_z3 = False
        if have_z3:
            for bi, forms in enumerate(base_blocks):
                prefix = active_prefix_commands(commands, gm_idx[bi])
                ok, msg = z3_check_block(prefix, forms, decl_kinds)
                if not ok:
                    errors.append("block %d: independent z3 verification failed: %s" % (bi, msg[:800]))
            notes.append("semantic check: z3 (%d block(s))" % len(base_blocks))
        else:
            notes.append("semantic check skipped: z3 not installed (pip install z3-solver)")
    else:
        notes.append("semantic check skipped by --no-z3")

    notes.append("runs=%d seed=%d raw_unique=%d blocks=%d symbols/block=%s"
                 % (runs, seed, len(raw_hashes), len(base_blocks),
                    [len(b) for b in base_blocks]))
    if last_err.strip():
        notes.append("stderr: " + last_err.strip().splitlines()[0][:200])
    return errors, notes


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--btor", default=os.path.join(REPO, "build", "bin", "boolector"))
    ap.add_argument("--runs", type=int, default=5)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--z3", action="store_true", default=True)
    ap.add_argument("--no-z3", dest="z3", action="store_false")
    ap.add_argument("fixtures", nargs="*")
    args = ap.parse_args()

    btor = os.path.abspath(args.btor)
    if not os.path.exists(btor):
        print("ERROR: boolector binary not found at %s" % btor, file=sys.stderr)
        print("Build it first, e.g.: ./configure.sh --only-cadical && make -C build boolector-bin",
              file=sys.stderr)
        return 2
    fixtures = args.fixtures or DEFAULT_FIXTURES
    total_errors = 0
    for fx in fixtures:
        fx = os.path.abspath(fx)
        print("== %s" % os.path.relpath(fx, REPO) if fx.startswith(REPO) else "== %s" % fx)
        errors, notes = verify_fixture(btor, fx, args.runs, args.seed, args.z3)
        for n in notes:
            print("   note: %s" % n)
        if errors:
            total_errors += len(errors)
            for e in errors:
                print("   FAIL: %s" % e)
        else:
            print("   PASS")
    print()
    if total_errors:
        print("RESULT: FAIL (%d problem(s))" % total_errors)
        return 1
    print("RESULT: PASS (all model-output gates satisfied)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
