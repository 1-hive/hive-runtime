#!/usr/bin/env python3
"""How much of each Claude subscription's usage limits is used: for the Floor (hive-bridge) and its warnings.

    claude-usage.py --config accounts.json --out /var/lib/hive/work/.usage/claude-accounts.json [--claude BIN]

accounts.json: {"accounts": [{"id": "hive", "name": "Hive's Claude", "token_file": "/…/claude-oauth-token",
                              "used_by": ["chief of staff", "reviewer.claude", …]}, …],
                "switch": {"order": ["hive", "andy", "andy-personal-claude"], "at": 95, "back_under": 90,
                           "apply": ["/path/to/apply-command"], "apply_timeout": 1500}}

"order" lists the accounts the hive may run on, first choice first (the older "primary" and "fallback" are read as
an order of two). An account may say its "provider" (default "anthropic"); only Anthropic accounts are probed, and
only they belong in "order" (another provider's account is listed, with an error, for the Floor).

With "switch", the hive moves off an account before it runs into extra usage: when one of the windows of the
account it runs on reaches `at` percent (or it is past a limit, on extra usage, or its login is refused), the hive
runs on the next account in "order" that is under `back_under` percent; when every window of an earlier account is
under `back_under` percent again (after its reset), it returns to that one. When the last account with room reaches
`at` too, the hive returns to the first whose login works (there is no account left to move to; the Floor shows
them all), and it moves again only once another is under `back_under`: a move costs minutes of OpenClaw calls, so
it isn't made for the last few percent of an account (2026-12-02: the fallback at 93 % took the hive, only to send
it back at 95 %). Of two accounts, the first is the primary and the second the fallback. The readings are written before the
apply command runs (it can take many minutes; the switch carries "applying": true until it ends), and again after
with its outcome.

With "pause" in "switch" (a command, e.g. ["/path/hive-pause", "--auto"]), the hive stops instead of running on
extra usage (Andy, 2026-12-02): when the account it would run on is at `at` percent, past a limit, on extra usage or
refused (no account has room), the pause command runs with "stop" and the apply command doesn't (the hive stays
where it was); it resumes, on the account `decide` picks, once that account is under `back_under` again: the apply
command runs, then the pause command with "resume". The pause command runs after every probe ("stop" while paused,
"resume" otherwise), so it must be idempotent; CLAUDE_PAUSE_REASON and CLAUDE_PAUSE_UNTIL (when an account is
expected to have room, Unix seconds) are in its environment. The "switch" carries paused, paused_since,
pause_reason (or, on the probe that resumes, why) and resume_at. The apply command runs after every probe with the account to run
on (its id) as its last argument, and CLAUDE_SWITCH_FROM (the account before), CLAUDE_SWITCH_PRIMARY (the
first in the order), CLAUDE_SWITCH_FALLBACK (the second), CLAUDE_SWITCH_ORDER (all, space-separated) and CLAUDE_SWITCH_UNTIL (the primary's latest reset among its full windows, Unix seconds;
empty when on the primary) in its environment: it must be idempotent (e.g. refresh short-lived marks, change a
gateway's login order only when it differs). The decision, and whether the apply command succeeded, go into the
output's "switch".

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
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REFUSED = re.compile(r"\b401\b|revoked|expired|not logged in|authenticat|invalid (api key|token|bearer)|oauth token",
                     re.I)
WINDOW_NAMES = {"five_hour": "5-hour", "seven_day": "weekly", "seven_day_opus": "weekly Opus",
                "seven_day_sonnet": "weekly Sonnet"}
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


def fresh(rec: dict) -> bool:
    """This run's probe read the account's windows."""
    return bool(rec.get("windows")) and rec.get("read_at") == rec.get("checked_at") and not rec.get("error")


def refused(rec: dict) -> bool:
    return bool(rec.get("error")) and bool(REFUSED.search(rec["error"]))


def peak(rec: dict) -> tuple[float, str, float | None]:
    """The account's fullest window: (percent used, its name, its reset)."""
    best = (0.0, "usage", None)
    for k, w in (rec.get("windows") or {}).items():
        pct = 100.0 if w.get("status") == "rejected" else w["utilization"] * 100
        if pct >= best[0]:
            best = (pct, WINDOW_NAMES.get(k, k), w.get("resets_at"))
    return best


def hot(rec: dict, at: float) -> bool:
    return bool(rec.get("using_overage")) or peak(rec)[0] >= at


def order_of(sw: dict) -> list[str]:
    """The accounts the hive may run on, in order of preference: "order", or the older "primary" and "fallback"."""
    order = sw.get("order") or [sw.get("primary"), sw.get("fallback")]
    return [x for x in dict.fromkeys(order) if x]


def limits(sw: dict) -> tuple[float, float]:
    at = float(sw.get("at", 95))
    return at, float(sw.get("back_under", at - 5))


def decide(on: str, recs: dict, sw: dict) -> tuple[str, str | None]:
    """The account the hive runs on after these readings, and why it moved (None when it stays). The accounts are
    tried in `order_of(sw)`: an earlier one that has room again (under `back_under`) takes the hive back; the one
    it is on keeps it until it reaches `at` (or is past a limit, on extra usage or refused); then the next one with
    room (under `back_under`: a move costs minutes, not worth an account's last few percent) takes it. With none,
    it goes back to the first whose login works (nothing left to move to; with "pause", plan() pauses instead)."""
    order = order_of(sw)
    at, back = limits(sw)
    rec = lambda k: recs.get(k) or {}
    name = lambda k: rec(k).get("name") or k
    room = lambda k: fresh(rec(k)) and not hot(rec(k), back)
    full = lambda k: refused(rec(k)) or (fresh(rec(k)) and hot(rec(k), at))
    i = order.index(on) if on in order else 0
    on = order[i]
    for k in order[:i]:
        if room(k):
            return k, f"{name(k)} is under {back:.0f}% again"
    if not full(on):
        return on, None
    r = rec(on)
    if refused(r):
        why = f"{name(on)}'s login is refused"
    else:
        pct, win, _ = peak(r)
        why = (f"{name(on)} is on extra usage" if r.get("using_overage") and pct < at
               else f"{name(on)} at {pct:.0f}% of its {win} limit")
    for k in order[i + 1:]:
        if room(k):
            return k, why
    for k in order[:i]:
        if not refused(rec(k)):
            return k, (f"{name(on)} is near its limit too ({peak(r)[0]:.0f}% of its {peak(r)[1]} limit)"
                       if not refused(r) else f"{name(on)}'s login is refused")
    return on, None


def room_at(rec: dict, back: float) -> float | None:
    """When the account has room again (under `back` in every window): its latest reset among the full ones; None
    when that can't be known (refused, no reading)."""
    if refused(rec) or not rec.get("windows"):
        return None
    full = [w.get("resets_at") or 0 for w in rec["windows"].values()
            if w.get("status") == "rejected" or w["utilization"] * 100 >= back]
    return max(full) if full else 0.0


def plan(conf: dict, recs: dict, before: dict, now: float) -> dict:
    """Where the hive runs after these readings: the "switch" record, before the apply command runs."""
    sw = conf["switch"]
    order = order_of(sw)
    P = order[0]
    at, back = limits(sw)
    old = before if isinstance(before, dict) else {}
    on_before = old.get("on") if old.get("on") in order else P
    on, why = decide(on_before, recs, sw)
    paused, pause_why = bool(old.get("paused")), old.get("pause_reason")
    if sw.get("pause"):
        r = recs.get(on) or {}
        if paused and fresh(r) and not hot(r, back):
            pct, win, _ = peak(r)
            paused, pause_why = False, f"{r.get('name') or on} has room again ({pct:.0f}% of its {win} limit)"
        elif not paused and (refused(r) or (fresh(r) and hot(r, at))):
            paused = True
            pause_why = ("both Claude accounts are at their limits" if len(order) == 2 else
                         f"all {len(order)} Claude accounts are at their limits" if len(order) > 2 else
                         "the Claude account is at its limit") + ": " + "; ".join(
                (f"{a.get('name') or k}'s login is refused" if refused(a) else
                 f"{a.get('name') or k} at {peak(a)[0]:.0f}% of its {peak(a)[1]} limit"
                 + (" (extra usage)" if a.get("using_overage") else ""))
                for k, a in ((k, recs.get(k) or {}) for k in order))
        if paused:   # it stays where it was while paused; a move costs minutes, and decide picks again at the resume
            on, why = on_before, None
    p = recs.get(P) or {}
    full = [w.get("resets_at") for w in (p.get("windows") or {}).values()
            if w.get("resets_at") and (w.get("status") == "rejected" or w["utilization"] * 100 >= back)]
    until = max(full) if on != P and full else None
    rec = {"on": on, "primary": P, "fallback": order[1] if len(order) > 1 else None, "order": order,
           "at": sw.get("at", 95), "from": on_before,
           "since": now if on != on_before else old.get("since", now),
           "reason": why if on != on_before else old.get("reason"), "until": until}
    if sw.get("pause"):
        rooms = [t for t in (room_at(recs.get(k) or {}, back) for k in order) if t is not None]
        rec.update(paused=paused, paused_since=(old.get("paused_since") or now) if paused else None,
                   pause_reason=pause_why if paused or old.get("paused") else None,
                   resume_at=(min(rooms) or None) if paused and rooms else None)
    if sw.get("apply") or sw.get("pause"):
        rec["applying"] = True
        if on == on_before and paused == bool(old.get("paused")) and "applied" in old:
            rec["applied"], rec["detail"] = old["applied"], old.get("detail", "")   # until this one's is known
    return rec


def run(cmd: list[str], env: dict, timeout: float) -> tuple[bool, str]:
    """Run a switch command: did it succeed, and its last line of output."""
    try:
        r = subprocess.run(cmd, env={**os.environ, **env}, capture_output=True, text=True, timeout=timeout)
        lines = [x for x in (r.stdout + r.stderr).splitlines() if x.strip()]
        return r.returncode == 0, (lines[-1] if lines else "")[:300]
    except (OSError, subprocess.SubprocessError) as e:
        return False, f"{type(e).__name__}: {e}"[:300]


def apply(conf: dict, rec: dict) -> dict:
    """Run the apply and pause commands for this switch record; the record with their outcome."""
    sw, rec = conf["switch"], dict(rec)
    on, on_before, why = rec["on"], rec.pop("from"), rec["reason"]
    if rec.pop("applying", False):
        ok, detail = True, ""
        pause_env = {"CLAUDE_PAUSE_REASON": rec.get("pause_reason") or "",
                     "CLAUDE_PAUSE_UNTIL": str(int(rec["resume_at"])) if rec.get("resume_at") else ""}
        if rec.get("paused"):
            ok, detail = run([*sw["pause"], "stop"], pause_env, float(sw.get("pause_timeout", 300)))
        else:
            if sw.get("apply"):
                ok, detail = run([*sw["apply"], on], {
                    "CLAUDE_SWITCH_FROM": on_before, "CLAUDE_SWITCH_PRIMARY": rec["primary"],
                    "CLAUDE_SWITCH_FALLBACK": rec["fallback"] or "", "CLAUDE_SWITCH_ORDER": " ".join(rec["order"]),
                    "CLAUDE_SWITCH_UNTIL": str(int(rec["until"])) if rec["until"] else ""},
                    float(sw.get("apply_timeout", 1500)))
            if sw.get("pause"):   # after the move: the hive resumes on the account it should run on
                pok, pdetail = run([*sw["pause"], "resume"], pause_env, float(sw.get("pause_timeout", 300)))
                if not pok or pdetail:
                    ok, detail = ok and pok, "; ".join(x for x in (detail, pdetail) if x)[:300]
        rec["applied"], rec["detail"] = ok, detail
    print(f"switch: on {on}" + (f" (was {on_before}: {why})" if on != on_before else "")
          + (f"; PAUSED since {time.strftime('%H:%M', time.gmtime(rec['paused_since']))}: {rec.get('pause_reason')}"
             if rec.get("paused") else "")
          + (f"; apply {'ok' if rec.get('applied') else 'FAILED'}: {rec.get('detail')}" if "applied" in rec else ""),
          flush=True)
    return rec


def write(out: Path, body: dict) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(out.parent, 0o755)
    tmp = out.with_suffix(".tmp")
    tmp.write_text(json.dumps(body, indent=1) + "\n")
    os.chmod(tmp, 0o644)
    tmp.replace(out)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--config", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--claude", default=shutil.which("claude") or "/opt/hive/bin/claude")
    a = ap.parse_args()
    conf = json.loads(Path(a.config).read_text())
    out = Path(a.out)
    try:
        prev = json.loads(out.read_text())
        before = {x["id"]: x for x in prev.get("accounts", [])}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        prev, before = {}, {}
    accounts = []
    for acc in conf.get("accounts", []):
        rec = {"id": acc["id"], "name": acc.get("name") or acc["id"], "used_by": acc.get("used_by") or [],
               "checked_at": time.time()}
        rec["provider"] = acc.get("provider") or "anthropic"
        token = ""
        if rec["provider"] != "anthropic":
            rec["error"] = f"no usage reading for {rec['provider']} accounts"
        else:
            try:
                token = Path(acc["token_file"]).read_text().strip()
            except OSError as e:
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
    body = {"v": 1, "at": time.time(), "accounts": accounts}
    if conf.get("switch"):
        rec = plan(conf, {a["id"]: a for a in accounts}, prev.get("switch") or {}, time.time())
        write(out, {**body, "switch": {k: v for k, v in rec.items() if k != "from"}})   # the Floor sees it now
        body["switch"] = apply(conf, rec)
    write(out, body)


if __name__ == "__main__":
    sys.exit(main())
