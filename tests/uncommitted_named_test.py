#!/usr/bin/env python3
"""Before a result (hive channel, v0.5.92): files the report names that aren't committed in the task's clone
(untracked or changed; ignored ones aren't counted), by their path or a distinctive file name, never a substring of
another name; the result action refuses them before anything is staged.

    python3 tests/uncommitted_named_test.py
"""
import importlib.util
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("hive_channel", ROOT / "adapters" / "iter" / "channels" / "hive.py")
ch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ch)


def check(name, cond, detail=""):
    print(("ok   " if cond else "FAIL ") + name + ("" if cond else f": {detail}"))
    cond or sys.exit(1)


d = Path(tempfile.mkdtemp())
g = lambda *a: subprocess.run(["git", "-C", str(d), *a], capture_output=True, text=True).stdout
g("init", "-q")
(d / ".gitignore").write_text("ignored.log\n")
(d / "kept.py").write_text("x")
(d / "sub").mkdir()
(d / "sub" / "metadata.py").write_text("x")
g("add", ".")
g("-c", "user.name=a", "-c", "user.email=a@a", "commit", "-qm", "x")
(d / "sub" / "results_r08.json").write_text("{}")
(d / "kept.py").write_text("y")
(d / "ignored.log").write_text("z")
(d / "data.py").write_text("q")
(d / "SHA256SUMS").write_text("q")


class H:
    def git(self, clone, *a, check=True):
        return g(*a)


rep = "Evidence: results_r08.json; kept.py changed; see sub/metadata.py; ignored.log; SHA256SUMS"
got = sorted(ch.uncommitted_named(H(), str(d), rep))
check("untracked and changed files the report names", got == ["SHA256SUMS", "kept.py", "sub/results_r08.json"], got)
check("a name inside another (data.py in metadata.py), committed and ignored files: not counted",
      ch.uncommitted_named(H(), str(d), "only metadata.py and ignored.log") == [])
check("short bare names only by their path", ch.uncommitted_named(H(), str(d), "the file data.py") == ["data.py"])
g("add", ".")
g("-c", "user.name=a", "-c", "user.email=a@a", "commit", "-qm", "y")
check("all committed: nothing", ch.uncommitted_named(H(), str(d), rep) == [])
print("PASSED: a result naming files that aren't committed is refused before anything is staged")
