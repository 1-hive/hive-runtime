#!/usr/bin/env python3
"""Task jobs: long runs (a training run, a big evaluation) outside the worker's model session.

A worker's session ends when its model stops: a usage limit, a restart, a crash. Everything it started in its
container went with it, so a multi-day GPU run died with the session (1-hive g0-2-train, 2026-12-08: the Claude
account's spend limit ended the session twice, killing leg 2 of the training each time, and the GPU then sat idle
for 24 h behind a repeated_failure escalation). A job runs instead in its own container that the host starts and
watches, so it outlives the session; the next attempt finds it still running and carries on.

The worker asks through files in its task folder (the helper `hive-job`, skills/hive-worker/scripts):

    <task folder>/.jobs/<name>/request.json   {"id", "command", "gpu", "hours"}: written by the worker
    <task folder>/.jobs/<name>/stop           the run id to stop: written by the worker
    <task folder>/.jobs/<name>/state.json     what the host did and sees: written here, read by the worker
    <task folder>/.jobs/<name>/log            the job's output; exit: "<code> <run id>" when it ends

The supervisor calls sweep() every tick. For each open worker task, a request with an id not yet run starts a job
(at most HIVE_JOB_MAX_PER_TASK running per task): the same agent image, as the OS user of the task's latest worker
attempt (its rootless Podman), mounting only the task folder and the goal's host inputs (read-only), with the GPU
when asked (refused, with why, when the host's GPU is off or its driver broken: a GPU run on the CPU is no run),
for at most `hours` (default HIVE_JOB_DEFAULT_HOURS, at most HIVE_JOB_MAX_HOURS: podman's --timeout). A job gets no
record key, no SSH key, no model login and no relayed host service: it computes and writes files. A job ends by
itself (exit code), on the worker's stop, at its time limit, or when its task closes (done, cancelled, gone): then
the host stops it. What the host knows is kept outside the task folder, in .route/<task>/jobs.json; state.json is
a copy for the worker, never read back.

    jobs.py list                one line per job the host knows, every task
    jobs.py sweep [--dry-run]   one pass, as the supervisor's tick does
"""
from __future__ import annotations

import argparse
import datetime as dt
import glob
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import hive_paths as hp

ROOT = hp.WORK_DIR
ROUTE = ROOT / ".route"
IMAGE = os.environ.get("HIVE_AGENT_IMAGE") or "localhost/1hive-agent:latest"
AGENT_PODMAN = "/usr/local/bin/hive-agent-podman"
OPEN = ("assigned", "in_progress", "blocked", "in_review")   # task statuses a job may run in
NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
TASK = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")
RUN_ID = re.compile(r"^[A-Za-z0-9_-]{6,64}$")
MAX_PER_TASK = int(os.environ.get("HIVE_JOB_MAX_PER_TASK") or 3)
DEFAULT_HOURS = float(os.environ.get("HIVE_JOB_DEFAULT_HOURS") or 168)
MAX_HOURS = float(os.environ.get("HIVE_JOB_MAX_HOURS") or 336)
MAX_COMMAND = 8000
MAX_FILE = 64 * 1024
# In the container: run the command in the task folder, its output to the job's log, then leave its exit code with
# the run id (so an older run's exit file is never read as this one's).
WRAPPER = ('d="$1/.jobs/$2"; cd "$1" || exit 1; '
           'printf "%s run %s started\\n" "$(date -u +%FT%TZ)" "$3" >> "$d/log"; '
           '/bin/bash -c "$4" >> "$d/log" 2>&1 < /dev/null; rc=$?; '
           'printf "%s run %s ended: exit %s\\n" "$(date -u +%FT%TZ)" "$3" "$rc" >> "$d/log"; '
           'printf "%s %s\\n" "$rc" "$3" > "$d/exit"; exit $rc')


def log(msg: str) -> None:
    print(f"{dt.datetime.now(dt.timezone.utc):%Y-%m-%dT%H:%M:%SZ} jobs: {msg}", flush=True)


def iso(t: float | None) -> str | None:
    return None if t is None else dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def podman(user: str) -> list[str]:
    """The Podman that runs the task's agents: the agent user's own (via the launcher's sudo rule), or the operator's."""
    if os.environ.get("HIVE_JOB_PODMAN"):   # tests
        return [os.environ["HIVE_JOB_PODMAN"], user]
    return ["podman"] if user in ("", "-") else ["sudo", "-n", "-u", user, AGENT_PODMAN]


# ---- the task folder is the agent's: never follow its links, never trust what it wrote --------------------------

def open_dir(parent: int | None, name: str) -> int | None:
    try:
        return os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    except OSError:
        return None


def read_small(dfd: int, name: str) -> str | None:
    """A regular file in the job's folder, at most MAX_FILE bytes; None for missing, a link or anything else."""
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dfd)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not (st.st_mode & 0o170000 == 0o100000) or st.st_size > MAX_FILE:
            return None
        return os.read(fd, MAX_FILE).decode("utf-8", "replace")
    finally:
        os.close(fd)


def write_state(dfd: int, rec: dict) -> None:
    """state.json, whole or not at all; a link the agent put there is replaced, never followed."""
    tmp = f".state.{os.getpid()}.tmp"
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o664, dir_fd=dfd)
        with os.fdopen(fd, "w") as f:
            json.dump(public(rec), f, indent=2)
            f.write("\n")
        os.replace(tmp, "state.json", src_dir_fd=dfd, dst_dir_fd=dfd)
    except OSError as e:
        log(f"can't write state.json: {e}")
        try:
            os.unlink(tmp, dir_fd=dfd)
        except OSError:
            pass


def public(rec: dict) -> dict:
    keys = ("id", "state", "reason", "gpu", "hours", "started_at", "ended_at", "exit_code", "container", "updated_at")
    return {k: rec.get(k) for k in keys if k in rec}


def unlink(dfd: int, name: str) -> None:
    try:
        os.unlink(name, dir_fd=dfd)
    except OSError:
        pass


# ---- the host's own knowledge: .route/<task>/jobs.json ----------------------------------------------------------

def load(task: str) -> dict:
    try:
        return json.loads((ROUTE / task / "jobs.json").read_text())
    except (OSError, ValueError):
        return {}


def save(task: str, jobs: dict) -> None:
    p = ROUTE / task / "jobs.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(jobs, indent=2) + "\n")
    os.replace(tmp, p)


def task_user(task: str) -> str | None:
    """The OS user of the task's latest worker attempt (launch-task.sh's worker.<n>.container: "<user> <name>")."""
    best = None
    for f in (ROUTE / task).glob("worker.*.container"):
        try:
            n = int(f.name.split(".")[1])
        except ValueError:
            continue
        if best is None or n > best[0]:
            best = (n, f)
    if not best:
        return None
    words = best[1].read_text().split()
    user = words[0] if words else ""
    return user if user == "-" or re.fullmatch(r"hive-[a-z0-9-]+", user) else None


def gpu_selection() -> tuple[str | None, str]:
    """The devices a GPU job gets (deploy/gpu, as the launcher), or None and why not."""
    sel = os.environ.get("HIVE_TASK_GPU")
    if not sel:
        try:
            sel = "".join((hp.DEPLOY_DIR / "gpu").read_text().split())
        except OSError:
            sel = ""
    if not sel or sel == "off":
        return None, "the hive's task GPU is off (deploy/gpu)"
    if not re.fullmatch(r"[A-Za-z0-9,_-]+", sel):
        return None, f"deploy/gpu doesn't name devices: {sel[:40]!r}"
    specs = os.environ.get("HIVE_JOB_CDI_GLOB") or "/etc/cdi/*.yaml /etc/cdi/*.json /var/run/cdi/*.yaml /var/run/cdi/*.json"
    if not any(re.search(r'kind"?: *"?nvidia\.com/gpu', Path(f).read_text(errors="replace"))
               for g in specs.split() for f in glob.glob(g)):
        return None, "the host has no NVIDIA CDI spec (nvidia-ctk cdi generate)"
    smi = shutil.which("nvidia-smi")
    if smi:
        try:
            r = subprocess.run([smi, "-L"], capture_output=True, text=True, timeout=20)
            ok, msg = r.returncode == 0, (r.stdout + r.stderr).strip().splitlines()[:1]
        except subprocess.TimeoutExpired:
            ok, msg = False, ["timed out"]
        if not ok:
            return None, f"the host's NVIDIA driver doesn't work (nvidia-smi: {(msg or [''])[0][:120]}); usually a reboot fixes it"
    return sel, ""


def inputs_mount(task: str, goal: str | None) -> list[str]:
    """The goal's host inputs, read-only, as the launcher mounts them: only a link into .inputs/<goal>/."""
    link = ROOT / task / "host-inputs"
    if not goal or not link.is_symlink():
        return []
    target = link.resolve()
    base = (ROOT / ".inputs" / goal).resolve()
    if base not in target.parents or not target.is_dir():
        return []
    return ["-v", f"{target}:{target}:ro"]


def ensure_image(user: str) -> str | None:
    """The agent image in the user's own storage, copied from the operator's when it differs (as the launcher does: the
    sweeper prunes an agent user's unused images). None when it's there, else why it isn't."""
    if user in ("", "-") or os.environ.get("HIVE_JOB_PODMAN"):
        return None
    want = subprocess.run(["podman", "image", "inspect", "--format", "{{.Id}}", IMAGE], capture_output=True, text=True)
    have = subprocess.run([*podman(user), "image", "inspect", "--format", "{{.Id}}", IMAGE], capture_output=True, text=True)
    if want.returncode != 0:
        return f"the operator has no {IMAGE} to copy (agent/build.sh)"
    if have.returncode == 0 and have.stdout.strip() == want.stdout.strip():
        return None
    log(f"copying {IMAGE} to {user}")
    save = subprocess.Popen(["podman", "save", IMAGE], stdout=subprocess.PIPE)
    load = subprocess.run([*podman(user), "load", "-q"], stdin=save.stdout, capture_output=True, text=True)
    save.stdout.close()
    save.wait()
    if save.returncode != 0 or load.returncode != 0:
        return f"copying {IMAGE} to {user} failed: {(load.stderr.strip().splitlines() or [''])[-1][:200]}"
    return None


def container_name(task: str, name: str) -> str:
    return f"hive-job-{task}-{name}"[:120]


def running_names(user: str, cache: dict) -> set[str] | None:
    """Names of the user's running containers; None when Podman can't say (then nothing is called ended)."""
    if user not in cache:
        r = subprocess.run([*podman(user), "ps", "--format", "{{.Names}}"], capture_output=True, text=True)
        cache[user] = set(r.stdout.split()) if r.returncode == 0 else None
    return cache[user]


def parse_request(text: str | None) -> tuple[dict | None, str]:
    if text is None:
        return None, "request.json isn't a readable file"
    try:
        req = json.loads(text)
    except ValueError:
        return None, "request.json isn't JSON"
    if not isinstance(req, dict) or not RUN_ID.fullmatch(str(req.get("id", ""))):
        return None, "request.json needs an id (6-64 letters, digits, _ or -)"
    cmd = req.get("command")
    if not isinstance(cmd, str) or not cmd.strip() or len(cmd) > MAX_COMMAND or "\0" in cmd:
        return None, f"command must be a non-empty string of at most {MAX_COMMAND} characters"
    hours = req.get("hours", DEFAULT_HOURS)
    if not isinstance(hours, (int, float)) or isinstance(hours, bool) or not 0 < hours <= MAX_HOURS:
        return None, f"hours must be a number above 0 and at most {MAX_HOURS:g}"
    return {"id": req["id"], "command": cmd, "gpu": bool(req.get("gpu")), "hours": float(hours)}, ""


def start(task: str, name: str, req: dict, user: str, goal: str | None, dry: bool) -> dict:
    rec = {"id": req["id"], "command": req["command"], "hours": req["hours"], "user": user,
           "requested_gpu": req["gpu"], "gpu": None, "updated_at": iso(time.time())}
    gpu = []
    if req["gpu"]:
        sel, why = gpu_selection()
        if not sel:
            return {**rec, "state": "refused", "reason": f"asked for the GPU, but {why}"}
        rec["gpu"], gpu = sel, ["--device", f"nvidia.com/gpu={sel}"]
    d = str(ROOT / task)
    cname = container_name(task, name)
    cmd = [*podman(user), "run", "-d", "--rm", "--name", cname, "--init", "--timeout", str(int(req["hours"] * 3600)),
           "--pull", "never", "--network", "slirp4netns", "--security-opt", "label=disable", *gpu,
           "-v", f"{d}:{d}", *inputs_mount(task, goal), "-w", d,
           "-e", f"HIVE_JOB={name}", "-e", f"HIVE_JOB_RUN={req['id']}", "-e", f"HIVE_TASK={task}",
           "--entrypoint", "/bin/bash", IMAGE, "-c", WRAPPER, "hive-job", d, name, req["id"], req["command"]]
    if dry:
        log(f"DRY start {task}/{name} as {user}: {req['command'][:120]}")
        return {**rec, "state": "starting", "reason": "dry run"}
    why = ensure_image(user)
    if why:
        return {**rec, "state": "failed_to_start", "reason": why}
    # A container of that name left from an earlier run that the host lost track of: gone before the new one.
    subprocess.run([*podman(user), "rm", "-f", "-t", "10", cname], capture_output=True, text=True)
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        err = (r.stderr.strip() or r.stdout.strip()).splitlines()[-1:] or [""]
        log(f"{task}/{name}: podman run failed (rc {r.returncode}): {err[0][:300]}")
        return {**rec, "state": "failed_to_start", "reason": f"the container didn't start (rc {r.returncode}): {err[0][:300]}"}
    now = time.time()
    log(f"started {task}/{name} run {req['id']} as {user}{' with GPU ' + rec['gpu'] if rec['gpu'] else ''} "
        f"(at most {req['hours']:g} h)")
    return {**rec, "state": "running", "container": cname, "started": now, "started_at": iso(now), "reason": None}


def stop_container(rec: dict) -> None:
    subprocess.run([*podman(rec["user"]), "stop", "-t", "30", rec["container"]], capture_output=True, text=True)


def ended(rec: dict, why: str, state: str, code: int | None = None) -> dict:
    now = time.time()
    log(f"{rec.get('container')}: {state}: {why}")
    return {**rec, "state": state, "reason": why, "exit_code": code, "ended_at": iso(now), "updated_at": iso(now)}


def sweep_task(task: str, status: str | None, goal: str | None, dry: bool, cache: dict) -> None:
    jobs = load(task)
    is_open = status in OPEN
    tfd = open_dir(None, str(ROOT / task)) if (ROOT / task).is_dir() else None
    jfd = open_dir(tfd, ".jobs") if tfd is not None else None
    changed = False
    try:
        # 1. Jobs the host is running: still running, ended, asked to stop, or past their task.
        for name, rec in list(jobs.items()):
            if rec.get("state") != "running":
                continue
            dfd = open_dir(jfd, name) if jfd is not None else None
            try:
                live = running_names(rec["user"], cache)
                if live is None:
                    continue
                if rec["container"] not in live:
                    ex = (read_small(dfd, "exit") or "").split() if dfd is not None else []
                    if len(ex) == 2 and ex[1] == rec["id"] and ex[0].lstrip("-").isdigit():
                        code = int(ex[0])
                        rec = ended(rec, "finished" if code == 0 else f"exited with code {code}",
                                    "exited", code)
                    elif time.time() - rec.get("started", 0) >= rec["hours"] * 3600 - 90:
                        rec = ended(rec, f"stopped at its time limit ({rec['hours']:g} h)", "timed_out")
                    else:
                        rec = ended(rec, "its container is gone without an exit code (a host restart, or killed "
                                         "from outside)", "lost")
                elif not is_open:
                    if not dry:
                        stop_container(rec)
                    rec = ended(rec, f"its task is {status or 'gone'}", "stopped")
                elif dfd is not None and (read_small(dfd, "stop") or "").strip() in (rec["id"], "all"):
                    if not dry:
                        stop_container(rec)
                    rec = ended(rec, "the worker asked to stop it", "stopped")
                else:
                    continue
                jobs[name], changed = rec, True
                if dfd is not None and not dry:
                    write_state(dfd, rec)
            finally:
                if dfd is not None:
                    os.close(dfd)
        # 2. New requests.
        if is_open and jfd is not None:
            for name in sorted(os.listdir(jfd))[:50]:
                if not NAME.fullmatch(name):
                    continue
                dfd = open_dir(jfd, name)
                if dfd is None:
                    continue
                try:
                    text = read_small(dfd, "request.json")
                    if text is None:
                        continue
                    req, why = parse_request(text)
                    prev = jobs.get(name) or {}
                    rid = (req or {}).get("id") or "invalid-" + hashlib.sha256(text.encode()).hexdigest()[:16]
                    if prev.get("id") == rid or prev.get("state") == "running":
                        continue
                    if req is None:
                        rec = {"id": rid, "state": "refused", "reason": why, "updated_at": iso(time.time())}
                    elif sum(1 for r in jobs.values() if r.get("state") == "running") >= MAX_PER_TASK:
                        if not dry:   # not kept in jobs.json: checked again next tick
                            write_state(dfd, {"id": rid, "state": "waiting", "updated_at": iso(time.time()),
                                              "reason": f"{MAX_PER_TASK} jobs already run for this task; it starts "
                                                        "when one ends"})
                        continue
                    else:
                        user = task_user(task)
                        if user is None:
                            rec = {"id": rid, "state": "refused", "reason": "the task has no worker attempt launched "
                                   "by the launcher, so no agent user to run it as", "updated_at": iso(time.time())}
                        else:
                            if not dry:
                                unlink(dfd, "exit")
                            rec = start(task, name, req, user, goal, dry)
                    jobs[name], changed = rec, True
                    if not dry:
                        write_state(dfd, rec)
                finally:
                    os.close(dfd)
    finally:
        for fd in (jfd, tfd):
            if fd is not None:
                os.close(fd)
    if changed and not dry:
        save(task, jobs)


def sweep(tasks: dict, dry: bool = False) -> None:
    """One pass: every open task's folder, and every task the host has a running job for."""
    if not tasks:   # a record that shows no tasks at all is a bad read, not a reason to stop every job
        return
    cache: dict = {}
    names = dict(tasks)
    known = {p.parent.name for p in ROUTE.glob("*/jobs.json")}
    with_requests = {p.parents[2].name for p in ROOT.glob("*/.jobs/*/request.json")}
    for task in sorted(known | {t for t in with_requests if t in names}):
        if not TASK.fullmatch(task):
            continue
        t = names.get(task) or {}
        try:
            sweep_task(task, t.get("status"), t.get("goal"), dry, cache)
        except Exception as e:   # one task's jobs never stop the others
            log(f"{task}: {e!r}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    sw = sub.add_parser("sweep")
    sw.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    if a.cmd == "list":
        for p in sorted(ROUTE.glob("*/jobs.json")):
            for name, rec in json.loads(p.read_text()).items():
                print(f"{p.parent.name}/{name}  {rec.get('state')}  run {rec.get('id')}  gpu {rec.get('gpu') or '-'}  "
                      f"since {rec.get('started_at') or rec.get('updated_at')}  {rec.get('reason') or ''}")
        return 0
    env = hp.tool_env(hp.CONFIG_DIR / "agents" / "supervisor.key", "supervisor")
    state = json.loads(subprocess.run(["hive", "state"], capture_output=True, text=True, env=env, check=True).stdout)
    sweep(state.get("tasks", {}), a.dry_run)
    return 0


if __name__ == "__main__":
    sys.exit(main())
