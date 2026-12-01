#!/usr/bin/env python3
"""How much of each Claude subscription's usage limits is used: for the Floor (hive-bridge) and its warnings.

    claude-usage.py --config accounts.json --out /var/lib/hive/work/.usage/claude-accounts.json [--claude BIN]

accounts.json: {"accounts": [{"id": "hive", "name": "Hive's Claude", "token_file": "/…/claude-oauth-token",
                              "used_by": ["chief of staff", "reviewer.claude", …]}, …]}

A login made with `claude setup-token` can't read Anthropic's usage endpoint (/api/oauth/usage wants the
user:profile scope, which those tokens lack). So each account is probed with one tiny call through Claude Code
(Haiku, a two-word system prompt, no tools, no MCP, no settings: about 370 input tokens and a one-word answer) and
the call's rate_limit_event is kept: each window's utilization (0 to 1), when it resets and its status, and whether
the account is past a limit and on paid extra usage. A refused login (revoked or expired token) is kept as the
account's error.

The token goes to the probe only in its environment, which runs as an unprivileged user (nobody) when this runs as
root; it is never written or printed. The output holds no secret (mode 644). A failed probe keeps the account's
last good reading, marked with when it was taken. Run as root (the token files are root's) from a timer.
"""
import argparse
import json
import os
import pwd
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

PROBE = ["-p", "--model", "claude-haiku-4-5", "--system-prompt", "Reply OK.", "--tools", "", "--strict-mcp-config",
         "--disable-slash-commands", "--no-session-persistence", "--setting-sources", "", "--max-turns", "1",
         "--output-format", "stream-json", "--verbose", "OK?"]
TIMEOUT = 120


def parse(stream: str) -> dict:
    """The reading from one probe's stream-json output: windows, status, extra usage, or the error."""
    info, result = None, None
    for line in stream.splitlines():
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if not isinstance(e, dict):
            continue
        if e.get("type") == "rate_limit_event" and isinstance(e.get("rate_limit_info"), dict):
            info = e["rate_limit_info"]
        elif e.get("type") == "result":
            result = e
    out: dict = {"error": None}
    if info:
        wins = {}
        for k, w in (info.get("unifiedWindows") or {}).items():
            if isinstance(w, dict) and isinstance(w.get("utilization"), (int, float)):
                wins[k] = {"utilization": float(w["utilization"]), "resets_at": w.get("resetsAt"),
                           "status": w.get("status")}
        out.update(windows=wins, status=info.get("status"), limit=info.get("rateLimitType"),
                   resets_at=info.get("resetsAt"), using_overage=bool(info.get("isUsingOverage")),
                   overage_status=info.get("overageStatus"))
    if result is None:
        out["error"] = "the probe gave no result"
    elif result.get("is_error"):
        text = " ".join(str(result.get("result") or result.get("subtype") or "error").split())
        out["error"] = text[:200]
    if not info and not out["error"]:
        out["error"] = "the probe answered without limit data"
    return out


def probe(claude: str, token: str) -> dict:
    """One probe call with this token; its reading."""
    tmp = Path(tempfile.mkdtemp(prefix="claude-usage-"))
    kw: dict = {}
    try:
        if os.geteuid() == 0:   # the model call runs as nobody: it can't read the token files or anything else here
            nobody = pwd.getpwnam("nobody")
            os.chown(tmp, nobody.pw_uid, nobody.pw_gid)
            kw = {"user": nobody.pw_uid, "group": nobody.pw_gid, "extra_groups": []}
        env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": str(tmp), "CLAUDE_CONFIG_DIR": str(tmp / "c"),
               "DISABLE_AUTOUPDATER": "1", "CLAUDE_CODE_OAUTH_TOKEN": token}
        try:
            r = subprocess.run([claude, *PROBE], env=env, cwd=tmp, stdin=subprocess.DEVNULL, capture_output=True,
                               text=True, timeout=TIMEOUT, **kw)
        except subprocess.TimeoutExpired:
            return {"error": f"the probe took over {TIMEOUT} s"}
        except OSError as e:
            return {"error": f"can't run {claude}: {e.strerror or e}"}
        return parse(r.stdout)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--config", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--claude", default=shutil.which("claude") or "/opt/hive/bin/claude")
    a = ap.parse_args()
    conf = json.loads(Path(a.config).read_text())
    out = Path(a.out)
    try:
        before = {x["id"]: x for x in json.loads(out.read_text()).get("accounts", [])}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        before = {}
    accounts = []
    for acc in conf.get("accounts", []):
        rec = {"id": acc["id"], "name": acc.get("name") or acc["id"], "used_by": acc.get("used_by") or [],
               "checked_at": time.time()}
        try:
            token = Path(acc["token_file"]).read_text().strip()
        except OSError as e:
            token = ""
            rec["error"] = f"can't read its token file: {e.strerror or e}"
        if token:
            rec.update(probe(a.claude, token))
        del token
        if rec.get("windows"):
            rec["read_at"] = rec["checked_at"]
        else:   # keep the last good reading, marked with when it was taken
            old = before.get(acc["id"]) or {}
            for k in ("windows", "status", "limit", "resets_at", "using_overage", "overage_status", "read_at"):
                if k in old:
                    rec.setdefault(k, old[k])
        accounts.append(rec)
        print(f"{rec['id']}: " + (f"error: {rec['error']}" if rec.get("error") else
              ", ".join(f"{k} {w['utilization']:.0%}" for k, w in rec.get("windows", {}).items())
              + (" (extra usage)" if rec.get("using_overage") else "")), flush=True)
    out.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(out.parent, 0o755)
    tmp = out.with_suffix(".tmp")
    tmp.write_text(json.dumps({"v": 1, "at": time.time(), "accounts": accounts}, indent=1) + "\n")
    os.chmod(tmp, 0o644)
    tmp.replace(out)


if __name__ == "__main__":
    sys.exit(main())
