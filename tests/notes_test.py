#!/usr/bin/env python3
"""Notes to a working agent (record A8, task.noted): the hive channel delivers each to the task's owner once, framed
as a note from the chief of staff or the operator; the task folder's Claude Code hook brings them into a running
worker's session; `op note` and the chief of staff's `note` tool send one, and say plainly when the record's policy
doesn't have A8 yet.

    python3 tests/notes_test.py
"""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
T = Path(tempfile.mkdtemp())


def check(name, cond, detail=""):
    print(("ok   " if cond else "FAIL ") + name + ("" if cond else f": {detail}"))
    cond or sys.exit(1)


def note(pos, task, msg, cls="chief_of_staff", actor="cos"):
    return {"type": "task.noted", "task": task, "position": pos, "recorded_at": "2026-12-09T10:00:00Z",
            "actor": {"class": cls, "id": actor}, "data": {"message": msg}}


# ---- the hive channel (Iter and OpenClaw bots' sidecars) --------------------------------------------------------------
spec = importlib.util.spec_from_file_location("hive_channel", ROOT / "adapters" / "iter" / "channels" / "hive.py")
ch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ch)
ch.configure(str(T / "agent"))
ch._dirs()
told = []
ch.tell = told.append
EVENTS = []


class FakeHive:
    actor = "worker.bot"

    def read_pin(self, pin):
        return f"(workspace {pin['path']})\nThe full list of boards to skip."

    def hive(self, *args):
        if args[0] == "events":
            after, typ = int(args[args.index("--after") + 1]), args[args.index("--type") + 1]
            return "".join(json.dumps(e) + "\n" for e in EVENTS if e["type"] == typ and e["position"] > after)
        raise AssertionError(args)


h = FakeHive()
st = {"tasks": {"t1": {"id": "t1", "owner": "worker.bot"}, "t2": {"id": "t2", "owner": "worker.other"}}}
EVENTS[:] = [note(5, "t1", "old note")]
seen = {}
ch.deliver_notes(h, st, seen, first=True)
check("a first poll (state lost) only sets where to start", not told and seen["_notes"] == 5, (told, seen))
EVENTS += [note(9, "t1", "Use the v2 dataset, not v1.", "operator", "operator"), note(10, "t2", "not yours")]
ch.deliver_notes(h, st, seen, first=False)
check("a new note on its own task is delivered, once, from whom", len(told) == 1 and "Note on t1 from the operator "
      "(operator)" in told[0] and "Use the v2 dataset, not v1." in told[0] and "not a new task" in told[0], told)
check("not another agent's", not any("not yours" in x for x in told))
told.clear()
ctx = note(11, "t1", "Skip the boards listed in the attached file.", "coordinator", "coord")
ctx["refs"] = [{"rel": "context", "pin": {"repository": "workspace", "path": "notes/skip.md", "commit_oid": "sha1:abc"}}]
EVENTS.append(ctx)
ch.deliver_notes(h, st, seen, first=False)
check("a note with a pinned longer text: the text comes with it", len(told) == 1 and "from the coordinator (coord)"
      in told[0] and "The full list of boards to skip." in told[0], told)
EVENTS.pop()
seen["_notes"] = 10
told.clear()
ch.deliver_notes(h, st, seen, first=False)
check("and not again", not told and seen["_notes"] == 10, (told, seen))
told.clear()
seen = {"t1": {"status": "in_progress"}}   # a channel that ran before A8: no notes cursor yet
ch.deliver_notes(h, st, seen, first=False)
check("a channel with state but no notes cursor delivers from the start", len(told) == 2
      and "Note on t1 from the chief of staff (cos)" in told[0], told)
told.clear()


class Refusing(FakeHive):
    def hive(self, *args):
        raise ch.Failed("hive events: connection refused")


seen = {"_notes": 3}
ch.deliver_notes(Refusing(), st, seen, first=False)
check("a record that can't be read: nothing delivered, the cursor kept", not told and seen["_notes"] == 3)

# ---- the worker's Claude Code hook ------------------------------------------------------------------------------------
d = T / "task"
(d / ".hive-task" / "bin").mkdir(parents=True)
hook = d / ".hive-task" / "bin" / "notes-hook.py"
hook.write_bytes((ROOT / "task-tools" / "notes-hook.py").read_bytes())
fakebin = T / "fakebin"
fakebin.mkdir()
events_file = T / "events.jsonl"
(fakebin / "hive").write_text(f"""#!/usr/bin/env python3
import json, sys
a = sys.argv[1:]
assert a[0] == "events" and a[a.index("--type") + 1] == "task.noted" and a[a.index("--task") + 1] == "t1", a
after = int(a[a.index("--after") + 1])
for l in open({str(events_file)!r}):
    e = json.loads(l)
    if e["position"] > after:
        print(l.strip())
""")
os.chmod(fakebin / "hive", 0o755)
(d / "hive.env").write_text(f"export HIVE_URL=http://127.0.0.1:8470 HIVE_ID=1-hive HIVE_KEY_FILE=/k\n"
                            f"export HIVE_ACTOR=worker.claude.1 HIVE_TASK=t1 HIVE_TASK_DIR={d}\n"
                            f"export PATH={fakebin}:$PATH\n")
events_file.write_text(json.dumps(note(4, "t1", "Skip the 9x9 board; 13x13 only.")) + "\n")
clean = {k: v for k, v in os.environ.items() if not k.startswith("HIVE_")}


def run_hook(event, **env):
    r = subprocess.run([sys.executable, str(hook)], input=json.dumps({"hook_event_name": event}), capture_output=True,
                       text=True, env={**clean, **env})
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)["hookSpecificOutput"] if r.stdout.strip() else None


out = run_hook("SessionStart")
check("at the session's start: the task's notes as context for the model",
      out and out["hookEventName"] == "SessionStart" and "Skip the 9x9 board" in out["additionalContext"]
      and "from the chief of staff (cos)" in out["additionalContext"], out)
n8 = note(8, "t1", "Also post the timing table.", "operator", "operator")
n8["refs"] = [{"rel": "context", "pin": {"repository": "workspace", "path": "notes/timing.md", "commit_oid": "sha1:f00"}}]
with open(events_file, "a") as f:
    f.write(json.dumps(n8) + "\n")
check("after a tool call within the minute: not checked yet", run_hook("PostToolUse") is None)
out = run_hook("PostToolUse", HIVE_NOTES_EVERY="0")
check("after a tool call: only the new note", out and out["hookEventName"] == "PostToolUse"
      and "timing table" in out["additionalContext"] and "9x9" not in out["additionalContext"]
      and "show f00:notes/timing.md" in out["additionalContext"], out)
check("nothing new: nothing said", run_hook("PostToolUse", HIVE_NOTES_EVERY="0") is None)
check("a restarted session gets no old note again", run_hook("SessionStart") is None)
(d / "hive.env").write_text("export PATH=/nonexistent\n")
check("a record it can't read: silent, no failure", run_hook("SessionStart") is None)

# ---- the launcher's hook settings: merged into what the folder has --------------------------------------------------
src = (ROOT / "launch-task.sh").read_text()
py = src[src.index("python3 - \"$DIR/.claude/settings.json\""):]
py = py[py.index("<<'EOF'\n") + 8:py.index("\nEOF\n")]
sf = T / "settings.json"
sf.write_text(json.dumps({"permissions": {"allow": ["Bash(ls)"]}, "hooks": {"PostToolUse": [{"hooks": [
    {"type": "command", "command": "echo theirs"}]}]}}))
for _ in range(2):   # a relaunch doesn't add it twice
    subprocess.run([sys.executable, "-c", py, str(sf), "/w/t1/.hive-task/bin/notes-hook.py"], check=True)
s = json.loads(sf.read_text())
check("the launcher adds its hook beside the folder's own settings, once", s["permissions"] == {"allow": ["Bash(ls)"]}
      and len(s["hooks"]["SessionStart"]) == 1 and len(s["hooks"]["PostToolUse"]) == 2
      and s["hooks"]["PostToolUse"][1]["matcher"] == "*", s)

# ---- op note ------------------------------------------------------------------------------------------------------------
fake = T / "fake-op-hive"
fake.write_text("""#!/usr/bin/env python3
import json, os, sys
a = sys.argv[1:]
open(os.environ["OPLOG"], "w").write(json.dumps(a))
if os.environ.get("NO_A8"):
    print(json.dumps({"status": "refused", "code": "UNKNOWN_EVENT_TYPE", "reason": "task.noted is not in profile 1-hive",
                      "retryable": False}, indent=2))
    sys.exit(1)
print(json.dumps({"type": a[1], "task": a[a.index("--task") + 1], "position": 42}))
""")
os.chmod(fake, 0o755)
oplog = T / "op.json"
OPENV = {**os.environ, "HIVE": str(fake), "OPLOG": str(oplog)}
r = subprocess.run([str(ROOT / "op"), "note", "t1", "Use", "the", "v2", "dataset."], capture_output=True, text=True,
                   env=OPENV)
a = json.loads(oplog.read_text())
check("op note emits task.noted with the message", r.returncode == 0 and a[:4] == ["emit", "task.noted", "--task", "t1"]
      and json.loads(a[a.index("--data") + 1]) == {"message": "Use the v2 dataset."} and "position 42" in r.stdout,
      (r.stdout, r.stderr, a))
r = subprocess.run([str(ROOT / "op"), "note", "t1"], input="From stdin.\n", capture_output=True, text=True, env=OPENV)
check("op note takes the message on stdin", r.returncode == 0
      and json.loads(json.loads(oplog.read_text())[-1])["message"] == "From stdin.", r.stderr)
r = subprocess.run([str(ROOT / "op"), "note", "t1", "x" * 4001], capture_output=True, text=True, env=OPENV)
check("op note refuses a message over 4000 characters", r.returncode == 2 and "4000" in r.stderr, r.stderr)
r = subprocess.run([str(ROOT / "op"), "note", "t1", "hello"], capture_output=True, text=True, env={**OPENV, "NO_A8": "1"})
check("op note on a record without A8 says so", r.returncode == 1 and "A8" in r.stderr and "nothing was sent" in r.stderr
      and "Traceback" not in r.stderr, r.stderr)

# ---- the chief of staff's note tool -----------------------------------------------------------------------------------
mcp = types.ModuleType("mcp")
server = types.ModuleType("mcp.server")
mserver = types.ModuleType("mcp.server.mcpserver")


class MCPServer:
    def __init__(self, name):
        pass

    def tool(self):
        return lambda f: f


mserver.MCPServer = MCPServer
sys.modules.update({"mcp": mcp, "mcp.server": server, "mcp.server.mcpserver": mserver})
spec = importlib.util.spec_from_file_location("hive_mcp", ROOT / "hive-mcp.py")
hm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hm)
calls = []
hm.subprocess = types.SimpleNamespace(run=lambda args, **k: calls.append(args) or types.SimpleNamespace(
    returncode=1, stdout=json.dumps({"status": "refused", "code": "UNKNOWN_EVENT_TYPE",
                                     "reason": "task.noted is not in profile 1-hive"}), stderr=""))
out = hm.note("t1", "Stop the sweep and post what you have.", cause_external="telegram:1/2")
check("note on a record without A8: refused, plainly, with what to do", out.startswith("refused:") and "A8" in out
      and "re-file" in out, out)
check("note emits task.noted with the message and its cause", calls[0][:5] == ["hive", "emit", "task.noted", "--task", "t1"]
      and json.loads(calls[0][calls[0].index("--data") + 1]) == {"message": "Stop the sweep and post what you have."}
      and calls[0][-2:] == ["--cause-external", "telegram:1/2"], calls)
calls.clear()
hm.run = lambda *a: calls.append(list(a)) or ""
hm.note("t1", "See the attached plan.", context_path="projects/p/notes/plan.md")
check("note: a longer text pinned beside it as its context", calls[0][:4] == ["hive-pin", "mint", "workspace",
      "projects/p/notes/plan.md"] and calls[1][calls[1].index("--ref") + 1].startswith("context="), calls)
calls[:] = calls[:1]
check("note: success in one line", hm.note_outcome(0, json.dumps({"task": "t1", "position": 5}), "")
      .startswith("ok: task.noted on t1 at position 5"))
check("note: an empty or long message isn't sent", hm.note("t1", "  ").startswith("refused here")
      and hm.note("t1", "y" * 4001).startswith("refused here") and len(calls) == 1)
check("note: another refusal, its code and reason", hm.note_outcome(1, json.dumps(
    {"code": "ILLEGAL_TRANSITION", "reason": "task t1 is done"}), "") == "refused: ILLEGAL_TRANSITION: task t1 is done")

print("PASSED: notes delivered once to the owner (sidecar and in-session hook), sent by op note and the CoS's note tool, "
      "a record without A8 said plainly")
