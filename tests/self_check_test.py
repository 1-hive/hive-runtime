#!/usr/bin/env python3
"""self_check: a result report answers its order's Acceptance items and "Useless if" lines in a Self-check section
(the iter adapter refuses one that doesn't, before anything is committed or staged)."""
import re
from pathlib import Path

src = (Path(__file__).resolve().parent.parent / "adapters/iter/channels/hive.py").read_text()
i = src.index("SELF_CHECK_HEAD = ")
exec(src[i:src.index("\ndef short_question", i)])

order = """# Order: measure it

## Do
1. Measure.
2. Replay.

## Acceptance
1. Measurement table with the sample saved.
   - sub-point, not a row
2. The flag, off by default; tests.
- Both arms with their range.

Useless if: judged by the system's own scores.
**Useless if** the judges see the arm.

## Stop-lines
1. Not a row either.
"""
assert self_check_items(order) == ["A1", "A2", "A3", "U1", "U2"], self_check_items(order)
assert self_check_items("# Proposal\nDo it.\nUseless if: never.") is None, "no Acceptance heading: nothing owed"
assert self_check_items("### Acceptance criteria\nSee above.\n") == [], "a heading with no list owes only the section"

full = """## Summary
Done.

## Self-check
| Row | Done | Evidence |
|---|---|---|
| A1 | yes | `results/table.md`, commit abc123 |
| A2 | yes | `pytest -q`: 41 passed |
| A3 | yes | `runs/arms.json` |
| U1 | ok | blind judges, `judge/blind.py` |
| U2 | ok | arm labels hashed |

## Evidence
A10 is not a row.
"""
assert self_check_gaps(order, full) == [], self_check_gaps(order, full)
assert self_check_gaps(order, "## Summary\nDone.") == ["section"]
assert self_check_gaps(order, full.replace("| A2 |", "| -- |")) == ["A2"]
# rows outside the section don't count, and A10 doesn't stand in for A1
outside = "## Self-check\n- A10 done\n- A2, A3, U1, U2 done\n\n## Notes\nA1 done\n"
assert self_check_gaps(order, outside) == ["A1"], self_check_gaps(order, outside)
# a deeper heading inside the section stays in it; any heading spelling works
nested = "# Self check\n### Acceptance\nA1 A2 A3\n### Useless if\nU1 U2\n"
assert self_check_gaps(order, nested) == [], self_check_gaps(order, nested)
assert self_check_gaps("# Proposal\nDo it.", "no section") == [], "nothing owed, nothing refused"
assert self_check_gaps(None, "x") == []

hint = self_check_hint(order)
assert "A1, A2, A3, U1, U2" in hint and "## Self-check" in hint, hint
assert self_check_hint("# Proposal") == ""
r = self_check_refusal(["A2", "U1"])
assert "no row for A2, U1" in r and "Nothing was committed" in r, r
assert "no \"## Self-check\" section" in self_check_refusal(["section"])

# code samples (``` or ~~~ fences) are neither headings, items nor Useless-if lines, in the order or the report
fenced = """## Acceptance
1. The setup runs:
```bash
# install first
- not an item
python setup.py
```
2. Second item.
~~~
Useless if: inside a sample, not a line of the order
~~~
- Third item.

Useless if: the setup was never run.
"""
assert self_check_items(fenced) == ["A1", "A2", "A3", "U1"], self_check_items(fenced)
assert unfenced("a\n```\n# x\n```\nb\n") == "a\n   \n   \n   \nb\n"
assert unfenced("```\nnever closed\n# x\n").strip() == "", "an unclosed fence runs to the end"
assert unfenced("````\n```\n# x\n````\nafter\n").endswith("after\n"), "a shorter fence doesn't close a longer one"
report = """## Summary
Done.

## Self-check
A1 done:
```
# what it printed
$ python setup.py
ok
```
A2 done, A3 done, U1: the run's log is committed.

## Evidence
A4
"""
assert self_check_gaps(fenced, report) == [], self_check_gaps(fenced, report)
assert self_check_gaps(fenced, "## Summary\n```\n## Self-check\nA1 A2 A3 U1\n```\n") == ["section"], \
    "a Self-check heading inside a code sample isn't the section"

# end to end: the channel's result action refuses before touching any clone, and posts once the rows are there
import importlib.util, tempfile
spec = importlib.util.spec_from_file_location("hive_channel", Path(__file__).resolve().parent.parent / "adapters/iter/channels/hive.py")
ch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ch)


class H:
    actor = "bot.one"

    def __init__(self, repos, conf=None):
        self.c, self.calls = conf or {}, []
        self.task = {"id": "t-1", "title": "measure it", "owner": self.actor, "status": "in_progress",
                     "order": {"repository": "ws", "commit_oid": "ws:abc", "path": "orders/t-1.md"},
                     "ext": {"repos": repos}}

    def state(self):
        return {"tasks": {"t-1": self.task}}

    def pin_text(self, pin):
        assert pin == self.task["order"]
        return order

    def work(self, r, tid):
        self.calls.append(("work", r))
        raise AssertionError("a refused result must not reach the clone")

    def report(self, t, kind, text):
        self.calls.append(("report", kind))
        return "pin.json"

    def last_event(self, *a):
        return None

    def emit(self, typ, tid, data=None, refs=(), **kw):
        self.calls.append(("emit", typ))
        return {"position": 7}


with tempfile.TemporaryDirectory() as d:
    ch.configure(d)
    ch.TASKS.mkdir(parents=True)
    h = H(["code-repo"])
    try:
        ch.do(h, {"action": "result", "task": "t-1", "text": "## Summary\nDone."})
        raise SystemExit("a result without its Self-check was posted")
    except ch.Failed as e:
        assert "no \"## Self-check\" section" in str(e) and "Nothing was committed" in str(e), e
    try:
        ch.do(h, {"action": "result", "task": "t-1", "text": full.replace("| U2 |", "| -- |")})
        raise SystemExit("a result missing U2 was posted")
    except ch.Failed as e:
        assert "no row for U2" in str(e), e
    assert h.calls == [], h.calls                       # refused before any clone, report or event
    h = H([])                                           # all rows there (a task with no code): posted
    assert "result posted on t-1" in ch.do(h, {"action": "result", "task": "t-1", "text": full})
    assert h.calls == [("report", "result"), ("emit", "task.result_posted")], h.calls
    h = H([], {"self_check": False})                    # turned off in the channel's config: posted without
    assert "result posted" in ch.do(h, {"action": "result", "task": "t-1", "text": "## Summary\nDone."})
print("PASSED")
