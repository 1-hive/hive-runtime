#!/usr/bin/env python3
"""reviewer_runner.run_review: a review that runs past timeout_seconds is stopped with everything it started (TERM to
its whole process group, then KILL), not only the command itself. On 2026-12-25 subprocess.run's timeout killed
reviewer.claude's sudo and left the Claude session and its test run going beside the next review.

    python3 tests/reviewer_timeout_test.py
"""
import ast
import os
import signal
import subprocess
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
tree = ast.parse((ROOT / "adapters/reviewer/reviewer_runner.py").read_text())
keep = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "run_review"]
ns = {"os": os, "signal": signal, "subprocess": subprocess}
exec(compile(ast.Module(body=keep, type_ignores=[]), "reviewer_runner", "exec"), ns)
run_review = ns["run_review"]


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # a zombie is gone for our purposes (its parent, the stopped command, is what reaps it)
    try:
        return Path(f"/proc/{pid}/stat").read_text().split(")")[-1].split()[0] != "Z"
    except OSError:
        return False


with tempfile.TemporaryDirectory() as d:
    pids = Path(d) / "pids"

    # 1. a review that finishes: output and return code as subprocess.run gave them
    r = run_review(["bash", "-c", "echo report; echo VERDICT: passed; echo warn >&2; exit 3"], 10)
    assert (r.returncode, r.stdout, r.stderr) == (3, "report\nVERDICT: passed\n", "warn\n"), r

    # 2. a review past its time: the command and the child it is waiting on both end; what it printed is kept
    t0 = time.time()
    try:
        run_review(["bash", "-c", f"echo partial; sleep 300 & echo $! > {pids}; wait"], 1, grace=5)
        raise AssertionError("no timeout")
    except subprocess.TimeoutExpired as e:
        assert "partial" in (e.stdout or ""), e.stdout
    child = int(pids.read_text())
    time.sleep(0.2)
    assert not alive(child), "the review's child outlived the timeout"
    assert time.time() - t0 < 5, "TERM was enough here: no need to wait out the grace"

    # 3. a child that ignores TERM is killed after the grace
    pids.unlink()
    t0 = time.time()
    try:
        run_review(["bash", "-c", f"bash -c 'trap \"\" TERM; echo $$ > {pids}; while :; do sleep 0.1; done' & wait"],
                   1, grace=1)
        raise AssertionError("no timeout")
    except subprocess.TimeoutExpired:
        pass
    child = int(pids.read_text())
    time.sleep(0.2)
    assert not alive(child), "a TERM-ignoring child outlived the KILL"
    assert time.time() - t0 < 10

    # 4. the runner's own process group is not touched (the review runs in a session of its own)
    assert os.getpgrp() != child

print("PASSED: a review past its time ends with all it started (TERM to the group, KILL after the grace)")
