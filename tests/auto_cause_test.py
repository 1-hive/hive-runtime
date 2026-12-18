#!/usr/bin/env python3
"""An emit with no cause of its own gets the event it responds to (record A5 `cause`; auto_cause.py): through the
task folder's `hive` wrapper, the supervisor and the chief of staff's `emit` tool. A cause the caller gives wins, an
event type without a rule and a record that can't be read leave the command as it was.

    python3 tests/auto_cause_test.py
"""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "task-tools"))
import auto_cause  # noqa: E402

T = Path(tempfile.mkdtemp())


def check(name, cond, detail=""):
    print(("ok   " if cond else "FAIL ") + name + ("" if cond else f": {detail}"))
    cond or sys.exit(1)


def ev(pos, etype):
    return {"position": pos, "type": etype, "event_id": f"e{pos}"}


EVENTS = [ev(1, "task.created"), ev(2, "task.assigned"), ev(3, "task.accepted"), ev(4, "task.reported"),
          ev(5, "task.result_posted"), ev(6, "review.assigned"), ev(7, "review.recorded"), ev(8, "task.reported")]

# the rules
check("accepted <- assigned", auto_cause.pick("task.accepted", EVENTS) == "e2")
check("result <- the failed review before it", auto_cause.pick("task.result_posted", EVENTS) == "e7")
check("review.recorded <- review.assigned", auto_cause.pick("review.recorded", EVENTS) == "e6")
check("closed <- review.recorded", auto_cause.pick("task.closed", EVENTS) == "e7")
check("restart <- the task's latest event", auto_cause.pick("task.restarted", EVENTS) == "e8")
check("no rule for task.reported", auto_cause.pick("task.reported", EVENTS) is None)
check("no trigger on the task", auto_cause.pick("task.unblocked", EVENTS) is None)

# a fake record CLI: `hive task T` prints EVENTS and logs every call
fake = T / "hive"
calls = T / "calls.jsonl"
fake.write_text(f"""#!/usr/bin/env python3
import json, sys
open({str(calls)!r}, "a").write(json.dumps(sys.argv[1:]) + "\\n")
if sys.argv[1:2] == ["task"]:
    print(json.dumps({{"events": {json.dumps(EVENTS)}}}))
elif sys.argv[1:2] == ["emit"]:
    print(json.dumps({{"position": 9, "event_id": "e9"}}))
""")
fake.chmod(0o755)

a = auto_cause.with_cause(str(fake), ["emit", "task.closed", "--task", "t1", "--data", "{}"])
check("with_cause adds --cause-event", a[-2:] == ["--cause-event", "e7"], a)
a = auto_cause.with_cause(str(fake), ["emit", "task.closed", "--task", "t1", "--cause-external", "telegram:1/2"])
check("the caller's cause wins", "--cause-event" not in a, a)
a = auto_cause.with_cause(str(fake), ["emit", "task.closed", "--task=t1", "--cause-event=e1"])
check("the caller's cause wins (= form)", a.count("--cause-event") == 0 and a[-1] == "--cause-event=e1", a)
a = auto_cause.with_cause(str(fake), ["emit", "task.reported", "--task", "t1"])
check("no rule: unchanged", a == ["emit", "task.reported", "--task", "t1"], a)
a = auto_cause.with_cause(str(fake), ["emit", "goal.completed", "--goal", "g1"])
check("not on a task: unchanged", a == ["emit", "goal.completed", "--goal", "g1"], a)
a = auto_cause.with_cause(str(T / "missing"), ["emit", "task.closed", "--task", "t1"])
check("a record it can't read: unchanged", a == ["emit", "task.closed", "--task", "t1"], a)
broken = T / "broken"
broken.write_text("#!/bin/sh\necho not-json\n")
broken.chmod(0o755)
a = auto_cause.with_cause(str(broken), ["emit", "task.closed", "--task", "t1"])
check("an answer it can't parse: unchanged", a == ["emit", "task.closed", "--task", "t1"], a)

# the task folder's wrapper: a reviewer's verdict goes out with its review.assigned as cause
calls.write_text("")
env = {**os.environ, "HIVE_REAL_BIN": str(fake), "HIVE_ACTOR": "", "HIVE_VIA": ""}
r = subprocess.run([sys.executable, str(ROOT / "task-tools" / "hive"), "emit", "review.recorded", "--task", "t1",
                    "--data", json.dumps({"verdict": "passed", "ext": {"cost": {"tokens": 1}}})],
                   capture_output=True, text=True, env=env)
check("wrapper exits 0", r.returncode == 0, r.stderr)
sent = [json.loads(line) for line in calls.read_text().splitlines()]
emits = [c for c in sent if c[:1] == ["emit"]]
check("wrapper emits once, with the cause", len(emits) == 1 and emits[0][-2:] == ["--cause-event", "e6"], sent)

# the supervisor's emit and the chief of staff's tool use the same rules
sup = (ROOT / "supervisor.py").read_text()
check("supervisor emits through auto_cause", 'auto_cause.with_cause("hive", args, env=ENV)' in sup)
mcp = (ROOT / "hive-mcp.py").read_text()
check("hive-mcp's emit through auto_cause", "auto_cause.with_cause(\"hive\", args[1:]" in mcp)
build = (ROOT / "agent" / "build.sh").read_text()
check("the agent image carries auto_cause.py beside hive-mcp.py", "task-tools/auto_cause.py" in build
      and "auto_cause.py /opt/hive-mcp/" in (ROOT / "agent" / "Containerfile").read_text(), build)
check("task folders get auto_cause.py", "task-tools/auto_cause.py" in (ROOT / "launch-task.sh").read_text())
print("all ok")
