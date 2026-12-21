import json
import os
import shlex
import subprocess
from pathlib import Path

DESCRIPTION = ("Read the hive record as MeTTa atoms (One Hive R3; read-only, a copy refreshed every minute, no key). "
               "what: board (open goals and tasks, as `hive board`), list (the named queries), ask (a named "
               "query: args = its name and arguments, e.g. 'task-history t-2026-12-01-x'), query (args = a MeTTa "
               "expression over the atoms, e.g. '(match &self (task.status $t in_review) $t)'). Answers start with the record position the copy is at; "
               "write nothing based on it without checking the record (it can be a minute old).")

WHATS = ("board", "list", "ask", "query")
LIMIT = 4.0          # Iter gives a tool 5 s (DYNAMIC_TIMEOUT)
MAX_OUT = 12000


def _config():
    root = Path(__file__).resolve().parent.parent
    f = root / ".hive" / "atoms.json"
    if not f.is_file():
        return None
    return json.loads(f.read_text())


def _head(tree: Path) -> str:
    try:
        m = json.loads((tree / "manifest.json").read_text())
    except (OSError, ValueError):
        return "the atom tree isn't there yet (no manifest.json)"
    return f"atoms at position {m.get('head')} of {m.get('hive', 'the record')}, text level {m.get('text_level', '?')}"


def run(what, args=""):
    what = (what or "").strip().lower()
    if what not in WHATS:
        return f"FAILED: what must be one of {', '.join(WHATS)}"
    c = _config()
    if not c:
        return "FAILED: the atoms aren't installed for this agent (no .hive/atoms.json)"
    tree, home = Path(c["tree"]), Path(c["home"])
    if what == "board":
        cmd = ["board", "--tree", str(tree)]
    elif what == "list":
        cmd = ["ask", "--list", "--tree", str(tree)]
    elif what == "ask":
        try:
            a = shlex.split(args or "")
        except ValueError as e:
            return f"FAILED: args: {e}"
        if not a:
            return "FAILED: ask needs a query name (what=list shows them)"
        cmd = ["ask", "--tree", str(tree), *a]
    else:
        if not (args or "").strip():
            return "FAILED: query needs a MeTTa expression"
        cmd = ["query", "--tree", str(tree), args.strip()]
    env = {k: v for k, v in os.environ.items() if not k.startswith(("HIVE_KEY", "HIVE_URL"))}
    env.update(PYTHONPATH=str(home / "src"), PYTHONDONTWRITEBYTECODE="1", HIVE_ATOMS_NATIVE="1",
               HIVE_ATOMS_CETTA=str(home / "bin" / "cetta"))
    py = c.get("python", "python3")
    try:
        p = subprocess.run([py, "-c", "import sys; from hiveatoms.cli import main; sys.exit(main())", *cmd],
                           capture_output=True, text=True, timeout=LIMIT, env=env, cwd=str(home))
    except subprocess.TimeoutExpired:
        return (f"{_head(tree)}\nFAILED: no answer within {LIMIT:g} s; narrow the query "
                "(a task or goal, fewer layers) or use a named one")
    out = (p.stdout or "").strip() or "(no rows)"
    if p.returncode != 0:
        out = f"FAILED ({p.returncode}): {(p.stderr or p.stdout or '').strip()[-2000:]}"
    if len(out) > MAX_OUT:
        out = out[:MAX_OUT] + f"\n[... cut at {MAX_OUT} characters; narrow the query]"
    return f"{_head(tree)}\n{out}"
