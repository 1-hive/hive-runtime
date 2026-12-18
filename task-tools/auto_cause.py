"""The event an emit responds to, when its caller didn't say (record A5 `cause`).

The proto-hive's sidecars name a cause on 38% of their events; 1-hive's agents, supervisor and chief of staff on 3%
(2026-12-17), so following what triggered what (R9 replay, hive-atoms' `ev-cause`) mostly stopped at the dispatcher.
These rules fill the gap the way the Iter channel's `last_event` calls do: an event's cause is the latest event of the
given types on the same task, read from the record just before the emit. A caller's own --cause-event or
--cause-external always wins, and anything that goes wrong means no cause, never a failed emit.
"""
import json
import subprocess

# event type -> the types whose latest occurrence on the same task caused it ("*": the task's latest event)
RULES = {
    "task.accepted": ("task.assigned", "task.reassigned"),
    "task.assigned": ("task.created",),
    "task.reassigned": ("task.escalated", "task.restarted", "task.assigned"),
    "task.unblocked": ("task.answered",),
    "task.answered": ("task.blocked",),
    "task.result_posted": ("review.recorded", "task.answered", "task.noted", "task.restarted", "task.assigned",
                           "task.reassigned"),
    "review.assigned": ("task.result_posted",),
    "review.recorded": ("review.assigned",),
    "task.closed": ("review.recorded",),
    "task.escalation_resolved": ("task.escalated",),
    "task.restarted": ("*",),
    "task.nudged": ("*",),
    "task.escalated": ("*",),
}


def pick(etype: str, events: list[dict]) -> str | None:
    """The event id that `etype` responds to among a task's `events` (record order), or None."""
    want = RULES.get(etype)
    if not want:
        return None
    for e in reversed(events or []):
        if want == ("*",) or e.get("type") in want:
            return e.get("event_id")
    return None


def has_cause(args: list[str]) -> bool:
    return any(a in ("--cause-event", "--cause-external") or a.startswith(("--cause-event=", "--cause-external="))
               for a in args)


def task_of(args: list[str]) -> str | None:
    for i, a in enumerate(args):
        if a == "--task" and i + 1 < len(args):
            return args[i + 1]
        if a.startswith("--task="):
            return a[len("--task="):]
    return None


def with_cause(hive_bin: str, args: list[str], env=None, timeout: float = 20) -> list[str]:
    """`args` (a `hive` command line without the program) with --cause-event added when it is an emit these rules
    cover, on a task, with no cause of its own. Unchanged otherwise, or on any failure."""
    try:
        if len(args) < 2 or args[0] != "emit" or args[1] not in RULES or has_cause(args):
            return args
        task = task_of(args)
        if not task:
            return args
        r = subprocess.run([hive_bin, "task", task], capture_output=True, text=True, timeout=timeout, env=env)
        if r.returncode != 0:
            return args
        cause = pick(args[1], json.loads(r.stdout).get("events") or [])
        return [*args, "--cause-event", cause] if cause else args
    except Exception:
        return args
