#!/usr/bin/env python3
"""reviewer_usage: a Codex reviewer's beacon carries its login's usage limits, read from `codex app-server`
(account/rateLimits/read): the windows with percent used and reset, credits and plan; a refusal or silence is an error."""
import importlib.util
import json
import os
import signal
import stat
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("rr", ROOT / "adapters/reviewer/reviewer_runner.py")
rr = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rr)

tmp = Path(tempfile.mkdtemp())


def fake(name, answer):
    """A stand-in app-server: answers initialize, then id 2 with `answer` (None: says nothing more)."""
    f = tmp / name
    f.write_text(f"""#!{sys.executable}
import json, sys, time
for line in sys.stdin:
    m = json.loads(line)
    if m.get("id") == 1:
        print(json.dumps({{"id": 1, "result": {{}}}}), flush=True)
        print(json.dumps({{"method": "configWarning", "params": {{}}}}), flush=True)
    elif m.get("id") == 2:
        a = {answer!r}
        if a is None:
            time.sleep(30)
        print(json.dumps(dict(a, id=2)), flush=True)
        time.sleep(60)   # like the real one, it doesn't leave when the probe stops reading
""")
    f.chmod(f.stat().st_mode | stat.S_IEXEC)
    return [str(f), "app-server"]


ok = fake("ok", {"result": {"rateLimits": {
    "primary": {"usedPercent": 6, "windowDurationMins": 300, "resetsAt": 1797453837},
    "secondary": {"usedPercent": 100, "windowDurationMins": 10080, "resetsAt": 1797969061},
    "credits": {"hasCredits": False, "unlimited": False, "balance": None},
    "planType": "team", "rateLimitReachedType": "secondary", "spendControlReached": False}}})
u = rr.codex_usage(ok, timeout=20)
assert u["plan"] == "team" and u["reached"] == "secondary" and not u.get("error"), u
assert u["windows"] == [{"mins": 300, "used": 6, "resets_at": 1797453837},
                        {"mins": 10080, "used": 100, "resets_at": 1797969061}], u["windows"]
assert u["credits"] == {"has": False, "unlimited": False, "balance": None}, u

refused = fake("refused", {"error": {"code": -32600, "message": "codex account authentication required to read rate limits"}})
u = rr.codex_usage(refused, timeout=20)
assert u["error"].startswith("codex account authentication required"), u

u = rr.codex_usage(fake("silent", None), timeout=3)
assert "no answer" in u["error"], u
u = rr.codex_usage([str(tmp / "missing"), "app-server"], timeout=3)
assert u["error"].startswith("can't run"), u

# npm's codex is a launcher that starts the real binary as a child: the probe leaves neither running (pop-os, 2026-12-19:
# 904 orphaned app-servers filled its memory and the OpenClaw gateway was OOM-killed)
pidfile = tmp / "child.pid"
launcher = tmp / "launcher"
launcher.write_text(f"""#!{sys.executable}
import subprocess, sys
c = subprocess.Popen([{ok[0]!r}, "app-server"])
open({str(pidfile)!r}, "w").write(str(c.pid))
sys.exit(c.wait())
""")
launcher.chmod(launcher.stat().st_mode | stat.S_IEXEC)


def running(pid):
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


u = rr.codex_usage([str(launcher), "app-server"], timeout=20)
assert u["plan"] == "team", u
child, end = int(pidfile.read_text()), time.time() + 5
while running(child) and time.time() < end:
    time.sleep(0.05)
left = running(child)
if left:
    os.kill(child, signal.SIGKILL)
assert not left, "the launcher's child outlived the probe"

# which reviewers probe: a Codex review command, unless the config says otherwise
assert rr.usage_probe_cmd({"review_cmd": ["/opt/hive/codex/node_modules/.bin/codex", "exec", "x"]}) == \
    ["/opt/hive/codex/node_modules/.bin/codex", "app-server"]
assert rr.usage_probe_cmd({"review_cmd": ["deploy/reviewer-claude", "{kickoff}"]}) is None
assert rr.usage_probe_cmd({"review_cmd": ["codex", "exec"], "usage_probe": False}) is None
assert rr.usage_probe_cmd({"review_cmd": ["x"], "usage_probe": ["/bin/codex", "app-server"]}) == ["/bin/codex", "app-server"]
print("PASSED: a Codex reviewer's usage limits read from its app-server; refusals, silence and no Codex handled")
