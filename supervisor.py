#!/usr/bin/env python3
"""1-hive supervisor: keeps tasks moving, deterministically (1-hive PLAN D14).

Every tick it reads the record (as actor `supervisor`, with its own key) and,
for each task a worker holds, applies the ladder:

1. The worker's process ended without a result      -> restart it (task.restarted).
2. The worker is alive but silent past its check-in -> task.nudged (recorded; a
   print-mode worker can't receive messages). After 2 nudges with no activity,
   stop it and restart (class `stalled`).
3. A task already restarted 3 times                   -> task.escalated to the
   operator (`repeated_failure`: an interrupt, PLAN D15), and the supervisor leaves it alone,
   unless the operator asks for a fresh attempt (`op restart <task> [note]`: the escalation
   resolved with "Restart: <note>", signed by the operator). Then it restarts the worker (stopping
   it first if it is still running), and the attempts count again from that restart.
   The operator can also ask for one on a task that isn't escalated, e.g. to move it to another model
   after changing route-overrides.json: `op restart` leaves .route/<task>/restart-request.json. Either
   way the record's task.restarted says "the operator asked for a fresh attempt", never that the
   worker ended without a result; a worker that did end on its own gets why (end_reason) in its reason.
4. A reviewer's process ended without a verdict       -> task.escalated to the chief
   of staff (`other`), with why it ended (end_reason: stopped from outside, killed, lost its
   connection, the 90-minute limit, or unknown, and how long it ran); unless it hit a usage or quota limit: then the dispatcher relaunches
   it (the launcher holds that pool, so the router picks another or waits), and only after
   MAX_REVIEW_LIMITS such ends on the same result is it escalated, to the operator (`other`).
5. A worker task assigned but never launched        -> task.escalated to the chief of
   staff (`stuck`): at once when the dispatcher kept a launcher refusal (an order's bad
   `Route facts:` line), else past the acceptance window.
6. An active goal past a budget dimension              -> goal.escalated to the operator
   (`budget_exceeded`), once per budget: usd_micros and tokens against the goal's `spent`,
   wall_clock_seconds against the time since approval. Raising the budget re-arms it.

A worker may end its attempt at a routing checkpoint (worker contract, "Routing
checkpoints"; hive-route ROUTING.md §4.5): it leaves route-checkpoint.json in its task
folder and a checkpoint report on the record. The supervisor checks the request, keeps it
in the task's route state (outside the worker's folder), and restarts the worker with class
`checkpoint` and the facts or hint as they now stand, so the router recomputes the tier.
Checkpoints don't count as failed attempts; a task may make MAX_CHECKPOINTS of them.
A worker may also end its attempt for a fresh context (worker contract, "A fresh context"): its
last event a checkpoint report, no route-checkpoint.json. It's restarted without using up an attempt
(handoff(): at most MAX_HANDOFFS between two results, MAX_HANDOFFS_TOTAL in all).

A restart's context is generated from the record (order, last reports, reason),
committed to the workspace and pinned on task.restarted, then the worker is
relaunched through launch-task.sh with ROUTE_LAST_CLASS and the task's
first supplied ROUTE_FACTS, with its accepted checkpoints applied. Tasks with an open escalation are skipped until the chief
of staff acts on the task after it (e.g. assigns a new review), or, when a reviewer ended
without a verdict, until a review is recorded: only the chief of staff or the operator may
resolve an escalation, but these later events (by either) show it was handled.

    supervisor.py [--interval 60] [--once] [--dry-run]
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import signal
import subprocess
import sys
import re
import time
import urllib.request
from pathlib import Path

import hive_paths as hp
import jobs

sys.path.insert(0, str(Path(__file__).resolve().parent / "task-tools"))
import auto_cause  # noqa: E402

ROOT = hp.WORK_DIR
ROUTE = ROOT / ".route"
HOME = ROOT / ".supervisor"
REFUSED = ROOT / ".dispatcher" / "refused.json"   # the dispatcher's refused worker launches
WS = HOME / "workspace"
LAUNCH = Path(__file__).resolve().parent / "launch-task.sh"
REGISTRY_SRC = hp.DEPLOY_DIR / "registry.json"
ENV = {**hp.tool_env(hp.CONFIG_DIR / "agents" / "supervisor.key", "supervisor"),
       "HIVEPIN_REPOSITORY_REGISTRY_PATH": str(HOME / "registry.json")}
GRACE = 600          # seconds past the check-in interval before acting
MAX_ATTEMPTS = 4     # attempt 1 + 3 restarts, then escalate
RESTART_PREFIX = "Restart:"   # op restart: the operator's resolution that asks for a fresh attempt
OPERATOR_RESTART = "the operator asked for a fresh attempt"   # task.restarted reason for either kind of request
REASON_MAX = 500   # the record's maxLength for an event's reason
RESTART_FILE = "restart-request.json"   # op restart on a task with no open escalation: {"at": epoch, "note"}
MAX_NUDGES = 2
MAX_CHECKPOINTS = 3  # routing checkpoints per task
# A worker that ends its attempt on purpose right after a checkpoint report, for a fresh context (worker contract,
# "A fresh context"), is restarted without using up an attempt; at most MAX_HANDOFFS times between results, so a
# worker that keeps handing off without posting anything still reaches repeated_failure.
HANDOFF_REASON = "the worker ended its attempt after a checkpoint report, for a fresh context"
MAX_HANDOFFS = 2         # free hand-offs between two results
MAX_HANDOFFS_TOTAL = 4   # and in all, since the operator's latest fresh attempt (a worker that keeps posting failing
                         # results and handing off still reaches repeated_failure)
# Long-lived agents (HIVE_LONG_LIVED_ACTORS: comma-separated actor-id patterns, e.g. "worker.*,reviewer.astra"):
# no process to watch, nothing to relaunch. The ladder is nudge, nudge, escalate to the chief of staff, who
# reassigns. An owner the Floor shows can't run gets no nudges and one escalation, until it is active again. A result they must review that waits longer than HIVE_REVIEW_WAIT_SECONDS is escalated too.
LONG_LIVED = [p.strip() for p in os.environ.get("HIVE_LONG_LIVED_ACTORS", "").split(",") if p.strip()]
# A silent owner's task, once escalated and left with it, is escalated again every check-in window only while the
# Floor shows the owner's model running (it is spending tokens without reporting on the task, so it should be loud).
# Otherwise only this long after, while the same silence lasts (from its last activity or its assignment): on
# 2026-11-26 the pop-os bots' gateway was down and five of their tasks were escalated every 30 min, 113 times in
# 10 h, each a chief-of-staff turn and a message to the operator saying the same thing, with nothing being spent.
# A Floor that doesn't answer, or has no data for the owner, keeps the check-in window (it might be spending).
STUCK_REMIND_S = float(os.environ.get("HIVE_STUCK_REMIND_HOURS", "12") or 12) * 3600
REVIEW_WAIT_S = int(os.environ.get("HIVE_REVIEW_WAIT_SECONDS", 7200))
# A long-lived reviewer reviews one result at a time, so a result can wait in its queue for hours. The wait is
# counted from when the reviewer starts that result, as the Floor shows it (hive-bridge, HIVE_FLOOR_URL, its beacons):
# while the Floor shows the reviewer reviewing another result, this one is queued, not late. A Floor that doesn't
# answer, or a reviewer it shows idle, can't run or offline, leaves the count from the assignment (or from when the
# result was last seen queued).
FLOOR_URL = os.environ.get("HIVE_FLOOR_URL", "http://127.0.0.1:8476").rstrip("/")
FLOOR_NOW: dict[str, dict] = {}    # actor -> the Floor's "now" for it, read once per tick
QUEUED: dict[str, float] = {}      # task -> when its result was last seen waiting behind another review
RETRY_AFTER_S = 900                 # an owner that can't run gets its first retry nudge after this long
RETRIED: set[str] = set()           # tasks given a retry nudge since this supervisor started (a resume restarts it)
CP_FILE = "route-checkpoint.json"
# What a checkpoint may change: facts the worker learns from the work. verification,
# consequence and leverage describe the task's stakes and stay as the chief of staff set them.
CP_FACTS = {"specification": ("explicit", "partial", "goal_only"), "scope": ("single", "few", "many")}
TIERS = ("light", "standard", "strong")


def log(msg: str) -> None:
    print(f"{dt.datetime.now(dt.timezone.utc):%Y-%m-%dT%H:%M:%SZ} {msg}", flush=True)


def hive(*args: str, check: bool = True) -> str:
    r = subprocess.run(["hive", *args], capture_output=True, text=True, env=ENV)
    if check and r.returncode != 0:
        raise RuntimeError(f"hive {' '.join(args[:2])}: {r.stderr.strip() or r.stdout.strip()}")
    return r.stdout


def git(*args: str) -> str:
    return subprocess.run(["git", "-C", str(WS), *args], check=True, capture_output=True, text=True).stdout


def setup() -> None:
    HOME.mkdir(parents=True, exist_ok=True)
    if not (WS / ".git").exists():
        subprocess.run(["git", "clone", "-q", str(hp.WORKSPACE_REPO), str(WS)], check=True)
        git("config", "user.name", f"supervisor ({hp.HIVE_ID})")
        git("config", "user.email", f"supervisor@{hp.HIVE_ID}.invalid")
    reg = json.loads(REGISTRY_SRC.read_text())
    reg["repositories"]["workspace"]["local_path"] = str(WS)
    (HOME / "registry.json").write_text(json.dumps(reg, indent=2))


def long_lived(actor: str | None) -> bool:
    import fnmatch
    return bool(actor) and any(fnmatch.fnmatchcase(actor, p) for p in LONG_LIVED)


def supervise_long_lived(t: dict, now: float, dry: bool) -> None:
    """The ladder for an agent that is talked to, never restarted: a late acceptance or a silence past the
    check-in gets MAX_NUDGES nudges, then an escalation to the chief of staff (`stuck`); an owner the Floor shows
    can't run gets one escalation and a retry nudge per check-in window instead; a result whose
    long-lived reviewer gives no verdict within REVIEW_WAIT_S is escalated too (`other`)."""
    task, ext = t["id"], t.get("ext") or {}
    lease = ext.get("lease") or {}
    if t["status"] == "in_review":
        rv = t.get("assigned_reviewer")
        if not rv or t.get("latest_review"):
            return
        hist = json.loads(hive("task", task))["events"]
        assigned = max((ts(e["recorded_at"]) for e in hist if e["type"] == "review.assigned"), default=None)
        # after an escalation (or its resolution) the reviewer gets a full window again, not a re-escalation
        # every pass while the same reviewer stays silent
        since = max([assigned or 0, last_escalation(hist)])
        doing = reviewing(rv)
        if doing and doing[0] != task:   # busy with another result: this one waits in its queue
            QUEUED[task] = now
            return
        started = doing[1] if doing else None
        since = max([since, QUEUED.get(task, 0), started or 0])
        if assigned and now - since > REVIEW_WAIT_S:
            waited = f"after {int((now - started) / 60)} min reviewing it" if started else \
                f"{int((now - since) / 60)} min after it could start"
            emit("task.escalated", task, {"to": "chief_of_staff", "code": "other",
                                          "reason": f"no verdict from {rv} {waited}"}, dry=dry)
        return
    if t["status"] == "assigned":
        limit, since = lease.get("accept_within_seconds"), ts(t.get("assigned_at"))
        what = "not accepted"
    else:
        limit, since = lease.get("checkin_every_seconds"), ts((t.get("last_activity") or {}).get("at")) or ts(t.get("assigned_at"))
        what = "no activity"
    if not limit or not since or now - since <= limit + GRACE:
        return
    down = cant_run(t.get("owner"))
    if down is not None:
        # An owner the Floor shows can't run (its model account at a limit, ...) can't answer a nudge, and a "stuck"
        # escalation every check-in window only spends the chief of staff's turns: on 11-09 M0 was escalated seven
        # times while ProtoMegaBot2's account was at its spend limit, each a cos turn on the shared account. One
        # escalation that says why; then quiet until the owner is active again (the Floor alerts the operators).
        hist = json.loads(hive("task", task))["events"]
        if last_escalation(hist) < since:   # not yet escalated (or resolved) since the owner's last activity
            emit("task.escalated", task, {"to": "chief_of_staff", "code": "stuck",
                                          "reason": f"{what} for {int((now - since) / 60)} min; {t.get('owner')} "
                                                    f"can't run: {down}"[:500]}, dry=dry)
        # A retry nudge, at most once per check-in window. An Iter bot whose model call hit a limit waits for a new
        # message, and the Floor shows it can't run until a turn works: on 12-23 ProtoMegaBot2 and ProtomegaTron sat
        # 2 h after the hive's pause ended, until cos posted on their threads. If the account has room again, the
        # nudge's turn works; if not, the call fails at once. Nudges cost no chief-of-staff turns, unlike the
        # escalations above. The first tick after this supervisor starts (hive-pause resume starts it) doesn't wait
        # out the window.
        down_since = (FLOOR_NOW.get(t.get("owner") or "") or {}).get("since")
        last_nudge = max((ts(e["recorded_at"]) for e in hist if e["type"] == "task.nudged"), default=0)
        if (down_since is None or now - down_since >= RETRY_AFTER_S) and (task not in RETRIED or now - last_nudge > limit):
            RETRIED.add(task)
            emit("task.nudged", task, {"reason": (f"{what} for {int((now - since) / 60)} min while the Floor showed you "
                                                  f"can't run ({down}); if your model has room again, go on: "
                                                  f"report or ask")[:REASON_MAX]}, dry=dry)
        return
    nudges = ext.get("nudges_since_activity", 0)
    if nudges < MAX_NUDGES:
        hist = json.loads(hive("task", task))["events"]
        last_nudge = max((ts(e["recorded_at"]) for e in hist if e["type"] == "task.nudged"), default=0)
        if now - last_nudge > limit:
            emit("task.nudged", task, {"reason": f"{what} for {int((now - since) / 60)} min "
                                                 f"(limit {limit // 60} min); report or ask"}, dry=dry)
        return
    hist = json.loads(hive("task", task))["events"]
    last, spend = last_escalation(hist), spending(t.get("owner"))
    # escalated or resolved within the check-in window: wait; already escalated in this silence and left with the
    # owner, whose model isn't running: wait STUCK_REMIND_S (a reassignment or the owner's activity starts a new
    # silence, and the ladder again)
    if now - last <= (max(limit, STUCK_REMIND_S) if last >= since and spend is False else limit):
        return
    running = (f"; the Floor shows its model running ({spend}), so it is spending tokens without reporting on this "
               "task") if spend else ""
    emit("task.escalated", task, {"to": "chief_of_staff", "code": "stuck",
                                  "reason": (f"{what} for {int((now - since) / 60)} min after {nudges} nudges; "
                                             f"{t.get('owner')} may need reassigning{running}")[:REASON_MAX]}, dry=dry)


def read_floor() -> None:
    """The Floor's "now" for every agent, once per tick; one that doesn't answer leaves nothing known."""
    FLOOR_NOW.clear()
    try:
        with urllib.request.urlopen(FLOOR_URL + "/api/bots", timeout=10) as r:
            FLOOR_NOW.update({b["id"]: b.get("now") or {} for b in json.load(r)["bots"]})
    except Exception as e:
        log(f"the Floor: {e}")


def reviewing(actor: str) -> tuple[str, float | None] | None:
    """(task, since) when the Floor shows the reviewer reviewing a result now, else None."""
    st = FLOOR_NOW.get(actor) or {}
    if st.get("state") != "review":
        return None
    m = re.match(r"^Reviewing (\S+)$", st.get("headline") or "")
    task = st.get("task") or (m.group(1) if m else None)
    return (task, st.get("since")) if task else None


def spending(actor: str | None) -> str | bool | None:
    """The Floor's headline when it shows the agent's model running now (spending tokens), False when it shows it
    not running, None when the Floor didn't answer or has no activity data for it."""
    st = FLOOR_NOW.get(actor or "")
    if not st or st.get("state") == "nodata":
        return None
    return (st.get("headline") or "active") if st.get("active") else False


def cant_run(actor: str | None) -> str | None:
    """Why, when the Floor shows the agent can't run now (e.g. "its model account hit a usage limit: ..."), else None."""
    st = FLOOR_NOW.get(actor or "") or {}
    return (st.get("detail") or "can't run") if st.get("state") == "cantrun" else None


def last_escalation(hist: list[dict]) -> float:
    """When the task was last escalated or had an escalation resolved (0 if never)."""
    return max((ts(e["recorded_at"]) or 0 for e in hist
                if e["type"] in ("task.escalated", "task.escalation_resolved")), default=0)


def ts(s: str | None) -> float | None:
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp() if s else None


def latest_attempt(task: str, prefix: str) -> tuple[int, int | None] | None:
    """(n, pid) of the task's latest attempt of this kind, from the launcher's pid files."""
    d = ROUTE / (f"{task}-review" if prefix == "review" else task)   # reviewers run in <task>-review
    best = None
    for p in d.glob(f"{prefix}.*.pid") if d.is_dir() else []:
        try:
            n = int(p.name.split(".")[1])
            pid = int(p.read_text().strip())
        except ValueError:
            continue
        if best is None or n > best[0]:
            best = (n, pid)
    return best


def alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except PermissionError:   # sudo, starting an agent user's container, runs as root
        pass
    except OSError:
        return False
    return not Path(f"/proc/{pid}/status").read_text().count("State:\tZ")


def descendants(pid: int) -> list[int]:
    """Every process below pid, children first found. Walks the tree rather than process groups:
    tools like `timeout` put their child in a group of its own (the sup-1-drill orphan)."""
    out, todo = [], [pid]
    while todo:
        r = subprocess.run(["pgrep", "-P", str(todo.pop())], capture_output=True, text=True)
        kids = [int(k) for k in r.stdout.split()]
        out += kids
        todo += kids
    return out


def stop(pid: int, container: str | None = None) -> None:
    """Stops the attempt: its container if it runs in one (everything in it goes with it),
    and its whole process tree on the host: the harness and anything it started.
    `container` is the launcher's "<user> <name>" ("-": the operator's own Podman)."""
    if container:
        user, _, name = container.rpartition(" ")
        cmd = (["podman"] if user in ("", "-")
               else ["sudo", "-n", "-u", user, "/usr/local/bin/hive-agent-podman"])
        subprocess.run([*cmd, "stop", "-t", "10", name], capture_output=True, check=False)
    for p in [*descendants(pid), pid]:
        try:
            os.kill(p, signal.SIGTERM)
        except OSError:
            pass


CAPACITY_SIGNS = ("out of credits", "session limit", "usage limit", "rate limit", "hit your limit", "spend limit",
                  "credit balance is too low", "quota", "insufficient_quota", "overloaded")


# A worker that hit a usage limit whose reset time its output gives (Claude Code: rate_limit_info.resetsAt) is restarted
# once the limit has reset, not at once: on 1-hive g0-2-train (2026-12-08) three restarts in six minutes all hit the
# same limit, the task was escalated as repeated_failure, and it then sat for 24 h after the limit had reset. Such a
# restart doesn't count against MAX_ATTEMPTS: the attempt didn't fail, the account was out. A reset further away
# than LIMIT_WAIT_MAX_S (a monthly cap) is left to the old ladder.
LIMIT_RESET = re.compile(rb'"resetsAt"\s*:\s*(\d{10})')
LIMIT_REASON = "the worker hit a usage limit; restarted after it reset"
LIMIT_WAIT_MAX_S = float(os.environ.get("HIVE_LIMIT_WAIT_HOURS", "48") or 48) * 3600
LIMIT_WAITING: dict[str, float] = {}   # task -> the reset it is waiting for (logged once)


def limit_resets_at(task: str, n: int) -> float | None:
    """When the usage limit that ended worker attempt n resets, from its output's tail; None if it doesn't say."""
    try:
        out = json.loads((ROUTE / task / f"worker.{n}.attempt.json").read_text()).get("output")
        tail = Path(out).read_bytes()[-20000:]
    except (OSError, ValueError, TypeError):
        return None
    # Claude Code reports every window it tracks (five-hour, seven-day...), each with its own resetsAt; only a window
    # whose status is "rejected" stopped the attempt. Taking the latest of all of them picked a seven-day window that
    # was still allowed, past LIMIT_WAIT_MAX_S, so g1-2-train (2026-12-18) was restarted three times into a five-hour
    # limit and escalated instead of waiting 38 minutes.
    def own_object(m):   # the text of the JSON object holding this resetsAt, as far as it has no nested braces
        before = re.split(rb"[{}]", tail[max(0, m.start() - 300):m.start()])[-1]
        after = re.split(rb"[{}]", tail[m.end():m.end() + 300])[0]
        return before + after
    hits = [(int(m.group(1)), own_object(m)) for m in LIMIT_RESET.finditer(tail)]
    rejected = [r for r, obj in hits if re.search(rb'"status"\s*:\s*"rejected"', obj)]
    found = [r for r, _ in hits]
    return float(max(rejected) if rejected else min(found)) if found else None


MAX_REVIEW_LIMITS = 3   # reviewer ends on a usage limit, for one result, before the operator hears


def failure_class(task: str, prefix: str, n: int) -> str:
    """Why the attempt's process ended, from the tail of its output: `capacity` for a
    usage or quota limit (so the router avoids that pool), else `interrupted`."""
    folder = f"{task}-review" if prefix == "review" else task
    try:
        out = json.loads((ROUTE / folder / f"{prefix}.{n}.attempt.json").read_text()).get("output")
        tail = Path(out).read_bytes()[-6000:].decode("utf-8", "replace").lower()
        err = Path(str(Path(out).with_suffix("")) + ".err")
        if err.exists():
            tail += err.read_bytes()[-2000:].decode("utf-8", "replace").lower()
    except (OSError, ValueError, TypeError):
        return "interrupted"
    return "capacity" if any(sign in tail for sign in CAPACITY_SIGNS) else "interrupted"


END_SIGNS = (   # (signs in the output's tail, why it ended, for the record), first match wins
    (("exiting on signal 15", "signal: terminated", "sigterm"), "it was stopped from outside (SIGTERM), "
     "e.g. a host, service or container restart"),
    (("exiting on signal 9", "signal: killed", "sigkill", "out of memory", "oom"), "it was killed (SIGKILL or out of memory)"),
    (("connection timed out", "error sending request", "stream disconnected", "connection reset",
      "connection refused", "network is unreachable", "timed out waiting", "econnreset", "etimedout"),
     "it lost its connection to the model provider or the host"),
)
REVIEW_CAP_S = 90 * 60   # launch-task.sh: timeout 90m on a reviewer
# Podman refusing the task's container: the agent never starts, its output is empty and the error is only in the
# .err file. Matched there, and only on a short attempt (an agent's own output may run nested Podman).
START_SIGNS = ("oci runtime", "crun:", "runc:", "error: preparing container", "error: creating container",
               "error: unable to start container")


def end_reason(task: str, prefix: str, n: int) -> str:
    """Why an attempt's process ended, in words for the record (task.escalated reason), so the chief
    of staff can say why without host access. From its output's tail and how long it ran; never
    quotes the output itself."""
    folder = f"{task}-review" if prefix == "review" else task
    try:
        out = Path(json.loads((ROUTE / folder / f"{prefix}.{n}.attempt.json").read_text())["output"])
        started = (ROUTE / folder / f"{prefix}.{n}.pid").stat().st_mtime
        ran = int(out.stat().st_mtime - started)
        tail = out.read_bytes()[-6000:].decode("utf-8", "replace").lower()
        err = Path(str(out.with_suffix("")) + ".err")
        errtail = err.read_bytes()[-2000:].decode("utf-8", "replace").lower() if err.exists() else ""
        tail += errtail
    except (OSError, ValueError, TypeError, KeyError):
        return "its output can't be read"
    if ran < 180 and any(sign in errtail for sign in START_SIGNS):
        gpu = " (the host's NVIDIA GPU setup: a driver update needing a reboot?)" if "nvidia" in errtail else ""
        why = f"its container failed to start{gpu}: Podman/crun refused it (host log: {err})"
    elif any(sign in tail for sign in CAPACITY_SIGNS):
        why = "it hit a usage or quota limit"
    elif prefix == "review" and ran >= REVIEW_CAP_S - 120:
        why = "it reached the 90-minute review limit"
    else:
        why = next((w for signs, w in END_SIGNS if any(x in tail for x in signs)),
                   f"its output doesn't say why (host log: {out})")
    return f"{why}; it ran {ran // 60} min"


def pin_path(pin: dict) -> str:
    """A pin's path; a pin of a whole commit (R0 format 2 allows it) has none."""
    return pin.get("path") or f"(the whole commit {pin.get('commit_oid', '?').split(':', 1)[-1][:12]})"


def supplied_facts(task: str) -> str | None:
    """The facts the chief of staff supplied at the task's first routed work launch: they describe
    the task. A later hand launch for one step (e.g. only posting a result) may supply narrower
    facts, which must not set the tier of the next full attempt."""
    log_path = ROOT / "route-log.jsonl"
    facts = None
    if log_path.exists():
        for line in log_path.read_text().splitlines():
            try:
                e = json.loads(line)
            except ValueError:
                continue
            dec = (e.get("data") or {}).get("decision") or {}
            # Only the task's own work attempts: a review's facts include kind=review.
            if e.get("type") == "route.decided" and dec.get("task") == task and ".review." not in str(dec.get("attempt", "")):
                f = {k: v["value"] for k, v in (dec.get("facts") or {}).items()
                     if isinstance(v, dict) and v.get("source") == "supplied" and k != "kind"}
                facts = facts or f or None
    return json.dumps(facts) if facts else None


def checkpoints(task: str) -> list[dict]:
    """The task's accepted routing checkpoints, oldest first."""
    p = ROUTE / task / "checkpoints.jsonl"
    return [json.loads(line) for line in p.read_text().splitlines() if line.strip()] if p.exists() else []


def route_env(task: str) -> dict:
    """ROUTE_FACTS and ROUTE_HINT for the task's next attempt: the first supplied facts with each
    accepted checkpoint's facts applied in order, and the latest checkpoint's hint (an `up`
    checkpoint's hint holds until a later `down` one)."""
    base = supplied_facts(task)
    facts = json.loads(base) if base else {}
    cps = checkpoints(task)
    for cp in cps:
        facts.update(cp.get("facts") or {})
    env = {"ROUTE_FACTS": json.dumps(facts)} if facts else {}
    if cps and cps[-1].get("hint"):
        env["ROUTE_HINT"] = json.dumps(cps[-1]["hint"])
    return env


def take_checkpoint(t: dict, n: int, since: float, events: list[dict], dry: bool) -> dict | None:
    """The worker's routing checkpoint request from attempt n, if valid. Moves the request out of
    the worker's folder either way, so it's read once."""
    task = t["id"]
    src = ROOT / task / CP_FILE
    if not src.is_file() or src.stat().st_mtime < since - 5:
        return None
    problem, cp = None, None
    try:
        req = json.loads(src.read_text())
    except (OSError, ValueError) as e:
        req, problem = {}, f"unreadable ({e})"
    if not problem and not isinstance(req, dict):
        problem = "not a JSON object"
    if not problem:
        direction, reason = req.get("direction"), req.get("reason")
        if direction not in ("down", "up"):
            problem = "direction must be down or up"
        elif not isinstance(reason, str) or not reason.strip() or len(reason) > 300:
            problem = "a one-line reason (at most 300 characters) is required"
        elif len(checkpoints(task)) >= MAX_CHECKPOINTS:
            problem = f"the task already made {MAX_CHECKPOINTS} checkpoints"
        elif not any(e["type"] == "task.reported" and e["actor"]["id"] == t["owner"]
                     and (ts(e["recorded_at"]) or 0) >= since for e in events):
            problem = "no report on the record from this attempt (the handoff)"
        elif direction == "down":
            facts = req.get("facts") if isinstance(req.get("facts"), dict) else {}
            bad = [k for k, v in facts.items() if k not in CP_FACTS or v not in CP_FACTS[k]]
            if bad or not facts:
                problem = (f"facts may only set {', '.join(CP_FACTS)}" if bad
                           else "a down checkpoint names the facts that changed")
            else:
                cp = {"attempt": n, "direction": "down", "reason": reason.strip(), "facts": facts}
        else:
            if req.get("tier") not in TIERS:
                problem = f"tier must be one of {', '.join(TIERS)}"
            else:
                cp = {"attempt": n, "direction": "up", "reason": reason.strip(),
                      "hint": {"tier": req["tier"], "reason": f"worker checkpoint: {reason.strip()}"}}
    if dry:
        log(f"DRY checkpoint {task}: {cp or problem}")
        return cp
    src.rename(ROUTE / task / f"checkpoint.{n}.json")
    if cp is None:
        log(f"checkpoint {task} ignored: {problem}")
        return None
    cp["at"] = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with open(ROUTE / task / "checkpoints.jsonl", "a") as f:
        f.write(json.dumps(cp) + "\n")
    return cp


def emit(etype: str, task: str, data: dict, refs: list[str] = (), dry: bool = False, on: str = "task") -> None:
    args = ["emit", etype, f"--{on}", task, "--data", json.dumps(data)]
    for r in refs:
        args += ["--ref", r]
    if on == "task" and not dry:   # the event it responds to (record A5 cause), as the sidecars name theirs
        args = auto_cause.with_cause("hive", args, env=ENV)
    if dry:
        log(f"DRY {etype} {task} {data}")
        return
    ev = json.loads(hive(*args))
    log(f"{etype} {task} at position {ev['position']}")


def review_sent_back(t: dict, events: list[dict]) -> bool:
    """Whether the worker's attempt ended because a review failed its result: a failed (or
    needs_information) review with no restart after it. latest_review keeps the last verdict until a
    new result is reviewed, so once the supervisor has restarted the worker for it, a later attempt that
    ends without a result is classed by how it ended (checkpoint, capacity, no result), not as another
    failed check. Otherwise each such end counted as a failed review, pushing the route up a tier
    (hive-route F8) and using up the attempts (1-hive ref-2-ladder, 2026-11-05: one failed review,
    three restarts all called "the independent review sent the result back")."""
    lr = t.get("latest_review") or {}
    if lr.get("verdict") not in ("failed", "needs_information"):
        return False
    restarted = max((e["position"] for e in events if e["type"] == "task.restarted"), default=0)
    return lr.get("position", 0) > restarted


def restart_request(hist: list[dict]) -> dict | None:
    """The operator's latest request for a fresh attempt (`op restart`): a task.escalation_resolved signed by
    the operator whose resolution starts with RESTART_PREFIX. Only the supervisor may emit task.restarted,
    and after a repeated_failure the task had no way back: reassigning it to the worker that owns it is refused
    (INVALID_ASSIGNEE), and resolving the escalation got it escalated again at once (1-hive best-1-adopt-screen,
    2026-11-10: the chief of staff cancelled it and opened a new task instead). Only the operator's counts:
    repeated_failure is the operator's interrupt (PLAN D15)."""
    return next((e for e in reversed(hist) if e["type"] == "task.escalation_resolved"
                 and (e.get("actor") or {}).get("class") == "operator"
                 and str((e.get("data") or {}).get("resolution", "")).startswith(RESTART_PREFIX)), None)


def host_restart_request(task: str) -> dict | None:
    """The operator's request for a fresh attempt on a task with no open escalation (`op restart` writes it:
    the record has no operator event for that). Without it, the only way to move a running task to another
    model was to stop its container by hand, and the record then said its worker ended without a result
    (1-hive tune-1, 2026-11-11, moved to Opus after the operator set a goal override)."""
    try:
        req = json.loads((ROUTE / task / RESTART_FILE).read_text())
        return req if isinstance(req, dict) and isinstance(req.get("at"), (int, float)) else None
    except (OSError, ValueError):
        return None


def operator_restart(hist: list[dict]) -> dict | None:
    """The task.restarted that began the operator's latest fresh attempt: the first after an `op restart`
    resolution, or one whose reason says so (a request without an escalation leaves only that)."""
    req = restart_request(hist)
    restarts = [e for e in hist if e["type"] == "task.restarted"]
    marks = [e for e in restarts if str((e.get("data") or {}).get("reason", "")).startswith(OPERATOR_RESTART)]
    if req:
        marks += [e for e in restarts if e["position"] > req["position"]][:1]
    return max(marks, key=lambda e: e["position"], default=None)


def attempts_used(t: dict, hist: list[dict]) -> int:
    """The attempts that count against MAX_ATTEMPTS. Routing checkpoints don't count; after the operator's
    fresh attempt (`op restart`) the count starts again: that restart is attempt 1."""
    attempt = (t.get("ext") or {}).get("attempt", 1)
    cps = checkpoints(t["id"])
    mark = operator_restart(hist)
    if mark:
        attempt -= 1 + sum(1 for e in hist if e["type"] == "task.restarted" and e["position"] < mark["position"])
        at = ts(mark["recorded_at"]) or 0
        cps = [c for c in cps if (ts(c.get("at")) or 0) > at]
    after = mark["position"] if mark else 0
    free = sum(1 for e in hist if e["type"] == "task.restarted" and e["position"] > after
               and str((e.get("data") or {}).get("reason", "")).startswith((LIMIT_REASON, HANDOFF_REASON)))
    return attempt - len(cps) - free


def handoff(t: dict, hist: list[dict], since: float) -> bool:
    """Whether the attempt that began at `since` ended on purpose for a fresh context: the owner's last event in it
    is a checkpoint report (task.reported, kind checkpoint), and fewer than MAX_HANDOFFS such free restarts have
    happened since the task's latest result. 1-hive r3-d2-log (2026-12-18): a worker posted three results in one
    attempt, then a checkpoint saying it would restart for a fresh context, and ended; that end was counted as its
    fourth failed attempt and escalated to the operator, and the task sat for 22 hours."""
    owner = t.get("owner")
    mine = [e for e in hist if (e.get("actor") or {}).get("id") == owner and (ts(e.get("recorded_at")) or 0) >= since - 5
            and str(e.get("type", "")).startswith("task.")]
    if not mine or mine[-1]["type"] != "task.reported" or (mine[-1].get("data") or {}).get("kind") != "checkpoint":
        return False
    mark = operator_restart(hist)
    handoffs = [e["position"] for e in hist if e["type"] == "task.restarted"
                and e["position"] > (mark["position"] if mark else 0)
                and str((e.get("data") or {}).get("reason", "")).startswith(HANDOFF_REASON)]
    last_result = max((e["position"] for e in hist if e["type"] == "task.result_posted"), default=0)
    return len(handoffs) < MAX_HANDOFFS_TOTAL and sum(1 for p in handoffs if p > last_result) < MAX_HANDOFFS


def verdict_is_recent(t: dict, now: float, every: int) -> bool:
    """A worker that waited in its own session for its review (worker contract, "Lifecycle" 6; R5) was quiet on
    the record by design while the reviewer worked: after a verdict it hasn't acted on yet, its silence counts
    from the verdict, not from the result it posted. Otherwise a review longer than the check-in interval got
    the worker nudged, and after two nudges stopped, just as the verdict reached it."""
    lr = t.get("latest_review") or {}
    if not lr or lr.get("position", 0) <= ((t.get("last_activity") or {}).get("position") or 0):
        return False
    hist = json.loads(hive("task", t["id"]))["events"]
    at = next((ts(e["recorded_at"]) for e in hist if e["position"] == lr["position"]), None)
    return bool(at) and now - at <= every + GRACE


def reviewed_since_assigned(hist: list[dict]) -> bool:
    """Whether a verdict was recorded after the latest review assignment (a review asked for again by hand,
    `op review`, may follow an earlier verdict on the same result)."""
    asg = max((e["position"] for e in hist if e["type"] == "review.assigned"), default=0)
    return any(e["type"] == "review.recorded" and e["position"] > asg for e in hist)


def restart(t: dict, events: list[dict], reason: str, cls: str, dry: bool) -> None:
    task, attempt = t["id"], (t.get("ext") or {}).get("attempt", 1)
    reports = [pin_path(r["pin"]) for e in events if e["type"] == "task.reported" for r in e.get("refs", [])]
    reviews = [e for e in events if e["type"] == "review.recorded"]
    last_review = reviews[-1] if reviews and (reviews[-1].get("data") or {}).get("verdict") != "passed" else None
    review_note = ""
    if last_review:
        rp = next((pin_path(r["pin"]) for r in last_review.get("refs", []) if r["rel"] == "review"), None)
        review_note = (f"\n**The independent review of your last result said `{last_review['data']['verdict']}`.** "
                       f"Read it first and address every finding: `{{DIR}}/workspace/{rp}` (pull the workspace). "
                       "Then post a new result.\n")
    checkpoint_note = ("\n**This is a routing checkpoint, not a failure:** the previous attempt asked to be routed "
                       "again, so this attempt may run on another model. Your latest report is the handoff: "
                       "continue from it.\n") if cls == "checkpoint" else (
        "\n**This is the fresh context you asked for, not a failure:** your previous attempt ended after a checkpoint "
        "report. That report is the handoff: continue from it.\n" if reason.startswith(HANDOFF_REASON) else "")
    project = t.get("project") or (os.environ.get("HIVE_DEFAULT_REPO") or "mtg-player")
    rel = f"projects/{project}/runs/{task}/restart-{attempt + 1}.md"
    body = f"""# Restart context: {task}, attempt {attempt + 1}

Written by the supervisor from the record at {dt.datetime.now(dt.timezone.utc):%Y-%m-%d %H:%M} UTC.

You are **{t['owner']}**, restarted by the supervisor on task **{task}** ("{t['title']}", goal `{t.get('goal')}`).
**Why:** {reason}.
{review_note}{checkpoint_note}
Your earlier work is intact: your branch and task folder `{{DIR}}` (clones, hive.env, contract) are as you left them.

Read, in order:
1. `{{DIR}}/WORKER-CONTRACT.md`, especially "Running mode" (never wait on background processes; long runs are task jobs).
2. Your order: `{{DIR}}/workspace/{pin_path(t['order'])}`.
3. Your latest reports, which say where you were:
{chr(10).join(f"   - `{{DIR}}/workspace/{p}`" for p in dict.fromkeys(reports[-3:])) or "   - (none posted)"}

Then: `source {{DIR}}/hive.env`, pull the workspace, post a checkpoint that says you were restarted, and finish the order. After posting your result, wait for its review in this session: `python3 {{DIR}}/review-wait.py {task}` (contract, "Lifecycle" 6). Stop anything left running from the previous attempt (containers, games) before starting new ones, except task jobs: `{{DIR}}/hive-job list` shows them, and one still running is yours to keep (contract, "Running mode").
"""
    if dry:
        log(f"DRY restart {task} ({cls}): {reason}")
        return
    git("pull", "-q", "--rebase")
    path = WS / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body)
    git("add", rel)
    git("commit", "-q", "-m", f"{task}: restart context, attempt {attempt + 1}")
    git("push", "-q", "origin", "HEAD")
    pin = HOME / f"{task}-restart-{attempt + 1}.pin"
    subprocess.run(["hive-pin", "mint", "workspace", rel, "--output", str(pin)], check=True,
                   capture_output=True, env=ENV)
    # The record caps a reason at 500 characters; the context above keeps all of it. Unclipped, a long
    # `op restart` note (op allows 500, the prefix adds 40) was refused on every tick, its worker already
    # stopped (1-hive value-1, 2026-11-11).
    emit("task.restarted", task, {"reason": reason[:REASON_MAX]}, [f"context={pin}"])
    env = {**os.environ, "ROUTE_LAST_CLASS": cls, **route_env(task)}
    r = subprocess.run([str(LAUNCH), "worker", task, t["owner"], str(path)], capture_output=True, text=True, env=env)
    log(f"relaunch {task}: rc={r.returncode} {r.stdout.strip()} {r.stderr.strip()[-300:]}")
    if r.returncode != 0:
        emit("task.escalated", task, {"to": "chief_of_staff", "code": "other",
                                      "reason": f"restart launch failed (rc {r.returncode}): {r.stderr.strip()[-200:]}"})


def handled(task: str, esc: dict) -> bool:
    """The chief of staff has acted on the task since the escalation was raised, or, for a
    reviewer that ended without a verdict, a review has since been recorded."""
    events = json.loads(hive("task", task))["events"]
    reviewer_died = str(esc.get("reason", "")).startswith("reviewer ")
    return any(e["position"] > esc.get("position", 0)
               and (e["actor"]["class"] in ("chief_of_staff", "operator")
                    or (reviewer_died and e["type"] == "review.recorded"))
               for e in events)


def never_launched(t: dict, now: float, dry: bool) -> None:
    """A worker task assigned but never launched: escalate it to the chief of staff, with the launcher's
    reason when the dispatcher kept one (REFUSED). A refusal is escalated at once; with none, only past
    the acceptance window. After an escalation or its resolution, the clock starts again."""
    task, accept = t["id"], ((t.get("ext") or {}).get("lease") or {}).get("accept_within_seconds") or 0
    try:
        refusal = json.loads(REFUSED.read_text()).get(task)
    except (OSError, ValueError):
        refusal = None
    assigned = ts(t.get("assigned_at")) or now
    if not refusal and now - assigned <= accept + GRACE:
        return
    since = max(assigned, last_escalation(json.loads(hive("task", task))["events"]))
    if refusal and refusal["at"] < since or not refusal and now - since <= accept + GRACE:
        return
    reason = (f"the worker can't be launched; fix it (an order: push the fix, the launcher pulls it), then resolve "
              f"this escalation. Launcher (rc {refusal['rc']}): {refusal['reason'][-280:]}"
              if refusal else f"assigned {int((now - assigned) / 60)} min ago and never launched (no attempt in the task folder)")
    emit("task.escalated", task, {"to": "chief_of_staff", "code": "stuck", "reason": reason[:500]}, dry=dry)


BUDGETS = HOME / "budget-escalated.json"   # goal -> the budget it was last escalated for
# A cost's usd_micros is the harness's list-price estimate of the run (Claude Code's total_cost_usd), whether it ran
# on a subscription or an API key; only ext.cost.api (record A9) is billed per token. Say so where it's shown.
BUDGET_LABELS = {"usd_micros": "usd_micros (list-price estimate, not billed spend)"}


def check_budgets(state: dict, now: float, dry: bool) -> None:
    """Escalate each active goal past a budget dimension to the operator, once per budget."""
    try:
        done = json.loads(BUDGETS.read_text())
    except (OSError, ValueError):
        done = {}
    for g in state.get("goals", {}).values():
        budget = g.get("budget") or {}
        if g["status"] != "active" or not budget or g.get("escalation") or done.get(g["id"]) == budget:
            continue
        spent = {**(g.get("spent") or {}), "wall_clock_seconds": int(now - (ts(g.get("approved_at")) or now))}
        over = [f"{BUDGET_LABELS.get(k, k)} {spent.get(k, 0)} of {v}" for k, v in budget.items() if spent.get(k, 0) > v]
        if not over:
            continue
        emit("goal.escalated", g["id"], {"to": "operator", "code": "budget_exceeded",
                                         "reason": "over budget: " + ", ".join(over)}, dry=dry, on="goal")
        if not dry:
            done[g["id"]] = budget
            BUDGETS.write_text(json.dumps(done))


def tick(dry: bool) -> None:
    state = json.loads(hive("state"))
    now = time.time()
    if LONG_LIVED:
        read_floor()
    for task in [k for k, at in QUEUED.items() if now - at > 2 * 86400]:   # long gone
        QUEUED.pop(task, None)
    check_budgets(state, now, dry)
    try:   # task jobs (jobs.py): start what workers asked for, notice ends, stop those of closed tasks
        jobs.sweep(state.get("tasks", {}), dry)
    except Exception as e:
        log(f"jobs: {e!r}")
    for t in state.get("tasks", {}).values():
        try:   # one task's failure is logged, never stops the others
            supervise(t, now, dry)
        except Exception as e:
            log(f"{t['id']}: {e!r}")


def supervise(t: dict, now: float, dry: bool) -> None:
    ext = t.get("ext") or {}
    if t["status"] not in ("assigned", "in_progress", "in_review"):
        return
    esc = ext.get("escalation")
    if esc and not handled(t["id"], esc):
        return
    task = t["id"]
    if long_lived(t.get("assigned_reviewer") if t["status"] == "in_review" else t.get("owner")):
        supervise_long_lived(t, now, dry)
        return
    if t["status"] == "in_review":
        rv = t.get("assigned_reviewer")
        att = latest_attempt(task, "review")
        if rv and att and not alive(att[1]):
            hist = json.loads(hive("task", task))["events"]
            if reviewed_since_assigned(hist):
                return
            assigned =max((ts(e["recorded_at"]) for e in hist if e["type"] == "review.assigned"), default=0)
            pid_time = (ROUTE / f"{task}-review" / f"review.{att[0]}.pid").stat().st_mtime
            if pid_time >= assigned - 60 and failure_class(task, "review", att[0]) == "capacity":
                # The dispatcher relaunches it; tell the operator only when it keeps happening.
                ends = [n for n in range(att[0] + 1)
                        if (ROUTE / f"{task}-review" / f"review.{n}.pid").exists()
                        and (ROUTE / f"{task}-review" / f"review.{n}.pid").stat().st_mtime >= assigned - 60
                        and failure_class(task, "review", n) == "capacity"]
                if len(ends) >= MAX_REVIEW_LIMITS:
                    emit("task.escalated", task, {"to": "operator", "code": "other",
                                                  "reason": f"reviewer {rv} hit a usage or quota limit {len(ends)} "
                                                            "times on this result; check the model accounts"}, dry=dry)
            elif pid_time >= assigned - 60:   # this review's process, not an older one
                emit("task.escalated", task, {"to": "chief_of_staff", "code": "other",
                                              "reason": f"reviewer {rv}'s process ended without a verdict: "
                                                        f"{end_reason(task, 'review', att[0])}"[:500]}, dry=dry)
        return
    every = (ext.get("lease") or {}).get("checkin_every_seconds")
    if not every:
        return
    att = latest_attempt(task, "worker")
    if att is None:
        if t["status"] == "assigned" and t.get("owner", "").startswith("worker."):
            never_launched(t, now, dry)
        return   # otherwise launched by hand, not by the launcher: nothing to act on
    n, pid = att
    last = ts((t.get("last_activity") or {}).get("at")) or ts(t.get("assigned_at")) or now
    pid_start = (ROUTE / task / f"worker.{n}.pid").stat().st_mtime
    since = max(last, pid_start)
    hist = json.loads(hive("task", task))["events"]
    req = restart_request(hist)
    if req and any(e["type"] == "task.restarted" and e["position"] > req["position"] for e in hist):
        req = None   # already acted on
    hreq = host_restart_request(task)
    if hreq and hreq["at"] <= pid_start:   # asked before this attempt began: an attempt has started since
        (ROUTE / task / RESTART_FILE).unlink(missing_ok=True)
        hreq = None
    if req or hreq:
        if alive(pid):
            if not dry:
                cf = ROUTE / task / f"worker.{n}.container"
                stop(pid, cf.read_text().strip() if cf.exists() else None)
                time.sleep(5)
            cls = "interrupted"
        else:
            cls = "failed_check" if review_sent_back(t, hist) else failure_class(task, "worker", n)
        note = (req["data"]["resolution"][len(RESTART_PREFIX):] if req else str(hreq.get("note") or "")).strip()
        restart(t, hist, OPERATOR_RESTART + (f": {note}" if note else ""), cls, dry)
        if hreq and not dry:
            (ROUTE / task / RESTART_FILE).unlink(missing_ok=True)
        return
    used = attempts_used(t, hist)
    if not alive(pid):
        if now - pid_start < 120:
            return
        sent_back = review_sent_back(t, hist)
        if not sent_back:
            cp = take_checkpoint(t, n, pid_start, hist, dry)
            if cp:
                restart(t, hist, f"the worker asked to be routed again ({cp['direction']}): {cp['reason']}",
                        "checkpoint", dry)
                return
        # A usage limit with a known reset: wait for it, then restart (not a failed attempt).
        if not sent_back and failure_class(task, "worker", n) == "capacity":
            reset = limit_resets_at(task, n)
            if reset and reset > pid_start and reset - now <= LIMIT_WAIT_MAX_S:
                if now < reset + 60:
                    if LIMIT_WAITING.get(task) != reset:
                        log(f"{task}: worker {n} hit a usage limit; restarting it after the reset at "
                            f"{dt.datetime.fromtimestamp(reset, dt.timezone.utc):%Y-%m-%d %H:%M} UTC")
                        LIMIT_WAITING[task] = reset
                    return
                LIMIT_WAITING.pop(task, None)
                restart(t, hist, f"{LIMIT_REASON} at "
                                 f"{dt.datetime.fromtimestamp(reset, dt.timezone.utc):%Y-%m-%d %H:%M} UTC", "interrupted", dry)
                return
        # A worker that ended on purpose after a checkpoint report, for a fresh context: not a failed attempt
        # (bounded by MAX_HANDOFFS between results). Not when it ended on a usage limit: that has its own ladder.
        # After reviews that didn't pass (review-wait.py exit 11) it stays a failed check for routing, so the next
        # attempt may go to a stronger model, as the contract says.
        if failure_class(task, "worker", n) != "capacity" and handoff(t, hist, pid_start):
            restart(t, hist, HANDOFF_REASON, "failed_check" if sent_back else "interrupted", dry)
            return
        # Checkpoints are not failed attempts.
        if used >= MAX_ATTEMPTS:
            emit("task.escalated", task, {"to": "operator", "code": "repeated_failure",
                                          "reason": f"{used} attempts; the last worker process ended without a "
                                                    f"result. A fresh attempt: op restart {task} [note]"[:500]}, dry=dry)
            return
        cls = failure_class(task, "worker", n)
        why = ("the worker hit a usage or quota limit" if cls == "capacity"
               else f"the worker's process ended without posting a result: {end_reason(task, 'worker', n)}")
        if sent_back:
            cls, why = "failed_check", "the independent review sent the result back"
        restart(t, hist, why, cls, dry)
        return
    if now - since <= every + GRACE:
        return
    if verdict_is_recent(t, now, every):
        return
    nudges = ext.get("nudges_since_activity", 0)
    if nudges < MAX_NUDGES:
        last_nudge = max((ts(e["recorded_at"]) for e in hist if e["type"] == "task.nudged"), default=0)
        if now - last_nudge > every:
            emit("task.nudged", task, {"reason": f"no activity for {int((now - since) / 60)} min "
                                                 f"(check-in every {every // 60} min); worker process alive"}, dry=dry)
        return
    if used >= MAX_ATTEMPTS:
        emit("task.escalated", task, {"to": "chief_of_staff", "code": "stuck",
                                      "reason": f"silent after {nudges} nudges and {used} attempts"}, dry=dry)
        return
    if not dry:
        cf = ROUTE / task / f"worker.{n}.container"
        stop(pid, cf.read_text().strip() if cf.exists() else None)
        time.sleep(5)
    restart(t, hist, f"silent for {int((now - since) / 60)} min after {nudges} nudges", "stalled", dry)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--interval", type=int, default=60)
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    setup()
    log(f"supervisor up (interval {a.interval}s{', dry run' if a.dry_run else ''})")
    while True:
        try:
            tick(a.dry_run)
        except Exception as e:   # one bad tick must not stop supervision
            log(f"tick failed: {e}")
        if a.once:
            return
        time.sleep(a.interval)


if __name__ == "__main__":
    sys.exit(main())
