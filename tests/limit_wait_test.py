#!/usr/bin/env python3
"""A worker that hit a usage limit is restarted once the limit has reset, not at once, and that restart isn't a failed
attempt. Before this, 1-hive g0-2-train (2026-12-08) was restarted three times in six minutes into the same limit,
escalated as repeated_failure, and sat for 24 h after the limit had reset. A limit whose output gives no reset time,
or one more than HIVE_LIMIT_WAIT_HOURS away, keeps the old ladder."""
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
TASK = "t1"
R = sup.ROUTE / TASK
R.mkdir(parents=True, exist_ok=True)
OUT = Path(tempfile.mkdtemp()) / "worker-5.jsonl"
(R / "worker.5.attempt.json").write_text(json.dumps({"output": str(OUT)}))
pid = R / "worker.5.pid"
pid.write_text("999999")
os.utime(pid, (NOW - 7200, NOW - 7200))


def limited(reset: float | None) -> None:
    info = f',"rate_limit_info":{{"status":"rejected","resetsAt":{int(reset)}}}' if reset else ""
    OUT.write_text('{"type":"assistant","error":"rate_limit","api_error":"usage_limit_reached"'
                   f'{info},"text":"You\'ve hit your individual spend limit"}}\n')


HIST = []
sup.hive = lambda *a, **k: json.dumps({"events": HIST})
sup.latest_attempt = lambda task, role: (5, 999999)
sup.take_checkpoint = lambda *a, **k: None
sup.alive = lambda p: False
restarts, emitted = [], []
sup.restart = lambda t, hist, reason, cls, dry: restarts.append((reason, cls))
sup.emit = lambda typ, task, data, *a, **k: emitted.append((typ, data))


def ev(pos, typ, ago=0, **data):
    return {"position": pos, "type": typ, "recorded_at": iso(ago), "actor": {"class": "supervisor"}, "data": data}


t = {"id": TASK, "status": "in_progress", "owner": "worker.claude.1", "title": "x",
     "last_activity": {"position": 3, "at": iso(3600)},
     "ext": {"lease": {"checkin_every_seconds": 1800}, "attempt": 4, "escalation": None}}
HIST[:] = [ev(1, "task.assigned", 9000), ev(2, "task.restarted", 8000, reason="x"),
           ev(3, "task.restarted", 7500, reason="y")]

# The limit resets in 30 minutes: no restart, no escalation, even with attempts used up.
limited(NOW + 1800)
assert sup.limit_resets_at(TASK, 5) == float(int(NOW + 1800))

# As Claude Code writes it (g1-2-train, 2026-12-18): every window with its own resetsAt; the five-hour one is
# rejected, the seven-day one (reset in 3.4 days, past the 48 h cap) still allowed. The rejected window counts.
OUT.write_text(
    '{"type":"rate_limit_event","rate_limit_info":{"status":"rejected","resetsAt":%d,"rateLimitType":"five_hour",'
    '"overageStatus":"rejected","memberSpendLimit":{"x":1}}}\n'
    '{"type":"rate_limit_event","rate_limit_info":{"resetsAt":%d,"status":"allowed","rateLimitType":"seven_day"}}\n'
    % (NOW + 2280, NOW + 3.4 * 86400))
assert sup.limit_resets_at(TASK, 5) == float(int(NOW + 2280)), sup.limit_resets_at(TASK, 5)
# resetsAt before status, as in the real output
OUT.write_text('{"rate_limit_info":{"resetsAt":%d,"status":"rejected"}}\n{"rate_limit_info":{"resetsAt":%d,'
               '"status":"allowed"}}\n' % (NOW + 600, NOW + 300000))
assert sup.limit_resets_at(TASK, 5) == float(int(NOW + 600))
limited(NOW + 1800)
sup.supervise(t, NOW, dry=False)
assert not restarts and not emitted, (restarts, emitted)

# After the reset: restarted, as not a failure.
sup.supervise(t, NOW + 1900, dry=False)
assert len(restarts) == 1 and restarts[0][0].startswith(sup.LIMIT_REASON) and restarts[0][1] == "interrupted", restarts
assert not emitted, emitted

# Such restarts don't count against MAX_ATTEMPTS.
HIST.append(ev(4, "task.restarted", 0, reason=restarts[0][0]))
t5 = {**t, "ext": {**t["ext"], "attempt": 5}}
assert sup.attempts_used(t5, HIST) == 4, sup.attempts_used(t5, HIST)
HIST.pop()

# No reset time in the output: the old ladder (attempts used up -> escalated).
restarts.clear()
limited(None)
sup.supervise(t, NOW, dry=False)
assert not restarts and emitted and emitted[0][1]["code"] == "repeated_failure", (restarts, emitted)

# A reset days away (a monthly cap): the old ladder too.
emitted.clear()
limited(NOW + 10 * 86400)
sup.supervise(t, NOW, dry=False)
assert not restarts and emitted and emitted[0][1]["code"] == "repeated_failure", (restarts, emitted)

# A reset from before this attempt started is an older limit's: not waited for.
emitted.clear()
limited(NOW - 8000)
sup.supervise(t, NOW, dry=False)
assert not restarts and emitted, (restarts, emitted)

print("limit_wait test: OK")
