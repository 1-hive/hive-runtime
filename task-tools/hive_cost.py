"""What an agent's model calls on a task cost, from its harness's own logs, for the record's `cost` (hive-record SPEC
Part II §24.4: optional ext `cost` {usd_micros?, tokens?, wall_clock_seconds?} on task.reported, task.result_posted
and review.recorded, the cost since the same actor's previous cost report on the task).

It is the harness's own count, so an estimate (PLAN D12: harness self-reports are a labelled estimate where no
gateway measures): the record's `cost` has no field for a label, so the label is this file and the README.

- tokens: everything the model read and wrote: input + output + cache creation + cache reads (Claude Code), or
  Codex's total_tokens (input, cached input included, + output). Subagents' calls count.
- usd_micros: only from Claude Code's own `total_cost_usd`, which it writes when a session ends (at list price, also
  on a subscription), and only when every token in the report comes with one; a report made inside a running
  session has none.
- wall_clock_seconds: how long the actor's attempts ran since its previous report.
- api (record A9): {tokens, usd_micros?}, the part billed per token through an API key rather than a subscription:
  a Claude Code session whose init line says it used an API key (`apiKeySource` other than "none"), a Codex login
  made with an API key (auth.json). Left out when any counted run can't say (an older stream, an unreadable login).

Standard library only: copied into every task folder (launch-task.sh, .hive-task/bin) and imported by the reviewer
runner. Nothing here raises to its caller's caller: a cost that can't be read is no cost, never a failed post.
"""
from __future__ import annotations

import datetime as dt
import glob
import json
import os
import re
import time
from pathlib import Path

COST_TYPES = ("task.reported", "task.result_posted", "review.recorded")
CLAUDE_FIELDS = ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
MODEL_USAGE_FIELDS = ("inputTokens", "outputTokens", "cacheReadInputTokens", "cacheCreationInputTokens")
CODEX_SESSION = re.compile(r"^session id:\s*([0-9a-f][0-9a-f-]{7,})\s*$", re.M)
CODEX_TOKENS = re.compile(r"^tokens used:?\s*\n?\s*([\d,]+)\s*$", re.M)


def _ts(s) -> float | None:
    try:
        return dt.datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError):
        return None


def _lines(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                if line.startswith("{"):
                    try:
                        d = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(d, dict):
                        yield d
    except OSError:
        return


def _sum_messages(rows, msgs: dict) -> None:
    """Usage of assistant messages, once per message id: Claude Code writes one line per content block, each with the
    message's usage (in stream-json the output count is the stream's first, so take each field's largest)."""
    for d in rows:
        if d.get("type") != "assistant":
            continue
        m = d.get("message") or {}
        u = m.get("usage")
        if not isinstance(u, dict):
            continue
        key = m.get("id") or d.get("uuid") or id(d)
        cur = msgs.setdefault(key, {})
        for f in CLAUDE_FIELDS:
            v = u.get(f)
            if isinstance(v, int) and v > cur.get(f, 0):
                cur[f] = v


def _total(msgs: dict) -> int:
    return sum(sum(m.values()) for m in msgs.values())


def api_source(stream_rows) -> bool | None:
    """Whether a Claude Code session ran on an API key: its init line's apiKeySource ("none" for a subscription login
    or a gateway's token, else the key's source: ANTHROPIC_API_KEY, apiKeyHelper, a Console login). None when no init
    line says."""
    for d in stream_rows:
        if d.get("type") == "system" and d.get("subtype") == "init" and isinstance(d.get("apiKeySource"), str):
            return d["apiKeySource"] != "none"
    return None


def codex_api(codex_home: str | None = None) -> bool | None:
    """Whether Codex runs on an API key: its auth.json holds OPENAI_API_KEY and no ChatGPT login. None when it can't
    be read."""
    base = codex_home or os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex")
    try:
        a = json.loads(Path(base, "auth.json").read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(a, dict):
        return None
    if str(a.get("auth_mode") or "").lower() in ("chatgpt", "chatgptauthtokens") or a.get("tokens"):
        return False
    return bool(a.get("OPENAI_API_KEY"))


def with_api(cost: dict, api: bool | None) -> dict:
    """cost with its record A9 `api` part, when it's known whether the run used an API key."""
    if api is None:
        return cost
    part = {"tokens": int(cost.get("tokens") or 0) if api else 0}
    if api and cost.get("usd_micros") is not None:
        part["usd_micros"] = int(cost["usd_micros"])
    return {**cost, "api": part}


def clean_api(v) -> dict | None:
    """A cost's `api` part as the record takes it ({tokens, usd_micros?}, non-negative integers), else None."""
    if not isinstance(v, dict) or not isinstance(v.get("tokens"), (int, float)) or isinstance(v.get("tokens"), bool) \
            or v["tokens"] < 0:
        return None
    out = {"tokens": int(v["tokens"])}
    u = v.get("usd_micros")
    if isinstance(u, (int, float)) and not isinstance(u, bool) and u >= 0:
        out["usd_micros"] = int(u)
    return out


def result_cost(result: dict) -> dict:
    """{tokens, usd_micros?} from a Claude Code stream's `result` line: every model's usage (subagents' included),
    and Claude Code's own total_cost_usd."""
    mu = result.get("modelUsage")
    if isinstance(mu, dict) and mu:
        tokens = sum(int(v.get(f) or 0) for v in mu.values() if isinstance(v, dict) for f in MODEL_USAGE_FIELDS)
    else:
        u = result.get("usage") or {}
        tokens = sum(int(u.get(f) or 0) for f in CLAUDE_FIELDS)
    out = {"tokens": tokens}
    usd = result.get("total_cost_usd")
    if isinstance(usd, (int, float)) and usd >= 0:
        out["usd_micros"] = int(round(usd * 1_000_000))
    return out


def claude_session_files(session_id: str, config_dir: str | None = None) -> list[str]:
    """The session's own transcript (and its subagents') that Claude Code keeps under its config folder: final usage
    for every message, also while the session runs."""
    base = config_dir or os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
    if not session_id or not re.fullmatch(r"[0-9A-Za-z-]{8,80}", session_id):
        return []
    main = glob.glob(os.path.join(glob.escape(base), "projects", "*", session_id + ".jsonl"))
    subs = glob.glob(os.path.join(glob.escape(base), "projects", "*", session_id, "subagents", "*.jsonl"))
    return main[:1] + sorted(subs) if main else []


def claude_usage(stream: str | os.PathLike, config_dir: str | None = None) -> dict | None:
    """One Claude Code session's usage from its stream-json output (`claude -p --output-format stream-json`):
    {tokens, usd_micros (None unless ended), ended, start, end, source}. None when the file isn't Claude Code's."""
    sid, start, end, result, msgs, seen, api = None, None, None, None, {}, False, None
    rows = []
    for d in _lines(stream):
        seen = True
        t = _ts(d.get("timestamp"))
        if t:
            start = t if start is None else min(start, t)
            end = t if end is None else max(end, t)
        if d.get("type") == "system" and d.get("subtype") == "init":
            sid = sid or d.get("session_id")
            if isinstance(d.get("apiKeySource"), str):
                api = d["apiKeySource"] != "none"
        elif d.get("type") == "result":
            result = d
        elif d.get("type") == "assistant":
            rows.append(d)
    if not seen:
        return None
    try:
        mtime = os.path.getmtime(stream)
    except OSError:
        mtime = None
    out = {"start": start, "end": max(filter(None, [end, mtime]), default=None), "ended": result is not None, "api": api}
    if result is not None:
        rc = result_cost(result)
        out.update(tokens=rc["tokens"], usd_micros=rc.get("usd_micros"), source="result")
        return out
    _sum_messages(rows, msgs)
    from_stream = _total(msgs)
    files = claude_session_files(sid, config_dir)
    if files:
        smsgs: dict = {}
        for f in files:
            _sum_messages(_lines(f), smsgs)
        if _total(smsgs) >= from_stream:
            out.update(tokens=_total(smsgs), usd_micros=None, source="session")
            return out
    # the stream alone: input and cache counts are right, output only as the stream began (an undercount)
    out.update(tokens=from_stream, usd_micros=None, source="stream")
    return out


def codex_rollout(session_id: str, codex_home: str | None = None) -> str | None:
    base = codex_home or os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex")
    if not session_id or not re.fullmatch(r"[0-9a-f-]{8,80}", session_id):
        return None
    found = glob.glob(os.path.join(glob.escape(base), "sessions", "*", "*", "*", f"rollout-*{session_id}.jsonl"))
    return max(found, key=os.path.getmtime) if found else None


def codex_rollout_tokens(path: str) -> int | None:
    last = None
    for d in _lines(path):
        p = d.get("payload") or {}
        if d.get("type") == "event_msg" and p.get("type") == "token_count":
            tot = ((p.get("info") or {}).get("total_token_usage") or {})
            if isinstance(tot.get("total_tokens"), int):
                last = tot["total_tokens"]
    return last


def codex_text_usage(text: str, codex_home: str | None = None) -> dict | None:
    """A Codex exec run's usage from its printed output (stdout and stderr): its session's rollout file (the last
    token count), else the "tokens used" line Codex prints at its end. None when neither says."""
    m = CODEX_SESSION.search(text[:20000])
    roll = codex_rollout(m.group(1), codex_home) if m else None
    tokens = codex_rollout_tokens(roll) if roll else None
    ended = bool(CODEX_TOKENS.search(text[-4000:]))
    if tokens is None and ended:
        tokens = int(CODEX_TOKENS.findall(text[-4000:])[-1].replace(",", ""))
    if tokens is None:
        return None
    return {"tokens": tokens, "usd_micros": None, "ended": ended, "start": None, "end": None,
            "source": "rollout" if roll else "output", "api": codex_api(codex_home)}


def codex_usage(log: str | os.PathLike, codex_home: str | None = None) -> dict | None:
    try:
        with open(log, encoding="utf-8", errors="replace") as f:
            head = f.read(20000)
            f.seek(max(0, os.path.getsize(log) - 4000))
            tail = f.read()
        mtime = os.path.getmtime(log)
    except OSError:
        return None
    u = codex_text_usage(head + "\n" + tail, codex_home)
    if u:
        u["end"] = mtime
    return u


def usage(output: str | os.PathLike, harness: str = "") -> dict | None:
    """An attempt's usage from its output file, by harness (or the file's name when the harness isn't given)."""
    name = os.path.basename(str(output))
    if harness.startswith("codex") or (not harness and name.startswith("codex-")):
        return codex_usage(output)
    if harness.startswith("claude-code") or name.endswith(".jsonl"):
        return claude_usage(output)
    return None


# ---- since the actor's previous report ---------------------------------------------------------------------------
# A task folder keeps .hive-task/attempts.jsonl (one line per attempt the launcher started there: actor, role,
# harness, output file, start time) and .hive-task/cost-state.json (per actor and task: what each attempt's output
# had reached when the actor last reported cost, and when).

def _load(path: Path, default):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def _save(path: Path, data) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=1))
    os.replace(tmp, path)


def attempts(task_dir: Path, actor: str) -> list[dict]:
    out = []
    try:
        lines = (Path(task_dir) / ".hive-task" / "attempts.jsonl").read_text().splitlines()
    except OSError:
        return out
    for line in lines:
        try:
            a = json.loads(line)
        except ValueError:
            continue
        if isinstance(a, dict) and a.get("actor") == actor and a.get("output"):
            out.append(a)
    return out


def pending(task_dir, actor: str, task: str, now: float | None = None, usage_of=usage):
    """(cost, new state) for what `actor`'s attempts in task_dir have spent on `task` since its previous cost report;
    cost is None when there's nothing to report. Pass the new state to commit() once the event is on the record."""
    now = time.time() if now is None else now
    sf = Path(task_dir) / ".hive-task" / "cost-state.json"
    state = _load(sf, {})
    key = f"{actor} {task}"
    mine = state.get(key) or {}
    reported, last_at = dict(mine.get("reported") or {}), mine.get("at")
    tokens, usd, usd_whole, wall = 0, 0, True, 0.0
    api_tokens, api_usd, api_known = 0, 0, True
    ats = attempts(task_dir, actor)
    for i, a in enumerate(ats):
        u = usage_of(a["output"], a.get("harness") or "")
        if not u:
            continue
        prev = reported.get(a["output"]) or {}
        dtok = max(0, int(u.get("tokens") or 0) - int(prev.get("tokens") or 0))
        tokens += dtok
        dusd = None if u.get("usd_micros") is None else max(0, u["usd_micros"] - int(prev.get("usd_micros") or 0))
        if dusd is None:
            usd_whole = usd_whole and dtok == 0
        else:
            usd += dusd
        if dtok and u.get("api") is None:
            api_known = False
        elif u.get("api"):
            api_tokens += dtok
            api_usd += dusd or 0
        reported[a["output"]] = {"tokens": max(int(u.get("tokens") or 0), int(prev.get("tokens") or 0)),
                                 **({"usd_micros": u["usd_micros"]} if u.get("usd_micros") is not None else {})}
        start = a.get("started") or u.get("start")
        running = i == len(ats) - 1 and not u.get("ended")
        end = now if running else (u.get("end") or start)
        if start and end:
            wall += max(0.0, min(end, now) - max(float(start), float(last_at or 0)))
    cost = {"tokens": tokens, "wall_clock_seconds": int(wall)}
    if usd_whole and usd > 0:
        cost["usd_micros"] = usd
    if api_known:
        cost["api"] = {"tokens": api_tokens, **({"usd_micros": api_usd} if api_tokens and usd_whole and api_usd > 0 else {})}
    new = {**state, key: {"reported": reported, "at": now}}
    return (cost if tokens or cost["wall_clock_seconds"] else None), (sf, new)


def commit(pend) -> None:
    sf, new = pend
    try:
        sf.parent.mkdir(parents=True, exist_ok=True)
        _save(sf, new)
    except OSError:
        pass


# ---- one command run (the reviewer runner) -------------------------------------------------------------------------

def run_cost(stdout: str, stderr: str, seconds: float, cost_file: str | None = None) -> dict:
    """The cost of one review command: what the command wrote to its cost file (claude-failover.sh's
    CLAUDE_FAILOVER_COST_FILE), else a "[[cost: {...}]]" line at the top of its output (a command under another user,
    whose files the runner can't read), else Codex's own count; and the command's wall-clock time."""
    c = {}
    try:
        if cost_file and os.path.getsize(cost_file) > 0:
            c = json.loads(Path(cost_file).read_text())
    except (OSError, ValueError):
        c = {}
    if not c:
        m = COST_LINE.search("\n".join(stdout.splitlines()[:3]))
        if m:
            try:
                c = json.loads(m.group(1))
            except ValueError:
                c = {}
    if not c:
        u = codex_text_usage((stderr or "") + "\n" + (stdout or ""))
        if u:
            c = with_api({"tokens": u["tokens"]}, u.get("api"))
    c = c if isinstance(c, dict) else {}
    out = {k: int(v) for k, v in c.items()
           if k in ("tokens", "usd_micros") and isinstance(v, (int, float)) and v >= 0}
    api = clean_api(c.get("api"))
    if api is not None:
        out["api"] = api
    out["wall_clock_seconds"] = max(0, int(seconds))
    return out


COST_LINE = re.compile(r"^\s*\[\[cost:\s*(\{.*\})\s*\]\]\s*$", re.M)


def strip_cost_line(out: str) -> str:
    """The output without a leading "[[cost: ...]]" line (the report starts after it)."""
    lines = out.split("\n")
    keep = [l for i, l in enumerate(lines) if not (i < 3 and COST_LINE.match(l))]
    return "\n".join(keep)


def add(a: dict | None, b: dict | None) -> dict | None:
    """Two costs added; usd_micros only when both have it."""
    if not a:
        return dict(b) if b else None
    if not b:
        return dict(a)
    out = {k: int(a.get(k) or 0) + int(b.get(k) or 0) for k in ("tokens", "wall_clock_seconds")}
    if "usd_micros" in a and "usd_micros" in b:
        out["usd_micros"] = a["usd_micros"] + b["usd_micros"]
    pa, pb = clean_api(a.get("api")), clean_api(b.get("api"))
    if pa is not None and pb is not None:          # record A9: only when both runs could tell
        t = pa["tokens"] + pb["tokens"]
        out["api"] = {"tokens": t}
        priced = lambda p: p["tokens"] == 0 or "usd_micros" in p
        if t and priced(pa) and priced(pb):
            out["api"]["usd_micros"] = pa.get("usd_micros", 0) + pb.get("usd_micros", 0)
    return out
