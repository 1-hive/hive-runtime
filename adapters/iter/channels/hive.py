"""hive channel: a long-lived Iter agent's work, from a hive record (hive-runtime, adapters/iter).

The agent keeps running and keeps its memory; its tasks come from the record, never from chat.
Install: copy this file to the agent's channels/ and tools/hive_task.py to its tools/, then write
.hive/config.json in the agent's folder (README.md beside this file).

- receive(): what the record says this agent should now do, as plain text: a task assigned to it
  (with its order), an answer to its question, a review of its result, a result for it to review,
  and the outcome of each action it asked for.
- send(content): a short progress note on the agent's one open task (a task.reported progress).
- Actions (hive_task tool) and notes are queued as files; a small daemon does the slow parts (record
  reads, git commits and pushes, pins, signed events), so receive() and the tool return within Iter's
  5-second limit. The daemon is started by the channel on first use, or, in *sidecar* mode, runs
  elsewhere (e.g. on the host, outside the agent's container, as the agent's uid: sidecar.py), with
  the agent's record key where the agent itself can't read it. In sidecar mode the agent's
  .hive/config.json holds only {"daemon": "sidecar"}, and the sidecar gets the real config.
"""
import datetime
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

MAX_TEXT = 6000                                      # of an order, answer or review, per message


def configure(root, conf=None):
    """Where the agent's folder and the config are. The channel uses the defaults (this file's agent);
    a sidecar names them."""
    global ROOT, CONF, RUN, INBOX, OUTBOX, PID, SEEN, TASKS, LOG
    ROOT = Path(root).resolve()                      # the agent's Iter folder
    CONF = Path(conf) if conf else ROOT / ".hive" / "config.json"
    RUN = ROOT / ".runtime" / "hive"
    INBOX, OUTBOX, PID = RUN / "inbox", RUN / "outbox", RUN / "pid"
    SEEN, TASKS, LOG = RUN / "seen.json", RUN / "tasks", RUN / "log.txt"


configure(Path(__file__).resolve().parent.parent)


def _dirs():
    for d in (INBOX, OUTBOX, TASKS):
        d.mkdir(parents=True, exist_ok=True)


def _put(folder, payload):
    """Write one queue file atomically: readers never see half a file."""
    _dirs()
    name = f"{time.time_ns()}-{os.getpid()}"
    tmp = folder / f".{name}.tmp"
    tmp.write_text(payload if isinstance(payload, str) else json.dumps(payload))
    tmp.replace(folder / name)


def ensure_daemon():
    if not CONF.is_file():
        return False
    _dirs()
    try:
        if json.loads(CONF.read_text()).get("daemon") == "sidecar":
            return True                              # runs elsewhere; never spawned from here
    except ValueError:
        return False
    try:
        os.kill(int(PID.read_text()), 0)
        return True
    except Exception:
        pass
    p = subprocess.Popen([sys.executable, __file__, "--daemon"], cwd=str(ROOT), stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True)
    PID.write_text(str(p.pid))
    return True


def receive_now():
    """The queued messages, without starting anything (hive-task inbox)."""
    out = []
    for path in sorted(INBOX.glob("[0-9]*")):
        try:
            out.append(path.read_text())
            path.unlink()
        except FileNotFoundError:
            pass
    return "\n\n".join(out)


def receive():
    if not ensure_daemon():
        return ""
    out = []
    for path in sorted(INBOX.glob("[0-9]*")):
        try:
            out.append(path.read_text())
            path.unlink()
        except FileNotFoundError:
            pass
    return "\n\n".join(out)


def send(content):
    if not ensure_daemon():
        raise RuntimeError(f"hive channel not configured: no {CONF}")
    req = {"action": "progress", "task": "", "text": str(content), "via": "send"}
    model = os.environ.get("ITER_SERVED_MODEL", "").strip()   # the model that wrote this send (Iter, note_served)
    if model:
        req["model"] = model[:100]
    _put(OUTBOX, req)


# ---------------------------------------------------------------- daemon ------------------------

class Failed(Exception):
    pass


def _save(path, data, indent=None):
    """Write a state file whole or not at all (a temporary file, then a rename). A plain write on a full disk left
    seen.json empty, and every poll after failed on it until someone moved it aside (vm2, 2026-11-13 and 11-24)."""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(data, indent=indent))
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def _load(path, default):
    """A state file's JSON; `default` when it's missing, or not whole (one written before writes were whole)."""
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return default
    except ValueError:
        log(f"{path.name} unreadable (cut short?): starting it over")
        return default


def log(msg):
    with LOG.open("a") as f:
        f.write(f"{datetime.datetime.now().isoformat(timespec='seconds')} {msg}\n")


DELIVER = None   # a command (list) run per message with {text} filled in, instead of the inbox file
# How the agent sees the sidecar's paths, longest first (config "agent_paths": {"<sidecar's>": "<agent's>"}): a sidecar
# outside the agent's container names its own paths (on vm2 /opt/proto-hive-runtime/..., which the container mounts
# at /hive/...), and the agent can't find them (11-09: ProtoMegaBot2 looked for the accept message's clone path).
AGENT_PATHS = []
MAX_ATTACHMENTS = 50


def as_agent(text):
    """Text for the agent, with the sidecar's paths as the agent sees them."""
    for mine, theirs in AGENT_PATHS:
        text = text.replace(mine, theirs)
    return text


def tell(text):
    text = as_agent(text)
    if DELIVER:
        cmd = [text if a == "{text}" else a for a in DELIVER]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
        log(f"delivered ({r.returncode}): {text[:60]!r}")
        if r.returncode:
            _put(INBOX, text)                        # keep it for the next inbox read
        return
    _put(INBOX, text)


class Hive:
    """The record and the agent's clones, as config.json describes them."""

    def __init__(self, conf):
        self.c = conf
        self.actor = conf["actor"]
        self.ws = conf["workspace"]          # {"repository": ..., "clone": ..., "branch": ...}
        # code repository name -> the agent's clone: config's "repos", then those found earlier (find_clone)
        found = _load(RUN / "repos.json", {})
        self.repos = {**found, **conf.get("repos", {})}
        self._reg_file, self._reg_stamp, self._reg = Path(conf["registry"]), None, None
        for name in [self.ws["repository"], *self.repos]:
            if name not in self.reg["repositories"]:
                raise Failed(f"{name} isn't in the registry {conf['registry']}")
        self.write_registry()
        self.env = {**os.environ, "HIVE_URL": conf["hive_url"], "HIVE_ID": conf["hive_id"],
                    "HIVE_KEY_FILE": conf["key_file"], "HIVE_VIA": f"iter:{self.actor}",
                    "HIVEPIN_REPOSITORY_REGISTRY_PATH": str(RUN / "registry.json"),
                    "GIT_OPTIONAL_LOCKS": "0"}   # only read the agent's clones: never refresh their index

    @property
    def reg(self):
        """The hive's registry, read again whenever its file changes: a repository the operators add (new-repo.py)
        reaches a running sidecar or reviewer without a restart. A file caught mid-write keeps the last good one."""
        st = self._reg_file.stat()
        stamp = (st.st_mtime_ns, st.st_size)
        if stamp != self._reg_stamp:
            try:
                reg = json.loads(self._reg_file.read_text())
                reg["repositories"]
            except (ValueError, KeyError, TypeError):
                if self._reg is None:
                    raise
                return self._reg
            again = self._reg is not None
            self._reg, self._reg_stamp = reg, stamp
            if again:
                self.write_registry()
                log(f"registry reloaded: {len(reg['repositories'])} repositories")
        return self._reg

    def write_registry(self):
        """Pins resolve commits in the registry's local_path: point it at this agent's own clones, as
        hive-runtime's launcher does for a task folder."""
        reg = json.loads(json.dumps(self.reg))
        for name, clone in [(self.ws["repository"], self.ws["clone"]), *self.repos.items()]:
            if name in reg["repositories"]:
                reg["repositories"][name]["local_path"] = clone
        _save(RUN / "registry.json", reg, indent=1)

    def clone(self, repo):
        """The agent's clone of a registered repository: from config's "repos", or else the git folder under
        config's "repo_search" folders (default: the agent's folder) whose remote is one of the repository's
        fetch URLs in the registry. A found clone is remembered (.runtime/hive/repos.json)."""
        if repo in self.repos:
            return self.repos[repo]
        hits = self.search(repo)
        if not hits:
            raise Failed(f"no clone of {repo} found (looked under {', '.join(self.c.get('repo_search') or [str(ROOT)])}): "
                         f"clone {self.reg['repositories'][repo]['fetch_urls'][0]} there, or name it under \"repos\" "
                         f"in the sidecar's config")
        self.repos[repo] = hits[0]
        found = _load(RUN / "repos.json", {})
        _save(RUN / "repos.json", {**found, repo: hits[0]}, indent=1)
        self.write_registry()
        return hits[0]

    def search(self, repo):
        """Every git folder under config's "repo_search" folders (default: the agent's folder) whose remote is one
        of the repository's fetch URLs in the registry: a folder named like it first, then the shallowest."""
        spec = self.reg["repositories"].get(repo)
        if not spec:
            raise Failed(f"{repo} isn't in the hive's registry")
        want = {_norm_url(u) for u in spec.get("fetch_urls", [])}
        hits = []
        for top in self.c.get("repo_search") or [str(ROOT)]:
            for d, sub, files in os.walk(top):
                if d[len(top):].count(os.sep) >= 4:
                    sub[:] = []
                    continue
                sub[:] = [x for x in sub if x not in SKIP_DIRS]
                if ".git" in sub or ".git" in files:
                    urls = self.run("git", "-C", d, "remote", "-v", check=False).split()
                    if want & {_norm_url(u) for u in urls[1::3]}:
                        hits.append(d)
                    sub[:] = [x for x in sub if x != ".git"]
        return sorted(hits, key=lambda d: (Path(d).name.lower() != repo, len(d)))

    def work(self, repo, tid):
        """The agent's work on a task in a repository, as (clone, commit): the tip of the task's branch
        (hive/<task>) in its clone, or else in any other clone of the repository the search finds (an agent may
        keep several and commit in another one than the hive found first); else its clone's HEAD."""
        clone = self.clone(repo)
        ref = f"refs/heads/hive/{tid}^{{commit}}"
        for c in [clone] + [d for d in self.search(repo) if d != clone]:
            tip = self.git(c, "rev-parse", "-q", "--verify", ref, check=False).strip()
            if tip:
                return c, tip
        return clone, self.git(clone, "rev-parse", "HEAD").strip()

    def run(self, *cmd, cwd=None, check=True):
        r = subprocess.run(cmd, cwd=cwd, env=self.env, capture_output=True, text=True, timeout=300)
        if check and r.returncode != 0:
            raise Failed(f"{' '.join(cmd[:3])}: {(r.stderr or r.stdout).strip()[-400:]}")
        return r.stdout

    def hive(self, *args):
        return self.run(self.c.get("hive_bin", "hive"), *args)

    def git(self, clone, *args, check=True):
        return self.run("git", "-C", clone, *args, check=check)

    def state(self):
        return json.loads(self.hive("state"))

    def last_event(self, task, *types):
        """The id of the task's latest event of these types, as the cause of what follows (A5)."""
        try:
            evs = json.loads(self.hive("task", task)).get("events") or []
        except (Failed, ValueError):
            return None
        return next((e["event_id"] for e in reversed(evs) if e["type"] in types), None)

    def emit(self, etype, task, data=None, refs=(), cause=None, model=None, cost=None):
        """cost: the record's ext.cost (Part II: tokens, wall_clock_seconds, usd_micros, since this actor's previous
        cost report on the task). A record that refuses it gets the event without it: cost never fails a post."""
        args = ["emit", etype, "--task", task]
        if cause:
            args += ["--cause-event", cause]
        if model and self.takes_model_flag():
            args += ["--model", model]   # record A7: the model that wrote it (hive-record 1.5.1's hive emit)
        tail = []
        for rel, pin in refs:
            tail += ["--ref", f"{rel}={pin}"]
        cost = clean_cost(cost)
        tries = ([cost, {k: v for k, v in cost.items() if k != "api"}] if "api" in cost else [cost]) if cost else []
        out = None
        for c in tries:     # a profile before record A9 refuses the api part: the cost without it
            with_cost = {**(data or {}), "ext": {**((data or {}).get("ext") or {}), "cost": c}}
            try:
                out = self.hive(*args, "--data", json.dumps(with_cost), *tail)
                break
            except Failed as e:
                if "SCHEMA_INVALID" not in str(e) or "ext" not in str(e):
                    raise
                log(f"the record refused ext.cost{'.api' if 'api' in c else ''} on {etype} {task}: {str(e)[-200:]}; "
                    f"posting without it")
        if out is not None:
            try:
                return json.loads(out)
            except ValueError:
                raise Failed(out.strip()[-400:])
        if data is not None:
            args += ["--data", json.dumps(data)]
        out = self.hive(*args, *tail)
        try:
            return json.loads(out)
        except ValueError:
            raise Failed(out.strip()[-400:])

    def takes_model_flag(self):
        """Whether this hive CLI has `emit --model` (hive-record 1.5.1); an older one would refuse the flag."""
        if not hasattr(self, "_model_flag"):
            try:
                self._model_flag = "--model" in self.run(self.c.get("hive_bin", "hive"), "emit", "--help", check=False)
            except Exception:
                self._model_flag = False
        return self._model_flag

    def pin(self, repository, commit, path=None, name="pin"):
        f = RUN / "pins" / f"{name}-{time.time_ns()}.json"
        f.parent.mkdir(parents=True, exist_ok=True)
        args = [self.c.get("hive_pin_bin", "hive-pin"), "mint", repository] + ([path] if path else [])
        self.run(*args, "--commit", commit, "--output", str(f))
        return str(f)

    def read_pin(self, pin):
        """A pin's text from the agent's workspace clone, or a pointer to it."""
        if not pin:
            return ""
        repo, sha, path = pin.get("repository"), pin.get("commit_oid", "").split(":")[-1], pin.get("path")
        where = f"{repo}@{sha[:12]}" + (f":{path}" if path else "")
        if repo != self.ws["repository"] or not path:
            return f"({where})"
        text = self.pin_text(pin)
        if not text:
            return f"({where}: not readable in {self.ws['clone']})"
        return f"({where})\n{text[:MAX_TEXT]}" + ("\n[... truncated]" if len(text) > MAX_TEXT else "")

    def pin_text(self, pin):
        """A workspace pin's whole text; "" when it isn't a workspace file or can't be read."""
        if not pin or pin.get("repository") != self.ws["repository"] or not pin.get("path"):
            return ""
        clone = self.ws["clone"]
        self.git(clone, "fetch", "-q", "origin", check=False)
        return self.git(clone, "show", f"{pin.get('commit_oid', '').split(':')[-1]}:{pin['path']}", check=False)

    def attachments(self, tid, pin):
        """The files in the folder beside an order (orders/<name>.md: orders/<name>/), at the order's commit, copied
        into the agent's folder (.runtime/hive/attachments/<task>/), where it can read them; their paths. An order's
        text reaches the agent in its message, but files beside it did not (11-09: ProtoMegaBot2 blocked on the review
        attached to its M0 review-fixes order, and the chief of staff pasted a digest of it)."""
        if not pin or pin.get("repository") != self.ws["repository"] or not str(pin.get("path", "")).endswith(".md"):
            return []
        sha, folder, clone = pin.get("commit_oid", "").split(":")[-1], pin["path"][:-3], self.ws["clone"]
        names = [n for n in self.git(clone, "ls-tree", "-r", "--name-only", sha, "--", folder + "/",
                                     check=False).splitlines() if n.startswith(folder + "/")]
        out, dest = [], RUN / "attachments" / tid
        for n in names[:MAX_ATTACHMENTS]:
            r = subprocess.run(["git", "-C", str(clone), "show", f"{sha}:{n}"], env=self.env, capture_output=True,
                               timeout=300)
            if r.returncode:
                continue
            f = dest / n[len(folder) + 1:]
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_bytes(r.stdout)
            out.append(f)
        return out

    def order_text(self, tid, pin):
        """An order for the agent's message: its text, then the files attached to it, if any."""
        text = self.read_pin(pin)
        try:
            files = self.attachments(tid, pin)
        except (Failed, OSError, subprocess.TimeoutExpired) as e:
            return text + f"\n\n(Files attached beside the order couldn't be copied for you: {e})"
        if not files:
            return text
        return (text + "\n\nAttached to the order, copied for you to read (in full, as the order says): "
                + "".join(f"\n- {f}" for f in files))

    def order(self, pid, text):
        """Commit a proposed task's order to the workspace (proposals/), push it, and return its pin."""
        rel = Path("proposals") / f"{datetime.date.today().isoformat()}-{pid}.md"
        return self.commit_file(rel, text, f"{pid}: proposed", "order")

    def ws_sync(self, clone, branch):
        """Put the workspace clone exactly at the remote's branch. A local commit the remote lacks can only be an
        earlier write whose push failed (it was never pinned, and its writer retries), so it is dropped: kept, it
        would stop every later write (a merge that can't fast-forward)."""
        self.git(clone, "fetch", "-q", "origin")
        self.git(clone, "checkout", "-q", "-B", branch, f"origin/{branch}")
        self.git(clone, "reset", "-q", "--hard", f"origin/{branch}")

    def ws_push(self, clone, branch, tries=4):
        """Push the new commit; if someone else pushed first (the workspace has many writers), rebase onto theirs and
        try again. Each write adds its own file, so the rebase doesn't conflict."""
        for i in range(tries):
            try:
                return self.git(clone, "push", "-q", "origin", f"HEAD:{branch}")
            except Failed:
                if i == tries - 1:
                    raise
                time.sleep(1 + i)
                self.git(clone, "fetch", "-q", "origin")
                self.git(clone, "rebase", "-q", f"origin/{branch}")

    def commit_file(self, rel, content, msg, name):
        clone, branch = self.ws["clone"], self.ws.get("branch", "main")
        self.ws_sync(clone, branch)
        (Path(clone) / rel).parent.mkdir(parents=True, exist_ok=True)
        (Path(clone) / rel).write_text(content)
        self.git(clone, "add", str(rel))
        self.git(clone, "-c", f"user.name={self.actor}", "-c", f"user.email={self.actor}@{self.c['hive_id']}.invalid",
                 "commit", "-q", "-m", msg)
        self.ws_push(clone, branch)
        return self.pin(self.ws["repository"], self.git(clone, "rev-parse", "HEAD").strip(), str(rel), name)

    def report(self, task, kind, text):
        """Commit a report to the workspace, push it, and return its pin."""
        clone, branch = self.ws["clone"], self.ws.get("branch", "main")
        self.ws_sync(clone, branch)
        project = task.get("project") or "tasks"
        day = datetime.date.today().isoformat()
        rel_dir = Path("projects") / project / "reports"
        n = 1
        while (Path(clone) / rel_dir / f"{day}-{task['id']}-{kind}-{n}.md").exists():
            n += 1
        rel = rel_dir / f"{day}-{task['id']}-{kind}-{n}.md"
        (Path(clone) / rel).parent.mkdir(parents=True, exist_ok=True)
        (Path(clone) / rel).write_text(f"# {task['id']}: {kind} {n}\n\n{self.actor}, {day}\n\n{text.strip()}\n")
        self.git(clone, "add", str(rel))
        self.git(clone, "-c", f"user.name={self.actor}", "-c", f"user.email={self.actor}@{self.c['hive_id']}.invalid",
                 "commit", "-q", "-m", f"{task['id']}: {kind} {n}")
        self.ws_push(clone, branch)
        return self.pin(self.ws["repository"], self.git(clone, "rev-parse", "HEAD").strip(), str(rel), kind)


def default_tip(h, clone):
    """Where work in this repository starts from: the remote's default branch, not wherever the clone happens to
    be (a clone left on an earlier task's branch would make that branch the base, which the new work, started
    from main, doesn't contain: CODE_BASE_INVALID)."""
    for ref in ("refs/remotes/origin/HEAD", "refs/remotes/origin/main", "refs/remotes/origin/master"):
        tip = h.git(clone, "rev-parse", "--verify", "-q", ref + "^{commit}", check=False).strip()
        if tip:
            return tip
    return h.git(clone, "rev-parse", "HEAD").strip()


def addresses(h, clone, r=None):
    """Where to ask what a repository's branches are: the clone's remotes, then the registry's fetch URLs for it
    (public https: the sidecar runs as its own user, often without the agent's ssh key or its host keys)."""
    out = h.git(clone, "remote", check=False).split()
    if r:
        out += (h.reg["repositories"].get(r) or {}).get("fetch_urls", [])
    return out


def start_tip(h, clone, r, t):
    """Where work in repository r starts: the branch the operators set for this agent (config "base_branches",
    e.g. a bot whose own code lives on a branch that isn't the default), else the default branch. Never one
    the agent picks: a base of its choosing could hide part of its change from the review."""
    branch = (h.c.get("base_branches") or {}).get(r)
    if not branch:
        return default_tip(h, clone)
    for remote in addresses(h, clone, r):
        out = h.run("git", "-C", clone, "ls-remote", "--heads", remote, f"refs/heads/{branch}", check=False)
        tip = (out.split() or [""])[0]
        if tip and subprocess.run(["git", "-C", clone, "cat-file", "-e", tip + "^{commit}"], env=h.env,
                                  capture_output=True).returncode == 0:
            return tip
        if tip:
            raise Failed(f"{r}'s base branch {branch} is at {tip[:12]}, which your clone {clone} doesn't have: fetch it")
    raise Failed(f"{r}'s base branch {branch} isn't on any of {', '.join(addresses(h, clone, r))}")


def base_for(h, clone, head, recorded, start):
    """The base to pin with a result: the one recorded at accept if the work descends from it; otherwise where
    the work left its start branch (start_tip; a task accepted while the clone was elsewhere, or before it existed)."""
    if recorded and subprocess.run(["git", "-C", clone, "merge-base", "--is-ancestor", recorded, head], env=h.env,
                                   capture_output=True).returncode == 0:
        return recorded
    fork = h.git(clone, "merge-base", head, start, check=False).strip()
    if not fork:
        raise Failed(f"your work in {clone} shares no history with the branch it should start from ({start[:12]}): start it there")
    log(f"base {(recorded or '?')[:12]} isn't an ancestor of {head[:12]}; using {fork[:12]}, where the work left its start branch")
    return fork


def pushed(h, clone, head, r=None):
    """Whether a commit is on a remote branch, without writing to the clone (a sidecar may run as another
    user than the agent): a branch tip on any remote is the commit, or contains it."""
    for remote in addresses(h, clone, r):
        out = h.run("git", "-C", clone, "ls-remote", "--heads", remote, check=False)
        for tip in {line.split()[0] for line in out.splitlines() if line.strip()}:
            if tip == head:
                return True
            if subprocess.run(["git", "-C", clone, "merge-base", "--is-ancestor", head, tip], env=h.env,
                              capture_output=True).returncode == 0:
                return True
    return bool(h.git(clone, "branch", "-r", "--contains", head, check=False).strip())


def hive_copy(h, r):
    """Repository r's hive copy, when the hive stages it: the registry's first fetch URL, if that is a path on the
    record's host (file://; on another machine git's url.insteadOf turns it into the hive's ssh route). Results
    go there for review; the publisher sends a reviewed commit on to the repository's own home."""
    urls = (h.reg["repositories"].get(r) or {}).get("fetch_urls") or []
    return urls[0] if len(urls) > 1 and urls[0].startswith("file://") else None


def stage(h, clone, head, r, tid):
    """Push the agent's commit to the hive copy as refs/heads/hive/<task> (or hive/<task>-r2, -r3... when a later
    result doesn't fast-forward the earlier one: the copy keeps every ref, so every pinned commit stays
    reachable). Reads the agent's clone only: a push to a URL writes nothing there. Returns the branch."""
    url = hive_copy(h, r)
    env = {**h.env, "GIT_TERMINAL_PROMPT": "0"}
    for n in range(1, 21):
        branch = f"hive/{tid}" + (f"-r{n}" if n > 1 else "")
        p = subprocess.run(["git", "-C", clone, "push", "-q", url, f"{head}:refs/heads/{branch}"], env=env,
                           capture_output=True, text=True, timeout=300)
        if p.returncode == 0:
            log(f"staged {r} {head[:12]} in the hive copy as {branch}")
            return branch
        if not re.search(r"non-fast-forward|not a fast-forward|fetch first|rejected", p.stderr):
            raise Failed(f"couldn't put {r} {head[:12]} in the hive's copy for review: {p.stderr.strip()[-300:]}")
    raise Failed(f"couldn't put {r} {head[:12]} in the hive's copy for review: hive/{tid} and 19 retries are taken")


SKIP_DIRS = {".runtime", "node_modules", ".cache", ".venv", "venv", "__pycache__", ".npm", ".hive"}


def _norm_url(u):
    """github.com/owner/repo for any of a repository's URL forms (https, ssh, scp-like, with or without .git)."""
    u = re.sub(r"^[a-z+]+://", "", u.strip().lower())
    u = re.sub(r"^[^@/]*@", "", u)
    u = re.sub(r"^([^/:]+):\d+/", r"\1/", u)                   # host:port/path
    u = u.replace(":", "/", 1) if re.match(r"^[^/]+:[^/]", u) else u   # scp-like host:path
    u = re.sub(r"^ssh\.github\.com/", "github.com/", u)          # GitHub's SSH over port 443
    return re.sub(r"(\.git)?/*$", "", u)


def _mark(tid, key):
    """Note a moment of the agent's work on a task (for the time split: record work versus the rest)."""
    f = TASKS / f"{tid}.json"
    d = _load(f, {})
    d.setdefault("windows", []).append({key: time.time()})
    d[key] = time.time()
    _save(f, d)


ORIGIN = re.compile(r"^telegram:-?\d+/\d+$")


def propose(h, st, text, origin):
    """A task someone asked for in chat, proposed to the chief of staff through the record (proposal.submitted with
    a complete task.created, approver class chief_of_staff), from any chat, private ones included. The order goes
    to the workspace; the chief of staff approves (the task is created) and assigns, or rejects with a reason."""
    title, _, body = text.partition("\n")
    title = title.strip().lstrip("#").strip()[:200]
    if not title:
        raise Failed("propose needs text: a title line, then what is wanted")
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:28].strip("-") or "task"
    pid = f"p-{datetime.date.today().strftime('%m%d')}-{slug}-{os.urandom(2).hex()}"
    where = origin or "not given"
    order = (f"# {title}\n\nProposed by {h.actor}, asked in chat ({where}).\n\n{body.strip() or title}\n\n"
             "Route facts: specification=unknown verification=unknown scope=unknown consequence=unknown leverage=unknown\n")
    pin = json.loads(Path(h.order(pid, order)).read_text())
    proposed = {"type": "task.created", "task": pid, "basis": (st.get("hive") or {}).get("head", 0),
                "idempotency_key": f"proposal:{pid}", "refs": [{"rel": "order", "pin": pin}],
                "data": {"title": title, "ext": {"kind": "work"}}}
    if h.c.get("propose_goal"):        # a hive whose tasks need a goal (the 1-hive profile)
        proposed["goal"] = h.c["propose_goal"]
    args = ["emit", "proposal.submitted", "--data",
            json.dumps({"proposal_id": pid, "proposed": proposed, "approver_class": "chief_of_staff"})]
    if ORIGIN.match(origin):
        args += ["--cause-external", origin]
    out = h.hive(*args)
    try:
        e = json.loads(out)
    except ValueError:
        raise Failed(out.strip()[-400:])
    return (f"proposed {pid} at position {e['position']}: the chief of staff approves it (it becomes a task, "
            f"assigned on this channel) or says why not")


def find_task(h, st, task_id, roles=("owner",)):
    if task_id:
        t = st["tasks"].get(task_id)
        if not t:
            raise Failed(f"no task {task_id} on the record")
        return t
    mine = [t for t in st["tasks"].values() if t.get("owner") == h.actor and t["status"] in ("in_progress", "blocked")]
    if len(mine) != 1:
        raise Failed(f"say which task: you have {len(mine)} open tasks"
                     + (f" ({', '.join(t['id'] for t in mine)})" if mine else ""))
    return mine[0]


SELF_CHECK_HEAD = re.compile(r"^(#{1,6})[ \t]*self[- ]?check\b", re.I | re.M)
USELESS_LINE = re.compile(r"^\W*useless if\b", re.I)
FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")


def unfenced(text):
    """The text with every line inside a fenced code block (``` or ~~~) and its fence lines blanked to spaces, so a
    "# comment" or "- flag" in a code sample reads as neither a heading nor a list item; same length, same offsets."""
    out, fence = [], None
    for ln in (text or "").splitlines(keepends=True):
        m = FENCE.match(ln)
        if fence is None and m:
            fence = m.group(1)
        elif fence is not None:
            if m and m.group(1)[0] == fence[0] and len(m.group(1)) >= len(fence) and not ln[m.end():].strip():
                fence = None
        else:
            out.append(ln)
            continue
        out.append("".join(c if c in "\r\n" else " " for c in ln))
    return "".join(out)


def self_check_items(order):
    """The rows a result's Self-check owes its order: A1, A2, ... for each top-level item listed under the order's
    Acceptance heading, U1, ... for each "Useless if" line. None when the order has no Acceptance heading (a
    proposal, an order not written to the template): then nothing is owed."""
    items, useless, inside, found = [], 0, False, False
    for ln in unfenced(order).splitlines():       # code samples in the order are neither headings nor items
        if USELESS_LINE.match(ln):
            useless += 1
        elif re.match(r"^#{1,6}\s", ln):
            inside = bool(re.match(r"^#{1,6}\s*acceptance\b", ln, re.I))
            found = found or inside
        elif inside and re.match(r"^(\d+[.)]|[-*+])\s+\S", ln):
            items.append(f"A{len(items) + 1}")
    return items + [f"U{i + 1}" for i in range(useless)] if found else None


def self_check_gaps(order, report):
    """What a result report still owes its order's Self-check: [] when nothing; ["section"] when it has no
    "## Self-check" section; else the labels of the missing rows."""
    need = self_check_items(order)
    if need is None:
        return []
    plain = unfenced(report)                      # a "# ..." line in a code sample neither opens nor ends the section
    m = SELF_CHECK_HEAD.search(plain)
    if not m:
        return ["section"]
    end = re.compile(r"^#{1,%d}\s" % len(m.group(1)), re.M).search(plain, m.end())
    body = report[m.end():end.start() if end else len(report)]   # rows may be written inside a code block too
    return [k for k in need if not re.search(r"(?<![A-Za-z0-9])%s(?!\d)" % k, body)]


SELF_CHECK_HOW = ("one row per item, labelled as the order numbers them (A1, A2, ... for its Acceptance items, U1, ... "
                  "for its \"Useless if\" lines), each saying done or not done and its evidence: the commit, file, "
                  "or command and what it printed. Then the standing checks, each yes, no or n/a with how you know: "
                  "everything the order asks for committed and pushed (git status clean), checksums pass, credit given "
                  "for code or data you used, no note or chat text in a repository, the full test suite run, the "
                  "report's numbers from the final runs only. A row you can't mark done means the result isn't "
                  "ready: finish it, or block with the question")


def uncommitted_named(h, clone, report):
    """Files the report names (by their path in the repository, or by a file name of 8 or more characters with a
    dot) that are untracked or changed and not committed in the clone: evidence the reviewer won't see (v0.5.92: 10 of
    the proto-hive's 103 failed reviews in December were evidence not committed). Ignored files aren't counted."""
    try:
        out = h.git(clone, "status", "--porcelain", "-z", "--untracked-files=all", check=False)
    except Exception:
        return []
    names, parts = [], out.split("\0")
    i = 0
    while i < len(parts):
        entry = parts[i]
        i += 1
        if len(entry) < 4:
            continue
        code, path = entry[:2], entry[3:]
        if code[0] in "RC":
            i += 1                                     # a rename's old path follows
        if code == "  " or code[1] == "D" or code[0] == "D":
            continue
        base = path.rsplit("/", 1)[-1]
        named = lambda n: re.search(r"(?<![\w.-])" + re.escape(n) + r"(?![\w-])", report)
        if named(path) or (len(base) >= 8 and "." in base and named(base)):
            names.append(path)
    return names


def self_check_hint(order):
    """The line a new task's message adds about the Self-check its result will owe; "" when it owes none."""
    need = self_check_items(order)
    if need is None:
        return ""
    return (f"\n\nYour result report must include a \"## Self-check\" section, written before you post: "
            f"{SELF_CHECK_HOW}. Rows owed here: {', '.join(need) or 'none listed, but the section is still checked'}. "
            f"A result without them isn't posted.")


def self_check_refusal(gaps):
    what = ("it has no \"## Self-check\" section" if gaps == ["section"]
            else f"its \"## Self-check\" section has no row for {', '.join(gaps)}")
    return (f"result not posted: {what}. The section answers the order item by item: {SELF_CHECK_HOW}. Nothing was "
            f"committed or staged; post the result again with the section.")


def short_question(text: str, n: int = 500) -> str:
    """A question's first line for task.blocked's reason (the record holds 500 characters; the chat shows it, with
    the whole question as a file): a longer one ends at the last sentence end, else word break, with " …"."""
    lines = [l.strip() for l in text.strip().splitlines()]
    line = lines[0]
    if "---" in lines:   # a decision card (hive-bridge card.py): the reason is what waits, and its questions
        top = lines[:lines.index("---")]
        qs = [l for l in top if re.match(r"^\d{1,2}[.)]\s", l)]
        before = next((l.split(":", 1)[1].strip() for l in top if re.match(r"(?i)^before\s*:", l)), "")
        if qs and (before or any(re.match(r"(?i)^status\s*:", l) for l in top)):   # same rule as card.py
            line = (f"Before {before[0].lower()}{before[1:]}: " if before else "") + " ".join(qs)
    if len(line) <= n:
        return line
    head = line[:n - 2]
    i = max(head.rfind(". "), head.rfind("? "), head.rfind(": "))
    i = i + 1 if i > n // 2 else head.rfind(" ")
    return head[:i if i > n // 2 else n - 2].rstrip() + " …"


# ---- record A7: which model wrote an action --------------------------------------------------------
MODEL_TAG = re.compile(r"^\[([\w.:@/+-]{1,100})\]\n")   # Iter's own "[model]" line over what a send carries
MODEL_SLACK = 5                                            # seconds: a queue file's name is taken just after the call


def action_model(h, req, text):
    """(the model that wrote this action, its text): the queued request's "model"; for Iter's send(), the "[model]"
    line Iter put over it (taken off the report); else the agent's model at the moment it queued the action, from
    its route hook (Iter) or its OpenClaw session database. None when nothing says: never a guess."""
    if req.get("model"):
        return str(req["model"])[:100], text
    m = MODEL_TAG.match(text)
    if m and req.get("via") == "send":
        return m.group(1), text[m.end():].strip()
    at = req.get("queued_at")
    if not at:
        return None, text
    b = h.c.get("beacon") or {}
    hook = Path(b["route_hook"]) if b.get("route_hook") else ROOT / "route-hook.jsonl"
    found = hook_model(hook, at) if hook.is_file() else None
    for db in [b.get("openclaw_db")] + [w for w in b.get("watch", []) if str(w).endswith(".sqlite")]:
        if not found and db:
            found = openclaw_model(db, at)
    return found, text


def _tail_lines(path, size=262144):
    with open(path, "rb") as f:
        f.seek(max(0, os.path.getsize(path) - size))
        return f.read().decode("utf-8", "replace").splitlines()


def hook_model(hook, at):
    """The model of the route-hook episode open when the action was queued: the newest "routed" at or before `at`,
    if that episode hadn't "ended" by then and the route was applied (in read mode, "applied": false, it is only the
    router's pick). Iter that passes ITER_SERVED_MODEL to its tools doesn't need this. hive-route logs a "routed" for
    each call it routes, a fallback's too."""
    try:
        lines = _tail_lines(hook)
    except OSError:
        return None
    ended = set()
    for line in reversed(lines):
        try:
            e = json.loads(line)
            t = datetime.datetime.fromisoformat(str(e["at"]).replace("Z", "+00:00")).timestamp()
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
        if t > at + MODEL_SLACK:
            continue
        if e.get("event") == "ended":
            ended.add(e.get("episode"))
        elif e.get("event") == "routed" and e.get("model"):
            if e.get("applied") is False:   # read mode: the router's pick, not the model that ran
                return None
            return None if e.get("episode") in ended else str(e["model"])[:100]
    return None


def openclaw_model(db, at, window=1800):
    """The model of the newest assistant message in an OpenClaw agent's session database written at or before `at`
    (within `window` seconds): the turn that ran hive-task. response_model, the model the provider says answered,
    else the one asked for. Read-only; None when it can't be read."""
    import sqlite3
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
        newest = con.execute("select max(created_at) from transcript_events").fetchone()[0]
        scale = 1000 if isinstance(newest, (int, float)) and newest > 1e11 else 1
        rows = con.execute("select event_json, event_zstd from transcript_events where created_at >= ? and "
                           "created_at <= ? order by created_at desc limit 200",
                           ((at - window) * scale, (at + MODEL_SLACK) * scale)).fetchall()
        con.close()
    except Exception:
        return None
    for ej, blob in rows:
        if ej is None and blob:
            try:
                ej = subprocess.run(["zstd", "-dcq"], input=blob, capture_output=True, check=True,
                                    timeout=30).stdout.decode("utf-8", "replace")
            except (OSError, subprocess.SubprocessError):
                continue
        if not ej or '"assistant"' not in ej:
            continue
        try:
            m = json.loads(ej).get("message") or {}
        except ValueError:
            continue
        if m.get("role") == "assistant" and (m.get("response_model") or m.get("model")):
            return str(m.get("response_model") or m.get("model"))[:100]
    return None


def clean_cost(cost):
    """The record's ext.cost from what a caller gives: only its three non-negative integer fields, and record A9's
    `api` {tokens, usd_micros?} when well formed; None when empty."""
    if not isinstance(cost, dict):
        return None
    num = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0
    out = {k: int(v) for k, v in cost.items() if k in ("usd_micros", "tokens", "wall_clock_seconds") and num(v)}
    api = cost.get("api")
    if out and isinstance(api, dict) and num(api.get("tokens")):
        out["api"] = {"tokens": int(api["tokens"]), **({"usd_micros": int(api["usd_micros"])}
                                                         if num(api.get("usd_micros")) else {})}
    return out or None


# ---- what a long-lived bot's work on a task cost (v0.5.91) ------------------------------------------------------------
# A bot's model calls carry no task: Iter's and OpenClaw's own logs say when each call was made and what it used,
# and the record says when the bot worked on which task. A task's cost since the bot's previous cost report on it is
# the calls made while it worked on that task, a call made while it worked on n tasks counted 1/n to each; calls
# outside any task's work (chat between tasks, its own loop) count nowhere. An estimate, like every harness's count:
# chat or the bot's own loop during a task's work is counted to the task.
WORK_STARTS = ("task.accepted", "task.restarted", "task.answered", "task.unblocked")
WORK_STOPS = ("task.result_posted", "task.blocked", "task.closed", "task.cancelled", "task.reassigned")
COST_ACTIONS = ("progress", "checkpoint", "result")


def work_spans(events, actor, now):
    """[(start, end)] when `actor` worked on the task, from its events: from its accept (and each restart, answer,
    unblock, or review sent back) to its next result, question, close or hand-over; an open one ends now."""
    spans, start, mine = [], None, False
    for e in events:
        typ, at = e.get("type"), _epoch(e["recorded_at"])
        if typ == "task.accepted":
            mine = (e.get("actor") or {}).get("id") == actor
        if not mine:
            continue
        sent_back = typ == "review.recorded" and (e.get("data") or {}).get("verdict") != "passed"
        if (typ in WORK_STARTS or sent_back) and start is None:
            start = at
        elif typ in WORK_STOPS and start is not None:
            spans.append((start, at))
            start = None
        if typ == "task.reassigned":
            mine = False
    if start is not None:
        spans.append((start, now))
    return spans


def ledger_rows(patterns, lo, hi):
    """(time, tokens, usd_micros) per run in experiment spend ledgers (config "api_ledgers": paths or globs), runs
    finished in (lo, hi]: API calls an agent's own code makes with an API key, outside its harness (proto-hive's
    omega-collapse harness: {"runs": [{"run", "utc": "YYYY-MM-DD HH:MM:SS", "usd", "tokens": {model: [in, out]}}]},
    usd from the API's list prices, which an API key pays). A run found in several files (copies, snapshots) counts
    once."""
    import glob as _glob
    seen = set()
    for pat in patterns:
        for f in sorted(_glob.glob(os.path.expanduser(str(pat)), recursive=True)):
            try:
                runs = json.loads(Path(f).read_text()).get("runs") or []
            except (OSError, ValueError, AttributeError):
                continue
            for r in runs:
                try:
                    at = datetime.datetime.strptime(str(r["utc"])[:19], "%Y-%m-%d %H:%M:%S") \
                        .replace(tzinfo=datetime.timezone.utc).timestamp()
                    usd = float(r.get("usd") or 0)
                    tokens = sum(int(x) for v in (r.get("tokens") or {}).values() for x in (v if isinstance(v, list) else [v]))
                except (KeyError, ValueError, TypeError):
                    continue
                key = (r.get("run"), r["utc"], round(usd, 6))
                if key in seen or not lo < at <= hi or (tokens <= 0 and usd <= 0):
                    continue
                seen.add(key)
                yield at, tokens, int(round(usd * 1e6))


def usage_sources(h):
    """Where the bot's model calls are logged: config "usage" (a list of paths), else Iter's usage log
    (.runtime/usage.jsonl in the agent's folder, USAGE_LOG in Iter) when it exists, else the OpenClaw session
    databases its beacon reads. Never both: an Iter bot behind an OpenClaw gateway would be counted twice."""
    if h.c.get("usage") is not None:
        return [Path(p) for p in h.c["usage"]]
    log = ROOT / ".runtime" / "usage.jsonl"
    if log.is_file():
        return [log]
    b = h.c.get("beacon") or {}
    return [Path(p) for p in [b.get("openclaw_db")] + list(b.get("watch") or []) if p and str(p).endswith(".sqlite")]


API_BY_NAME = ("openrouter", "singularitycompute")   # providers that only take an API key (also any name ending -api)


def _local(url):
    """Whether a provider's baseUrl is this machine or a private network (a local model: nothing billed)."""
    host = re.sub(r"^[a-z]+://", "", str(url or "")).split("/")[0].split(":")[0].lower()
    return host in ("localhost", "") or host.startswith(("127.", "10.", "192.168.", "169.254.")) \
        or bool(re.match(r"172\.(1[6-9]|2\d|3[01])\.", host))


def api_providers(h):
    """The model providers whose calls are billed per token through an API key (record A9), not a subscription:
    config "api_providers" (a list); else from the agent's OpenClaw config when the channel can read it (config
    "openclaw_config", else the beacon's openclaw_auth.config): a provider with an api_key login, or with its own
    apiKey and a baseUrl off this machine and private networks; plus, either way, providers that only take an API
    key (API_BY_NAME, names ending -api). A subscription login (OAuth or a setup token) is not one."""
    if h.c.get("api_providers") is not None:
        return {str(x) for x in h.c["api_providers"]}
    out = set(API_BY_NAME)
    conf = h.c.get("openclaw_config") or ((h.c.get("beacon") or {}).get("openclaw_auth") or {}).get("config")
    try:
        c = json.loads(Path(conf).read_text()) if conf else {}
    except (OSError, ValueError):
        c = {}
    for name, prof in (((c.get("auth") or {}).get("profiles")) or {}).items():
        if isinstance(prof, dict) and str(prof.get("mode") or prof.get("type") or "").lower() in ("api_key", "apikey"):
            out.add(prof.get("provider") or name.split(":")[0])
    for name, prov in (((c.get("models") or {}).get("providers")) or {}).items():
        if isinstance(prov, dict) and prov.get("apiKey") and prov.get("baseUrl") and not _local(prov["baseUrl"]):
            out.add(name)
    return out


def is_api(provider, apis):
    """True or False for a call's provider; None when the call doesn't say which provider served it."""
    if not provider:
        return None
    return provider in apis or provider.endswith("-api")


def usage_rows(paths, lo, hi):
    """(time, tokens, usd_micros or None, provider or None) for each model call logged in (lo, hi]. Iter's log names
    the provider in its model ("anthropic/claude-opus-5-5", as the OpenClaw gateway served it) or in "provider"."""
    for p in paths:
        if str(p).endswith(".sqlite"):
            yield from openclaw_usage(p, lo, hi)
            continue
        for f in (Path(str(p) + ".1"), Path(p)):
            try:
                lines = f.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                continue
            for line in lines:
                try:
                    r = json.loads(line)
                    at, tokens = float(r["at"]), int(r.get("total") or 0)
                except (ValueError, KeyError, TypeError):
                    continue
                if lo < at <= hi and tokens > 0:
                    usd = r.get("usd")
                    model = str(r.get("model") or "")
                    yield at, tokens, (int(round(usd * 1e6)) if isinstance(usd, (int, float)) and usd >= 0 else None), \
                        (r.get("provider") or (model.split("/")[0] if "/" in model else None))


USAGE_SLACK = 6 * 3600     # seconds: events are appended in time order, give or take this


def _first_rowid_after(con, at, top):
    """The first rowid whose event was made after `at`, by binary search on rowid (events are appended in time
    order): a few dozen indexed reads instead of a scan of the whole table (2 GB on pop-os, 30 s cold on vm2)."""
    lo, hi = 0, top + 1
    while lo < hi:
        mid = (lo + hi) // 2
        r = con.execute("select created_at from transcript_events where rowid >= ? order by rowid limit 1",
                        (mid,)).fetchone()
        if r is None or r[0] > at:
            hi = mid
        else:
            lo = mid + 1
    return max(0, lo - 1)


def openclaw_usage(db, lo, hi):
    """(time, tokens, usd_micros or None, provider) per assistant message in an OpenClaw agent's session database: its
    usage's input + output + cacheRead + cacheWrite (else totalTokens), and cost.total, OpenClaw's own list-price
    figure. Read-only; nothing when it can't be read."""
    import sqlite3
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
        last = con.execute("select rowid, created_at from transcript_events order by rowid desc limit 1").fetchone()
        scale = 1000 if last and isinstance(last[1], (int, float)) and last[1] > 1e11 else 1
        start = _first_rowid_after(con, (lo - USAGE_SLACK) * scale, last[0] if last else 0)
        rows = con.execute("select created_at, event_json, event_zstd from transcript_events where rowid >= ? and "
                           "created_at > ? and created_at <= ?", (start, lo * scale, hi * scale)).fetchall()
        con.close()
    except Exception:
        return
    for ca, ej, blob in rows:
        if ej is None and blob:
            try:
                ej = subprocess.run(["zstd", "-dcq"], input=blob, capture_output=True, check=True,
                                    timeout=30).stdout.decode("utf-8", "replace")
            except (OSError, subprocess.SubprocessError):
                continue
        if not ej or '"usage"' not in ej:
            continue
        try:
            m = json.loads(ej).get("message") or {}
        except ValueError:
            continue
        u = m.get("usage") if m.get("role") == "assistant" else None
        if not isinstance(u, dict):
            continue
        n = lambda k: u.get(k) if isinstance(u.get(k), (int, float)) and u.get(k) >= 0 else 0
        tokens = int(n("input") + n("output") + n("cacheRead") + n("cacheWrite")) or int(n("totalTokens"))
        total = (u.get("cost") or {}).get("total") if isinstance(u.get("cost"), dict) else None
        usd = int(round(total * 1e6)) if isinstance(total, (int, float)) and total >= 0 else None
        if tokens:
            yield ca / scale, tokens, usd, m.get("provider")


def bot_cost(h, st, t, now=None):
    """(the record's ext.cost for the bot's work on task t since its previous cost report on it, the moment it
    runs to): tokens of the calls made while it worked on t (1/n of a call made while it worked on n tasks),
    wall-clock seconds it worked on t, usd_micros only when every call counted carries one, and record A9's `api`:
    {tokens} of those calls whose provider bills per token through an API key (api_providers), with usd_micros when
    each of them carries a price; left out when a call doesn't name its provider. Plus the runs in the bot's
    experiment spend ledgers (config "api_ledgers", ledger_rows) finished since its previous cost report on any
    task: API spend its own code made with an API key. (None, now) when nothing says; never raises."""
    now = time.time() if now is None else now
    try:
        sources = [p for p in usage_sources(h) if Path(p).exists() or Path(str(p) + ".1").exists()]
        ledgers = list(h.c.get("api_ledgers") or [])
        if not sources and not ledgers:
            return None, now
        tid = t["id"]
        events = lambda i: json.loads(h.hive("task", i)).get("events") or []
        spans = {tid: work_spans(events(tid), h.actor, now)}
        if not spans[tid]:
            return None, now
        lo = max(_load(TASKS / f"{tid}.json", {}).get("cost_at") or 0, spans[tid][0][0])
        for o in st["tasks"].values():
            last = (o.get("last_activity") or {}).get("at")     # the record's {"at": ..., "position": ...}
            if o["id"] != tid and o.get("owner") == h.actor and last and _epoch(last) > lo:
                spans[o["id"]] = work_spans(events(o["id"]), h.actor, now)
        inside = lambda at, sp: any(a < at <= b for a, b in sp)
        apis = api_providers(h)
        tokens, usd, all_usd = 0.0, 0.0, True
        api_tokens, api_usd, api_priced, api_known = 0.0, 0.0, True, True
        for at, tk, us, prov in usage_rows(sources, lo, now):
            if not inside(at, spans[tid]):
                continue
            share = 1 / sum(1 for sp in spans.values() if inside(at, sp))
            tokens += tk * share
            if us is None:
                all_usd = False
            else:
                usd += us * share
            api = is_api(prov, apis)
            if api is None:
                api_known = False
            elif api:
                api_tokens += tk * share
                if us:                        # OpenClaw writes 0 for a model it has no price for: unpriced, not free
                    api_usd += us * share
                else:
                    api_priced = False
        if ledgers:
            # an experiment's API spend (always API, priced): every run finished since the bot's previous cost report
            # on any task goes on this one, so none is lost when a queue outlives the task that started it
            for at, tk, us in ledger_rows(ledgers, _load(RUN / "ledger-at.json", {}).get("at") or lo, now):
                tokens += tk
                usd += us
                api_tokens += tk
                api_usd += us
        wall = sum(max(0, min(b, now) - max(a, lo)) for a, b in spans[tid])
        cost = {"tokens": int(round(tokens)), "wall_clock_seconds": int(wall)}
        if all_usd and tokens:
            cost["usd_micros"] = int(round(usd))
        if api_known:
            cost["api"] = {"tokens": int(round(api_tokens))}
            if api_tokens and api_priced:
                cost["api"]["usd_micros"] = int(round(api_usd))
        return (cost if cost["tokens"] or cost["wall_clock_seconds"] else None), now
    except Exception as e:
        log(f"cost of {t.get('id')}: not measured ({str(e)[-200:]})")
        return None, now


def _cost_reported(tid, at):
    f = TASKS / f"{tid}.json"
    d = _load(f, {})
    d["cost_at"] = at
    _save(f, d)
    _save(RUN / "ledger-at.json", {"at": at, "task": tid})     # experiment ledgers: counted up to here, on any task


def do(h, req):
    """One queued action. Returns the line the agent sees. req["cost"], when given (the reviewer runner's measure of
    its review command), goes on the record as the event's ext.cost; else a bot's report or result gets the cost of
    its model calls on the task from its own logs (bot_cost)."""
    st = h.state()
    action, text = req["action"], (req.get("text") or "").strip()
    model, text = action_model(h, req, text)
    cost = req.get("cost")
    cost_at = None
    if cost is None and action in COST_ACTIONS and h.c.get("cost", True):
        try:
            cost, cost_at = bot_cost(h, st, find_task(h, st, req.get("task", "")))
        except Failed:
            cost = None
    if action == "propose":
        return propose(h, st, text, (req.get("extra") or "").strip())
    t = find_task(h, st, req.get("task", ""))
    tid = t["id"]
    if action == "accept":
        h.emit("task.accepted", tid, cause=h.last_event(tid, "task.assigned", "task.reassigned"))
        base = {}
        for r in (t.get("ext") or {}).get("repos") or []:
            try:
                base[r] = start_tip(h, h.clone(r), r, t)
            except Failed as e:
                raise Failed(f"accepted, but {e}; you can't post a result for {r} until then (accept again after cloning)")
        _save(TASKS / f"{tid}.json", {"base": base, "accepted_at": time.time()})
        return f"accepted {tid}" + (f"; base {', '.join(f'{r} {c[:12]} (the hive reads {h.clone(r)})' for r, c in base.items())}; "
                                    f"commit on branch hive/{tid} there" if base else "")
    if action in ("progress", "checkpoint"):
        if not text:
            raise Failed("a report needs text")
        e = h.emit("task.reported", tid, {"kind": action}, [("report", h.report(t, action, text))], model=model, cost=cost)
        if cost_at and cost:
            _cost_reported(tid, cost_at)
        return f"{action} report on {tid} at position {e['position']}"
    if action == "block":
        needs = req.get("extra") or "decision"
        if needs not in ("decision", "information", "access", "external"):
            raise Failed("block needs extra = decision, information, access or external")
        if not text:
            raise Failed("a question needs text")
        q = h.report(t, "question", text)
        e = h.emit("task.blocked", tid, {"needs": needs, "reason": short_question(text)}, [("question", q)], model=model)
        return f"{tid} is blocked (needs {needs}) at position {e['position']}; you'll get the answer here"
    if action == "unblock":
        e = h.emit("task.unblocked", tid, cause=h.last_event(tid, "task.answered"))
        return f"{tid} unblocked at position {e['position']}"
    if action == "result":
        if not text:
            raise Failed("a result needs its report text")
        if h.c.get("self_check", True):         # the report answers its order item by item (config: false turns it off)
            gaps = self_check_gaps(h.pin_text(t.get("order")), text)
            if gaps:
                raise Failed(self_check_refusal(gaps))
        refs, base = [], {}
        base = _load(TASKS / f"{tid}.json", {}).get("base", {})
        for r in (t.get("ext") or {}).get("repos") or []:
            clone, head = h.work(r, tid)
            loose = uncommitted_named(h, clone, text)
            if loose:
                raise Failed(f"the report names files that aren't committed in {r} ({clone}): {', '.join(loose[:10])}"
                             f"{' and more' if len(loose) > 10 else ''}. The reviewer reads only what is committed: "
                             f"commit them on hive/{tid}, or take their names out of the report, then post again")
            base[r] = base_for(h, clone, head, base.get(r), start_tip(h, clone, r, t))   # none recorded: the clone came later
            if head == base[r]:
                raise Failed(f"no work to post for {r}: {clone}, where the hive reads {r}, is at the task's base "
                             f"{head[:12]}, and no clone of {r} it can find has a branch hive/{tid}. Commit your work "
                             f"on hive/{tid} in a clone the hive reads, then post the result again")
            if hive_copy(h, r):
                stage(h, clone, head, r, tid)             # staged repository: the hive publishes it after review
            elif not pushed(h, clone, head, r):
                raise Failed(f"push {r} first: its HEAD {head[:12]} is on no remote branch")
            refs += [("code", h.pin(r, head, name="code")), ("base", h.pin(r, base[r], name="base"))]
        e = h.emit("task.result_posted", tid, None, [("result", h.report(t, "result", text))] + refs,
                   cause=h.last_event(tid, "review.recorded", "task.answered", "task.assigned", "task.reassigned"),
                   model=model, cost=cost)
        if cost_at and cost:
            _cost_reported(tid, cost_at)
        _mark(tid, "result_at")
        return f"result posted on {tid} at position {e['position']}; a reviewer will look at it"
    if action == "review":
        verdict = req.get("extra")
        if verdict not in ("passed", "failed", "needs_information"):
            raise Failed("review needs extra = passed, failed or needs_information")
        if t.get("assigned_reviewer") != h.actor or not t.get("current_result"):
            raise Failed(f"you aren't the assigned reviewer of {tid}'s current result")
        e = h.emit("review.recorded", tid, {"verdict": verdict, "result_event": t["current_result"]["event_id"]},
                   [("review", h.report(t, "review", text or verdict))], cause=t["current_result"]["event_id"], model=model,
                   cost=cost)
        return f"review of {tid}: {verdict}, at position {e['position']}"
    raise Failed(f"unknown action {action}")


def poll(h):
    """Turn what changed on the record into messages for the agent. The first poll after the channel
    starts reports everything still waiting on the agent; later ones, only what changed."""
    st = h.state()
    seen = _load(SEEN, None)      # missing or cut short: a first poll, which reports all the agent's open work
    first = seen is None
    seen = seen or {}
    for t in sorted(st["tasks"].values(), key=lambda t: t["id"]):
        tid, prev, now = t["id"], seen.get(t["id"], {}), {}
        if t.get("owner") == h.actor:
            now["status"] = t["status"]
            if t["status"] in ("done", "cancelled") and prev.get("status") not in (None, "done", "cancelled"):
                why = "closed after a passed review" if t["status"] == "done" else "cancelled"
                tell(f"Task {tid} ({t.get('title', '')}) is {why}: nothing more to do on it.")
            if t["status"] == "assigned" and prev.get("status") != "assigned":
                hint = self_check_hint(h.pin_text(t.get("order"))) if h.c.get("self_check", True) else ""
                tell(f"New task {tid} for you: {t.get('title', '')}\nOrder: {h.order_text(tid, t.get('order'))}{hint}\n\n"
                     f"Accept it with hive_task(action='accept', task='{tid}', text='', extra='') when you start.")
            b = t.get("block") or {}
            ans = next((v for v in b.values() if isinstance(v, dict) and "commit_oid" in v), None)
            # the answer itself, not just "answered": a block can be answered more than once
            now["answer"] = (f"{ans.get('commit_oid')}:{ans.get('path')}" if ans
                             else b.get("note") or "answered") if b.get("answered") else None
            if now["answer"] and now["answer"] != prev.get("answer") and t["status"] == "blocked":
                tell(f"Your question on {tid} was answered: {h.read_pin(ans) or b.get('note', '')}\n"
                     f"Continue with hive_task(action='unblock', task='{tid}', text='', extra='').")
            lr = t.get("latest_review") or {}
            now["review"] = lr.get("event_id")
            if (lr and lr.get("event_id") != prev.get("review") and lr.get("verdict") != "passed"
                    and (not first or t["status"] == "in_progress")):
                tell(f"Review of your result on {tid}: {lr.get('verdict')} ({lr.get('reviewer')})\n"
                     f"{h.read_pin(lr.get('review_pin'))}\n\nAddress it and post a new result.")
        cr = t.get("current_result") or {}
        if t.get("assigned_reviewer") == h.actor and t["status"] == "in_review" and cr:
            now["to_review"] = cr.get("event_id")
            if prev.get("to_review") != cr.get("event_id"):
                tell(f"Review {tid} ({t.get('title', '')}): its result by {cr.get('author')} against its order.\n"
                     f"Order: {h.order_text(tid, t.get('order'))}\n\nResult: {h.read_pin(cr.get('pin'))}\n\n"
                     f"Record your verdict with hive_task(action='review', task='{tid}', text='<findings>', "
                     f"extra='passed|failed|needs_information').")
        if now:
            seen[tid] = now
    # the agent's proposals: tell it when the chief of staff decides
    for p in (st.get("proposals") or {}).values():
        if p.get("proposer") != h.actor or p.get("status") not in ("approved", "rejected"):
            continue
        key = f"_proposal:{p['id']}"
        if key not in seen and not first:
            if p["status"] == "approved":
                tell(f"Your proposal {p['id']} was approved: it is a task now; its assignment comes on this channel.")
            else:
                tell(f"Your proposal {p['id']} was rejected: {p.get('reason') or 'no reason given'}. Tell the person "
                     "who asked, if they're waiting.")
        seen[key] = p["status"]
    # the supervisor's nudges, delivered as messages (a long-lived agent is talked to, not restarted)
    nudged_after = seen.get("_nudges")
    out = h.hive("events", "--after", str(nudged_after or 0), "--type", "task.nudged")
    evs = [json.loads(x) for x in out.splitlines() if x.strip()]
    for e in evs:
        if nudged_after is not None and e.get("task") in st["tasks"] and st["tasks"][e["task"]].get("owner") == h.actor:
            tell(f"Nudge on {e['task']} from the supervisor: {(e.get('data') or {}).get('reason', '')}\n"
                 f"Report what you're doing with hive_task(action='progress', task='{e['task']}', text='...', extra=''), "
                 f"or block with a question if you're stuck.")
    seen["_nudges"] = max([e["position"] for e in evs], default=nudged_after or 0)
    deliver_notes(h, st, seen, first)
    _save(SEEN, seen)
    if first:
        mine = [t["id"] for t in st["tasks"].values()
                if t.get("owner") == h.actor and t["status"] in ("assigned", "in_progress", "blocked")]
        tell(f"hive channel connected as {h.actor}." + (f" Open tasks: {', '.join(mine)}." if mine else ""))


NOTE_FROM = {"chief_of_staff": "the chief of staff", "operator": "the operator", "coordinator": "the coordinator"}


def note_message(e, h=None):
    """A task.noted event (record A8) as the agent's message: who wrote it, their words, and the longer text they
    pinned beside it (a `context` ref), if any."""
    a = e.get("actor") or {}
    who = NOTE_FROM.get(a.get("class"), a.get("class") or "someone")
    msg = ((e.get("data") or {}).get("message") or "").strip()
    for r in e.get("refs") or []:
        if r.get("rel") == "context" and h is not None:
            try:
                msg += "\n\nAttached to the note:\n" + h.read_pin(r.get("pin"))
            except Exception as ex:   # the note itself still goes
                msg += f"\n\n(A document attached to the note couldn't be read: {ex})"
    return (f"Note on {e.get('task')} from {who} ({a.get('id', '?')}):\n{msg}\n\n"
            "This is a message for you as the task's owner, not a new task: keep working on the task with it in mind, "
            f"and say what you did about it in your next report (hive_task(action='progress', task='{e.get('task')}', "
            "text='...', extra='')).")


def deliver_notes(h, st, seen, first):
    """Notes to this agent's tasks from the chief of staff, an operator or a coordinator (task.noted, record A8), each
    delivered once, as a message, like a nudge. The first poll after the channel's state was lost only sets where to start, as for
    nudges; a channel that kept its state but has no notes cursor yet (it ran before A8) starts from the beginning,
    where there is nothing older than A8. A record without A8 has no such events: nothing to deliver."""
    after = seen.get("_notes")
    if after is None and not first:
        after = 0
    try:
        out = h.hive("events", "--after", str(after or 0), "--type", "task.noted")
    except Failed as e:
        log(f"notes: {e}")
        return
    evs = [json.loads(x) for x in out.splitlines() if x.strip()]
    for e in evs:
        t = st["tasks"].get(e.get("task")) or {}
        if after is not None and t.get("owner") == h.actor and e.get("type") == "task.noted":
            tell(note_message(e, h))
    seen["_notes"] = max([e["position"] for e in evs], default=after or 0)


CODE_SUFFIXES = (".py", ".metta", ".sh", ".js", ".ts")   # untracked files that count as code


def code_state(h):
    """What the agent's code is now, in one line: its Iter folder's branch and commit, a hash of what's
    uncommitted (tracked changes plus untracked code files), a hash of the hive channel and tool it holds,
    and a hash of each file in config's "declare_files" (e.g. a memory system's flags)."""
    import hashlib

    def short(b):
        return hashlib.sha256(b).hexdigest()[:8]

    skip = [".runtime", ".hive", *h.c.get("declare_exclude", [])]
    parts = []
    try:
        top = h.git(str(ROOT), "rev-parse", "--show-toplevel").strip()
        branch = h.git(top, "rev-parse", "--abbrev-ref", "HEAD").strip()
        head = h.git(top, "rev-parse", "--short=10", "HEAD").strip()
        here = os.path.relpath(ROOT, top)
        excl = [f":(exclude,glob){os.path.relpath(ROOT / s, top)}/**" for s in skip]
        diff = h.git(top, "diff", "HEAD", "--binary", "--", here, *excl)
        untracked = [p for p in h.git(top, "ls-files", "--others", "--exclude-standard", "--", here, *excl).splitlines()
                     if p.endswith(CODE_SUFFIXES)]
        blob = diff.encode() + b"".join(p.encode() + b"\0" + (Path(top) / p).read_bytes() for p in sorted(untracked))
        parts.append(f"{branch}@{head}" + (f"+{short(blob)}" if blob else ""))
    except (Failed, OSError, subprocess.TimeoutExpired):
        parts.append("not under git")
    adapter = b"".join((ROOT / p).read_bytes() for p in ("channels/hive.py", "tools/hive_task.py") if (ROOT / p).is_file())
    parts.append(f"hive adapter {short(adapter)}" if adapter else "no hive adapter")
    for name, path in sorted(h.c.get("declare_files", {}).items()):
        f = ROOT / path
        parts.append(f"{name} {short(f.read_bytes())}" if f.is_file() else f"{name} missing")
    return "; ".join(parts)


def declare(h):
    """Re-declare the agent when its code changed (record SPEC §6.2: agents re-declare on
    self-modification). The code state goes into the declaration's harness line; model and sandbox
    stay as declared. Only for an Iter agent's folder, or where config names the "harness" (hive-task's
    queue folder for an OpenClaw agent holds no code)."""
    if "harness" not in h.c and not (ROOT / "channels" / "hive.py").is_file():
        return
    actors = json.loads(h.hive("actors"))
    cur = next((a.get("declaration") or {} for a in actors if a.get("id") == h.actor), None)
    if not cur:
        return
    harness = f"{h.c.get('harness', 'iter')} {code_state(h)}"[:200]
    if cur.get("harness") == harness:
        return
    data = {"actor_id": h.actor, "declaration": {**cur, "harness": harness}}
    h.hive("emit", "actor.declared", "--data", json.dumps(data))
    log(f"declared: {harness}")


# ---------------------------------------------------------------- beacons -----------------------
# What the agent is doing now, from its own files, posted to the hive's Floor every few seconds (config
# "beacon"): never authoritative, and never the text of a prompt or message. Signed with the agent's record
# key under the prefix "hive-beacon1", which the record never accepts, so a beacon can't be replayed as a write.

DAY = 86400
TAIL_BYTES = 2_000_000                               # of a route hook log, read per beacon
# A route-hook episode with no "ended" this long after it was routed is a turn that died (on 11-08 nine of ProtoMegaBot2's
# turns failed on its account's spend limit and never logged "ended"; the Floor then showed it "active" for 22 h).
# Its longest finished episode so far: 2 h 21 min.
OPEN_MAX = 6 * 3600
SESSION_CHAT = re.compile(r"(?:group|channel|direct|dm):(-?\d+)")


def _stamp(p):
    """When a file last changed: its mtime, or its ctime if later (a rename into processing/ or completed/
    keeps the mtime of arrival but sets the ctime)."""
    try:
        st = os.stat(p)
        return max(st.st_mtime, st.st_ctime)
    except OSError:
        return None


def _epoch(s):
    return datetime.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def _episodes(hook, since, now=None):
    """[start, end or None, model] per route-hook episode ending (or, if open, starting) after `since`,
    oldest first: a "routed" line paired with the later "ended" of the same episode (as time_split.py). An episode
    still open OPEN_MAX after it was routed is left out: it died without logging its end."""
    size = hook.stat().st_size
    with hook.open("rb") as f:
        f.seek(max(0, size - TAIL_BYTES))
        lines = f.read().decode(errors="replace").splitlines()
    if size > TAIL_BYTES:
        lines = lines[1:]                            # the first line of a tail is cut
    open_, out = {}, []
    for line in lines:
        try:
            e = json.loads(line)
            ep, at = e.get("episode"), _epoch(e["at"])
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
        if not ep:
            continue
        if e.get("event") == "routed":
            open_[ep] = [at, None, e.get("model")]
        elif e.get("event") == "ended" and ep in open_:
            r = open_.pop(ep)
            r[1] = at
            out.append(r)
    now = time.time() if now is None else now
    live = [r for r in open_.values() if now - r[0] <= OPEN_MAX]
    out = sorted([r for r in out + live if (r[1] or r[0]) >= since], key=lambda r: r[0])
    return out[-200:]


def _outer_channel(d, since):
    """An Iter outer channel (inbox/, processing/, completed/): only each claimed request's chat and message
    ids, never its prompt."""
    names = {}
    for sub in ("processing", "inbox", "completed"):
        try:
            names[sub] = [n for n in os.listdir(d / sub) if n.endswith(".json")]
        except OSError as e:
            return {"problem": f"can't read {d / sub}: {e.strerror or e}"}
    reqs = []
    for n in sorted(names["processing"]):
        try:
            src = json.loads((d / "processing" / n).read_text()).get("source") or {}
            reqs.append({"chat_id": int(src["chat_id"]), "message_id": int(src["message_id"]),
                         "since": _stamp(d / "processing" / n)})
        except OSError:
            # a request in progress that this user can't read (a sidecar under another user): only that it is there
            reqs.append({"chat_id": None, "message_id": None, "since": _stamp(d / "processing" / n)})
        except (ValueError, KeyError, TypeError):
            continue
    done = sorted(t for t in (_stamp(d / "completed" / n) for n in names["completed"]) if t)
    return {"requests": reqs, "queued": len(names["inbox"]), "last_answer": done[-1] if done else None,
            "answers": [t for t in done if t >= since][-300:]}


# An agent's model account out of money: the provider's or the gateway's words for it (not a passing rate limit)
ACCOUNT_LIMIT_SIGNS = ("billing error", "spend limit", "out of credits", "run out of credits", "insufficient balance",
                       "credit balance is too low", "usage limit", "insufficient_quota", "exceeded your current quota")
ACCOUNT_LIMIT_FRESH = 12 * 3600   # an older failed turn says nothing about the account now
ACCOUNT_LIMIT_PROBLEM = "its model account hit a usage limit"


def _openclaw_limit(path, now):
    """If the last assistant turn in this transcript failed on the model account's money (OpenClaw writes the failed
    turn's error as the assistant message: stopReason "error" and errorMessage, or a "⚠️ …" text), that error's
    first line, else None. Only the error is read back, never a reply or a prompt."""
    if not path or now - (_stamp(path) or 0) > ACCOUNT_LIMIT_FRESH:
        return None
    try:
        with open(path, "rb") as f:
            f.seek(max(0, os.path.getsize(path) - 262144))
            lines = f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        try:
            e = json.loads(line)
        except ValueError:
            continue
        m = e.get("message") if isinstance(e, dict) and isinstance(e.get("message"), dict) else e
        if not isinstance(m, dict) or m.get("role") != "assistant":
            continue
        err = m.get("errorMessage") or m.get("error")
        err = err.get("message") if isinstance(err, dict) else err
        if not err:
            texts = m.get("content") if isinstance(m.get("content"), list) else [m.get("content")]
            text = " ".join(c.get("text", "") if isinstance(c, dict) else str(c or "") for c in texts).strip()
            err = text if m.get("stopReason") == "error" or text.startswith("⚠️") else None
        if not err or not any(s in str(err).lower() for s in ACCOUNT_LIMIT_SIGNS):
            return None   # the last turn answered, or failed for another reason
        return " ".join(str(err).split())[:140]
    return None


ROUTE_LIMIT_SIGNS = ACCOUNT_LIMIT_SIGNS + ("quota is exhausted",)   # hive-route's reason for an HTTP 402 / quota
# the provider's sentence naming the limit, inside an error like RateLimitError: … {"error":{"message":"This request …"}}
LIMIT_SENTENCE = re.compile(r"[A-Z][^.:{}\"]{0,160}?(?i:%s)[^.{}\"]{0,80}\.?" % "|".join(map(re.escape, ROUTE_LIMIT_SIGNS)))


def _route_limit(hook, now):
    """If an Iter agent's model calls are failing on its account's money, the provider's words for it, else None.
    From its route hook (route-hook.jsonl): the newest "failure" whose reason or error names a usage, spend or credit
    limit (hive-route's "the provider's usage limit is reached" or "credit or quota is exhausted", not a passing
    "rate limited"), within ACCOUNT_LIMIT_FRESH, with no turn "ended" after it. hive-route logs "ended" only for a
    turn that finished; a turn that died logs failures, so the fallback model failing after the limit (500s, "stop")
    leaves it in place. Only the failure's reason and error are read, never a prompt or a reply."""
    try:
        if now - (_stamp(hook) or 0) > ACCOUNT_LIMIT_FRESH:
            return None
        with open(hook, "rb") as f:
            f.seek(max(0, os.path.getsize(hook) - 262144))
            lines = f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        try:
            e = json.loads(line)
            at = _epoch(e["at"])
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
        if now - at > ACCOUNT_LIMIT_FRESH:
            return None
        if e.get("event") == "ended":
            return None   # a turn finished since: the agent can work
        if e.get("event") != "failure":
            continue
        reason, err = str(e.get("reason") or ""), str(e.get("error") or "").replace("\\", "")
        if not any(s in f"{reason} {err}".lower() for s in ROUTE_LIMIT_SIGNS):
            continue      # another failure (the fallback's 500s, a timeout): keep looking back
        m = LIMIT_SENTENCE.search(err)
        return " ".join((m.group(0) if m else reason or err).split())[:140]
    return None


def _openclaw(d, now=None):
    """An OpenClaw agent's sessions folder: the newest transcript's time, the chat of the session
    updated last (from sessions.json's keys, e.g. agent:main:telegram:group:-100…), if it says, and a problem when
    the newest transcript's last turn failed on the model account's money (so the Floor shows it can't run)."""
    try:
        files = [(t, n) for n in os.listdir(d) if n.endswith(".jsonl") for t in [_stamp(d / n)] if t]
    except OSError as e:
        return {"problem": f"can't read {d}: {e.strerror or e}"}
    out = {"last_step": max(files)[0] if files else None}
    limit = _openclaw_limit(d / max(files)[1], now or time.time()) if files else None
    if limit:
        out["problem"] = f"{ACCOUNT_LIMIT_PROBLEM}: {limit}"
    try:
        sessions = json.loads((d / "sessions.json").read_text())
        newest = Path(max(files)[1]).stem if files else None

        def rank(kv):
            v = kv[1] if isinstance(kv[1], dict) else {}
            hit = newest and newest in (str(v.get("sessionId")), Path(str(v.get("sessionFile") or "")).stem)
            return (bool(hit), float(v.get("updatedAt") or 0))
        key = max(sessions.items(), key=rank)[0]
        m = SESSION_CHAT.search(key)
        if m:
            out["chat"] = {"chat_id": int(m.group(1))}
    except (OSError, ValueError, AttributeError, TypeError):
        pass
    return out


# An OpenClaw agent whose main model's every login is refused (a revoked or expired token): OpenClaw falls back to the
# next model in its list on every turn, so the agent looks busy while a weak fallback model can't finish the work
# (protocosmo, 2026-11-24 to 12-01: every run on qwen ran out its 60-minute turn limit without reporting).
ACCOUNT_REFUSED_PROBLEM = "its model account was refused"
REFUSED_REASONS = ("auth", "auth_permanent")


def _openclaw_auth(spec, now):
    """For an OpenClaw agent kept in SQLite (OpenClaw 2026.9+: no .jsonl transcripts), the problem when every auth
    profile in the agent's order for its main model's provider failed on auth (refused) or billing (out of money)
    after its last success, else None. spec: {"config": openclaw.json, "state_db": state/state/openclaw.sqlite,
    "agent_db": the agent's openclaw-agent.sqlite}. Reads the main model from the config and only the auth
    profiles' order and usage stats (when each last failed or worked, and why), never a token or a transcript."""
    import sqlite3

    def rows(db, sql):
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
            try:
                return con.execute(sql).fetchall()
            finally:
                con.close()
        except Exception:
            return []
    try:
        model = (json.loads(Path(spec["config"]).read_text()).get("agents") or {}).get("defaults", {}).get("model")
        primary = model if isinstance(model, str) else (model or {}).get("primary")
        fallbacks = [] if isinstance(model, str) else list((model or {}).get("fallbacks") or [])
        provider = str(primary).split("/", 1)[0]
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None
    if not primary:
        return None
    states = []   # auth profile state: the shared store's (auth.sharedStore state-db), then the agent's own
    if spec.get("state_db"):
        states += [r[0] for r in rows(spec["state_db"], "select value_json from config_machine_state "
                                                        "where state_key = 'authProfiles.state'")]
    if spec.get("agent_db"):
        states += [r[0] for r in rows(spec["agent_db"], "select state_json from auth_profile_state")]
    usage, order = {}, None
    for raw in states:
        try:
            s = json.loads(raw)
        except (TypeError, ValueError):
            continue
        usage.update(s.get("usageStats") or {})
        order = ((s.get("order") or {}).get(provider)) or order   # the agent's own order wins (read last)
    profiles = list(order or [p for p in usage if p.startswith(provider + ":")])
    failed = []
    for p in profiles:
        st = usage.get(p) or {}
        reason = st.get("disabledReason") or st.get("cooldownReason")
        at = st.get("lastFailureAt") or 0
        good = max(st.get("lastUsed") or 0, st.get("lastProbeAt") or 0)   # a success stamps lastProbeAt
        if reason not in REFUSED_REASONS + ("billing",) or at <= good:
            return None   # this login works, or is only cooling down from a passing error
        if reason == "billing" and now - at / 1000 > ACCOUNT_LIMIT_FRESH and (st.get("disabledUntil") or 0) / 1000 < now:
            return None   # an old billing stop may have been lifted; a refused token stays refused
        failed.append((p, reason, at / 1000))
    if not failed:
        return None
    last = time.strftime("%m-%d %H:%M UTC", time.gmtime(max(a for _, _, a in failed)))
    names = ", ".join(p for p, _, _ in failed)
    falls = f"; its turns fall back to {fallbacks[0]}" if fallbacks else ""
    if any(r in REFUSED_REASONS for _, r, _ in failed):
        return f"{ACCOUNT_REFUSED_PROBLEM}: {primary} login {names} refused (revoked or expired), last {last}{falls}"
    return f"{ACCOUNT_LIMIT_PROBLEM}: {primary} login {names} stopped on billing, last {last}{falls}"


def beacon_body(conf, root, started, kind=None, extra=None):
    """The beacon (v 1) for the agent whose folder is `root`, from its files alone (no record needed)."""
    b, root, now = conf.get("beacon") or {}, Path(root), time.time()
    since = now - DAY
    kind = kind or ("iter" if (root / "channels" / "hive.py").is_file()
                    else "openclaw" if b.get("openclaw_sessions") else "agent")
    body = {"v": 1, "actor": conf["actor"], "kind": kind, "at": now, "started": started, "problem": None}
    problems = []
    watch = [Path(p) for p in b.get("watch", [])]
    if kind == "iter" and (root / "experience.json").exists():
        watch.insert(0, root / "experience.json")
    steps = list(map(_stamp, watch))
    hook = Path(b["route_hook"]) if b.get("route_hook") else root / "route-hook.jsonl"
    if b.get("route_hook") or hook.is_file():
        try:
            body["episodes"] = _episodes(hook, since, now)
        except OSError as e:
            problems.append(f"can't read {hook}: {e.strerror or e}")
        limit = _route_limit(hook, now)
        if limit:
            problems.append(f"{ACCOUNT_LIMIT_PROBLEM}: {limit}")
    for key, read in (("iter_channel", lambda d: _outer_channel(d, since)), ("openclaw_sessions", lambda d: _openclaw(d, now))):
        if b.get(key):
            got = read(Path(b[key]))
            problems.append(got.pop("problem", None))
            steps.append(got.pop("last_step", None))
            body.update(got)
    if b.get("openclaw_auth"):
        problems.append(_openclaw_auth(b["openclaw_auth"], now))
    steps = [t for t in steps if t]
    if watch or b.get("openclaw_sessions"):
        body["last_step"] = max(steps) if steps else None
    if OUTBOX.is_dir():
        body["pending_actions"] = len(list(OUTBOX.glob("[0-9]*")))
    extra = dict(extra or {})
    problems.insert(0, extra.pop("problem", None))
    body.update(extra)
    body["problem"] = "; ".join(p for p in problems if p)[:200] or None
    return body


def beacon_send(conf, body, key=None):
    """POST a signed beacon to config's beacon.url; returns the HTTP status."""
    if key is None:
        from hiverecord.keys import SigningKey
        key = SigningKey.from_file(conf["key_file"])
    raw = json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
    at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    sig = key.sign(f"hive-beacon1\n{conf['hive_id']}\n{at}\n{hashlib.sha256(raw).hexdigest()}".encode())
    req = urllib.request.Request(conf["beacon"]["url"], data=raw, method="POST", headers={
        "Content-Type": "application/json", "X-Hive-Key": key.public, "X-Hive-Signed-At": at, "X-Hive-Signature": sig})
    with urllib.request.urlopen(req, timeout=10) as r:
        return r.status


def beacon_loop(conf, kind=None, extra=None):
    """Send a beacon every beacon.every seconds (default 30), for as long as the daemon runs. `extra` is
    a function giving fields to add (the reviewer runner's "reviewing" and "problem")."""
    try:
        from hiverecord.keys import SigningKey
        key = SigningKey.from_file(conf["key_file"])
    except (ImportError, OSError, ValueError, KeyError) as e:
        log(f"beacons off: {type(e).__name__}: {e}")
        return
    every, started, noted, failing = int(conf["beacon"].get("every", 30)), time.time(), 0.0, False
    while True:
        try:
            beacon_send(conf, beacon_body(conf, ROOT, started, kind, extra() if extra else None), key)
            if failing:
                log("beacons: sending again")
            failing = False
        except Exception as e:   # the Floor may be down or restarting: keep trying, log rarely
            failing = True
            if time.time() - noted >= 600:
                log(f"beacon failed: {type(e).__name__}: {e}")
                noted = time.time()
        time.sleep(every)


def start_beacon(conf, kind=None, extra=None):
    """A daemon thread for beacons, if config has a beacon.url: deliveries can block the main loop for minutes."""
    if not (conf.get("beacon") or {}).get("url"):
        return None
    t = threading.Thread(target=beacon_loop, args=(conf, kind, extra), daemon=True, name="beacon")
    t.start()
    return t


def daemon():
    global DELIVER
    _dirs()
    PID.write_text(str(os.getpid()))
    try:
        h = Hive(json.loads(CONF.read_text()))
    except (Failed, OSError, ValueError, KeyError) as e:
        tell(f"hive channel can't start: {e}. Fix {CONF}.")
        log(f"can't start: {e}")
        return
    start_beacon(h.c)
    DELIVER = h.c.get("deliver") or None             # e.g. ["openclaw", "agent", "exec", "--agent", "main", "--message", "{text}"]
    AGENT_PATHS[:] = sorted((h.c.get("agent_paths") or {}).items(), key=lambda kv: -len(kv[0]))
    every = int(h.c.get("poll_seconds", 30))
    declare_every = int(h.c.get("declare_seconds", 600))   # 0: never
    next_poll = next_declare = 0.0
    while True:
        for path in sorted(OUTBOX.glob("[0-9]*")):
            try:
                req = json.loads(path.read_text())
                path.unlink()
                req.setdefault("queued_at", int(path.name.split("-")[0]) / 1e9)   # the name is time_ns()-pid
            except (FileNotFoundError, ValueError):
                continue
            # hive-task waits on the inbox for its outcome; delivering it as a new turn would leave it waiting
            answer = (lambda t: _put(INBOX, as_agent(t))) if req.get("reply") == "inbox" else tell
            try:
                answer(f"OK: {do(h, req)}")
            except (Failed, subprocess.TimeoutExpired, KeyError) as e:
                answer(f"FAILED: {req.get('action')} {req.get('task') or ''}: {e}")
            log(f"did {req.get('action')} {req.get('task')}")
            next_poll = 0.0
        if time.time() >= next_poll:
            try:
                poll(h)
            except Exception as e:   # keep running through record or network errors
                log(f"poll failed: {type(e).__name__}: {e}")
            next_poll = time.time() + every
        if declare_every and time.time() >= next_declare:
            try:
                declare(h)
            except Exception as e:
                log(f"declare failed: {type(e).__name__}: {e}")
            next_declare = time.time() + declare_every
        time.sleep(1)


if __name__ == "__main__" and "--daemon" in sys.argv:
    args = sys.argv[1:]
    root = args[args.index("--root") + 1] if "--root" in args else ROOT
    conf = args[args.index("--config") + 1] if "--config" in args else None
    configure(root, conf)
    daemon()
