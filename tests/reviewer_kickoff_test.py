#!/usr/bin/env python3
"""The reviewer runner's kickoff (v0.5.92): what fails a result and what is only a note, every finding in one review,
needs_information only with what couldn't be judged; and the task's latest earlier reviews (not the current
result's), cut to size, before the questions, answers and notes that may have settled them.

    python3 tests/reviewer_kickoff_test.py
"""
import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "adapters" / "reviewer"))
spec = importlib.util.spec_from_file_location("reviewer_runner", ROOT / "adapters" / "reviewer" / "reviewer_runner.py")
rr = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rr)


def check(name, cond, detail=""):
    print(("ok   " if cond else "FAIL ") + name + ("" if cond else f": {detail}"))
    cond or sys.exit(1)


def review(i, who, verdict, result):
    return {"type": "review.recorded", "actor": {"id": who}, "recorded_at": f"2026-12-1{i}T10:00:00Z",
            "data": {"verdict": verdict, "result_event": result},
            "refs": [{"rel": "review", "pin": {"path": f"review-{i}.md"}}]}


EVENTS = [review(1, "reviewer.sol", "failed", "r1"), review(2, "reviewer.sol", "failed", "r2"),
          review(3, "reviewer.sol", "needs_information", "r3"), review(4, "reviewer.sol", "failed", "r4"),
          {"type": "task.answered", "actor": {"id": "cos"}, "recorded_at": "2026-12-14T11:00:00Z",
           "refs": [{"rel": "answer", "pin": {"path": "answer.md"}}]}]
TEXTS = {"order.md": "Do A1 and A2.", "result.md": "Done.", "review-1.md": "first findings",
         "review-2.md": "second findings", "review-3.md": "x" * 9000, "review-4.md": "fourth findings",
         "answer.md": "A2 may use the old base."}


class H:
    actor = "reviewer.astra"
    c = {}

    def hive(self, *a):
        return json.dumps({"events": EVENTS})

    def read_pin(self, pin):
        return TEXTS[(pin or {}).get("path")]


t = {"id": "t1", "title": "x", "order": {"path": "order.md"},
     "current_result": {"event_id": "r5", "author": "worker.bot", "pin": {"path": "result.md"}}}
k = rr.kickoff(H(), t)
check("what fails, and the rest as notes", "and nothing else" in k and "Notes (not failing)" in k)
check("every finding in one review", "List every finding in this one review" in k)
check("needs_information says what couldn't be judged", "the path and the error you got" in k)
check("the latest 3 earlier reviews, oldest first", "first findings" not in k and k.index("second findings")
      < k.index("fourth findings"), k)
check("each cut to size", "[... cut]" in k and "x" * 5001 not in k)
check("who and what verdict", "### needs_information, by reviewer.sol, 2026-12-13T10:00" in k)
check("earlier reviews come before the answers that may settle them",
      k.index("## Earlier reviews") < k.index("## Questions, answers and notes") < k.index("old base"))
t["current_result"]["event_id"] = "r4"
check("the current result's own review is not an earlier one", "fourth findings" not in rr.kickoff(H(), t))
EVENTS[:] = EVENTS[-1:]
check("no earlier reviews: no section", "## Earlier reviews" not in rr.kickoff(H(), t))
print("PASSED: reviewers get what fails a result, and the task's earlier reviews")
