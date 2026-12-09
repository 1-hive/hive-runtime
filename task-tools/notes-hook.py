#!/usr/bin/env python3
"""A Claude Code hook in a worker's task folder (launch-task.sh writes .claude/settings.json): brings the notes the
chief of staff or the operator left on the worker's task (record amendment A8, `task.noted`) into the session.

On SessionStart, and after a tool call at most every HIVE_NOTES_EVERY seconds (60), it reads the task's task.noted
events after the last one delivered (`hive events --type task.noted --task <task>`, signed as the worker, with the
folder's hive.env) and returns each as additionalContext, which Claude Code gives the model before its next step.
Delivered up to .hive-task/notes.json, kept in the folder, so a restarted attempt gets only notes it hasn't had.
Prints nothing when there's nothing new or the record can't be read; always exits 0.
"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
DIR = Path(os.environ.get("HIVE_TASK_DIR") or HERE.parent.parent)
STATE = DIR / ".hive-task" / "notes.json"
EVERY = float(os.environ.get("HIVE_NOTES_EVERY") or 60)
WHO = {"chief_of_staff": "the chief of staff", "operator": "the operator", "coordinator": "the coordinator"}


def note_text(task: str, e: dict) -> str:
    a = e.get("actor") or {}
    who = WHO.get(a.get("class"), a.get("class") or "someone")
    when = str(e.get("recorded_at", ""))[:16].replace("T", " ")
    msg = ((e.get("data") or {}).get("message") or "").strip()
    for r in e.get("refs") or []:   # a longer text pinned beside the note
        p = r.get("pin") or {}
        if r.get("rel") == "context":
            sha = str(p.get("commit_oid", "")).split(":")[-1]
            where = (f"`git -C {DIR / 'workspace'} fetch -q origin && git -C {DIR / 'workspace'} show {sha}:{p.get('path')}`"
                     if p.get("repository") == "workspace" and p.get("path") else
                     f"{p.get('repository')} {p.get('path') or ''} at {sha}")
            msg += f"\n\nA longer text is attached to the note; read it: {where}"
    return (f"Note on task {task} from {who} ({a.get('id', '?')}), {when} UTC, on the record (task.noted at position "
            f"{e.get('position')}):\n\n{msg}\n\nThis is a message for you as the task's owner, not a new order: it "
            "changes nothing on the record by itself. Take it into account from here on, and say in your next report "
            "what you did about it.")


def fetch(after: int) -> list[dict] | None:
    env_file = DIR / "hive.env"
    if not env_file.is_file():
        return None
    r = subprocess.run(["bash", "-c", '. "$0" && exec hive events --after "$1" --type task.noted --task "$HIVE_TASK"',
                        str(env_file), str(after)], capture_output=True, text=True, timeout=30)
    if r.returncode:
        return None
    out = []
    for line in r.stdout.splitlines():
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if isinstance(e, dict) and e.get("type") == "task.noted":
            out.append(e)
    return out


def main() -> int:
    try:
        hook = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        hook = {}
    event = hook.get("hook_event_name") or "PostToolUse"
    try:
        st = json.loads(STATE.read_text())
    except (OSError, ValueError):
        st = {}
    now = time.time()
    if event != "SessionStart" and now - float(st.get("checked") or 0) < EVERY:
        return 0
    st["checked"] = now
    try:
        evs = fetch(int(st.get("after") or 0))
    except (OSError, subprocess.SubprocessError):
        evs = None
    task = os.environ.get("HIVE_TASK") or DIR.name
    if evs:
        task = evs[0].get("task") or task
        st["after"] = max(int(e.get("position") or 0) for e in evs)
    try:
        STATE.parent.mkdir(parents=True, exist_ok=True)
        tmp = STATE.with_name(STATE.name + ".tmp")
        tmp.write_text(json.dumps(st))
        os.replace(tmp, STATE)
    except OSError:
        pass
    if evs:
        text = "\n\n---\n\n".join(note_text(task, e) for e in evs)
        print(json.dumps({"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:   # a hook never stops the session
        sys.exit(0)
