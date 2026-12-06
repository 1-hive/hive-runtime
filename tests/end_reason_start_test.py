#!/usr/bin/env python3
"""An attempt Podman refused to start says so: crun's error is only in the .err file and the output is empty, so the
reason used to be "its output doesn't say why" on every attempt (1-hive g0-1-features, 2026-12-06: NVIDIA userspace
upgraded over the loaded kernel module, crun couldn't stat /run/nvidia-persistenced/socket). A long attempt whose
.err happens to mention crun (an agent running nested Podman) isn't called a start failure."""
import importlib.util, json, os, sys, tempfile
from pathlib import Path

os.environ.pop("HIVE_LONG_LIVED_ACTORS", None)
os.environ["HIVE_WORK_DIR"] = tempfile.mkdtemp()
HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))
spec = importlib.util.spec_from_file_location("supervisor", HERE / "supervisor.py")
sup = importlib.util.module_from_spec(spec); sys.modules["supervisor"] = sup; spec.loader.exec_module(sup)
sup.log = lambda msg: None
sup.ROUTE = Path(tempfile.mkdtemp())
WORK = Path(tempfile.mkdtemp())
CRUN = ("Error: crun: cannot stat `/run/nvidia-persistenced/socket`: No such file or directory: "
        "OCI runtime attempted to invoke a command that was not found\n")


def attempt(n: int, err: str, ran: int, out_text: str = "") -> str:
    (sup.ROUTE / "t1").mkdir(exist_ok=True)
    out = WORK / f"worker-{n}.jsonl"
    out.write_text(out_text)
    (WORK / f"worker-{n}.err").write_text(err)
    (sup.ROUTE / "t1" / f"worker.{n}.attempt.json").write_text(json.dumps({"output": str(out)}))
    pid = sup.ROUTE / "t1" / f"worker.{n}.pid"
    pid.write_text("1")
    os.utime(pid, (1000, 1000)); os.utime(out, (1000 + ran, 1000 + ran))
    return sup.end_reason("t1", "worker", n)


r = attempt(0, CRUN, 5)
assert r.startswith("its container failed to start (the host's NVIDIA GPU setup") and "worker-0.err" in r, r
r = attempt(1, "Error: OCI runtime error: crun: something else\n", 30)
assert r.startswith("its container failed to start: Podman/crun refused it"), r
r = attempt(2, CRUN, 3600)
assert "failed to start" not in r and r.startswith("its output doesn't say why"), r
r = attempt(3, "", 10)
assert r.startswith("its output doesn't say why"), r
r = attempt(4, "", 600, "... exiting on signal 15\n")
assert r.startswith("it was stopped from outside"), r
print("PASSED: a container Podman refused says so; long attempts and other ends unchanged")
