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
print("PASSED")
