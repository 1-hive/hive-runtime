#!/usr/bin/env python3
"""Task jobs (jobs.py): a long run a worker asks for runs in its own container, started and watched by the host, so it
outlives the worker's session. Before this a training run lived in the worker's container and died with it when the
Claude account hit its limit (1-hive g0-2-train, 2026-12-08, twice). Checked with a fake Podman: start (as the task's
agent user, task folder only, GPU when asked and usable), refusals, ends (exit code, stop, time limit, lost, task
closed), one run per request id, links in the agent's folder never followed, and the worker's helper."""
import json, os, subprocess, sys, tempfile, time
from pathlib import Path

WORK = Path(tempfile.mkdtemp())
FAKE = Path(tempfile.mkdtemp())
DEPLOY = Path(tempfile.mkdtemp())
os.environ.update(HIVE_WORK_DIR=str(WORK), HIVE_DEPLOY_DIR=str(DEPLOY), HIVE_JOB_PODMAN=str(FAKE / "podman"),
                  HIVE_JOB_MAX_PER_TASK="2", HIVE_JOB_CDI_GLOB=str(FAKE / "cdi" / "*.yaml"))
os.environ.pop("HIVE_TASK_GPU", None)
# The fake Podman: `<user> <podman args>`; logs each call, keeps running container names in a file.
(FAKE / "podman").write_text(f"""#!/usr/bin/env python3
import json, sys
from pathlib import Path
F = Path({str(FAKE)!r})
user, args = sys.argv[1], sys.argv[2:]
with open(F / "calls.jsonl", "a") as f:
    f.write(json.dumps([user, *args]) + "\\n")
run = F / "running.txt"
names = set(run.read_text().split()) if run.exists() else set()
if args[0] == "ps":
    print("\\n".join(sorted(names)))
elif args[0] == "run":
    if (F / "fail-run").exists():
        print("Error: crun: something broke", file=sys.stderr); sys.exit(126)
    names.add(args[args.index("--name") + 1])
elif args[0] == "stop":
    names.discard(args[-1])
run.write_text("\\n".join(sorted(names)))
""")
(FAKE / "podman").chmod(0o755)
(FAKE / "cdi").mkdir()

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))
import jobs   # noqa: E402
jobs.log = lambda msg: print("LOG", msg) if os.environ.get("JOBS_DEBUG") else None
jobs.shutil.which = lambda name: None   # no nvidia-smi on the test host: the CDI spec decides


def calls():
    p = FAKE / "calls.jsonl"
    return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []


def running():
    p = FAKE / "running.txt"
    return set(p.read_text().split()) if p.exists() else set()


def kill(name):   # the container ends without the host stopping it
    (FAKE / "running.txt").write_text("\n".join(sorted(running() - {name})))


def task(tid, user="hive-worker-claude-1"):
    d = WORK / tid
    (d / ".jobs").mkdir(parents=True, exist_ok=True)
    (d / "KICKOFF.md").write_text("k")
    (WORK / ".route" / tid).mkdir(parents=True, exist_ok=True)
    (WORK / ".route" / tid / "worker.0.container").write_text(f"- hive-t-old\n")
    (WORK / ".route" / tid / "worker.2.container").write_text(f"{user} hive-{tid}-worker-2\n")
    return d


def ask(d, name, rid, command="build/run_all.sh", gpu=False, hours=None):
    j = d / ".jobs" / name
    j.mkdir(parents=True, exist_ok=True)
    req = {"id": rid, "command": command, "gpu": gpu}
    if hours is not None:
        req["hours"] = hours
    (j / "request.json").write_text(json.dumps(req))
    return j


def st(j):
    return json.loads((j / "state.json").read_text())


TASKS = {"t1": {"id": "t1", "status": "in_progress", "goal": "g1"},
         "t2": {"id": "t2", "status": "in_progress", "goal": "g1"}}
d = task("t1")

# 1. A request starts a job: as the latest attempt's user, the task folder only, no keys, its time limit.
j = ask(d, "train", "run000001", "apt-get install -y x && build/run_all.sh", hours=60)
jobs.sweep(TASKS)
s = st(j)
assert s["state"] == "running" and s["container"] == "hive-job-t1-train" and s["gpu"] is None, s
run = [c for c in calls() if c[1] == "run"][-1]
assert run[0] == "hive-worker-claude-1", run
assert run[run.index("--timeout") + 1] == str(60 * 3600), run
vols = [run[i + 1] for i, a in enumerate(run) if a == "-v"]
assert vols == [f"{d}:{d}"], vols
assert not any(a.startswith("--secret") or a == "--device" or "hive-ports" in a for a in run), run
assert run[-4:] == [str(d), "train", "run000001", "apt-get install -y x && build/run_all.sh"], run[-4:]
assert "hive-job-t1-train" in running()
host = json.loads((WORK / ".route" / "t1" / "jobs.json").read_text())
assert host["train"]["user"] == "hive-worker-claude-1" and host["train"]["state"] == "running", host

# 2. The same request isn't started twice; a second tick with it running changes nothing.
n = len([c for c in calls() if c[1] == "run"])
jobs.sweep(TASKS)
assert len([c for c in calls() if c[1] == "run"]) == n

# 3. It ends with an exit code: exited, with the code; a stale exit file of another run is ignored.
(j / "exit").write_text("0 run000000\n")
kill("hive-job-t1-train")
(j / "exit").write_text("3 run000001\n")
jobs.sweep(TASKS)
s = st(j)
assert s["state"] == "exited" and s["exit_code"] == 3 and "code 3" in s["reason"], s

# 4. A new request id under the same name runs again (the old exit file is removed first).
ask(d, "train", "run000002")
jobs.sweep(TASKS)
assert st(j)["state"] == "running" and st(j)["id"] == "run000002" and not (j / "exit").exists(), st(j)

# 5. The worker asks to stop it.
(j / "stop").write_text("run000002\n")
jobs.sweep(TASKS)
assert st(j)["state"] == "stopped" and "hive-job-t1-train" not in running(), st(j)
assert any(c[1] == "stop" and c[-1] == "hive-job-t1-train" for c in calls())

# 6. Gone without an exit code: lost; past its time limit: timed_out.
ask(d, "train", "run000003")
jobs.sweep(TASKS)
kill("hive-job-t1-train")
jobs.sweep(TASKS)
assert st(j)["state"] == "lost", st(j)
ask(d, "train", "run000004", hours=1)
jobs.sweep(TASKS)
rec = json.loads((WORK / ".route" / "t1" / "jobs.json").read_text())
rec["train"]["started"] -= 3600
(WORK / ".route" / "t1" / "jobs.json").write_text(json.dumps(rec))
kill("hive-job-t1-train")
jobs.sweep(TASKS)
assert st(j)["state"] == "timed_out", st(j)

# 7. The GPU: refused with why while the hive's GPU is off or has no CDI spec; given when usable.
g = ask(d, "gpu-run", "gpurun0001", gpu=True)
jobs.sweep(TASKS)
assert st(g)["state"] == "refused" and "deploy/gpu" in st(g)["reason"], st(g)
(DEPLOY / "gpu").write_text("all\n")
ask(d, "gpu-run", "gpurun0002", gpu=True)
jobs.sweep(TASKS)
assert st(g)["state"] == "refused" and "CDI" in st(g)["reason"], st(g)
(FAKE / "cdi" / "nvidia.yaml").write_text('cdiVersion: 0.6.0\nkind: nvidia.com/gpu\n')
ask(d, "gpu-run", "gpurun0003", gpu=True)
jobs.sweep(TASKS)
assert st(g)["state"] == "running" and st(g)["gpu"] == "all", st(g)
run = [c for c in calls() if c[1] == "run"][-1]
assert run[run.index("--device") + 1] == "nvidia.com/gpu=all", run

# 8. At most HIVE_JOB_MAX_PER_TASK (2) at once: a third waits, and starts when one ends.
ask(d, "a", "arun000001")
jobs.sweep(TASKS)
assert st(d / ".jobs" / "a")["state"] == "running"
w = ask(d, "b", "brun000001")
jobs.sweep(TASKS)
assert st(w)["state"] == "waiting", st(w)
(d / ".jobs" / "a" / "exit").write_text("0 arun000001\n")
kill("hive-job-t1-a")
jobs.sweep(TASKS)
assert st(d / ".jobs" / "a")["state"] == "exited" and st(d / ".jobs" / "a")["exit_code"] == 0
assert st(w)["state"] == "running", st(w)

# 9. The task closes: its jobs are stopped, even with its folder gone.
jobs.sweep({**TASKS, "t1": {**TASKS["t1"], "status": "done"}})
assert not {n for n in running() if n.startswith("hive-job-t1-")}, running()
assert st(g)["state"] == "stopped" and "done" in st(g)["reason"], st(g)
# ...and a request in a closed task's folder isn't started.
ask(d, "late", "laterun001")
jobs.sweep({**TASKS, "t1": {**TASKS["t1"], "status": "done"}})
assert not (d / ".jobs" / "late" / "state.json").exists()

# 10. Bad requests are refused once, with why; a podman failure says so.
d2 = task("t2")
b = d2 / ".jobs" / "bad"
b.mkdir()
(b / "request.json").write_text("not json")
jobs.sweep(TASKS)
assert st(b)["state"] == "refused" and "JSON" in st(b)["reason"], st(b)
ask(d2, "long", "longrun001", hours=10000)
jobs.sweep(TASKS)
assert st(d2 / ".jobs" / "long")["state"] == "refused" and "hours" in st(d2 / ".jobs" / "long")["reason"]
(FAKE / "fail-run").write_text("")
f = ask(d2, "fails", "failrun001")
jobs.sweep(TASKS)
assert st(f)["state"] == "failed_to_start" and "crun" in st(f)["reason"], st(f)
(FAKE / "fail-run").unlink()

# 11. Links in the agent's folder are never followed: a linked request isn't read, a linked .jobs isn't entered.
secret = Path(tempfile.mkdtemp()) / "operator.key"
secret.write_text(json.dumps({"id": "stolen0001", "command": "cat /etc/shadow"}))
l = d2 / ".jobs" / "linked"
l.mkdir()
(l / "request.json").symlink_to(secret)
jobs.sweep(TASKS)
assert not (l / "state.json").exists(), "a linked request.json is ignored"
d3 = task("t3")
os.rmdir(d3 / ".jobs")
elsewhere = Path(tempfile.mkdtemp())
(elsewhere / "x").mkdir()
(elsewhere / "x" / "request.json").write_text(json.dumps({"id": "elsewhere1", "command": "true"}))
(d3 / ".jobs").symlink_to(elsewhere)
jobs.sweep({**TASKS, "t3": {"id": "t3", "status": "in_progress"}})
assert not (elsewhere / "x" / "state.json").exists(), "a linked .jobs folder is not entered"
# A state.json the agent replaced with a link is replaced, not written through.
target = Path(tempfile.mkdtemp()) / "victim"
target.write_text("keep")
(d2 / ".jobs" / "fails" / "state.json").unlink()
(d2 / ".jobs" / "fails" / "state.json").symlink_to(target)
ask(d2, "fails", "failrun002")
jobs.sweep(TASKS)
assert target.read_text() == "keep" and not (d2 / ".jobs" / "fails" / "state.json").is_symlink()

# 12. No tasks at all (a bad read of the record) stops nothing.
ask(d2, "keep", "keeprun001")
jobs.sweep(TASKS)
assert "hive-job-t2-keep" in running()
jobs.sweep({})
assert "hive-job-t2-keep" in running()

# 13. No worker attempt from the launcher: refused (no agent user to run it as).
d4 = WORK / "t4"
(d4 / ".jobs").mkdir(parents=True)
nj = ask(d4, "x", "xrun000001")
jobs.sweep({**TASKS, "t4": {"id": "t4", "status": "in_progress"}})
assert st(nj)["state"] == "refused" and "agent user" in st(nj)["reason"], st(nj)

# 14. The worker's helper: start writes a request and reports the host's state; list, wait and stop read it.
d5 = task("t5")
helper = d5 / ".agents" / "skills" / "hive-worker" / "scripts"
helper.mkdir(parents=True)
(helper / "hive-job").write_bytes((HERE / "skills" / "hive-worker" / "scripts" / "hive-job").read_bytes())
(helper / "hive-job").chmod(0o755)
(d5 / "hive-job").symlink_to(".agents/skills/hive-worker/scripts/hive-job")
T5 = {**TASKS, "t5": {"id": "t5", "status": "in_progress"}}
p = subprocess.Popen([str(d5 / "hive-job"), "start", "train", "--hours", "5", "--", "python3", "train.py", "--resume"],
                     cwd="/", stdout=subprocess.PIPE, text=True)
for _ in range(50):
    if (d5 / ".jobs" / "train" / "request.json").exists():
        break
    time.sleep(0.1)
req = json.loads((d5 / ".jobs" / "train" / "request.json").read_text())
assert req["command"] == "python3 train.py --resume" and req["hours"] == 5 and not req["gpu"], req
jobs.sweep(T5)
out, _ = p.communicate(timeout=30)
assert p.returncode == 0 and "train: running" in out, (p.returncode, out)
r = subprocess.run([str(d5 / "hive-job"), "list"], capture_output=True, text=True)
assert "train: running" in r.stdout, r.stdout
r = subprocess.run([str(d5 / "hive-job"), "wait", "train", "--minutes", "0"], capture_output=True, text=True)
assert r.returncode == 75, r
(d5 / ".jobs" / "train" / "exit").write_text(f"0 {req['id']}\n")
kill("hive-job-t5-train")
jobs.sweep(T5)
r = subprocess.run([str(d5 / "hive-job"), "wait", "train", "--minutes", "0"], capture_output=True, text=True)
assert r.returncode == 0 and "exited" in r.stdout, r
r = subprocess.run([str(d5 / "hive-job"), "start", "Bad_Name", "--", "true"], capture_output=True, text=True)
assert r.returncode == 2, r

print("jobs test: OK")
