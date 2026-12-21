#!/usr/bin/env python3
"""A worker that ends its attempt on purpose after a checkpoint report, for a fresh context, is restarted without
using up an attempt, at most MAX_HANDOFFS times between two results and MAX_HANDOFFS_TOTAL in all. 1-hive r3-d2-log
(2026-12-18): the worker posted three results in one attempt, got review-wait.py's exit 11 (two reviews that didn't
pass), posted a checkpoint report and ended, as the contract says; the supervisor counted that end as its fourth
failed attempt and escalated it to the operator, and the task sat for 22 hours.

Also: a goal's budget alert calls usd_micros a list-price estimate, not spend (only record A9's `api` is billed)."""
import datetime as dt, importlib.util, json, os, sys, tempfile, time
from pathlib import Path

os.environ.pop("HIVE_LONG_LIVED_ACTORS", None)
os.environ["HIVE_WORK_DIR"] = tempfile.mkdtemp()
HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))
spec = importlib.util.spec_from_file_location("supervisor", HERE / "supervisor.py")
sup = importlib.util.module_from_spec(spec); sys.modules["supervisor"] = sup; spec.loader.exec_module(sup)
sup.log = lambda msg: None
sup.jobs.log = lambda msg: None

NOW = time.time()
iso = lambda s_ago: dt.datetime.fromtimestamp(NOW - s_ago, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
TASK, OWNER = "r3-d2-log", "worker.claude.1"
R = sup.ROUTE / TASK
R.mkdir(parents=True, exist_ok=True)
pid = R / "worker.3.pid"
pid.write_text("999999")
ATTEMPT_START = 4000   # seconds ago
os.utime(pid, (NOW - ATTEMPT_START, NOW - ATTEMPT_START))

HIST: list[dict] = []
sup.hive = lambda *a, **k: json.dumps({"events": HIST})
sup.latest_attempt = lambda task, role: (3, 999999)
sup.take_checkpoint = lambda *a, **k: None
sup.alive = lambda p: False
sup.failure_class = lambda task, prefix, n: "interrupted"
restarts, emitted = [], []
sup.restart = lambda t, hist, reason, cls, dry: restarts.append((reason, cls))
sup.emit = lambda typ, task, data, *a, **k: emitted.append((typ, data))


def ev(pos, typ, ago, actor="supervisor", cls="supervisor", **data):
    return {"position": pos, "type": typ, "recorded_at": iso(ago), "actor": {"id": actor, "class": cls}, "data": data}


def worker(pos, typ, ago, **data):
    return ev(pos, typ, ago, actor=OWNER, cls="agent", **data)


# r3-d2-log as it happened: attempt 1, then three restarts (a usage limit without a wait, a failed review, a usage
# limit); attempt 4 posted three results, each failed in review, then a checkpoint report, and ended.
BASE = [worker(3622, "task.accepted", 30000),
        ev(3625, "task.restarted", 29000, reason="the worker hit a usage or quota limit"),
        worker(3641, "task.result_posted", 20000),
        ev(3666, "review.recorded", 5000, actor="reviewer.claude.1", cls="agent", verdict="failed"),
        ev(3667, "task.restarted", 4100, reason="the independent review sent the result back"),
        ev(3670, "task.restarted", ATTEMPT_START, reason="the worker hit a usage or quota limit"),
        worker(3673, "task.reported", 3200, kind="checkpoint"),
        worker(3674, "task.result_posted", 3150),
        ev(3678, "review.recorded", 2500, actor="reviewer.codex.1", cls="agent", verdict="failed"),
        worker(3679, "task.result_posted", 2000),
        ev(3682, "review.recorded", 1500, actor="reviewer.codex.1", cls="agent", verdict="failed"),
        worker(3683, "task.result_posted", 1300),
        ev(3686, "review.recorded", 600, actor="reviewer.codex.1", cls="agent", verdict="failed"),
        worker(3687, "task.reported", 560, kind="checkpoint")]
t = {"id": TASK, "status": "in_progress", "owner": OWNER, "title": "R3 D2", "goal": "r3-d2-d3",
     "last_activity": {"position": 3687, "at": iso(560)},
     "latest_review": {"position": 3686, "verdict": "failed"},
     "ext": {"lease": {"checkin_every_seconds": 1800}, "attempt": 4, "escalation": None}}

HIST[:] = list(BASE)
assert sup.attempts_used(t, HIST) == 4
sup.supervise(t, NOW, dry=False)
assert not emitted, emitted                                 # before: repeated_failure to the operator
assert restarts == [(sup.HANDOFF_REASON, "failed_check")], restarts   # after failed reviews: may go up a tier

# That restart doesn't count: attempt 5 still has 4 used.
HIST.append(ev(3688, "task.restarted", 500, reason=sup.HANDOFF_REASON))
t5 = {**t, "ext": {**t["ext"], "attempt": 5}}
assert sup.attempts_used(t5, HIST) == 4, sup.attempts_used(t5, HIST)

# No failed review pending (a fresh context in the middle of work): restarted as interrupted, route kept.
restarts.clear()
HIST[:] = [e for e in BASE if e["type"] != "review.recorded" or e["position"] < 3670]
tq = {**t, "latest_review": {"position": 3666, "verdict": "failed"}}   # older than the last restart: not sent back
sup.supervise(tq, NOW, dry=False)
assert restarts == [(sup.HANDOFF_REASON, "interrupted")] and not emitted, (restarts, emitted)

# The owner's last event in the attempt isn't a checkpoint (a progress report after it): the old ladder.
restarts.clear()
HIST[:] = BASE + [worker(3690, "task.reported", 300, kind="progress")]
sup.supervise(t, NOW, dry=False)
assert not restarts and emitted and emitted[0][1]["code"] == "repeated_failure", (restarts, emitted)
emitted.clear()

# A checkpoint from an earlier attempt only (none in this one): the old ladder.
HIST[:] = [e for e in BASE if e["position"] != 3687]
HIST.append(worker(3687, "task.result_posted", 560))
sup.supervise(t, NOW, dry=False)
assert not restarts and emitted, (restarts, emitted)
emitted.clear()

# Bounded: two hand-offs since the latest result already -> the third end counts as a failed attempt.
HIST[:] = BASE + [ev(3688, "task.restarted", 3900, reason=sup.HANDOFF_REASON),
                  ev(3689, "task.restarted", 3800, reason=sup.HANDOFF_REASON)]
t6 = {**t, "ext": {**t["ext"], "attempt": 6}}   # the two hand-offs were restarts: this is attempt 6, 4 used
sup.supervise(t6, NOW, dry=False)
assert not restarts and emitted and emitted[0][1]["code"] == "repeated_failure", (restarts, emitted)
emitted.clear()

# One hand-off since the latest result: still free.
HIST[:] = BASE[:-1] + [ev(3684, "task.restarted", 1200, reason=sup.HANDOFF_REASON), BASE[-1]]
sup.supervise({**t, "ext": {**t["ext"], "attempt": 5}}, NOW, dry=False)
assert restarts and restarts[0][0] == sup.HANDOFF_REASON and not emitted, (restarts, emitted)
restarts.clear()

# MAX_HANDOFFS_TOTAL in all, results in between or not: a loop of failing results and hand-offs still escalates.
loop = [ev(3000 + i, "task.restarted", 20000 - i, reason=sup.HANDOFF_REASON) for i in range(sup.MAX_HANDOFFS_TOTAL)]
HIST[:] = loop + BASE
t8 = {**t, "ext": {**t["ext"], "attempt": 4 + sup.MAX_HANDOFFS_TOTAL}}
sup.supervise(t8, NOW, dry=False)
assert not restarts and emitted, (restarts, emitted)
emitted.clear()

# A usage limit right after the checkpoint is the limit's ladder, not a hand-off.
sup.failure_class = lambda task, prefix, n: "capacity"
sup.limit_resets_at = lambda task, n: None
HIST[:] = list(BASE)
sup.supervise(t, NOW, dry=False)
assert not restarts and emitted, (restarts, emitted)
emitted.clear()

# The budget alert's wording: usd_micros is a list-price estimate, not billed spend.
sup.BUDGETS = Path(tempfile.mkdtemp()) / "budget-escalated.json"
g = {"id": "r3-d2-d3", "status": "active", "budget": {"usd_micros": 1_000_000, "wall_clock_seconds": 10**9},
     "spent": {"usd_micros": 5_314_404}, "approved_at": iso(3600)}
sup.check_budgets({"goals": {"r3-d2-d3": g}}, NOW, dry=False)
reason = emitted[-1][1]["reason"]
assert "list-price estimate" in reason and "5314404 of 1000000" in reason, reason
doc = (HERE / "docs" / "chief-of-staff.md").read_text()
assert "list-price estimate" in doc and "ext.cost.api" in doc

print("handoff test: OK")
