import json
import os
import time
from pathlib import Path

DESCRIPTION = ("Hive record actions; the hive channel tells you of tasks. action: propose (a task asked for in "
               "chat: text = title, then what is wanted; extra = where, telegram:<chat>/<msg>), accept, "
               "progress, checkpoint (text), block (text = question, starting with a decision card shown in chat: lines 'Status: <where "
               "things stand>', 'Before: <what waits>', '1. <question>? yes: <leads to> / no: <leads to>', "
               "'Recommend: ', 'If nobody answers: ', then a line '---' and the details; extra = decision, "
               "information, access, external), unblock, result (text = report, starting ## Summary for the asker, "
               "with a ## Self-check section answering the order's Acceptance items A1.. and Useless-if lines U1.. "
               "row by row, each with its evidence; push code first), "
               "review (text = findings; extra = passed, failed, needs_information). task = id (empty: your open "
               "task). Outcomes: hive channel.")

ACTIONS = ("propose", "accept", "progress", "checkpoint", "block", "unblock", "result", "review")


def run(action, task, text, extra=""):
    action = (action or "").strip().lower()
    if action not in ACTIONS:
        return f"FAILED: action must be one of {', '.join(ACTIONS)}"
    root = Path(__file__).resolve().parent.parent
    if not (root / ".hive" / "config.json").is_file():
        return "FAILED: the hive channel isn't configured (no .hive/config.json)"
    out = root / ".runtime" / "hive" / "outbox"
    out.mkdir(parents=True, exist_ok=True)
    name = f"{time.time_ns()}-{os.getpid()}"
    tmp = out / f".{name}.tmp"
    req = {"action": action, "task": (task or "").strip(), "text": text or "", "extra": (extra or "").strip()}
    model = os.environ.get("ITER_SERVED_MODEL", "").strip()   # the model that wrote this call (Iter, note_served)
    if model:
        req["model"] = model[:100]
    tmp.write_text(json.dumps(req))
    tmp.replace(out / name)
    what = "a proposal" if action == "propose" else (task or "(your open task)")
    return f"QUEUED: {action} {what}; the outcome arrives on the hive channel"
