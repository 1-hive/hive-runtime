"""Long-lived mode of the supervisor and dispatcher, against a stubbed record.

    HIVE_LONG_LIVED_ACTORS='worker.*,reviewer.astra' python3 tests/long_lived_sim.py

Checks: no launch and no restart for long-lived actors; nudge, nudge, escalate; a review assigned
but not recorded within the wait is escalated, and after an escalation or its resolution only again a full
window later; a review is assigned once (never re-assigned).
"""
import importlib.util, json, os, sys, tempfile, time
from pathlib import Path

os.environ.setdefault("HIVE_LONG_LIVED_ACTORS", "worker.*,reviewer.astra")
os.environ["HIVE_WORK_DIR"] = tempfile.mkdtemp()
os.environ["HIVE_REVIEWERS"] = "reviewer.astra"
HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))


def load(name):
    spec = importlib.util.spec_from_file_location(name, HERE / f"{name}.py")
    m = importlib.util.module_from_spec(spec); sys.modules[name] = m; spec.loader.exec_module(m); return m


sup = load("supervisor"); dis = load("dispatcher")
NOW = time.time(); iso = lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))
emitted, launched = [], []
sup.log = dis.log = lambda m: None
sup.emit = lambda etype, task, data, refs=(), dry=False, on="task": emitted.append((etype, task, data))
sup.restart = lambda *a, **k: emitted.append(("RESTART",))
sup.stop = lambda *a, **k: emitted.append(("STOP",))
EVENTS = {}
def fake_hive(*a):
    if a[0] == "task": return json.dumps({"events": EVENTS.get(a[1], [])})
    if a[0] == "emit": emitted.append((a[1], a[3], json.loads(a[a.index("--data") + 1]))); return json.dumps({"position": 1})
    raise AssertionError(a)
sup.hive = dis.hive = fake_hive
dis.subprocess.run = lambda *a, **k: launched.append(a[0]) or type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()


def check(name, cond, detail=""):
    print(("ok   " if cond else "FAIL ") + name + ("" if cond else f": {detail}")); cond or sys.exit(1)


lease = {"accept_within_seconds": 600, "checkin_every_seconds": 900}
t = {"id": "t1", "status": "assigned", "owner": "worker.protomegabot2", "assigned_at": iso(NOW - 2000),
     "ext": {"lease": lease, "nudges_since_activity": 0}, "title": "x", "order": {"path": "o.md"}, "current_result": None}
sup.supervise(t, NOW, False)
check("late acceptance: first nudge", emitted[-1][0] == "task.nudged" and "not accepted" in emitted[-1][2]["reason"], emitted)
EVENTS["t1"] = [{"type": "task.nudged", "recorded_at": iso(NOW - 10)}]
t["ext"]["nudges_since_activity"] = 1; emitted.clear(); sup.supervise(t, NOW, False)
check("a fresh nudge isn't repeated", not emitted, emitted)
EVENTS["t1"] = [{"type": "task.nudged", "recorded_at": iso(NOW - 1000)}]; sup.supervise(t, NOW, False)
check("second nudge after the interval", emitted and emitted[-1][0] == "task.nudged", emitted)
t["ext"]["nudges_since_activity"] = 2; emitted.clear(); sup.supervise(t, NOW, False)
check("then escalate to the chief of staff, never restart", emitted == [("task.escalated", "t1", emitted[0][2])]
      and emitted[0][2]["to"] == "chief_of_staff" and emitted[0][2]["code"] == "stuck", emitted)
t.update(status="in_progress", last_activity={"at": iso(NOW - 100)}); t["ext"]["nudges_since_activity"] = 0; emitted.clear()
sup.supervise(t, NOW, False); check("active worker: nothing", not emitted, emitted)
r = {"id": "t2", "status": "in_review", "owner": "worker.protomegabot2", "assigned_reviewer": "reviewer.astra",
     "latest_review": None, "current_result": {"event_id": "e1"}, "ext": {"lease": lease}, "title": "y"}
EVENTS["t2"] = [{"type": "review.assigned", "recorded_at": iso(NOW - 3600), "data": {"reviewer": "reviewer.astra", "result_event": "e1"}}]
emitted.clear(); sup.supervise(r, NOW, False); check("review waiting under the limit: nothing", not emitted, emitted)
EVENTS["t2"][0]["recorded_at"] = iso(NOW - 8000); sup.supervise(r, NOW, False)
check("review waiting past the limit: escalated", emitted and emitted[-1][2]["code"] == "other" and "no verdict" in emitted[-1][2]["reason"], emitted)
EVENTS["t2"] += [{"type": "task.escalated", "recorded_at": iso(NOW - 180)}, {"type": "task.escalation_resolved", "recorded_at": iso(NOW - 60)}]
emitted.clear(); sup.supervise(r, NOW, False)
check("just resolved, same silent reviewer: no re-escalation (the overnight loop)", not emitted, emitted)
EVENTS["t2"][-1]["recorded_at"] = iso(NOW - 7300); EVENTS["t2"][-2]["recorded_at"] = iso(NOW - 7400)
sup.supervise(r, NOW, False)
check("a full window after the resolution: escalated again", emitted and emitted[-1][2]["code"] == "other", emitted)
# the wait counts from when the reviewer starts the result (the Floor), not from the assignment: a result queued
# behind another review isn't late (2026-11-06: ~12 escalations for results still waiting on reviewer.claude)
q = {**r, "id": "t3"}
EVENTS["t3"] = [{"type": "review.assigned", "recorded_at": iso(NOW - 8000), "data": {"reviewer": "reviewer.astra", "result_event": "e1"}}]
sup.FLOOR_NOW.clear(); sup.FLOOR_NOW["reviewer.astra"] = {"state": "review", "headline": "Reviewing t-other", "since": NOW - 600}
emitted.clear(); sup.supervise(q, NOW, False)
check("queued behind another review, past the limit since assignment: nothing", not emitted and "t3" in sup.QUEUED, emitted)
sup.FLOOR_NOW["reviewer.astra"] = {"state": "review", "headline": "Reviewing t3", "since": NOW - 300}
sup.supervise(q, NOW + 60, False)
check("its own review started 5 min ago: nothing", not emitted, emitted)
sup.supervise(q, NOW + 7300, False)
check("its own review running past the limit: escalated, counting from its start",
      emitted and "reviewing it" in emitted[-1][2]["reason"] and "126 min" in emitted[-1][2]["reason"], emitted)
emitted.clear(); sup.FLOOR_NOW["reviewer.astra"] = {"state": "cantrun", "headline": "Can't run"}
sup.supervise(q, NOW + 600, False)
check("can't run after queueing: counted from when it was last seen queued, not from the assignment", not emitted, emitted)
sup.supervise(q, NOW + 7300, False)
check("... and escalated a full window later", emitted and "could start" in emitted[-1][2]["reason"], emitted)
emitted.clear(); sup.FLOOR_NOW.clear(); sup.QUEUED.clear(); sup.supervise(q, NOW, False)
check("no Floor: counted from the assignment, as before", emitted and emitted[-1][2]["code"] == "other", emitted)
sup.FLOOR_NOW.clear(); sup.QUEUED.clear()
EVENTS["t1"] = [{"type": "task.nudged", "recorded_at": iso(NOW - 1000)}, {"type": "task.escalation_resolved", "recorded_at": iso(NOW - 100)}]
t.update(status="assigned", assigned_at=iso(NOW - 2000)); t["ext"]["nudges_since_activity"] = 2; emitted.clear()
sup.supervise(t, NOW, False)
check("stuck, resolved without a reassignment: wait a check-in window", not emitted, emitted)
# the same silence, the escalation left with the owner, its model not running: not again every check-in window
# (2026-11-26: 113 escalations of five tasks in 10 h while the pop-os gateway was down), only STUCK_REMIND_S later
t["assigned_at"] = iso(NOW - 30 * 3600)
ESC_LEFT = [{"type": "task.nudged", "recorded_at": iso(NOW - 29 * 3600)}, {"type": "task.escalated", "recorded_at": iso(NOW - 3000)},
            {"type": "task.escalation_resolved", "recorded_at": iso(NOW - 2900)}]
EVENTS["t1"] = ESC_LEFT
sup.FLOOR_NOW["worker.protomegabot2"] = {"state": "idle", "headline": "Idle for 9h 02m", "active": False}
for k in range(20): sup.supervise(t, NOW + k * 1800, False)
check("model not running, escalation left with the owner: none for 10 h", not emitted, emitted)
sup.supervise(t, NOW + sup.STUCK_REMIND_S, False)
check("... then one reminder escalation, STUCK_REMIND_S after", len(emitted) == 1 and emitted[0][0] == "task.escalated"
      and emitted[0][2]["code"] == "stuck" and "spending" not in emitted[0][2]["reason"], emitted)
emitted.clear(); sup.FLOOR_NOW["worker.protomegabot2"] = {"state": "own", "headline": "Active, not on a chat or a task", "active": True}
sup.supervise(t, NOW, False)
check("model running (spending tokens) without reporting: escalated every check-in window, loud, saying so",
      len(emitted) == 1 and "spending tokens" in emitted[0][2]["reason"] and "Active, not on a chat" in emitted[0][2]["reason"], emitted)
emitted.clear(); sup.FLOOR_NOW.clear(); sup.supervise(t, NOW, False)
check("no Floor: the check-in window, as before (it might be spending)", len(emitted) == 1 and emitted[0][0] == "task.escalated", emitted)
emitted.clear(); sup.FLOOR_NOW["worker.protomegabot2"] = {"state": "idle", "active": False}; t["assigned_at"] = iso(NOW - 2000)
EVENTS["t1"] = [{"type": "task.escalated", "recorded_at": iso(NOW - 4000)}, {"type": "task.escalation_resolved", "recorded_at": iso(NOW - 3900)}]
sup.supervise(t, NOW, False)
check("reassigned after the escalation, silent again past the window: escalated (a new silence)",
      emitted and emitted[-1][0] == "task.escalated", emitted)
emitted.clear(); sup.FLOOR_NOW.clear()
# an owner the Floor shows can't run: one escalation that says why, then no more (11-09: M0 escalated seven times,
# every 30 min, while ProtoMegaBot2's model account was at its spend limit); but a retry nudge per check-in window,
# since an Iter bot whose call hit a limit waits for a message and the Floor shows it can't run until a turn works
# (12-23: two bots sat 2 h after the hive's pause ended)
lim = "its model account hit a usage limit: This request would exceed your account's monthly spend limit."
c = {"id": "t4", "status": "in_progress", "owner": "worker.protomegabot2", "assigned_at": iso(NOW - 9000),
     "last_activity": {"at": iso(NOW - 5000)}, "ext": {"lease": lease, "nudges_since_activity": 0}, "title": "m0"}
sup.FLOOR_NOW["worker.protomegabot2"] = {"state": "cantrun", "headline": "Can't run", "detail": lim}
EVENTS["t4"] = []; emitted.clear(); sup.supervise(c, NOW, False)
check("can't run: escalated at once, saying why, and a retry nudge", [e[0] for e in emitted] == ["task.escalated", "task.nudged"]
      and "can't run: its model account hit a usage limit" in emitted[0][2]["reason"]
      and "if your model has room again" in emitted[1][2]["reason"], emitted)
EVENTS["t4"] = [{"type": "task.escalated", "recorded_at": iso(NOW - 1800)}, {"type": "task.escalation_resolved", "recorded_at": iso(NOW - 1700)}]
emitted.clear()
for k in range(8): sup.supervise(c, NOW + k * 1800, False)
check("still can't run, escalation resolved: no more escalations for 4 h, a retry nudge each 30-min tick (window 15 min)",
      [e[0] for e in emitted] == ["task.nudged"] * 8, emitted)
emitted.clear(); EVENTS["t4"].append({"type": "task.nudged", "recorded_at": iso(NOW + 4 * 3600 - 300)})
sup.supervise(c, NOW + 4 * 3600, False)
check("a retry nudge 5 min ago (window 15 min): none now", not emitted, emitted)
d = {**c, "id": "t5"}; EVENTS["t5"] = []
sup.FLOOR_NOW["worker.protomegabot2"] = {"state": "cantrun", "headline": "Can't run", "detail": lim, "since": NOW - 300}
emitted.clear(); sup.supervise(d, NOW, False)
check("can't run for only 5 min: escalated, no retry yet", [e[0] for e in emitted] == ["task.escalated"], emitted)
emitted.clear(); EVENTS["t5"] = [{"type": "task.escalated", "recorded_at": iso(NOW)}]; sup.supervise(d, NOW + 900, False)
check("can't run for 20 min: the retry nudge, no second escalation", [e[0] for e in emitted] == ["task.nudged"], emitted)
sup.FLOOR_NOW["worker.protomegabot2"] = {"state": "cantrun", "headline": "Can't run", "detail": lim}
del sup.FLOOR_NOW["worker.protomegabot2"]; c["ext"]["nudges_since_activity"] = 0
sup.supervise(c, NOW, False)
check("can run again, still silent: the usual ladder (a nudge)", emitted and emitted[-1][0] == "task.nudged", emitted)
sup.FLOOR_NOW.clear()
# dispatcher
state = {"tasks": {}, "goals": {}}
emitted.clear(); launched.clear()
dis.handle({**t, "status": "assigned"}, state, False, {}); check("dispatcher: a long-lived worker is never launched", not launched and not emitted, (launched, emitted))
r2 = {**r, "assigned_reviewer": None}; EVENTS["t2"] = []
dis.handle(r2, state, False, {})
check("dispatcher: review assigned, cause = the result, no launch", emitted and emitted[0][0] == "review.assigned"
      and emitted[0][2]["reviewer"] == "reviewer.astra" and not launched, (emitted, launched))
EVENTS["t2"] = [{"type": "review.assigned", "recorded_at": iso(NOW), "data": {"reviewer": "reviewer.astra", "result_event": "e1"}}]
emitted.clear(); dis.handle({**r2, "assigned_reviewer": "reviewer.astra"}, state, False, {})
check("dispatcher: an assigned long-lived review is never re-assigned", not emitted and not launched, emitted)
print("PASSED")
