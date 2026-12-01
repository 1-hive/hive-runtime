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
    assert acc["gone"]["error"].startswith("can't read its token file"), acc["gone"]
    print(p.stdout.strip())
    # the hive's token is refused at the next probe: its error, and the last good reading with when it was taken
    (tmp / "token-b").write_text(SECRET + "revoked\n")
    run()
    hive = {a["id"]: a for a in json.loads(out.read_text())["accounts"]}["hive"]
    assert hive["error"].startswith("Not logged in") and hive["windows"]["five_hour"]["utilization"] == 1.0
    assert hive["read_at"] < hive["checked_at"], hive
    print("PASSED: each account's windows, extra usage and refusals from a probe; no token written; "
          "a failed probe keeps the last reading")


if __name__ == "__main__":
    main()
