#!/bin/bash
# review-finish.sh <stream-file> claude -p ... "<prompt>"
#
# Runs a reviewer's Claude Code session (stream-json to stdout, which the launcher writes to <stream-file>). If the
# session ends without a verdict on the record (no review.recorded since the latest review.assigned on the task), it
# resumes the same session once (`claude --resume <session_id>`, the same flags) and asks it to record the verdict
# it reached. Only then does the process end, and the supervisor's ladder (escalation to the chief of staff) applies.
#
# Why: 1-hive r3-d2-log (2026-12-18), reviewer.claude.1 wrote its whole review, verdict "failed" and findings, as its
# final message and never emitted review.recorded. The supervisor escalated "process ended without a verdict", and
# the 14-minute review was redone from scratch.
#
# Not resumed: a session stopped by the 90-minute cap (rc 124/137) or one that hit a usage or quota limit (the
# dispatcher relaunches those), one with no session id, or when the record can't be read. Run in the task folder
# (the launcher's working directory), where hive.env is.
set -uo pipefail
STREAM=$1; shift
"$@"
rc=$?
case "$rc" in 124|137|143) exit "$rc" ;; esac
[ -s "$STREAM" ] || exit "$rc"
# The supervisor's CAPACITY_SIGNS, over the same tail: a limit is the dispatcher's to relaunch, not a resume's.
if tail -c 6000 "$STREAM" | grep -qiE 'out of credits|session limit|usage limit|rate limit|hit your limit|spend limit|credit balance is too low|quota|overloaded'; then
  exit "$rc"
fi
# shellcheck disable=SC1091
[ -f ./hive.env ] && . ./hive.env
TASK=${HIVE_TASK:-}
[ -n "$TASK" ] || exit "$rc"
state=$(hive task "$TASK" 2>/dev/null | python3 -c '
import json, sys
try:
    ev = json.load(sys.stdin)["events"]
except Exception:
    print("unknown"); sys.exit()
asg = max((e["position"] for e in ev if e["type"] == "review.assigned"), default=0)
print("recorded" if any(e["type"] == "review.recorded" and e["position"] > asg for e in ev) else "missing")')
[ "$state" = missing ] || exit "$rc"
sid=$(python3 - "$STREAM" <<'EOF'
import json, sys
for line in open(sys.argv[1], errors="replace"):
    try:
        e = json.loads(line)
    except ValueError:
        continue
    if isinstance(e, dict) and e.get("session_id"):
        print(e["session_id"]); break
EOF
)
[ -n "$sid" ] || exit "$rc"
prompt="Your session ended, but no verdict is on the record: there is no review.recorded on task $TASK since this review was assigned. If you reached a verdict, record it now exactly as your review contract says (commit and pin the review report, then emit review.recorded with the verdict and the review ref), and end. If you hadn't finished reviewing, finish first, then record it. Don't start the review over."
printf '%s\n' "{\"type\":\"system\",\"subtype\":\"hive_review_resume\",\"session_id\":\"$sid\",\"reason\":\"no verdict on the record\"}"
args=("$@")
unset 'args[${#args[@]}-1]'   # the kickoff prompt: the resumed session already has it
"${args[@]}" --resume "$sid" "$prompt"
exit $?
