#!/usr/bin/env python3
"""claude-usage.py: each Claude account's limits from a probe's rate_limit_event, for the Floor.

    python3 tests/claude_usage_test.py

Readings from real probes (2026-12-01: the hive's account past its 5-hour limit on extra usage, Andy's at 4%), a
refused login, a probe without a result; then the whole run with a stand-in claude: the token reaches the probe only
in its environment and never the output, and a failed probe keeps the last good reading.
"""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
SECRET = "sk-ant-oat01-THIS-TOKEN-MUST-NEVER-BE-WRITTEN"

OVER = {"type": "rate_limit_event", "rate_limit_info": {
    "status": "rejected", "resetsAt": 1796155800, "rateLimitType": "five_hour", "overageStatus": "allowed",
    "overageResetsAt": 1798761600, "isUsingOverage": True, "overageInUse": True, "unifiedWindows": {
        "five_hour": {"utilization": 1, "resetsAt": 1796155800, "status": "rejected", "surpassedThreshold": 1},
        "seven_day": {"utilization": 0.72, "resetsAt": 1796508000, "status": "allowed"}}}}
FINE = {"type": "rate_limit_event", "rate_limit_info": {
    "status": "allowed", "resetsAt": 1796166000, "rateLimitType": "five_hour", "overageStatus": "allowed",
    "isUsingOverage": False, "unifiedWindows": {
        "five_hour": {"utilization": 0.04, "resetsAt": 1796166000, "status": "allowed"},
        "seven_day": {"utilization": 0.11, "resetsAt": 1796662800, "status": "allowed"}}}}
OK = {"type": "result", "subtype": "success", "is_error": False, "result": "OK"}


def stream(*events):
    return "".join(json.dumps(e) + "\n" for e in ({"type": "system", "subtype": "init"}, *events))


def load():
    spec = importlib.util.spec_from_file_location("claude_usage", HERE / "claude-usage.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def main():
    mod = load()
    r = mod.parse(stream(OVER, OK))
    assert r["error"] is None and r["using_overage"] is True and r["status"] == "rejected", r
    assert r["windows"]["five_hour"] == {"utilization": 1.0, "resets_at": 1796155800, "status": "rejected"}, r
    assert r["windows"]["seven_day"]["utilization"] == 0.72
    r = mod.parse(stream(FINE, OK))
    assert r["using_overage"] is False and r["windows"]["five_hour"]["utilization"] == 0.04 and r["error"] is None
    r = mod.parse(stream({"type": "result", "is_error": True, "result": "Failed to authenticate. API Error: 401 "
                          "{\"error\":{\"message\":\"OAuth access token has been revoked.\"}}"}))
    assert "revoked" in r["error"] and "windows" not in r, r
    assert mod.parse("not json\n")["error"] == "the probe gave no result"
    assert mod.parse(stream(OK))["error"] == "the probe answered without limit data"

    # the whole run, with a stand-in claude that answers by token
    tmp = Path(tempfile.mkdtemp(prefix="claude-usage-"))
    fake = tmp / "claude"
    fake.write_text(f"""#!{sys.executable}
import json, os, sys
t = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN", "")
assert {SECRET!r} not in " ".join(sys.argv), "token on the command line"
ev = {{"good": {json.dumps(FINE)!r}, "over": {json.dumps(OVER)!r}}}
for k, e in ev.items():
    if t.endswith(k):
        print(json.dumps({{"type": "system"}})); print(e); print({json.dumps(OK)!r})
        break
else:
    print(json.dumps({{"type": "result", "is_error": True, "result": "Not logged in · Please run /login"}}))
""")
    fake.chmod(0o755)
    for name, tail in (("a", "good"), ("b", "over"), ("c", "dead")):
        (tmp / f"token-{name}").write_text(SECRET + tail + "\n")
    conf = tmp / "accounts.json"
    conf.write_text(json.dumps({"accounts": [
        {"id": "andy", "name": "Andy's Claude", "token_file": str(tmp / "token-a"), "used_by": ["fallback"]},
        {"id": "hive", "name": "Hive's Claude", "token_file": str(tmp / "token-b"), "used_by": ["chief of staff"]},
        {"id": "old", "token_file": str(tmp / "token-c")},
        {"id": "gone", "token_file": str(tmp / "missing")}]}))
    out = tmp / "usage" / "claude-accounts.json"
    run = lambda: subprocess.run([sys.executable, str(HERE / "claude-usage.py"), "--config", str(conf), "--out", str(out),
                                  "--claude", str(fake)], capture_output=True, text=True, check=True)
    p = run()
    raw = out.read_text()
    assert SECRET not in raw and SECRET not in p.stdout + p.stderr, "token leaked"
    assert oct(out.stat().st_mode & 0o777) == "0o644"
    acc = {a["id"]: a for a in json.loads(raw)["accounts"]}
    assert acc["andy"]["windows"]["seven_day"]["utilization"] == 0.11 and not acc["andy"]["error"]
    assert acc["andy"]["read_at"] == acc["andy"]["checked_at"] and acc["andy"]["used_by"] == ["fallback"]
    assert acc["hive"]["using_overage"] is True and acc["hive"]["name"] == "Hive's Claude"
    assert acc["old"]["error"].startswith("Not logged in") and "windows" not in acc["old"]
    assert acc["gone"]["unmeasured"] == "no token stored yet" and not acc["gone"].get("error"), acc["gone"]
    print(p.stdout.strip())
    # the hive's token is refused at the next probe: its error, and the last good reading with when it was taken
    (tmp / "token-b").write_text(SECRET + "revoked\n")
    run()
    hive = {a["id"]: a for a in json.loads(out.read_text())["accounts"]}["hive"]
    assert hive["error"].startswith("Not logged in") and hive["windows"]["five_hour"]["utilization"] == 1.0
    assert hive["read_at"] < hive["checked_at"], hive
    print("PASSED: each account's windows, extra usage and refusals from a probe; no token written; "
          "a failed probe keeps the last reading")


def rec(id_, five, week=0.3, over=False, fresh=True, error=None, reset=1796155800):
    r = {"id": id_, "name": f"{id_.capitalize()}'s Claude", "checked_at": 100.0, "read_at": 100.0 if fresh else 50.0,
         "using_overage": over, "windows": {
             "five_hour": {"utilization": five, "resets_at": reset, "status": "rejected" if five >= 1 else "allowed"},
             "seven_day": {"utilization": week, "resets_at": reset + 86400, "status": "allowed"}}}
    if error:
        r["error"] = error
    return r


def switching():
    mod = load()
    sw = {"primary": "hive", "fallback": "andy", "at": 95, "back_under": 90}
    d = lambda on, h, a: mod.decide(on, {"hive": h, "andy": a}, sw)
    assert d("hive", rec("hive", 0.96), rec("andy", 0.05)) == ("andy", "Hive's Claude at 96% of its 5-hour limit")
    assert d("hive", rec("hive", 0.94), rec("andy", 0.05)) == ("hive", None), "under 95: stays"
    assert d("hive", rec("hive", 0.5, week=0.97), rec("andy", 0.05)) == ("andy", "Hive's Claude at 97% of its weekly limit")
    assert d("hive", rec("hive", 1.0, over=True), rec("andy", 0.05))[0] == "andy", "past the limit, on extra usage"
    assert d("hive", rec("hive", 0.3, over=True), rec("andy", 0.05)) == ("andy", "Hive's Claude is on extra usage")
    assert d("andy", rec("hive", 0.92), rec("andy", 0.2)) == ("andy", None), "not under 90 yet: stays"
    assert d("andy", rec("hive", 0.03), rec("andy", 0.2)) == ("hive", "Hive's Claude is under 90% again"), "after its reset"
    assert d("andy", rec("hive", 0.96), rec("andy", 0.95)) == (
        "hive", "Andy's Claude is near its limit too (95% of its 5-hour limit)"), "nowhere left to go: back"
    assert d("hive", rec("hive", 0.97), rec("andy", 0.96)) == ("hive", None), "no room on the fallback: stays"
    assert d("hive", rec("hive", 1.0, over=True), rec("andy", 0.93)) == ("hive", None), \
        "the fallback has only a few percent left: not worth a move (2026-12-02)"
    assert d("hive", rec("hive", 1.0, over=True), rec("andy", 0.89))[0] == "andy", "under 90: room"
    assert d("andy", rec("hive", 0.97), rec("andy", 0.93)) == ("andy", None), "once there, it stays until 95"
    assert d("andy", rec("hive", 0.03, fresh=False, error="the probe took over 120 s"), rec("andy", 0.2)) == ("andy", None), \
        "the primary's probe failed: no move"
    assert d("hive", rec("hive", 0.5, fresh=False, error="the probe took over 120 s"), rec("andy", 0.2)) == ("hive", None)
    dead = {"id": "hive", "name": "Hive's Claude", "checked_at": 100.0, "error": "401 OAuth access token has been revoked"}
    assert d("hive", dead, rec("andy", 0.2)) == ("andy", "Hive's Claude's login is refused")
    assert d("andy", dead, rec("andy", 0.2)) == ("andy", None), "refused stays refused: stays on the fallback"
    assert d("hive", rec("hive", 0.96), {"id": "andy", "checked_at": 100.0, "error": "Not logged in"}) == ("hive", None)

    # the whole run: the apply command gets the account, the account before, and when the primary is back
    tmp = Path(tempfile.mkdtemp(prefix="claude-switch-"))
    fake = tmp / "claude"
    fake.write_text(f"""#!{sys.executable}
import json, os, sys
t = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN", "")
ev = json.load(open(os.path.join(os.path.dirname(sys.argv[0]), "events.json")))
print(json.dumps({{"type": "system"}}))
print(json.dumps(ev[t[-1]])); print(json.dumps({{"type": "result", "is_error": False, "result": "OK"}}))
""")
    fake.chmod(0o755)
    def readings(h, a):
        (tmp / "events.json").write_text(json.dumps({"1": {"type": "rate_limit_event", "rate_limit_info": h},
                                                     "2": {"type": "rate_limit_event", "rate_limit_info": a}}))
    info = lambda five, reset=1796155800: {"status": "rejected" if five >= 1 else "allowed", "isUsingOverage": False,
                                          "unifiedWindows": {"five_hour": {"utilization": five, "resetsAt": reset,
                                                                           "status": "allowed"}}}
    (tmp / "t1").write_text(SECRET + "1")
    (tmp / "t2").write_text(SECRET + "2")
    apply = tmp / "apply"
    apply.write_text(f"""#!/bin/sh
echo "$1 from=$CLAUDE_SWITCH_FROM until=$CLAUDE_SWITCH_UNTIL p=$CLAUDE_SWITCH_PRIMARY f=$CLAUDE_SWITCH_FALLBACK" >> {tmp}/calls
cp {tmp}/out.json {tmp}/during.json
[ -f {tmp}/fail ] && {{ echo "protocosmo: order set failed"; exit 1; }}
echo "marks and gateways on $1"
""")
    apply.chmod(0o755)
    conf = tmp / "accounts.json"
    conf.write_text(json.dumps({"accounts": [{"id": "hive", "name": "Hive's Claude", "token_file": str(tmp / "t1")},
                                             {"id": "andy", "name": "Andy's Claude", "token_file": str(tmp / "t2")}],
                                "switch": {**sw, "apply": [str(apply)]}}))
    out = tmp / "out.json"
    def run():
        subprocess.run([sys.executable, str(HERE / "claude-usage.py"), "--config", str(conf), "--out", str(out),
                        "--claude", str(fake)], capture_output=True, text=True, check=True)
        return json.loads(out.read_text())["switch"]
    readings(info(0.5), info(0.05))
    s1 = run()
    assert s1["on"] == "hive" and s1["applied"] and s1["until"] is None and s1["reason"] is None, s1
    readings(info(0.96), info(0.05))
    s2 = run()
    assert s2["on"] == "andy" and s2["reason"] == "Hive's Claude at 96% of its 5-hour limit" and s2["until"] == 1796155800, s2
    assert s2["since"] > s1["since"] and s2["detail"] == "marks and gateways on andy"
    during = json.loads((tmp / "during.json").read_text())
    assert during["switch"]["on"] == "andy" and during["switch"]["applying"] is True and "applied" not in during["switch"] \
        and during["accounts"][0]["windows"]["five_hour"]["utilization"] == 0.96, "the Floor sees the move while it runs"
    assert "applying" not in s2 and "from" not in s2 and "from" not in during["switch"], s2
    s3 = run()
    assert s3["on"] == "andy" and s3["since"] == s2["since"] and s3["reason"] == s2["reason"], "stays, same since"
    (tmp / "fail").write_text("")
    s4 = run()
    assert s4["on"] == "andy" and s4["applied"] is False and "order set failed" in s4["detail"], s4
    (tmp / "fail").unlink()
    run()
    during = json.loads((tmp / "during.json").read_text())["switch"]
    assert during["applying"] and during["applied"] is False and "order set failed" in during["detail"], \
        "a retry keeps showing the last failure until it ends"
    readings(info(0.02, reset=1796173800), info(0.1))
    s5 = run()
    assert s5["on"] == "hive" and s5["reason"] == "Hive's Claude is under 90% again" and s5["until"] is None, s5
    calls = (tmp / "calls").read_text().splitlines()
    assert calls[0] == "hive from=hive until= p=hive f=andy", calls
    assert calls[1] == "andy from=hive until=1796155800 p=hive f=andy", calls
    assert calls[2].startswith("andy from=andy") and calls[5].startswith("hive from=andy until="), calls
    assert SECRET not in out.read_text()
    print("PASSED: the hive moves to the fallback at 95 % when it has room (under 90 %), stays until the primary is "
          "under 90 %, returns; the apply command runs every time with the account; the readings are written before "
          "it; a failed apply is kept")


def pausing():
    """No account has room: the hive pauses where it is (no move), and resumes once one is under 90 %."""
    mod = load()
    sw = {"primary": "hive", "fallback": "andy", "at": 95, "back_under": 90, "pause": ["p"]}
    conf = {"switch": sw}
    R1, R2 = 1796155800, 1796170000
    plan = lambda old, h, a: mod.plan(conf, {"hive": h, "andy": a}, old, 500.0)
    s = plan({"on": "hive"}, rec("hive", 1.0, over=True, reset=R1), rec("andy", 0.95, reset=R2))
    assert s["paused"] and s["on"] == "hive" and s["paused_since"] == 500.0 and s["resume_at"] == R1, s
    assert s["pause_reason"] == ("both Claude accounts are at their limits: Hive's Claude at 100% of its 5-hour limit "
                                 "(extra usage); Andy's Claude at 95% of its 5-hour limit"), s["pause_reason"]
    s2 = mod.plan(conf, {"hive": rec("hive", 1.0, over=True), "andy": rec("andy", 0.97)}, s, 800.0)
    assert s2["paused"] and s2["paused_since"] == 500.0 and s2["on"] == "hive", "still no room: stays paused"
    stale = {"id": "andy", "checked_at": 100.0, "read_at": 50.0, "error": "the probe took over 120 s",
             "windows": rec("andy", 0.02)["windows"]}
    assert plan(s, rec("hive", 1.0, over=True, fresh=False), stale)["paused"], "no fresh reading: no change"
    s3 = plan(s, rec("hive", 1.0, over=True), rec("andy", 0.02))
    assert not s3["paused"] and s3["on"] == "andy" and s3["from"] == "hive" and s3["paused_since"] is None, s3
    assert s3["pause_reason"] == "Andy's Claude has room again (30% of its weekly limit)" and s3["resume_at"] is None, s3
    assert plan(s3 | {"from": None}, rec("hive", 1.0, over=True), rec("andy", 0.5))["pause_reason"] is None, \
        "the resume's reason is told once"
    s4 = plan({"on": "andy"}, rec("hive", 0.2, week=1.0, over=True), rec("andy", 0.96))
    assert s4["paused"] and s4["on"] == "andy", "the fallback full, the primary on extra usage: paused, no move back"
    s5 = plan(s4, rec("hive", 0.2, week=1.0, over=True), rec("andy", 0.01))
    assert not s5["paused"] and s5["on"] == "andy" and s5["from"] == "andy", "the fallback resets: resumes there"
    s6 = plan({"on": "hive"}, rec("hive", 0.96), rec("andy", 0.93))
    assert s6["paused"] and s6["on"] == "hive", "the fallback's last few percent aren't room: paused"
    assert not plan(s6, rec("hive", 0.01), rec("andy", 0.93))["paused"], "the primary resets: resumes on it"
    dead = {"id": "hive", "name": "Hive's Claude", "checked_at": 100.0, "error": "401 OAuth access token has been revoked"}
    s7 = plan({"on": "hive"}, dead, rec("andy", 0.99))
    assert s7["paused"] and "Hive's Claude's login is refused" in s7["pause_reason"], s7
    assert "paused" not in mod.plan({"switch": {k: v for k, v in sw.items() if k != "pause"}},
                                    {"hive": rec("hive", 1.0, over=True), "andy": rec("andy", 0.97)}, {"on": "hive"}, 1.0)

    # the commands: paused, only the pause command runs ("stop"); resumed, the apply command, then "resume"
    tmp = Path(tempfile.mkdtemp(prefix="claude-pause-"))
    log = tmp / "calls"
    cmd = tmp / "cmd"
    cmd.write_text(f"""#!/bin/sh
echo "$0 $* reason=$CLAUDE_PAUSE_REASON until=$CLAUDE_PAUSE_UNTIL" >> {log}
[ "$2" = resume ] && [ -f {tmp}/was-paused ] && {{ rm {tmp}/was-paused; echo "resumed 26 processes"; }}
[ "$2" = stop ] && touch {tmp}/was-paused
exit 0
""")
    cmd.chmod(0o755)
    conf2 = {"switch": {**sw, "pause": [str(cmd), "pause"], "apply": [str(cmd), "apply"]}}
    a = mod.apply(conf2, s)
    assert a["applied"] and "from" not in a and "applying" not in a, a
    calls = log.read_text().splitlines()
    assert calls == [f"{cmd} pause stop reason={s['pause_reason']} until={R1}"], calls
    a3 = mod.apply(conf2, s3)
    calls = log.read_text().splitlines()[1:]
    assert [c.split(" reason=")[0] for c in calls] == [f"{cmd} apply andy", f"{cmd} pause resume"], calls
    assert a3["applied"] and a3["detail"] == "resumed 26 processes", a3
    log.unlink()
    a5 = mod.apply(conf2, s5)
    assert [c.split(" reason=")[0] for c in log.read_text().splitlines()] == [f"{cmd} apply andy", f"{cmd} pause resume"]
    assert a5["detail"] == "" and a5["applied"], "nothing to resume: no news"
    print("PASSED: no account with room pauses the hive where it is (only the pause command runs); it resumes on the "
          "account with room under 90 %: the apply command, then the pause command's resume")


def three_accounts():
    """An order of three: the hive goes down the order as accounts fill, and back up as earlier ones reset."""
    mod = load()
    sw = {"order": ["hive", "andy", "personal"], "at": 95, "back_under": 90, "pause": ["p"]}
    d = lambda on, h, a, q: mod.decide(on, {"hive": h, "andy": a, "personal": q}, sw)
    assert mod.order_of({"primary": "hive", "fallback": "andy"}) == ["hive", "andy"]
    assert d("hive", rec("hive", 0.5), rec("andy", 0.5), rec("personal", 0.1)) == ("hive", None)
    assert d("hive", rec("hive", 0.96), rec("andy", 0.5), rec("personal", 0.1)) == (
        "andy", "Hive's Claude at 96% of its 5-hour limit"), "the second first"
    assert d("hive", rec("hive", 0.96), rec("andy", 0.92), rec("personal", 0.1)) == (
        "personal", "Hive's Claude at 96% of its 5-hour limit"), "the second has no room: the third"
    assert d("andy", rec("hive", 1.0, over=True), rec("andy", 0.96), rec("personal", 0.1)) == (
        "personal", "Andy's Claude at 96% of its 5-hour limit")
    assert d("andy", rec("hive", 1.0), rec("andy", 0.5), rec("personal", 0.1)) == ("andy", None)
    assert d("personal", rec("hive", 1.0), rec("andy", 0.92), rec("personal", 0.5)) == ("personal", None), \
        "not under 90 yet: stays"
    assert d("personal", rec("hive", 1.0), rec("andy", 0.05), rec("personal", 0.5)) == (
        "andy", "Andy's Claude is under 90% again"), "an earlier one resets: back to it"
    assert d("personal", rec("hive", 0.05), rec("andy", 0.05), rec("personal", 0.5)) == (
        "hive", "Hive's Claude is under 90% again"), "the earliest with room"
    assert d("personal", rec("hive", 1.0, over=True), rec("andy", 0.97), rec("personal", 0.96)) == (
        "hive", "Personal's Claude is near its limit too (96% of its 5-hour limit)"), "nowhere left: the first"
    dead = lambda i: {"id": i, "name": f"{i.capitalize()}'s Claude", "checked_at": 100.0, "error": "401 revoked"}
    assert d("personal", dead("hive"), rec("andy", 0.97), rec("personal", 0.96))[0] == "andy", \
        "nowhere left: the first whose login works"
    assert d("hive", dead("hive"), dead("andy"), rec("personal", 0.2)) == ("personal", "Hive's Claude's login is refused")

    conf = {"switch": sw}
    plan = lambda old, h, a, q: mod.plan(conf, {"hive": h, "andy": a, "personal": q}, old, 500.0)
    s = plan({"on": "andy"}, rec("hive", 1.0, over=True), rec("andy", 0.96), rec("personal", 0.2))
    assert not s["paused"] and s["on"] == "personal" and s["order"] == ["hive", "andy", "personal"] \
        and s["primary"] == "hive" and s["fallback"] == "andy" and s["until"] == 1796155800, s
    s2 = plan(s, rec("hive", 1.0, over=True), rec("andy", 0.97), rec("personal", 0.96))
    assert s2["paused"] and s2["on"] == "personal" and s2["pause_reason"].startswith(
        "all 3 Claude accounts are at their limits: Hive's Claude at 100%"), s2
    s3 = plan(s2, rec("hive", 1.0, over=True), rec("andy", 0.02), rec("personal", 0.96))
    assert not s3["paused"] and s3["on"] == "andy" and s3["from"] == "personal", "resumes on the one with room"
    assert plan({"on": "gone"}, rec("hive", 0.2), rec("andy", 0.2), rec("personal", 0.2))["on"] == "hive", \
        "an account no longer in the order: the first"
    print("PASSED: three accounts: down the order as they fill (skipping one without room), back to the earliest "
          "with room, pause when none has room, resume where there is")


def accounts_set_up_and_limits():
    """An account without a token waits in the order (never taken, left at once if it was on it); an account's own
    `at`/`back_under`; `until` is when the first earlier account has room; `full` lists what the bots must skip."""
    mod = load()
    sw = {"order": ["hive", "andy", "personal"], "at": 95, "back_under": 90, "pause": ["p"]}
    waiting = {"id": "personal", "name": "Personal's Claude", "checked_at": 100.0, "unmeasured": "no token stored yet"}
    d = lambda on, h, a, q: mod.decide(on, {"hive": h, "andy": a, "personal": q}, sw)
    assert d("andy", rec("hive", 1.0), rec("andy", 0.96), waiting) == ("hive", "Andy's Claude is near its limit too "
                                                                       "(96% of its 5-hour limit)"), "never to one not set up"
    assert d("personal", rec("hive", 1.0), rec("andy", 0.5), waiting)[0] == "andy", "off one not set up at once"
    assert d("personal", rec("hive", 1.0), rec("andy", 0.93), waiting)[0] == "andy", \
        "off one not set up even to one without room"
    s = mod.plan({"switch": sw}, {"hive": rec("hive", 1.0, over=True), "andy": rec("andy", 0.97), "personal": waiting},
                 {"on": "andy"}, 500.0)
    assert s["paused"] and s["pause_reason"].startswith("both Claude accounts are at their limits"), s
    assert mod.room_at(waiting, 90) is None

    own = dict(rec("personal", 0.72), at=70)   # its owner keeps 30 % for himself
    assert mod.limits(sw, own) == (70.0, 65.0) and mod.limits(sw, {"at": 70, "back_under": 50}) == (70.0, 50.0)
    assert mod.limits(sw, {"back_under": 80}) == (95.0, 80.0) and mod.limits(sw) == (95.0, 90.0)
    assert d("andy", rec("hive", 1.0), rec("andy", 0.96), own)[0] == "hive", "personal at its own 70: no room there"
    assert d("andy", rec("hive", 1.0), rec("andy", 0.96), dict(rec("personal", 0.6), at=70))[0] == "personal"
    assert d("personal", rec("hive", 1.0), rec("andy", 0.96), dict(rec("personal", 0.66), at=70))[0] == "personal"
    assert d("personal", rec("hive", 1.0), rec("andy", 0.96), dict(rec("personal", 0.71), at=70))[0] == "hive"

    h = rec("hive", 0.5, week=1.0)
    h["windows"]["seven_day"]["resets_at"] = 1797000000.0
    a = rec("andy", 1.0, over=True, reset=1796200000.0)
    s = mod.plan({"switch": sw}, {"hive": h, "andy": a, "personal": rec("personal", 0.1)}, {"on": "personal"}, 500.0)
    assert s["on"] == "personal" and s["until"] == 1796200000.0, f"the earliest of the two: Andy's 5-hour ({s})"
    assert s["full"] == ["hive", "andy"], s
    s = mod.plan({"switch": sw}, {"hive": rec("hive", 0.1), "andy": a, "personal": waiting}, {"on": "hive"}, 500.0)
    assert s["on"] == "hive" and s["until"] is None and s["full"] == ["andy", "personal"], s
    print("PASSED: an account without a token waits in the order; an account's own limits; until is the first "
          "earlier account's room; full lists the accounts the bots skip")


def soonest_reset():
    """"rank": "soonest_reset": the order sorted by weekly reset, soonest first; the 5-hour window still gates; a move
    back to an account ranked earlier waits min_stay_seconds, a move off a full one doesn't."""
    mod = load()
    D = 86400

    def r(id_, five, week, week_reset, fresh=True):
        x = rec(id_, five, week=week, fresh=fresh)
        x["windows"]["seven_day"]["resets_at"] = week_reset
        return x
    sw = {"order": ["hive", "andy", "personal"], "rank": "soonest_reset", "at": 95, "back_under": 90}
    conf = {"switch": sw}
    # 2026-12-16: the hive's at 95% weekly (resets the 19th), Andy's 40% (the 21st), the personal one 49% (the 18th)
    now = 1797440000.0
    recs = {"hive": r("hive", 0.0, 0.95, now + 3.2 * D), "andy": r("andy", 0.14, 0.40, now + 5 * D),
            "personal": r("personal", 0.03, 0.49, now + 2.1 * D)}
    assert mod.ranked(sw, recs) == ["personal", "hive", "andy"], mod.ranked(sw, recs)
    assert mod.ranked({**sw, "rank": "order"}, recs) == ["hive", "andy", "personal"], "the default: as written"
    s = mod.plan(conf, recs, {"on": "andy", "since": now - 3 * 3600}, now)
    assert s["on"] == "personal" and s["order"] == ["personal", "hive", "andy"] and s["rank"] == "soonest_reset", s
    assert "resets first" in s["reason"] and "would be lost" in s["reason"], s["reason"]
    assert s["full"] == ["hive"], "the hive's at 95%: the bots skip it"
    # on Andy's for under 2 hours: it stays (each move rebuilds every agent's prompt cache)
    s2 = mod.plan(conf, recs, {"on": "andy", "since": now - 1800}, now)
    assert s2["on"] == "andy", s2
    # ... unless Andy's is full: a move off a full account is never held
    full_andy = dict(recs, andy=r("andy", 0.97, 0.40, now + 5 * D))
    assert mod.plan(conf, full_andy, {"on": "andy", "since": now - 60}, now)["on"] == "personal"
    # the 5-hour window gates: personal at 96% of its 5-hour goes to the next with room (Andy's; the hive's is full)
    hot5 = dict(recs, personal=r("personal", 0.96, 0.49, now + 2.1 * D))
    s3 = mod.plan(conf, hot5, {"on": "personal", "since": now - 5 * 3600}, now)
    assert s3["on"] == "andy" and "5-hour" in s3["reason"], s3
    # personal resets: its next reset is a week away, so it goes last; the hive's (the 19th) is first but full
    after = {"hive": r("hive", 0.0, 0.95, now + 1.1 * D), "andy": r("andy", 0.1, 0.45, now + 2.9 * D),
             "personal": r("personal", 0.0, 0.0, now + 9.1 * D)}
    s4 = mod.plan(conf, after, {"on": "personal", "since": now - 3 * D}, now)
    assert s4["order"] == ["hive", "andy", "personal"] and s4["on"] == "andy", s4
    # an account with no reading keeps its place after the others
    gone = dict(recs, hive={"id": "hive", "checked_at": 100.0, "error": "401 revoked"})
    assert mod.ranked(sw, gone) == ["personal", "andy", "hive"], mod.ranked(sw, gone)
    print("PASSED: soonest_reset: weekly resets order the accounts; the 5-hour window gates; a move back waits "
          "min_stay_seconds, a move off a full account doesn't; no reading keeps its place last")


def limit_errors():
    """Andy, 2027-01-01: no extra paid usage. A probe turned away by a limit makes the account full (12-31: the hive
    stayed on the personal account, unpaused, while its probe said "You've hit your weekly limit"); an account on
    extra usage past a rejected window isn't probed until it resets."""
    mod = load()
    import time as _t
    weekly = "You've hit your weekly limit · resets 7pm (UTC)"
    spend = ("You've hit your individual spend limit · ask your admin to raise it at "
             "https://claude.ai/admin-settings/usage · your 5-hour limit resets 11am (UTC)")
    assert mod.limited({"error": weekly}) and mod.limited({"error": spend})
    assert not mod.limited({"error": "OAuth access token has been revoked. 401"}), "refused, not limited"
    assert not mod.limited({"error": "the probe took over 120 s"})
    sw = {"order": ["hive", "andy", "personal"], "at": 90, "back_under": 85}
    d = lambda on, h, a, q: mod.decide(on, {"hive": h, "andy": a, "personal": q}, sw)
    # on the hive, turned away by its spend limit (no windows read): moves to the next with room
    on, why = d("hive", {"id": "hive", "name": "Hive's Claude", "checked_at": 100.0, "error": spend},
                rec("andy", 0.05), rec("personal", 0.05))
    assert on == "andy" and why.startswith("Hive's Claude is past a limit (You've hit your individual spend"), why
    # the 12-31 case: every account full, the one it runs on turned away with its last reading kept (stale, low)
    conf = {"switch": {**sw, "pause": ["/bin/true"]}}
    personal = rec("personal", 0.2, fresh=False, error=weekly)
    s = mod.plan(conf, {"hive": rec("hive", 0.0, week=1.0, over=True), "andy": rec("andy", 0.96),
                        "personal": personal}, {"on": "personal"}, 500.0)
    assert s["paused"] and "Personal's Claude is past a limit" in s["pause_reason"], s
    assert s["on"] == "personal" and set(s["full"]) == {"hive", "andy"}, s
    # a kept reading with a rejected window that hasn't reset is full too; once it has reset, it isn't
    later = _t.time() + 3600
    stale = rec("hive", 1.0, over=True, fresh=False, reset=later)
    assert mod.limited(stale) and mod.full(stale, sw)
    assert not mod.limited(rec("hive", 1.0, over=True, fresh=False, reset=_t.time() - 60))
    # held: on extra usage past a rejected window, until its reset; not on extra usage, or reset: probe
    assert mod.held(stale, _t.time()) == later
    assert mod.held(rec("hive", 1.0, over=False, reset=later), _t.time()) is None, "turned away for free: probe"
    assert mod.held(rec("hive", 1.0, over=True, reset=_t.time() - 60), _t.time()) is None

    # the whole run: the held account isn't probed, its reading stands, it is full
    tmp = Path(tempfile.mkdtemp(prefix="claude-usage-"))
    os.chmod(tmp, 0o755)
    fake = tmp / "claude"
    fake.write_text(f"""#!{sys.executable}
import json, os
t = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN", "")
open({str(tmp / "calls")!r}, "a").write(t[-1] + "\\n")
print(json.dumps({{"type": "system"}})); print({json.dumps(json.dumps(FINE))}); print({json.dumps(json.dumps(OK))})
""")
    fake.chmod(0o755)
    (tmp / "calls").write_text("")
    os.chmod(tmp / "calls", 0o666)
    for n in ("1", "2"):
        (tmp / f"t{n}").write_text(SECRET + n)
    conf = tmp / "accounts.json"
    conf.write_text(json.dumps({"accounts": [{"id": "hive", "token_file": str(tmp / "t1")},
                                             {"id": "andy", "token_file": str(tmp / "t2")}],
                                "switch": {"order": ["hive", "andy"], "at": 90, "back_under": 85}}))
    out = tmp / "out.json"
    out.write_text(json.dumps({"v": 1, "accounts": [{**stale, "id": "hive"}], "switch": {"on": "hive"}}))
    subprocess.run([sys.executable, str(HERE / "claude-usage.py"), "--config", str(conf), "--out", str(out),
                    "--claude", str(fake)], capture_output=True, text=True, check=True)
    body = json.loads(out.read_text())
    acc = {a["id"]: a for a in body["accounts"]}
    assert (tmp / "calls").read_text().split() == ["2"], "the held hive account was probed"
    assert acc["hive"]["held_until"] == later and acc["hive"]["using_overage"] is True, acc["hive"]
    assert body["switch"]["on"] == "andy", body["switch"]
    print("PASSED: a probe turned away by a limit is full (moves, pauses); a held account on extra usage isn't "
          "probed until its window resets")


if __name__ == "__main__":
    main()
    switching()
    pausing()
    three_accounts()
    accounts_set_up_and_limits()
    soonest_reset()
    limit_errors()
