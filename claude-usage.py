#!/usr/bin/env python3
"""How much of each Claude subscription's usage limits is used: for the Floor (hive-bridge) and its warnings.

    claude-usage.py --config accounts.json --out /var/lib/hive/work/.usage/claude-accounts.json [--claude BIN]

accounts.json: {"accounts": [{"id": "hive", "name": "Hive's Claude", "token_file": "/…/claude-oauth-token",
                              "used_by": ["chief of staff", "reviewer.claude", …]}, …],
                "switch": {"order": ["hive", "andy", "andy-personal-claude"], "at": 95, "back_under": 90,
                           "apply": ["/path/to/apply-command"], "apply_timeout": 1500}}

"order" lists the accounts the hive may run on, first choice first (the older "primary" and "fallback" are read as
an order of two). An account may say its "provider" (default "anthropic"); only Anthropic accounts are probed. An
account that can't be probed, because it is another provider's or its token file isn't there yet, is listed as
"unmeasured" (with why), not as an error: the hive never moves to it, moves off it, and the Floor shows it as not
set up. So an account can wait in "order" until its token is stored. An account may also set its own "at" and
"back_under" (e.g. a personal subscription its owner also uses: "at": 70), which override the switch's for it.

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

With "rank": "soonest_reset" in "switch", "order" is re-sorted at every probe by when each account's weekly window
resets, soonest first (Andy, 2026-12-16: an account's unused weekly usage is lost at its reset, so spend first what
expires first; e.g. his personal account, half unused and resetting on the 18th, before the hive's, resetting on
the 19th). Accounts with no weekly reading (not set up, refused, never read) keep their places after the others.
Everything above then works on that order: the 5-hour window still gates (an account at `at` in any window can't
take the hive, and takes it back under `back_under`). A move back to an account ranked earlier, while the one the
hive runs on still has room, waits until the hive has been on it for "min_stay_seconds" (default 7200): each move
rebuilds every active agent's prompt cache, which belongs to the account, and costs minutes of OpenClaw calls. A
move off an account that is full is never held. The default "rank": "order" keeps the order as written.

With "pause" in "switch" (a command, e.g. ["/path/hive-pause", "--auto"]), the hive stops instead of running on
extra usage (Andy, 2026-12-02): when the account it would run on is at `at` percent, past a limit, on extra usage or
refused (no account has room), the pause command runs with "stop" and the apply command doesn't (the hive stays
where it was); it resumes, on the account `decide` picks, once that account is under `back_under` again: the apply
command runs, then the pause command with "resume". The pause command runs after every probe ("stop" while paused,
"resume" otherwise), so it must be idempotent; CLAUDE_PAUSE_REASON and CLAUDE_PAUSE_UNTIL (when an account is
expected to have room, Unix seconds) are in its environment. The "switch" carries paused, paused_since,
pause_reason (or, on the probe that resumes, why) and resume_at. The apply command runs after every probe with the account to run
on (its id) as its last argument, and CLAUDE_SWITCH_FROM (the account before), CLAUDE_SWITCH_PRIMARY (the
first in the order), CLAUDE_SWITCH_FALLBACK (the second), CLAUDE_SWITCH_ORDER (all, space-separated), CLAUDE_SWITCH_FULL (the accounts of the order other than
the one to run on that are full or can't be used: at their `at`, past a limit, on extra usage, refused or not set
up; the apply command leaves them out of fallback orders, so an agent that runs out doesn't fall onto extra usage)
and CLAUDE_SWITCH_UNTIL (when the first of the accounts before the one it runs on has room again, Unix seconds;
empty when on the first) in its environment: it must be idempotent (e.g. refresh short-lived marks, change a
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

No extra paid usage (Andy, 2027-01-01): a probe turned away by a limit ("You've hit your weekly limit", "... spend
limit", HTTP 429/402) makes the account full, as one at its `at` is, though the probe read no windows; so does a kept
reading with a rejected window that hasn't reset. Until then (up to 2026-12-31) such an account was neither full nor
refused: the hive stayed on it and never paused. An account whose last reading was on extra usage past a rejected
window isn't probed again until that window resets ("held_until"): a probe that goes through there is paid for.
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
# A probe turned away by a limit (Andy, 2027-01-01: no extra paid usage beyond the subscriptions' limits): the account
# is full like one at its `at`, even though the probe read no windows ("You've hit your weekly limit", "You've hit your
# individual spend limit", HTTP 429/402, out of credits).
LIMITED = re.compile(r"hit your .{0,40}limit|spend limit|usage limit|limit reached|rate.?limit|out of (extra usage|credits)"
                     r"|credit balance|\b429\b|\b402\b", re.I)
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


def limited(rec: dict, now: float | None = None) -> bool:
    """Past a limit without a fresh reading to say so: the probe was turned away by a limit, or a window of the last
    reading was rejected and hasn't reset yet (the probe held back, see held())."""
    if rec.get("error") and LIMITED.search(rec["error"]) and not refused(rec):
        return True
    now = time.time() if now is None else now
    return any(w.get("status") == "rejected" and (w.get("resets_at") or 0) > now
               for w in (rec.get("windows") or {}).values())


def held(old: dict, now: float) -> float | None:
    """When an account whose last reading was on extra usage, past a rejected window, can be probed again: that
    window's reset (None: probe it now). A probe that goes through there is paid for, so it waits for the reset."""
    if not old.get("using_overage") or old.get("unmeasured") or refused(old):
        return None
    t = max([w.get("resets_at") or 0 for w in (old.get("windows") or {}).values() if w.get("status") == "rejected"],
            default=0)
    return t if t > now else None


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


MIN_STAY = 7200


def ranked(sw: dict, recs: dict) -> list[str]:
    """The order to run in: "order" as written, or with "rank": "soonest_reset", sorted by each account's weekly
    reset (soonest first); those without a weekly reading (not set up, refused, never read) after, as written."""
    order = order_of(sw)
    if sw.get("rank") != "soonest_reset":
        return order

    def key(k):
        r = recs.get(k) or {}
        t = ((r.get("windows") or {}).get("seven_day") or {}).get("resets_at")
        return (0, t, order.index(k)) if t and not unmeasured(r) and not refused(r) else (1, 0, order.index(k))
    return sorted(order, key=key)


def limits(sw: dict, rec: dict | None = None) -> tuple[float, float]:
    """(at, back_under): the account's own ("at", "back_under" in its reading, from accounts.json), else the
    switch's. An account with only its own `at` returns under `at` - 5."""
    rec = rec or {}
    if rec.get("at") is not None:
        at = float(rec["at"])
        return at, float(rec.get("back_under") if rec.get("back_under") is not None else at - 5)
    at = float(sw.get("at", 95))
    return at, float(rec.get("back_under") if rec.get("back_under") is not None else sw.get("back_under", at - 5))


def unmeasured(rec: dict) -> bool:
    """Not probed: another provider's account, or no token stored yet. The hive never runs on it."""
    return bool(rec.get("unmeasured"))


def full(rec: dict, sw: dict) -> bool:
    """Can't take the hive (or keep it): not set up, refused, past a limit, or at its `at` (or on extra usage)."""
    return unmeasured(rec) or refused(rec) or limited(rec) or (fresh(rec) and hot(rec, limits(sw, rec)[0]))


def room(rec: dict, sw: dict) -> bool:
    """Can take the hive: read now, and under its `back_under` in every window (a move costs minutes)."""
    return fresh(rec) and not unmeasured(rec) and not hot(rec, limits(sw, rec)[1])


def decide(on: str, recs: dict, sw: dict, take_back: bool = True) -> tuple[str, str | None]:
    """The account the hive runs on after these readings, and why it moved (None when it stays). The accounts are
    tried in `order_of(sw)`: an earlier one that has room again (under `back_under`) takes the hive back; the one
    it is on keeps it until it reaches `at` (or is past a limit, on extra usage or refused); then the next one with
    room (under `back_under`: a move costs minutes, not worth an account's last few percent) takes it. With none,
    it goes back to the first whose login works (nothing left to move to; with "pause", plan() pauses instead).
    take_back False: no move back to an earlier account while the one it is on has room (min_stay_seconds)."""
    order = order_of(sw)
    rec = lambda k: recs.get(k) or {}
    name = lambda k: rec(k).get("name") or k
    i = order.index(on) if on in order else 0
    on = order[i]
    for k in order[:i] if take_back or full(rec(on), sw) else []:
        if room(rec(k), sw):
            return k, (f"{name(k)} is under {limits(sw, rec(k))[1]:.0f}% again" if sw.get("rank") != "soonest_reset"
                       else f"{name(k)}'s weekly window resets first ({_day(rec(k))}): its unused usage would be lost")
    if not full(rec(on), sw):
        return on, None
    r = rec(on)
    if unmeasured(r):
        why = f"{name(on)} isn't set up ({r['unmeasured']})"
    elif refused(r):
        why = f"{name(on)}'s login is refused"
    elif not fresh(r) and limited(r):
        why = f"{name(on)} is past a limit" + (f" ({r['error'][:80]})" if r.get("error") else "")
    else:
        pct, win, _ = peak(r)
        why = (f"{name(on)} is on extra usage" if r.get("using_overage") and pct < limits(sw, r)[0]
               else f"{name(on)} at {pct:.0f}% of its {win} limit")
    for k in order[i + 1:]:
        if room(rec(k), sw):
            return k, why
    near = (f"{name(on)} is near its limit too ({peak(r)[0]:.0f}% of its {peak(r)[1]} limit)"
            if fresh(r) and not refused(r) else why)
    if unmeasured(r):   # it must leave one that isn't set up: one not yet full, else any whose login works
        for k in order:
            if k != on and not full(rec(k), sw):
                return k, why
    for k in order:   # nowhere with room: back to the first whose login works (with "pause", plan() pauses)
        if k != on and not refused(rec(k)) and not unmeasured(rec(k)) and (k in order[:i] or unmeasured(r)):
            return k, near
    return on, None


def _day(rec: dict) -> str:
    t = ((rec.get("windows") or {}).get("seven_day") or {}).get("resets_at")
    return time.strftime("%a %d %b %H:%M UTC", time.gmtime(t)) if t else "?"


def room_at(rec: dict, back: float) -> float | None:
    """When the account has room again (under `back` in every window): its latest reset among the full ones; None
    when that can't be known (refused, no reading)."""
    if refused(rec) or unmeasured(rec) or not rec.get("windows"):
        return None
    full = [w.get("resets_at") or 0 for w in rec["windows"].values()
            if w.get("status") == "rejected" or w["utilization"] * 100 >= back]
    return max(full) if full else 0.0


def plan(conf: dict, recs: dict, before: dict, now: float) -> dict:
    """Where the hive runs after these readings: the "switch" record, before the apply command runs."""
    old = before if isinstance(before, dict) else {}
    sw = {**conf["switch"], "order": ranked(conf["switch"], recs)}
    order = order_of(sw)
    P = order[0]
    on_before = old.get("on") if old.get("on") in order else P
    stay = float(sw.get("min_stay_seconds", MIN_STAY))
    take_back = sw.get("rank") != "soonest_reset" or now - float(old.get("since") or 0) >= stay
    on, why = decide(on_before, recs, sw, take_back)
    paused, pause_why = bool(old.get("paused")), old.get("pause_reason")
    if sw.get("pause"):
        r = recs.get(on) or {}
        set_up = [k for k in order if not unmeasured(recs.get(k) or {})]
        if paused and room(r, sw):
            pct, win, _ = peak(r)
            paused, pause_why = False, f"{r.get('name') or on} has room again ({pct:.0f}% of its {win} limit)"
        elif not paused and full(r, sw):
            paused = True
            pause_why = ("both Claude accounts are at their limits" if len(set_up) == 2 else
                         f"all {len(set_up)} Claude accounts are at their limits" if len(set_up) > 2 else
                         "the Claude account is at its limit") + ": " + "; ".join(
                (f"{a.get('name') or k}'s login is refused" if refused(a) else
                 f"{a.get('name') or k} is past a limit" if not fresh(a) and limited(a) else
                 f"{a.get('name') or k} at {peak(a)[0]:.0f}% of its {peak(a)[1]} limit"
                 + (" (extra usage)" if a.get("using_overage") else ""))
                for k, a in ((k, recs.get(k) or {}) for k in set_up))
        if paused:   # it stays where it was while paused; a move costs minutes, and decide picks again at the resume
            on, why = on_before, None
    # when the hive can go back: the first of the accounts before the one it runs on to have room again
    backs = [t for t in (room_at(recs.get(k) or {}, limits(sw, recs.get(k))[1])
                         for k in (order[:order.index(on)] if on in order else [])) if t]
    until = min(backs) if backs else None
    rec = {"on": on, "primary": P, "fallback": order[1] if len(order) > 1 else None, "order": order,
           "rank": sw.get("rank") or "order",
           "full": [k for k in order if k != on and full(recs.get(k) or {}, sw)],
           "at": sw.get("at", 95), "back_under": limits(sw)[1], "from": on_before,
           "since": now if on != on_before else old.get("since", now),
           "reason": why if on != on_before else old.get("reason"), "until": until}
    if sw.get("pause"):
        rooms = [t for t in (room_at(recs.get(k) or {}, limits(sw, recs.get(k))[1]) for k in order)
                 if t is not None]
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
                    "CLAUDE_SWITCH_FULL": " ".join(rec.get("full") or []),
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
        for k in ("at", "back_under"):   # the account's own limits for the switch
            if acc.get(k) is not None:
                rec[k] = acc[k]
        token = ""
        if rec["provider"] != "anthropic":
            rec["unmeasured"] = f"no usage probe for {rec['provider']} accounts"
        else:
            try:
                token = Path(acc["token_file"]).read_text().strip()
            except FileNotFoundError:
                pass
            except OSError as e:
                rec["error"] = f"can't read its token file: {e.strerror or e}"
            if not token and not rec.get("error"):
                rec["unmeasured"] = "no token stored yet"
        wait = held(before.get(acc["id"]) or {}, rec["checked_at"]) if token else None
        if wait:
            rec["held_until"] = wait   # not probed: the last reading stands until its rejected window resets
        elif token:
            rec.update(probe(a.claude, token))
        del token
        if rec.get("windows"):
            rec["read_at"] = rec["checked_at"]
        elif not rec.get("unmeasured"):   # keep the last good reading, marked with when it was taken
            old = before.get(acc["id"]) or {}
            for k in ("windows", "status", "limit", "resets_at", "using_overage", "overage_status", "read_at"):
                if k in old:
                    rec.setdefault(k, old[k])
        accounts.append(rec)
        print(f"{rec['id']}: " + (f"not measured: {rec['unmeasured']}" if rec.get("unmeasured") else
              f"not probed until {time.strftime('%d %b %H:%M', time.gmtime(wait))} UTC (on extra usage past a limit)"
              if wait else
              f"error: {rec['error']}" if rec.get("error") else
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
