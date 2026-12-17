#!/usr/bin/env python3
"""A long-lived bot's cost on a task (hive channel, v0.5.91): the model calls in its own logs (Iter's usage log, an
OpenClaw session database) made while it worked on the task, by the record's events; a call made while it worked on
two tasks counts half to each; calls between tasks count nowhere; dollars only when every call has them; the next
report counts from the last one; a report or result carries it as ext.cost; nothing breaks without logs.

    python3 tests/bot_cost_test.py
"""
import datetime
import importlib.util
import json
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("hive_channel", ROOT / "adapters" / "iter" / "channels" / "hive.py")
ch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ch)
T = Path(tempfile.mkdtemp())
ch.configure(T / "agent", T / "agent" / ".hive" / "config.json")
ch._dirs()


def check(name, cond, detail=""):
    print(("ok   " if cond else "FAIL ") + name + ("" if cond else f": {detail}"))
    cond or sys.exit(1)


B = 1_800_000_000                                   # a base time; events at B + seconds


def iso(s):
    return datetime.datetime.fromtimestamp(B + s, datetime.timezone.utc).isoformat().replace("+00:00", "Z")


def ev(typ, s, actor="worker.bot", **data):
    return {"type": typ, "recorded_at": iso(s), "actor": {"id": actor}, "data": data}


EVENTS = {
    # t1: worked 0..1000, result at 1000, sent back at 2000, worked again 2000..now (3000)
    "t1": [ev("task.assigned", -10, "cos"), ev("task.accepted", 0), ev("task.result_posted", 1000),
           ev("review.recorded", 2000, "reviewer.x", verdict="failed")],
    # t2: worked 500..1500 (overlaps t1 for 500..1000)
    "t2": [ev("task.accepted", 500), ev("task.result_posted", 1500)],
    # t3: someone else's
    "t3": [ev("task.accepted", 0, "worker.other")],
}
STATE = {"tasks": {
    "t1": {"id": "t1", "owner": "worker.bot", "status": "in_progress", "last_activity": {"at": iso(2000), "position": 1}},
    "t2": {"id": "t2", "owner": "worker.bot", "status": "done", "last_activity": {"at": iso(1600), "position": 1}},
    "t3": {"id": "t3", "owner": "worker.other", "status": "in_progress", "last_activity": {"at": iso(2900), "position": 1}},
}}


class FakeHive:
    actor = "worker.bot"

    def __init__(self, conf):
        self.c = conf
        self.emitted = []

    def hive(self, *args):
        assert args[0] == "task"
        return json.dumps({"events": EVENTS[args[1]]})


# ---- spans from events -----------------------------------------------------------------------------------------------
sp = ch.work_spans(EVENTS["t1"], "worker.bot", B + 3000)
check("work spans: accept to result, sent back to now", sp == [(B, B + 1000), (B + 2000, B + 3000)], sp)
check("someone else's task: no spans", ch.work_spans(EVENTS["t3"], "worker.bot", B + 3000) == [])
re = [ev("task.accepted", 0), ev("task.reassigned", 100, "cos"), ev("task.accepted", 200, "worker.other")]
check("handed over: the span ends", ch.work_spans(re, "worker.bot", B + 3000) == [(B, B + 100)])

# ---- Iter's usage log ------------------------------------------------------------------------------------------------
log = T / "agent" / ".runtime" / "usage.jsonl"
log.parent.mkdir(parents=True, exist_ok=True)
rows = [(200, 1000), (700, 2000), (1200, 4000), (1800, 8000), (2500, 16000), (3500, 99999)]
Path(str(log) + ".1").write_text(json.dumps({"at": B + 200, "total": 1000}) + "\n")
log.write_text("".join(json.dumps({"at": B + s, "total": n}) + "\n" for s, n in rows[1:]) + "not json\n")
h = FakeHive({})
check("sources: Iter's usage log", ch.usage_sources(h) == [log])
t1 = STATE["tasks"]["t1"]
cost, at = ch.bot_cost(h, STATE, t1, now=B + 3000)
# t1 alone at 200 (1000), shared with t2 at 700 (2000/2), t2 only at 1200, between tasks at 1800, t1 at 2500
check("tokens: own calls, shared calls halved, calls between tasks and after now left out",
      cost == {"tokens": 1000 + 1000 + 16000, "wall_clock_seconds": 2000}, cost)
check("no dollars when the log has none", "usd_micros" not in cost)
ch._cost_reported("t1", at)
cost2, _ = ch.bot_cost(h, STATE, t1, now=B + 3600)
check("the next report counts from the last one", cost2 == {"tokens": 99999, "wall_clock_seconds": 600}, cost2)

# ---- an OpenClaw session database ------------------------------------------------------------------------------------
db = T / "openclaw-agent.sqlite"
con = sqlite3.connect(db)
con.execute("create table transcript_events (session_id text, seq integer, event_json text, created_at integer, "
            "event_zstd blob)")
def msg(s, usage, role="assistant"):
    con.execute("insert into transcript_events values ('s', ?, ?, ?, null)",
                (s, json.dumps({"type": "message", "message": {"role": role, "usage": usage}}), (B + s) * 1000))
msg(100, {"input": 4, "output": 106, "cacheRead": 0, "cacheWrite": 17361, "totalTokens": 17471,
          "cost": {"total": 0.088941}})
msg(900, {"input": 2, "output": 981, "cacheRead": 105947, "cacheWrite": 268, "cost": {"total": 0.0421524}})
msg(950, {"input": 1}, role="user")
con.commit()
con.close()
(T / "agent" / ".runtime" / "usage.jsonl").unlink()
Path(str(log) + ".1").unlink()
h2 = FakeHive({"beacon": {"watch": [str(db), str(db) + "-wal"]}})
check("sources: the beacon's OpenClaw database when there's no usage log", ch.usage_sources(h2) == [db])
ch._save(ch.TASKS / "t1.json", {})
cost3, _ = ch.bot_cost(h2, STATE, t1, now=B + 1000)
check("OpenClaw: tokens and its own dollars, shared call halved",
      cost3 == {"tokens": 17471 + 107198 // 2, "wall_clock_seconds": 1000,
                "usd_micros": 88941 + 21076}, cost3)

# ---- nothing to read, and a broken record read ----------------------------------------------------------------------
h3 = FakeHive({"usage": [str(T / "none.jsonl")]})
check("no logs: no cost", ch.bot_cost(h3, STATE, t1, now=B + 3000)[0] is None)
h4 = FakeHive({"beacon": {"watch": [str(db)]}})
h4.hive = lambda *a: "not json"
check("a record read that fails: no cost, no error", ch.bot_cost(h4, STATE, t1, now=B + 3000)[0] is None)

# ---- do(): a report and a result carry it, and mark it --------------------------------------------------------------
ch._save(ch.TASKS / "t1.json", {})
calls = []
class DoHive(FakeHive):
    def state(self):
        return STATE
    def report(self, t, kind, text):
        return "w.pin"
    def emit(self, etype, task, data=None, refs=(), cause=None, model=None, cost=None):
        calls.append((etype, cost))
        return {"position": 7}
h5 = DoHive({"beacon": {"watch": [str(db)]}, "self_check": False})
ch.time.time, real_time = (lambda: B + 1000), ch.time.time
try:
    out = ch.do(h5, {"action": "progress", "task": "t1", "text": "half way"})
    check("a progress report carries the bot's cost", calls[-1][1] and calls[-1][1]["tokens"] == 17471 + 107198 // 2,
          calls)
    check("and marks it", ch._load(ch.TASKS / "t1.json", {}).get("cost_at") == B + 1000)
    out = ch.do(h5, {"action": "progress", "task": "t1", "text": "again", "cost": {"tokens": 5}})
    check("a caller's own cost wins", calls[-1][1] == {"tokens": 5}, calls)
    h6 = DoHive({"beacon": {"watch": [str(db)]}, "cost": False})
    ch.do(h6, {"action": "checkpoint", "task": "t1", "text": "x"})
    check('"cost": false turns it off', calls[-1][1] is None, calls)
finally:
    ch.time.time = real_time

# ---- record A9: the part billed through an API key ----------------------------------------------------------------
# Iter's log names the provider in its model; t1 worked 0..1000, t2 500..1500 (overlap halves)
log.write_text("".join(json.dumps(r) + "\n" for r in [
    {"at": B + 100, "model": "anthropic/claude-opus-5-5", "total": 1000},            # subscription, t1 only
    {"at": B + 200, "model": "singularitycompute/qwen/qwen3.8-27b", "total": 400},   # API, t1 only
    {"at": B + 600, "model": "anthropic-api/claude-opus-5-5", "total": 2000},        # API (-api), shared: 1000
]))
ch._save(ch.TASKS / "t1.json", {})
h7 = FakeHive({})
c7, _ = ch.bot_cost(h7, STATE, t1, now=B + 1000)
check("api: tokens of API providers' calls, shared ones halved, no price in Iter's log",
      c7.get("api") == {"tokens": 400 + 1000} and c7["tokens"] == 1000 + 400 + 1000, c7)
log.write_text(json.dumps({"at": B + 100, "model": "anthropic/claude-opus-5-5", "total": 1000}) + "\n")
check("api: tokens 0 when every call was on a subscription",
      ch.bot_cost(h7, STATE, t1, now=B + 1000)[0].get("api") == {"tokens": 0})
log.write_text(json.dumps({"at": B + 100, "model": "anthropic/claude-opus-5-5", "total": 1000}) + "\n"
               + json.dumps({"at": B + 150, "model": "claude-opus-5-5", "total": 10}) + "\n")
check("api: left out when a call doesn't name its provider", "api" not in ch.bot_cost(h7, STATE, t1, now=B + 1000)[0])
log.write_text(json.dumps({"at": B + 100, "model": "anthropic/claude-opus-5-5", "total": 1000}) + "\n")
check('api: config "api_providers" names one',
      ch.bot_cost(FakeHive({"api_providers": ["anthropic"]}), STATE, t1, now=B + 1000)[0].get("api") == {"tokens": 1000})
log.unlink()

# providers from an OpenClaw config: an api_key login, an apiKey with a remote baseUrl; not OAuth, tokens or local
oc = T / "openclaw.json"
oc.write_text(json.dumps({"auth": {"profiles": {
    "anthropic:hive": {"provider": "anthropic", "mode": "token"}, "openai:me": {"provider": "openai", "mode": "oauth"},
    "acme:manual": {"provider": "acme", "mode": "api_key"}}},
    "models": {"providers": {"ollama": {"baseUrl": "http://172.18.0.1:11434", "apiKey": "x"},
                             "remote": {"baseUrl": "https://llm.example.com/v1", "apiKey": "x"}, "anthropic": {}}}}))
ap = ch.api_providers(FakeHive({"beacon": {"openclaw_auth": {"config": str(oc)}}}))
check("api providers from the OpenClaw config", {"acme", "remote"} <= ap and not ({"anthropic", "openai", "ollama"} & ap), ap)
check("api providers by name when the config can't be read",
      ch.api_providers(FakeHive({"openclaw_config": str(T / "nope.json")})) == set(ch.API_BY_NAME))

# OpenClaw rows name their provider; an API call's price counts only when OpenClaw has one (0 = no price set)
db2 = T / "oc2.sqlite"
con = sqlite3.connect(db2)
con.execute("create table transcript_events (session_id text, seq integer, event_json text, created_at integer, "
            "event_zstd blob)")
def pmsg(s, provider, usage):
    con.execute("insert into transcript_events values ('s', ?, ?, ?, null)",
                (s, json.dumps({"type": "message", "message": {"role": "assistant", "provider": provider,
                                                               "usage": usage}}), (B + s) * 1000))
pmsg(100, "anthropic", {"totalTokens": 5000, "cost": {"total": 0.5}})
pmsg(200, "anthropic-api", {"totalTokens": 300, "cost": {"total": 0.03}})
con.commit()
ch._save(ch.TASKS / "t1.json", {})
c8, _ = ch.bot_cost(FakeHive({"beacon": {"watch": [str(db2)]}}), STATE, t1, now=B + 1000)
check("OpenClaw: api tokens and their own price", c8.get("api") == {"tokens": 300, "usd_micros": 30000}, c8)
pmsg(300, "singularitycompute", {"totalTokens": 700, "cost": {"total": 0}})
con.commit()
con.close()
ch._save(ch.TASKS / "t1.json", {})
c9, _ = ch.bot_cost(FakeHive({"beacon": {"watch": [str(db2)]}}), STATE, t1, now=B + 1000)
check("an API call OpenClaw has no price for: api tokens, no api dollars", c9.get("api") == {"tokens": 1000}, c9)

# the record's ext.cost keeps a well-formed api part; a record before A9 gets the cost without it
check("clean_cost keeps api", ch.clean_cost({"tokens": 5, "api": {"tokens": 2, "usd_micros": 3, "x": 1}})
      == {"tokens": 5, "api": {"tokens": 2, "usd_micros": 3}})
check("clean_cost drops a malformed api", ch.clean_cost({"tokens": 5, "api": {"usd_micros": 3}}) == {"tokens": 5})
sent = []
class OldRecord:
    c = {}
    def takes_model_flag(self):
        return False
    def hive(self, *args):
        d = json.loads(args[args.index("--data") + 1])
        sent.append(d)
        if "api" in ((d.get("ext") or {}).get("cost") or {}):
            raise ch.Failed("hive emit: SCHEMA_INVALID: ext: Additional properties are not allowed ('api')")
        return json.dumps({"position": 9})
e = ch.Hive.emit(OldRecord(), "task.reported", "t1", {"kind": "progress"}, cost={"tokens": 5, "api": {"tokens": 1}})
check("a record before A9: posted with the cost, without its api part",
      e == {"position": 9} and sent[-1]["ext"]["cost"] == {"tokens": 5} and len(sent) == 2, sent)

# experiment spend ledgers (config "api_ledgers"): API spend the bot's own code made with an API key; every run
# finished since the bot's previous cost report on any task goes on its next one; copies of a ledger count once
def utc(s):
    return datetime.datetime.fromtimestamp(B + s, datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
L = T / "exp"
(L / "snap").mkdir(parents=True)
runs = [{"run": "old", "utc": utc(-500), "usd": 9.0, "tokens": {"gpt-4o-mini": [900, 9]}},        # before the window
        {"run": "A_s0", "utc": utc(300), "usd": 2.0, "tokens": {"gpt-4o-mini": [1000, 100], "emb": [50, 0]}},
        {"run": "A_s1", "utc": utc(1200), "usd": 1.5, "tokens": {"gpt-4o-mini": [700, 30]}}]   # while t1 waits review
(L / "spend_ledger.json").write_text(json.dumps({"total_usd": 12.5, "runs": runs}))
(L / "snap" / "spend_ledger_snapshot.json").write_text(json.dumps({"runs": runs[:2]}))          # a copy: once
(L / "ledger.json").write_text(json.dumps({"runs": [{"run": "test", "utc": utc(400), "usd": 99, "tokens": {"m": [1, 1]}}]}))
ch._save(ch.TASKS / "t1.json", {})
(ch.RUN / "ledger-at.json").unlink(missing_ok=True)
hl = FakeHive({"usage": [], "api_ledgers": [str(L / "**" / "spend_ledger*.json")]})
c10, at10 = ch.bot_cost(hl, STATE, t1, now=B + 1000)
check("ledgers: runs in the window, a copy once, other files not", c10 == {"tokens": 1150, "wall_clock_seconds": 1000,
      "usd_micros": 2_000_000, "api": {"tokens": 1150, "usd_micros": 2_000_000}}, c10)
ch._cost_reported("t1", at10)
c11, _ = ch.bot_cost(hl, STATE, t1, now=B + 3000)
check("ledgers: a run that finished after the task's result goes on the bot's next report",
      c11["api"] == {"tokens": 730, "usd_micros": 1_500_000}, c11)
ch._cost_reported("t2", B + 3000)
c12, _ = ch.bot_cost(hl, STATE, t1, now=B + 3000)
check("ledgers: counted once, whichever task took them", c12 is None or c12.get("api", {}).get("tokens", 0) == 0, c12)

print("PASSED: a bot's cost on a task from its own model-call logs, split where tasks overlap, and its API part")
