#!/usr/bin/env python3
"""A reviewer on Claude Code whose session ends without a verdict on the record is resumed once, in the same session,
and asked to record the verdict it reached (task-tools/review-finish.sh). 1-hive r3-d2-log (2026-12-18): reviewer
.claude.1 wrote its whole review, verdict "failed" and findings, as its final message, never emitted review.recorded,
and the 14-minute review was escalated and redone. Not resumed: a verdict already recorded, a usage limit, the
90-minute cap, no session id."""
import json, os, stat, subprocess, tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
FINISH = HERE / "task-tools" / "review-finish.sh"
SID = "e07e641a-3a04-4263-9737-cf1d6d7aab8b"


def setup(events: list[dict], final_text: str, rc: int = 0, with_sid: bool = True):
    d = Path(tempfile.mkdtemp())
    bin_ = d / "bin"
    bin_.mkdir()
    calls = d / "calls.jsonl"
    stream = d / "review-3.jsonl"
    init = {"type": "system", "subtype": "init", "cwd": str(d), "model": "claude-opus-5-5", "permissionMode": "auto"}
    if with_sid:
        init["session_id"] = SID
    first = [json.dumps(init),
             json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": final_text}]}}),
             json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": final_text,
                         **({"session_id": SID} if with_sid else {})})]
    # A fake claude: the first run prints the review's stream; a resumed run says it recorded the verdict.
    (bin_ / "claude").write_text(f"""#!/usr/bin/env python3
import json, sys
open({str(calls)!r}, "a").write(json.dumps(sys.argv[1:]) + "\\n")
if "--resume" in sys.argv:
    print(json.dumps({{"type": "result", "subtype": "success", "result": "recorded"}}))
    sys.exit(0)
print({chr(10).join(first)!r})
sys.exit({rc})
""")
    (bin_ / "hive").write_text(f"""#!/usr/bin/env python3
import json, sys
assert sys.argv[1:] == ["task", "r3-d2-log"], sys.argv
print(json.dumps({{"task": {{"id": "r3-d2-log"}}, "events": {json.dumps(events)}}}))
""")
    for f in ("claude", "hive"):
        (bin_ / f).chmod((bin_ / f).stat().st_mode | stat.S_IEXEC)
    (d / "hive.env").write_text(f"export HIVE_TASK=r3-d2-log PATH={bin_}:$PATH\n")
    return d, stream, calls


def run(d: Path, stream: Path) -> int:
    with open(stream, "w") as out:
        r = subprocess.run(["bash", str(FINISH), str(stream), "claude", "-p", "--model", "claude-opus-5-5",
                            "--permission-mode", "auto", "--output-format", "stream-json", "--verbose",
                            "THE KICKOFF PROMPT"], cwd=d, stdout=out, stderr=subprocess.PIPE, text=True,
                           env={**os.environ, "PATH": f"{d / 'bin'}:{os.environ['PATH']}"})
    return r.returncode


def calls(path: Path) -> list[list[str]]:
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


ASSIGNED = [{"position": 3660, "type": "review.assigned"}]
VERDICT_TEXT = ("**Verdict: failed.** Fixing the slice filter and cap, tightening the slicing test, and running the "
                "prefix test at every position would make this pass.")

# The r3-d2-log case: a review written out, no review.recorded on the record -> resumed once, same flags, new prompt.
d, stream, c = setup(ASSIGNED, VERDICT_TEXT)
assert run(d, stream) == 0
got = calls(c)
assert len(got) == 2, got
first, resumed = got
assert first[-1] == "THE KICKOFF PROMPT" and "--resume" not in first
i = resumed.index("--resume")
assert resumed[i + 1] == SID, resumed
assert resumed[:i] == first[:-1], (resumed, first)                 # the same flags, the kickoff prompt dropped
assert "review.recorded" in resumed[-1] and "r3-d2-log" in resumed[-1]
lines = stream.read_text().splitlines()
assert any('"hive_review_resume"' in line for line in lines), lines   # the stream says it resumed
assert lines[-1] == json.dumps({"type": "result", "subtype": "success", "result": "recorded"})

# A verdict already recorded after the assignment: no resume.
d, stream, c = setup(ASSIGNED + [{"position": 3662, "type": "review.recorded"}], VERDICT_TEXT)
assert run(d, stream) == 0 and len(calls(c)) == 1

# A verdict from an earlier assignment only (op review asked again): resumed.
d, stream, c = setup([{"position": 3650, "type": "review.recorded"}] + ASSIGNED, VERDICT_TEXT)
run(d, stream)
assert len(calls(c)) == 2

# A usage limit: the dispatcher relaunches it; no resume.
d, stream, c = setup(ASSIGNED, "You've hit your usage limit · resets 3am", rc=1)
assert run(d, stream) == 1 and len(calls(c)) == 1

# The 90-minute cap (timeout's 124): no resume, its rc kept.
d, stream, c = setup(ASSIGNED, VERDICT_TEXT, rc=124)
assert run(d, stream) == 124 and len(calls(c)) == 1

# No session id in the stream: nothing to resume.
d, stream, c = setup(ASSIGNED, VERDICT_TEXT, with_sid=False)
run(d, stream)
assert len(calls(c)) == 1

# The launcher runs reviewers on Claude Code through it, workers not.
launch = (HERE / "launch-task.sh").read_text()
assert 'FINISH=(); [ "$ROLE" = reviewer ] && FINISH=("$TT/bin/review-finish.sh" "$OUT")' in launch
assert launch.count('"${RUN[@]}" "${FINISH[@]}" claude -p') == 2
assert "task-tools/review-finish.sh" in launch

print("review_finish test: OK")
