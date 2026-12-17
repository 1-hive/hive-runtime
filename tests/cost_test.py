#!/usr/bin/env python3
"""Cost on the record (record Part II ext.cost): what an attempt's harness logs say it spent, summed once per message,
reported as the change since the actor's previous report, and attached by the task folder's `hive` without ever failing
a post; the reviewer runner's measure of one review command; claude-result.py --cost-file; the hive channel's emit.

    python3 tests/cost_test.py
"""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "task-tools"))
import hive_cost  # noqa: E402

T = Path(tempfile.mkdtemp())


def check(name, cond, detail=""):
    print(("ok   " if cond else "FAIL ") + name + ("" if cond else f": {detail}"))
    cond or sys.exit(1)


def jl(path, rows):
    Path(path).write_text("".join(json.dumps(r) + "\n" for r in rows))


def asst(mid, inp, out, cc, cr, ts="2026-12-09T10:00:00Z", parent=None):
    return {"type": "assistant", "timestamp": ts, "parent_tool_use_id": parent,
            "message": {"id": mid, "model": "claude-opus-5-5", "role": "assistant", "content": [],
                        "usage": {"input_tokens": inp, "output_tokens": out, "cache_creation_input_tokens": cc,
                                  "cache_read_input_tokens": cr}}}


# ---- one Claude Code session ----------------------------------------------------------------------------------------
cfg = T / "claude-config"
init = {"type": "system", "subtype": "init", "session_id": "0424b5b6-d708-47da-97ed-62e1cb968903",
        "timestamp": "2026-12-09T10:00:00Z"}
# stream-json: one line per content block, the same message's usage repeated, its output count as the stream began
stream = T / "worker-0.jsonl"
jl(stream, [init, asst("m1", 2, 8, 100, 1000), asst("m1", 2, 8, 100, 1000), asst("m2", 1, 5, 10, 2000,
                                                                                   ts="2026-12-09T10:05:00Z")])
u = hive_cost.claude_usage(stream, str(cfg))
check("a running session without its transcript: the stream's counts, once per message",
      u["tokens"] == (2 + 8 + 100 + 1000) + (1 + 5 + 10 + 2000) and u["source"] == "stream" and not u["ended"]
      and u["usd_micros"] is None, u)
# the session's own transcript (and a subagent's) has the final output counts
proj = cfg / "projects" / "-work-t1"
(proj / init["session_id"] / "subagents").mkdir(parents=True)
jl(proj / f"{init['session_id']}.jsonl", [asst("m1", 2, 300, 100, 1000), asst("m1", 2, 300, 100, 1000),
                                           asst("m2", 1, 50, 10, 2000)])
jl(proj / init["session_id"] / "subagents" / "agent-a1.jsonl", [asst("s1", 5, 40, 0, 500)])
u = hive_cost.claude_usage(stream, str(cfg))
check("a running session: its transcript and its subagents', once per message",
      u["tokens"] == 1402 + 2061 + 545 and u["source"] == "session", u)
# an ended session: its result says it all, dollars too
ended = T / "worker-1.jsonl"
jl(ended, [init, asst("m1", 2, 8, 100, 1000),
           {"type": "result", "subtype": "success", "total_cost_usd": 1.25,
            "usage": {"input_tokens": 3, "output_tokens": 350, "cache_creation_input_tokens": 110,
                      "cache_read_input_tokens": 3000},
            "modelUsage": {"claude-opus-5-5": {"inputTokens": 3, "outputTokens": 350, "cacheReadInputTokens": 3000,
                                               "cacheCreationInputTokens": 110},
                           "claude-sonnet-5": {"inputTokens": 5, "outputTokens": 40, "cacheReadInputTokens": 500,
                                               "cacheCreationInputTokens": 0}}}])
u = hive_cost.claude_usage(ended, str(cfg))
check("an ended session: every model's usage from its result, and its dollars",
      u["tokens"] == 3463 + 545 and u["usd_micros"] == 1_250_000 and u["ended"] and u["source"] == "result", u)
check("not Claude Code's output: none", hive_cost.claude_usage(T / "absent.jsonl") is None)

# ---- Codex ------------------------------------------------------------------------------------------------------------
ch = T / "codex-home"
sid = "01a24ae6-9184-7671-89a2-2f96a5b72c39"
roll = ch / "sessions" / "2026" / "12" / "09" / f"rollout-2026-12-09T10-00-00-{sid}.jsonl"
roll.parent.mkdir(parents=True)
tc = lambda n: {"type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": {"total_tokens": n}}}}
jl(roll, [{"type": "session_meta", "payload": {"id": sid}}, tc(1000), tc(5000)])
log = T / "codex-0.log"
log.write_text(f"OpenAI Codex v0.158.0\n--------\nworkdir: /w\nsession id: {sid}\n--------\nuser\nreview it\n")
u = hive_cost.codex_usage(log, str(ch))
check("a running Codex session: its rollout's last token count", u and u["tokens"] == 5000 and not u["ended"], u)
log.write_text(log.read_text() + "VERDICT: passed\ntokens used\n12,345\n")
u = hive_cost.codex_usage(log, str(T / "no-codex-home"))
check("an ended Codex run without its rollout: the count it printed", u and u["tokens"] == 12345 and u["ended"], u)

# ---- since the actor's previous report --------------------------------------------------------------------------------
d = T / "task"
(d / ".hive-task").mkdir(parents=True)
USAGE = {}
fake_usage = lambda out, harness: USAGE.get(out)
lines = [{"actor": "worker.claude.1", "output": "w0", "harness": "claude-code", "started": 1000},
         {"actor": "reviewer.codex.1", "output": "r0", "harness": "codex", "started": 1100},
         {"actor": "worker.claude.1", "output": "w1", "harness": "claude-code", "started": 2000}]
(d / ".hive-task" / "attempts.jsonl").write_text("".join(json.dumps(x) + "\n" for x in lines))
USAGE.update(w0={"tokens": 100, "usd_micros": 50, "ended": True, "end": 1500},
             r0={"tokens": 7777, "usd_micros": None, "ended": True, "end": 1200},
             w1={"tokens": 40, "usd_micros": None, "ended": False})
cost, pend = hive_cost.pending(d, "worker.claude.1", "t1", now=2300, usage_of=fake_usage)
check("first report: this actor's attempts only, and how long they ran",
      cost == {"tokens": 140, "wall_clock_seconds": 500 + 300}, cost)
check("no dollars when part of the tokens has none", "usd_micros" not in cost)
again, _ = hive_cost.pending(d, "worker.claude.1", "t1", now=2300, usage_of=fake_usage)
check("nothing is remembered until the event is on the record", again == cost, again)
hive_cost.commit(pend)
USAGE["w1"] = {"tokens": 90, "usd_micros": None, "ended": False}
cost, pend = hive_cost.pending(d, "worker.claude.1", "t1", now=2900, usage_of=fake_usage)
check("next report: only what was spent since", cost == {"tokens": 50, "wall_clock_seconds": 600}, cost)
hive_cost.commit(pend)
cost, _ = hive_cost.pending(d, "worker.claude.1", "t1", now=2900, usage_of=fake_usage)
check("nothing new: no cost", cost is None, cost)
cost, pend = hive_cost.pending(d, "reviewer.codex.1", "t1", now=2900, usage_of=fake_usage)
check("another actor in the same folder: its own count", cost == {"tokens": 7777, "wall_clock_seconds": 100}, cost)
check("another actor's report keeps this one's state", json.loads((d / ".hive-task" / "cost-state.json").read_text())
      .get("worker.claude.1 t1", {}).get("at") == 2900)
# all from ended sessions with dollars: dollars too
d2 = T / "task2"
(d2 / ".hive-task").mkdir(parents=True)
(d2 / ".hive-task" / "attempts.jsonl").write_text(json.dumps({"actor": "a", "output": "x", "started": 10}) + "\n")
USAGE["x"] = {"tokens": 10, "usd_micros": 2500, "ended": True, "end": 70}
cost, _ = hive_cost.pending(d2, "a", "t2", now=100, usage_of=fake_usage)
check("every token with Claude Code's dollars: usd_micros", cost == {"tokens": 10, "wall_clock_seconds": 60,
                                                                    "usd_micros": 2500}, cost)
# A9: the api part from each run's own say (Claude Code's init line, Codex's login)
d3 = T / "task3"
(d3 / ".hive-task").mkdir(parents=True)
(d3 / ".hive-task" / "attempts.jsonl").write_text("".join(json.dumps({"actor": "a", "output": o, "started": 10}) + "\n"
                                                         for o in ("s1", "k1")))
USAGE.update(s1={"tokens": 100, "usd_micros": 40, "ended": True, "end": 50, "api": False},
             k1={"tokens": 30, "usd_micros": 9, "ended": True, "end": 70, "api": True})
cost, _ = hive_cost.pending(d3, "a", "t3", now=100, usage_of=fake_usage)
check("A9: api tokens and dollars of the runs on an API key", cost.get("api") == {"tokens": 30, "usd_micros": 9}, cost)
USAGE["s1"] = {"tokens": 100, "usd_micros": 40, "ended": True, "end": 50, "api": None}
cost, _ = hive_cost.pending(d3, "a", "t3", now=100, usage_of=fake_usage)
check("A9: a run that can't say: no api part", "api" not in cost, cost)
s3 = T / "worker-3.jsonl"
jl(s3, [{**init, "apiKeySource": "none"}, asst("m1", 2, 8, 100, 1000)])
check("A9: Claude Code's stream says it ran on no API key", hive_cost.claude_usage(s3, str(cfg))["api"] is False)
cost, _ = hive_cost.pending(T / "no-such-folder", "a", "t2")
check("a folder with no attempts: nothing, no error", cost is None)

# ---- the task folder's `hive` -------------------------------------------------------------------------------------
w = T / "wrap"
(w / ".hive-task" / "bin").mkdir(parents=True)
for f in ("hive", "hive_cost.py"):
    (w / ".hive-task" / "bin" / f).write_bytes((ROOT / "task-tools" / f).read_bytes())
os.chmod(w / ".hive-task" / "bin" / "hive", 0o755)
argv_log = T / "argv.jsonl"
real = T / "real-hive"
real.write_text(f"""#!/usr/bin/env python3
import json, os, sys
open({str(argv_log)!r}, "a").write(json.dumps(sys.argv[1:]) + "\\n")
mode = os.environ.get("FAKE_MODE", "")
data = sys.argv[sys.argv.index("--data") + 1] if "--data" in sys.argv else "{{}}"
if mode == "refuse-ext" and "cost" in data:
    print(json.dumps({{"status": "refused", "code": "SCHEMA_INVALID", "reason": "data.ext is not allowed on task.reported"}}))
    sys.exit(1)
if mode == "stale":
    print(json.dumps({{"status": "refused", "code": "STALE_REVISION", "reason": "stale"}}))
    sys.exit(1)
print(json.dumps({{"type": sys.argv[2] if len(sys.argv) > 2 else "", "position": 7}}))
""")
os.chmod(real, 0o755)
wstream = w / "worker-0.jsonl"
jl(wstream, [init, asst("m1", 1, 9, 0, 90)])
(w / ".hive-task" / "attempts.jsonl").write_text(json.dumps({"actor": "worker.claude.1", "output": str(wstream),
                                                              "harness": "claude-code", "started": 1}) + "\n")
ENV = {**os.environ, "HIVE_REAL_BIN": str(real), "HIVE_ACTOR": "worker.claude.1", "HIVE_TASK_DIR": str(w),
       "CLAUDE_CONFIG_DIR": str(T / "none")}


def wrap(*args, **env):
    argv_log.unlink(missing_ok=True)
    r = subprocess.run([str(w / ".hive-task" / "bin" / "hive"), *args], capture_output=True, text=True,
                       env={**ENV, **env})
    calls = [json.loads(x) for x in argv_log.read_text().splitlines()] if argv_log.exists() else []
    return r, calls


def data_of(call):
    return json.loads(call[call.index("--data") + 1])


r, calls = wrap("task", "t1")
check("other commands pass through untouched", r.returncode == 0 and calls == [["task", "t1"]], calls)
r, calls = wrap("emit", "task.reported", "--task", "t1", "--data", '{"kind":"progress"}', "--ref", "report=p.pin")
dd = data_of(calls[0])
check("a report gets the attempt's cost in ext.cost, the rest as given",
      r.returncode == 0 and dd["kind"] == "progress" and dd["ext"]["cost"]["tokens"] == 100
      and dd["ext"]["cost"]["wall_clock_seconds"] > 0 and calls[0][-2:] == ["--ref", "report=p.pin"], (r, calls))
check("its output is the record's", json.loads(r.stdout)["position"] == 7, r.stdout)
r, calls = wrap("emit", "task.result_posted", "--task", "t1", "--ref", "result=r.pin")
dd = data_of(calls[0]) if "--data" in calls[0] else {}
check("the next one only what came since (here: nothing new but time)",
      dd.get("ext", {}).get("cost", {}).get("tokens", 0) == 0, calls)
jl(wstream, [init, asst("m1", 1, 9, 0, 90), asst("m2", 1, 9, 0, 190)])
r, calls = wrap("emit", "task.reported", "--task", "t1", "--data", '{"kind":"checkpoint"}', FAKE_MODE="stale")
check("a refused post isn't remembered", r.returncode == 1 and data_of(calls[0])["ext"]["cost"]["tokens"] == 200,
      calls)
r, calls = wrap("emit", "task.reported", "--task", "t1", "--data", '{"kind":"checkpoint"}', FAKE_MODE="refuse-ext")
check("a record that refuses ext.cost gets the event without it", r.returncode == 0 and len(calls) == 2
      and "ext" not in data_of(calls[1]), calls)
r, calls = wrap("emit", "task.reported", "--task", "t1", "--data", '{"kind":"progress","ext":{"cost":{"tokens":1}}}')
check("a cost the caller gave is kept", data_of(calls[0])["ext"]["cost"] == {"tokens": 1}, calls)
r, calls = wrap("emit", "task.accepted", "--task", "t1")
check("other events: no cost", calls == [["emit", "task.accepted", "--task", "t1"]], calls)
(w / ".hive-task" / "attempts.jsonl").write_text("{broken\n")
r, calls = wrap("emit", "task.reported", "--task", "t1", "--data", '{"kind":"progress"}')
check("cost that can't be read: posted without it", r.returncode == 0 and data_of(calls[0]) == {"kind": "progress"},
      calls)

# ---- the reviewer runner's measure of one command -------------------------------------------------------------------
cf = T / "review-cost"
cf.write_text('{"tokens": 4000, "usd_micros": 900}\n')
check("from the cost file", hive_cost.run_cost("x", "", 61.5, str(cf)) == {"tokens": 4000, "usd_micros": 900,
                                                                          "wall_clock_seconds": 61})
out = '[[model: claude-fable-5-1]]\n[[cost: {"tokens": 12, "usd_micros": 3}]]\nreview text\nVERDICT: passed\n'
check("from a [[cost: ...]] line", hive_cost.run_cost(out, "", 5, str(T / "none")) == {"tokens": 12, "usd_micros": 3,
                                                                                      "wall_clock_seconds": 5})
check("the line is taken off the report", "[[cost" not in hive_cost.strip_cost_line(out)
      and hive_cost.strip_cost_line(out).startswith("[[model:"))
os.environ["CODEX_HOME"] = str(T / "codex-none")        # no login to read: no api part
check("from Codex's own count", hive_cost.run_cost("review\nVERDICT: failed", "tokens used\n1,234\n", 9) ==
      {"tokens": 1234, "wall_clock_seconds": 9})
(T / "codex-sub").mkdir()
(T / "codex-sub" / "auth.json").write_text(json.dumps({"auth_mode": "chatgpt", "OPENAI_API_KEY": None, "tokens": {"a": 1}}))
os.environ["CODEX_HOME"] = str(T / "codex-sub")
check("A9: Codex on a ChatGPT login: api tokens 0", hive_cost.run_cost("x", "tokens used\n1,234\n", 9)
      == {"tokens": 1234, "wall_clock_seconds": 9, "api": {"tokens": 0}})
(T / "codex-key").mkdir()
(T / "codex-key" / "auth.json").write_text(json.dumps({"auth_mode": "apikey", "OPENAI_API_KEY": "sk-x"}))
os.environ["CODEX_HOME"] = str(T / "codex-key")
check("A9: Codex on an API key: all of it", hive_cost.run_cost("x", "tokens used\n1,234\n", 9)
      == {"tokens": 1234, "wall_clock_seconds": 9, "api": {"tokens": 1234}})
del os.environ["CODEX_HOME"]
cf.write_text('{"tokens": 4000, "usd_micros": 900, "api": {"tokens": 4000, "usd_micros": 900}}\n')
check("A9: the cost file's api part is kept", hive_cost.run_cost("x", "", 1, str(cf)).get("api")
      == {"tokens": 4000, "usd_micros": 900})
check("A9: added: api when both runs know it", hive_cost.add({"tokens": 5, "api": {"tokens": 5, "usd_micros": 7}},
                                                            {"tokens": 3, "api": {"tokens": 0}}).get("api")
      == {"tokens": 5, "usd_micros": 7})
check("A9: added: no api when one run doesn't know", "api" not in hive_cost.add({"tokens": 5, "api": {"tokens": 5}},
                                                                               {"tokens": 3}))
check("A9: Claude Code's init line: an API key or not",
      hive_cost.api_source([{"type": "system", "subtype": "init", "apiKeySource": "ANTHROPIC_API_KEY"}]) is True
      and hive_cost.api_source([{"type": "system", "subtype": "init", "apiKeySource": "none"}]) is False
      and hive_cost.api_source([{"type": "system", "subtype": "init"}]) is None)
check("nothing known but the time", hive_cost.run_cost("review", "", 3) == {"wall_clock_seconds": 3})
check("added: usd only when both have it", hive_cost.add({"tokens": 1, "wall_clock_seconds": 2, "usd_micros": 5},
                                                         {"tokens": 3, "wall_clock_seconds": 4})
      == {"tokens": 4, "wall_clock_seconds": 6})
spec = importlib.util.spec_from_file_location("reviewer_runner", ROOT / "adapters" / "reviewer" / "reviewer_runner.py")
rr = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rr)
rd = T / "runner"
rd.mkdir()
rr.unreported(rd, "t1", {"tokens": 10, "wall_clock_seconds": 60})
p = rr.unreported(rd, "t1", {"tokens": 5, "wall_clock_seconds": 30})
check("runs that recorded nothing add up for the task's next review", p == {"tokens": 15, "wall_clock_seconds": 90}, p)
rr.unreported(rd, "t1", clear=True)
check("and are forgotten once on the record", rr.unreported(rd, "t1") is None)

# ---- claude-result.py --cost-file -------------------------------------------------------------------------------------
cf2 = T / "cost2.json"
r = subprocess.run([sys.executable, str(ROOT / "claude-result.py"), str(ended), "--cost-file", str(cf2)],
                   capture_output=True, text=True)
check("claude-result.py writes the call's cost", r.returncode == 0
      and json.loads(cf2.read_text()) == {"tokens": 4008, "usd_micros": 1_250_000}, (r.stderr, cf2.read_text()))

# ---- the hive channel's emit ------------------------------------------------------------------------------------------
spec = importlib.util.spec_from_file_location("hive_channel", ROOT / "adapters" / "iter" / "channels" / "hive.py")
ch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ch)
ch.configure(str(T / "agent"))
ch._dirs()
h = ch.Hive.__new__(ch.Hive)
h.c, h._model_flag = {}, True
seen_args, mode = [], {"refuse": False}


def fake_run(*cmd, cwd=None, check=True):
    seen_args.append(list(cmd))
    if mode["refuse"] and any('"cost"' in a for a in cmd):
        raise ch.Failed('hive emit task: {"status": "refused", "code": "SCHEMA_INVALID", "reason": "data.ext: ..."}')
    return json.dumps({"position": 3})


h.run = fake_run
h.emit("review.recorded", "t1", {"verdict": "passed", "result_event": "e"}, [("review", "r.pin")],
       cost={"tokens": 9, "wall_clock_seconds": 4, "junk": 1, "usd_micros": -1})
dd = json.loads(seen_args[-1][seen_args[-1].index("--data") + 1])
check("the channel puts a caller's cost in ext.cost, only its record fields",
      dd == {"verdict": "passed", "result_event": "e", "ext": {"cost": {"tokens": 9, "wall_clock_seconds": 4}}}, dd)
mode["refuse"] = True
seen_args.clear()
e = h.emit("task.result_posted", "t1", None, [("result", "r.pin")], cost={"tokens": 9})
check("refused with cost: posted without it", e == {"position": 3} and len(seen_args) == 2
      and "--data" not in seen_args[1], seen_args)

print("PASSED: cost from Claude Code and Codex logs, since the previous report, attached without failing a post")
