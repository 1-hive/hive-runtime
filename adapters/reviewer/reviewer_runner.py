#!/usr/bin/env python3
"""A reviewer that runs a command per review: for a reviewer that is a model behind a CLI (Astra:
`openclaw agent exec --agent astra-reviewer …`, or `codex exec`), with its own record key.

    reviewer_runner.py --config <config.json>

The config is the Iter adapter's (adapters/iter/README.md: actor, hive_url, hive_id, key_file,
registry, workspace, repos), plus:
    "clones_dir":   where it clones a repository it has no clone of (default: clones/ beside the workspace)
    "review_cmd":   the command, as a list; "{kickoff}" is replaced by the kickoff file's path,
                    "{text}" by its contents; it runs in the workspace clone
    "poll_seconds": default 30;  "timeout_seconds": default 5400;  "retry_seconds": default 900
    "review_notes": text (or lines) added to every kickoff, e.g. how to set up a clone to run its tests

It watches the record for results assigned to this reviewer that it hasn't judged (or that were assigned to it again
after its review), writes a kickoff
(the order, the result, each repository's base..code range), runs the command, and takes the verdict
from its output: the last line that reads `VERDICT: passed|failed|needs_information`. The command's environment
has CLAUDE_FAILOVER_MODEL_FILE and HIVE_REVIEW_MODEL_FILE (the same file): a command that writes the model that wrote
the review there (hive-runtime's claude-failover.sh does), or starts its output with a line "[[model: <model>]]"
(taken off the report), gets it recorded with the review (record A7). The output is
the review report, committed to the workspace and recorded as review.recorded, citing the result (A5).
A run that gives no verdict is retried later; nothing is recorded for it. So is a run whose verdict comes with
almost nothing before it (under MIN_REVIEW characters): a verdict without its findings and checks isn't a review.

Cost (record Part II's ext.cost on review.recorded, an estimate from the harness's own count): the command's
wall-clock time, and its tokens (and dollars, where Claude Code gave them) from HIVE_REVIEW_COST_FILE (the same file as
CLAUDE_FAILOVER_COST_FILE, which claude-failover.sh fills), else a "[[cost: {json}]]" line among the output's first
lines (taken off the report; for a command under another user, as the model line), else Codex's own count (its
session's rollout file, or the "tokens used" it prints). Runs that recorded nothing (no verdict, a thin review, a
timeout) are added to the next review of the same task, so each review's cost is everything since the previous one.

With "beacon": {"url": ...} in the config (adapters/iter/README.md, Beacons), it posts a signed beacon of
kind "reviewer" every 30 s: "reviewing" (the task and since when) while a review command runs, and
"problem" after a run that timed out, couldn't start, gave no verdict or a verdict without a review (the output's last error line, else its last line,
cut to 200 characters; "its model account hit a usage limit: <the line>" when the output says so), cleared by the next
run that gives one. The Floor then shows the reviewer as unable to run, and tells the operators once.

A Codex reviewer's beacon also carries "usage": its ChatGPT login's usage limits as Codex reports them (the 5-hour
and weekly windows, percent used and reset time, credits, plan), read every "usage_seconds" (default 600) by asking
`codex app-server` for account/rateLimits/read under the reviewer's own login: it costs no model call, and no login
leaves the reviewer's user. "usage_probe" in the config is the command to ask (default: the review command's own
codex, when its first word is codex; false: none). The Floor shows these accounts beside the Claude ones.
"""
import importlib.util
import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
CHANNEL = HERE.parent / "iter" / "channels" / "hive.py"
sys.path.insert(0, str(HERE.parent.parent / "task-tools"))
import hive_cost  # noqa: E402
VERDICT = re.compile(r"^\s*VERDICT:\s*(passed|failed|needs_information)\s*$", re.I | re.M)
MODEL_LINE = re.compile(r"^\s*\[\[model:\s*([^\]\s]+)\s*\]\]\s*$")   # record A7, as cos.sh chat
# A model account out of usage, spend or credit (Claude Code, Codex, the API); as supervisor.py's CAPACITY_SIGNS
LIMIT_SIGNS = ("out of credits", "session limit", "usage limit", "rate limit", "hit your limit", "spend limit",
               "credit balance is too low", "insufficient_quota", "quota exceeded", "exceeded your current quota")
# The least a review says before its verdict line, in characters other than whitespace. A real review (findings with
# evidence, what was re-run) runs to thousands; on 11-09 reviewer.claude's whole saved output was two sentences ("the
# review above is complete and final. VERDICT: passed") because a background monitor woke the session after its review,
# and `claude -p` keeps only the last message.
MIN_REVIEW = 400


USAGE_SECONDS = 600


def usage_probe_cmd(c: dict) -> list[str] | None:
    """The command whose app-server tells this reviewer's usage limits: config's "usage_probe", else the review
    command's codex; None for a reviewer that isn't Codex."""
    p = c.get("usage_probe")
    if p is False:
        return None
    if isinstance(p, list) and p:
        return [str(x) for x in p]
    cmd = c.get("review_cmd") or []
    return [cmd[0], "app-server"] if cmd and Path(str(cmd[0])).name == "codex" else None


def codex_usage(cmd: list[str], timeout: float = 60) -> dict:
    """Ask a Codex app-server for its login's rate limits (account/rateLimits/read; no model call). Returns the
    beacon's "usage": {read_at, plan, windows: [{mins, used, resets_at}], credits, reached, spend_control} or
    {read_at, error}."""
    import queue
    import threading
    now = time.time()
    msgs = [{"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "hive-reviewer-usage", "version": "1"}}},
            {"method": "initialized"}, {"id": 2, "method": "account/rateLimits/read"}]
    try:
        p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                             cwd=os.environ.get("HOME") or "/", start_new_session=True)
    except OSError as e:
        return {"read_at": now, "error": f"can't run {cmd[0]}: {e}"[:200]}
    try:
        p.stdin.write("".join(json.dumps(m) + "\n" for m in msgs))
        p.stdin.flush()
        lines = queue.Queue()
        threading.Thread(target=lambda: [lines.put(x) for x in iter(p.stdout.readline, "")] + [lines.put(None)],
                         daemon=True).start()
        end = time.time() + timeout
        while time.time() < end:
            try:
                line = lines.get(timeout=max(0.01, end - time.time()))
            except queue.Empty:
                break
            if line is None:
                break
            try:
                m = json.loads(line)
            except ValueError:
                continue
            if m.get("id") != 2:
                continue
            if m.get("error"):
                return {"read_at": now, "error": str((m["error"] or {}).get("message") or m["error"])[:200]}
            rl = (m.get("result") or {}).get("rateLimits") or {}
            wins = [{"mins": w.get("windowDurationMins"), "used": w.get("usedPercent"), "resets_at": w.get("resetsAt")}
                    for w in (rl.get("primary"), rl.get("secondary")) if isinstance(w, dict)]
            cr = rl.get("credits") or {}
            return {"read_at": now, "plan": rl.get("planType"), "windows": wins,
                    "credits": {"has": cr.get("hasCredits"), "unlimited": cr.get("unlimited"), "balance": cr.get("balance")},
                    "reached": rl.get("rateLimitReachedType"), "spend_control": rl.get("spendControlReached")}
        return {"read_at": now, "error": f"no answer from {Path(cmd[0]).name} app-server in {int(timeout)} s"}
    except (OSError, ValueError) as e:
        return {"read_at": now, "error": f"{type(e).__name__}: {e}"[:200]}
    finally:
        try:
            os.killpg(p.pid, signal.SIGKILL)   # the whole group: npm's codex is a launcher, and its child outlives it
            p.wait(timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            pass


def usage_loop(cmd: list[str], doing: dict, every: int, log) -> None:
    """Keep doing["usage"] current, for the beacon."""
    while True:
        u = codex_usage(cmd)
        if u.get("error") and not (doing.get("usage") or {}).get("error"):
            log(f"usage probe: {u['error']}")
        doing["usage"] = u
        time.sleep(every)


def run_review(cmd: list[str], timeout: float, grace: float = 60, **kw) -> subprocess.CompletedProcess:
    """subprocess.run(cmd, capture_output=True, text=True, timeout=timeout), but the command runs in a session of its
    own, and a timeout ends all of it: TERM to the whole group, then KILL after `grace` seconds. subprocess.run killed
    only the command (sudo for reviewer.claude), and the model session it started went on beside the next review
    (2026-12-25: two reviews of one result at once). TERM first, because sudo relays it to the command it started as
    another user, which this user can't signal; that command cleans up behind itself (deploy/reviewer-claude).
    Raises subprocess.TimeoutExpired with what the command printed before it was stopped."""
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True, **kw)
    try:
        out, err = p.communicate(timeout=timeout)
        return subprocess.CompletedProcess(cmd, p.returncode, out, err)
    except subprocess.TimeoutExpired:
        pass
    out = err = None
    for sig, wait in ((signal.SIGTERM, grace), (signal.SIGKILL, 10)):
        try:
            os.killpg(p.pid, sig)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            out, err = p.communicate(timeout=wait)
            break
        except subprocess.TimeoutExpired:   # something outside the group holds the pipes: stop waiting for it
            pass
    for f in (p.stdout, p.stderr):
        try:
            f.close()
        except OSError:
            pass
    raise subprocess.TimeoutExpired(cmd, timeout, output=out, stderr=err)


def thin_review(out: str) -> bool:
    """True when the text before the output's last VERDICT line is too short to hold findings and checks."""
    m = list(VERDICT.finditer(out))
    return bool(m) and len(re.sub(r"\s", "", out[:m[-1].start()])) < MIN_REVIEW


def assigned_again(evs, lr: dict, actor: str) -> bool:
    """True when a task's events assign its review to actor again after lr, actor's own latest review of it: whoever
    assigns reviews sent the review back to the same reviewer (on 11-09 the CoS did, after a review with no findings,
    and the runner, which skipped every task it had already reviewed, never ran it)."""
    return any(e.get("type") == "review.assigned" and (e.get("data") or {}).get("reviewer") == actor
               and (e.get("position") or 0) > (lr.get("position") or 0) for e in evs)


def limit_line(out: str) -> str | None:
    """The output's line saying its model account hit a usage, spend or credit limit, if any."""
    for line in reversed([x.strip() for x in out.splitlines() if x.strip()]):
        if any(sign in line.lower() for sign in LIMIT_SIGNS):
            return line
    return None


def unreported(run_dir: Path, task: str, add: dict | None = None, clear: bool = False) -> dict | None:
    """The cost of this reviewer's runs on `task` not yet on the record (kept in cost-pending.json): with `add`, add
    to it; with `clear`, forget it (it went on the record). Returns what is pending."""
    f = run_dir / "cost-pending.json"
    try:
        pend = json.loads(f.read_text())
    except (OSError, ValueError):
        pend = {}
    cur = hive_cost.add(pend.get(task), add) if add else pend.get(task)
    if clear:
        pend.pop(task, None)
    elif cur:
        pend[task] = cur
    try:
        tmp = f.with_name(f.name + ".tmp")
        tmp.write_text(json.dumps(pend))
        os.replace(tmp, f)
    except OSError:
        pass
    return cur


def load_channel():
    spec = importlib.util.spec_from_file_location("hive_channel", CHANNEL)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def reviewer_clone(h, repo):
    """The reviewer's clone of a repository: one it has (config's "repos", or found under "repo_search"), or
    else a fresh clone from the registry's first fetch URL into its own clones/ folder. Fetched either way."""
    try:
        clone = h.clone(repo)
    except Exception:
        spec = h.reg["repositories"].get(repo) or {}
        url = (spec.get("fetch_urls") or [None])[0]
        if not url:
            return None
        clone = str(Path(h.c.get("clones_dir") or Path(h.ws["clone"]).parent / "clones") / repo)
        if not Path(clone, ".git").exists():
            Path(clone).parent.mkdir(parents=True, exist_ok=True)
            if subprocess.run(["git", "clone", "-q", url, clone], capture_output=True).returncode:
                return None
        h.repos[repo] = clone
        h.write_registry()
    subprocess.run(["git", "-C", clone, "fetch", "-q", "origin"], capture_output=True)
    # A staged repository's results are only in the hive's copy until they pass review (publisher.py): fetch its
    # hive/* branches too, so the commit under review is in the clone.
    urls = (h.reg["repositories"].get(repo) or {}).get("fetch_urls") or []
    if len(urls) > 1 and urls[0].startswith("file://"):
        subprocess.run(["git", "-C", clone, "fetch", "-q", "--no-tags", urls[0], "+refs/heads/hive/*:refs/remotes/hive-copy/hive/*"],
                       capture_output=True, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
    return clone


# What fails a result, for every reviewer the runner starts (v0.5.92). Why: on the proto-hive, 12-09..15, six tasks
# took 40 of 76 verdicts, one reviewer sending a task back seven times, each time on a point it hadn't raised before
# (an extra line in a file, a test flag, the wording of a count), and failing results on evidence it couldn't read.
VERDICT_RULES = (
    "What fails a result, and nothing else: an Acceptance item or \"Useless if\" line of the order, as the answers and "
    "notes below left it, not met; a stop-line of the order broken; or wrong work (a defect, a wrong number, a claim "
    "the evidence doesn't hold up). Anything else (wording, an extra file, style, a better way, a cheap extra run) goes "
    "under a \"Notes (not failing)\" heading and doesn't change the verdict. List every finding in this one review: "
    "the worker fixes them all at once, so look at everything now. VERDICT: needs_information only when you tried and "
    "can't judge an item that decides the verdict: say exactly what (the path and the error you got, or the question).")
EARLIER_MAX = 3            # earlier reviews shown, the latest ones
EARLIER_CHARS = 5000       # of each


def earlier_reviews(h, evs, current):
    """The task's latest earlier reviews (of other results than the current one), newest last, each cut to
    EARLIER_CHARS: [heading, text, ...]."""
    out = []
    recs = [e for e in evs if e.get("type") == "review.recorded" and (e.get("data") or {}).get("result_event") != current]
    for e in recs[-EARLIER_MAX:]:
        pin = next((r.get("pin") for r in e.get("refs") or [] if r.get("rel") == "review"), None)
        try:
            text = h.read_pin(pin) if pin else ""
        except Exception:
            text = "(couldn't be read)"
        if len(text) > EARLIER_CHARS:
            text = text[:EARLIER_CHARS] + "\n[... cut]"
        out += ["", f"### {(e.get('data') or {}).get('verdict', '?')}, by {(e.get('actor') or {}).get('id', '')}, "
                    f"{str(e.get('recorded_at', ''))[:16]}", text]
    return out


def kickoff(h, t):
    """What the reviewer gets: the order, the questions and answers that changed it, the result, and where the code is."""
    cr = t["current_result"]
    lines = [f"# Review {t['id']}: {t.get('title', '')}", "",
             f"You are {h.actor}, an independent reviewer. Judge the result below against its order. Re-run what "
             "matters; don't trust the report's claims, and don't fix anything. If the report has a Self-check section, "
             "check its rows against the order and the evidence: a row marked done whose evidence doesn't hold, or "
             "an order item it skips, is a finding. Write your findings with evidence, then end with one line: VERDICT: passed, VERDICT: failed, or VERDICT: needs_information.", "",
             VERDICT_RULES, "",
             "## Order", h.read_pin(t.get("order")), "", f"## Result (by {cr.get('author')})", h.read_pin(cr.get("pin"))]
    refs, evs = {}, []
    try:
        evs = json.loads(h.hive("task", t["id"])).get("events") or []
    except (ValueError, KeyError):
        pass
    # the worker's questions and their answers, and the notes it was sent (record A8): an answer or a note can change
    # the order (a criterion relaxed, a scope cut)
    qa = []
    for e in evs:
        if e.get("type") == "task.noted":
            qa += ["", f"### Note to the worker ({(e.get('actor') or {}).get('id', '')}), {str(e.get('recorded_at', ''))[:16]}",
                   ((e.get("data") or {}).get("message") or "").strip()]
            qa += [h.read_pin(r.get("pin")) for r in e.get("refs") or [] if r.get("rel") == "context"]
        for r in e.get("refs") or []:
            if (e.get("type"), r.get("rel")) in (("task.blocked", "question"), ("task.answered", "answer")):
                who = "Question (worker)" if r["rel"] == "question" else "Answer (" + (e.get("actor") or {}).get("id", "") + ")"
                qa += ["", f"### {who}, {str(e.get('recorded_at', ''))[:16]}", h.read_pin(r.get("pin"))]
    earlier = earlier_reviews(h, evs, cr.get("event_id"))
    if earlier:
        lines += ["", "## Earlier reviews of this task",
                  "What the worker was asked to fix. Check each of their failing findings against this result. A "
                  "finding none of them raised fails this result only if it is one of the failures above, never "
                  "because it is new; an answer or note after an earlier review can settle one of its findings."] + earlier
    if qa:
        lines += ["", "## Questions, answers and notes during the task",
                  "An answer or a note from whoever assigned the task can change the order: where they differ, the "
                  "latest one holds. Judge against the order as they left it."] + qa
    try:
        res = next((e for e in reversed(evs) if e.get("event_id") == cr.get("event_id")), None)
        for r in (res or {}).get("refs") or []:
            if r["rel"] in ("code", "base"):
                refs.setdefault(r["pin"]["repository"], {})[r["rel"]] = r["pin"]["commit_oid"].split(":")[-1]
    except (ValueError, KeyError):
        pass
    for repo, cb in refs.items():
        clone = reviewer_clone(h, repo)
        lines += ["", f"## Code: {repo}", f"base {cb.get('base')} .. code {cb.get('code')}"
                  + (f"; your clone: {clone} (both commits are fetched there: `git diff {cb.get('base')}..{cb.get('code')}`, "
                     f"and check out {cb.get('code')} to run things)" if clone else " (no clone configured)")]
    notes = h.c.get("review_notes")
    if notes:   # the hive's own notes for its reviewer, e.g. how to set up a clone to run its tests
        lines += ["", "## Notes for reviewers in this hive", notes if isinstance(notes, str) else "\n".join(notes)]
    return "\n".join(lines) + "\n"


def main():
    args = sys.argv[1:]
    if "--config" not in args:
        sys.exit(__doc__)
    conf = Path(args[args.index("--config") + 1])
    mod = load_channel()
    c = json.loads(conf.read_text())
    mod.configure(c.get("root") or conf.parent, conf)
    mod._dirs()
    h = mod.Hive(c)
    every, timeout, retry = int(c.get("poll_seconds", 30)), int(c.get("timeout_seconds", 5400)), int(c.get("retry_seconds", 900))
    tried = {}   # result event -> when last tried without a verdict
    again = {}   # (task, its revision) -> whether its review was assigned to this reviewer again since its own review
    doing = {"reviewing": None, "problem": None}   # for the beacon
    probe = usage_probe_cmd(c)
    if probe:   # a Codex reviewer: its login's usage limits, for the Floor
        import threading
        threading.Thread(target=usage_loop, args=(probe, doing, int(c.get("usage_seconds", USAGE_SECONDS)), mod.log),
                         daemon=True, name="usage").start()
    mod.start_beacon(c, kind="reviewer", extra=lambda: {k: v for k, v in doing.items() if v is not None or k != "usage"})
    mod.log(f"reviewer runner up as {h.actor}")
    while True:
        try:
            st = h.state()
            for t in st["tasks"].values():
                cr = t.get("current_result") or {}
                lr = t.get("latest_review") or {}
                if (t.get("assigned_reviewer") != h.actor or t["status"] != "in_review" or not cr
                        or time.time() - tried.get(cr["event_id"], 0) < retry):
                    continue
                if lr.get("reviewer") == h.actor:   # reviewed it already: again only if assigned to it again since
                    k = (t["id"], t.get("revision"))   # a new assignment is a new revision
                    if k not in again:
                        try:
                            again[k] = assigned_again(json.loads(h.hive("task", t["id"])).get("events") or [], lr, h.actor)
                        except (mod.Failed, ValueError):
                            continue
                    if not again[k]:
                        continue
                tried[cr["event_id"]] = time.time()
                kf = mod.RUN / "kickoffs" / f"{t['id']}-{cr['event_id'][:8]}.md"
                kf.parent.mkdir(parents=True, exist_ok=True)
                kf.write_text(kickoff(h, t))
                cmd = [kf.read_text() if a == "{text}" else str(kf) if a == "{kickoff}" else a for a in c["review_cmd"]]
                mod.log(f"reviewing {t['id']} ({cr['event_id'][:8]})")
                doing["reviewing"] = {"task": t["id"], "since": time.time()}
                # Record A7: the command may write the model that wrote the review here (claude-failover.sh does,
                # as CLAUDE_FAILOVER_MODEL_FILE); nothing written, no model.
                mf, cf = mod.RUN / "review-model", mod.RUN / "review-cost"
                mf.unlink(missing_ok=True)
                cf.unlink(missing_ok=True)
                env = {**os.environ, "CLAUDE_FAILOVER_MODEL_FILE": str(mf), "HIVE_REVIEW_MODEL_FILE": str(mf),
                       "CLAUDE_FAILOVER_COST_FILE": str(cf), "HIVE_REVIEW_COST_FILE": str(cf)}
                t0 = time.time()
                try:
                    r = run_review(cmd, timeout, cwd=h.ws["clone"], env=env)
                    out = (r.stdout or "") + (("\n" + r.stderr) if r.returncode else "")
                except subprocess.TimeoutExpired as e:
                    mod.log(f"review of {t['id']} timed out after {timeout}s")
                    doing.update(reviewing=None, problem=f"the review of {t['id']} timed out after {timeout} s")
                    so, se = (x.decode(errors="replace") if isinstance(x, bytes) else (x or "") for x in (e.stdout, e.stderr))
                    unreported(mod.RUN, t["id"], hive_cost.run_cost(so, se, time.time() - t0, str(cf)))
                    continue
                except OSError as e:
                    mod.log(f"review of {t['id']}: can't run {cmd[0]}: {e}")
                    doing.update(reviewing=None, problem=f"can't run the review command: {e}"[:200])
                    continue
                doing["reviewing"] = None
                try:
                    pend = unreported(mod.RUN, t["id"], hive_cost.run_cost(r.stdout or "", r.stderr or "", time.time() - t0,
                                                                           str(cf)))
                except Exception as e:   # never the review's failure
                    mod.log(f"review of {t['id']}: no cost: {type(e).__name__}: {e}")
                    pend = None
                out = hive_cost.strip_cost_line(out)
                model = mf.read_text().strip()[:100] if mf.is_file() else ""
                first, _, rest = out.partition("\n")
                hm = MODEL_LINE.match(first)
                if hm:   # a command under another user (sudo drops the environment) says it on its first line
                    model, out = model or hm.group(1)[:100], rest
                m = VERDICT.findall(out)
                if not m:
                    mod.log(f"review of {t['id']}: no verdict in the output (rc {r.returncode}); retry in {retry}s")
                    # the last error line if there is one (Codex ends with a token count after its "ERROR: ..."),
                    # else the last line
                    lines = [x.strip() for x in out.splitlines() if x.strip()]
                    last = next((x for x in reversed(lines) if re.match(r"(?i)\W*(error|fatal)\b", x)),
                                lines[-1] if lines else "no output")
                    limit = limit_line(out)
                    doing["problem"] = (f"its model account hit a usage limit: {limit}" if limit else
                                        f"no verdict from the review of {t['id']} (rc {r.returncode}): {last}")[:200]
                    continue
                if thin_review(out):
                    mod.log(f"review of {t['id']}: a verdict with no review before it; retry in {retry}s")
                    doing["problem"] = f"the review of {t['id']} gave a verdict with no findings or checks"[:200]
                    continue
                doing["problem"] = None
                verdict = m[-1].lower()
                try:
                    mod.log("recorded: " + mod.do(h, {"action": "review", "task": t["id"], "text": out.strip(), "extra": verdict,
                                                       "model": model or None, "cost": pend}))
                    unreported(mod.RUN, t["id"], clear=True)
                except mod.Failed as e:
                    mod.log(f"recording the review of {t['id']} failed: {e}")
        except Exception as e:   # keep running through record or network errors
            mod.log(f"poll failed: {type(e).__name__}: {e}")
        time.sleep(every)


if __name__ == "__main__":
    main()
