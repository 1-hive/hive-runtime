#!/usr/bin/env bash
# Prepare a task folder for one actor and launch its session.
# Minimal stand-in for the Phase E launcher. Agents run on the host or, with the container
# runtime (ROUTE_RUNTIME, default deploy/runtime), each in its own rootless Podman container.
#
#   launch-task.sh worker   <task-id> <actor-id> <kickoff-file> [base-branch]
#   launch-task.sh reviewer <task-id> <actor-id> <kickoff-file>
#
# worker:   in ~/work/1hive/<task-id>, mtg-player on a new branch hive/<task-id> from
#           base-branch (default main). The commit the branch starts from is recorded once in
#           base.json ({"mtg-player": "<sha>"}): the worker pins it as the result's base.
#           Re-running for an existing folder relaunches in it (a restart, same base).
# reviewer: in ~/work/1hive/<task-id>-review, mtg-player on hive/<task-id>. The reviewer
#           reviews base..code from the result's pins (result-refs.sh), not the branch.
# Both get the hive's registered skills for their role (load-skills.sh, One Hive R4) once the route is known,
# and the host inputs the operator granted the task's goal by approving it, read-only (inputs.py).
#
# The kickoff file may use {DIR} for the task folder; it is copied to KICKOFF.md.
#
# The router (hive-route) picks the harness, model and effort for every attempt; the
# route block below. Optional environment for the router (ROUTING.md §4):
#   ROUTE_FACTS       JSON object of task facts (default: the order's 'Route facts:' line, below), e.g. '{"specification":"explicit",
#                     "verification":"independent","scope":"few","consequence":"reversible"}'
#   ROUTE_HINT        JSON {"tier": ..., "reason": ...}: raises the tier, never lowers it.
#                     For a reviewer, an order line "Review tier: strong" (or standard) sets it,
#                     so a high-stakes task's reviews ask for a higher tier than the author's.
#   ROUTE_LAST_CLASS  failure class of this role's previous attempt on the task (§5):
#                     outage, capacity, truncated, missing_info, failed_check, stalled,
#                     indeterminate, interrupted, checkpoint (the worker asked to be routed again;
#                     the supervisor passes it with the facts or hint the checkpoint set)
#   ROUTE_LIMITED_UNTIL  with ROUTE_LAST_CLASS=capacity: when the pool frees up, if the provider said;
#                     else the pool is held for ROUTE_CAPACITY_HOLD seconds (default 3600)
#   ROUTE_REASON      reassign, to move off the previous route
#   EXTRA_REPOS       more registered repositories the task changes (e.g. "mtg-colosseum"), each
#                     mirrored at ~/repos/<name>.git: a worker gets <name> on hive/<task> from main
#                     (its base recorded in base.json), a reviewer gets hive/<task>, or main when
#                     the task left that repo unchanged (no branch pushed).
#   ROUTE_RUNTIME     host or container (default: deploy/runtime). The container runtime needs the
#                     agent image (agent/build.sh), git keys (git/install.sh) and, for
#                     Claude Code, ~/.config/hive/claude-oauth-token (`claude setup-token`).
#   ROUTE_OVERRIDE    JSON {"route_id": ..., "reason": ..., "by": "operator"}: an operator's
#                     explicit choice (RT1), e.g. a same-family review when no other family has
#                     capacity. Only on the operator's instruction; the reason says which.
#                     Without it, a worker takes the operator's standing override for its task, goal or
#                     project (the most specific first) from ~/.config/hive/route-overrides.json, if any:
#                     {"tasks": {"<task>": {route_id, reason, by}}, "goals": {"<goal>": {...}},
#                      "projects": {"<project>": {...}}}.
#                     Reviews never do: RT4 (another family) stays theirs. A `reviews` entry there
#                     ({route_id, reason, by}) is the fallback when the router can't route a review now.
# Claude Code runs in print mode with auto permissions; Codex runs `exec`.
set -euo pipefail
source "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/paths.sh"
ROLE=$1 TASK=$2 ACTOR=$3 KICKOFF=$4 BASE=${5:-main}
# Ids go into paths, a Codex config override and an HTTP header: only the record's id syntax.
ID='^[a-z0-9][a-z0-9._-]{0,63}$'
[[ "$TASK" =~ $ID && "$ACTOR" =~ $ID && "$TASK" != *..* && "$ACTOR" != *..* ]] \
  || { echo "task and actor ids must match $ID" >&2; exit 2; }
case "$ROLE" in worker|reviewer) ;; *) echo "role must be worker or reviewer" >&2; exit 2 ;; esac
[[ "$BASE" =~ ^[A-Za-z0-9._/-]+$ && "$BASE" != -* ]] || { echo "bad base branch" >&2; exit 2; }
ROOT=$HIVE_WORK_DIR
CODE=$HIVE_DEFAULT_REPO   # the repository every task folder holds; others come as EXTRA_REPOS
DIR=$ROOT/$TASK; [ "$ROLE" = reviewer ] && DIR=$ROOT/$TASK-review
SEED_BUILD=${SEED_BUILD:-$ROOT/hbp-1-feasibility/$CODE/adapters/xmage-external-seat/.build}
KEY=$HIVE_CONFIG_DIR/agents/$ACTOR.key
[ -f "$KEY" ] || { echo "no key for $ACTOR" >&2; exit 2; }
# Where the attempt runs: `host`, as the operator's user, or `container`: its own rootless Podman
# container (PLAN Phase E 1; SPEC §6.6), holding only this task's folder, this actor's record and
# git keys, and the harness's credentials. Default: deploy/runtime. Reported to the router.
# A task folder keeps the runtime it was first launched with, so a supervisor restart doesn't move it.
RTF=$ROOT/.route/$(basename "$DIR")/runtime
RUNTIME=${ROUTE_RUNTIME:-$(cat "$RTF" 2>/dev/null || cat "$HIVE_DEPLOY_DIR/runtime" 2>/dev/null || echo host)}
case "$RUNTIME" in
  host) H=127.0.0.1 HP=$HIVE_GATEWAY_PORT ;;
  container)   # in a container, the record, model gateway and sshd are relayed to its own loopback
    H=127.0.0.1 HP=8470   # agent/hive-entry relays the record to 8470 in every container
    [ -S "$ROOT/.ports/record.sock" ] \
      || { echo "agent ports aren't up: systemctl --user start 1-hive-agent-ports" >&2; exit 2; }
    [ -f "$HIVE_CONFIG_DIR/agents/$ACTOR.ssh" ] && [ -f "$HIVE_CONFIG_DIR/agents/known_hosts" ] \
      || { echo "no git key for $ACTOR: the operator runs git/install.sh" >&2; exit 2; }
    case "$ACTOR" in reviewer.codex.*) ;; *)
      grep -q '[^[:space:]]' "$HIVE_CONFIG_DIR/claude-oauth-token" 2>/dev/null \
        || { echo "no ~/.config/hive/claude-oauth-token: the operator runs 'claude setup-token' and saves it there" >&2; exit 2; } ;;
    esac ;;
  *) echo "unknown runtime $RUNTIME (host or container)" >&2; exit 2 ;;
esac
mkdir -p "$(dirname "$RTF")"; echo "$RUNTIME" > "$RTF"

if [ ! -d "$DIR" ]; then
  mkdir -p "$DIR"
  git clone -q "$HIVE_WORKSPACE_REPO" "$DIR/workspace"
  if [ "$ROLE" = worker ]; then
    git clone -q -b "$BASE" "$HIVE_REPOS_DIR/$CODE.git" "$DIR/$CODE"
    git -C "$DIR/$CODE" checkout -q -b "hive/$TASK"
    # The result's base pin: where this task's change starts (hive-record SPEC §24.7).
    jq -n --arg r "$CODE" --arg c "$(git -C "$DIR/$CODE" rev-parse HEAD)" '{($r): $c}' > "$DIR/base.json"
  else
    # The task's code may live in another repo (e.g. the arena); then review $CODE main.
    git clone -q -b "hive/$TASK" "$HIVE_REPOS_DIR/$CODE.git" "$DIR/$CODE" 2>/dev/null \
      || git clone -q "$HIVE_REPOS_DIR/$CODE.git" "$DIR/$CODE"
  fi
  for R in ${EXTRA_REPOS:-}; do
    [[ "$R" =~ $ID ]] || { echo "bad repo name $R" >&2; exit 2; }
    if [ "$ROLE" = worker ]; then
      git clone -q "$HIVE_REPOS_DIR/$R.git" "$DIR/$R"
      git -C "$DIR/$R" checkout -q -b "hive/$TASK"
      jq --arg r "$R" --arg c "$(git -C "$DIR/$R" rev-parse HEAD)" '. + {($r): $c}' "$DIR/base.json" > "$DIR/base.json.tmp"
      mv "$DIR/base.json.tmp" "$DIR/base.json"
    else
      # No branch when the task left this repo unchanged (its code pin equals its base): review main.
      git clone -q -b "hive/$TASK" "$HIVE_REPOS_DIR/$R.git" "$DIR/$R" 2>/dev/null \
        || git clone -q "$HIVE_REPOS_DIR/$R.git" "$DIR/$R"
    fi
  done
  if [ -d "$SEED_BUILD" ]; then
    cp -a "$SEED_BUILD" "$DIR/$CODE/adapters/xmage-external-seat/.build"
  fi
  python3 - "$DIR" "$HIVE_DEPLOY_DIR/registry.json" "$CODE" ${EXTRA_REPOS:-} <<'EOF'
import json, sys
d = sys.argv[1]
reg = json.load(open(sys.argv[2]))
for name in ["workspace", *sys.argv[3:]]:
    reg["repositories"][name]["local_path"] = f"{d}/{name}"
json.dump(reg, open(f"{d}/registry.json", "w"), indent=2)
EOF
fi
sed "s#{DIR}#$DIR#g" "$KICKOFF" > "$DIR/KICKOFF.md"
git -C "$DIR/workspace" pull -q --ff-only || true
cd "$DIR"

# ---- host inputs: host files the operator granted the task's goal by approving it (inputs.py) -------------------
# One read-only copy per goal, the same for its workers and reviewers: linked as host-inputs, described at the end of
# KICKOFF.md, mounted read-only into the container below. Inputs that can't be granted stop the launch, with why.
INPUTS=$(python3 "$RUNTIME_DIR/inputs.py" stage "$TASK" --key "$KEY" --task-dir "$DIR") \
  || { echo "host inputs: not launching" >&2; exit 2; }
IDIR=$(jq -r '.dir // empty' <<<"$INPUTS")
IMNT=()
# One Hive R3: the hive's Atomspace view, read-only, when the host keeps one ($ROOT/.atoms, hive-atoms tail; the deploy
# gives group hive read access). Agents query it with hive-atoms (HIVE_ATOMS_TREE); it is a copy, never the authority.
[ -f "$ROOT/.atoms/manifest.json" ] && IMNT+=(-v "$ROOT/.atoms:/hive/atoms:ro" -e HIVE_ATOMS_TREE=/hive/atoms)
if [ -n "$IDIR" ]; then
  IMNT+=(-v "$IDIR:$IDIR:ro")
  echo "host inputs: $(jq -r '[.inputs[].name] | join(", ")' <<<"$INPUTS") ($IDIR)"
fi

# ---- route: ask the router which harness and model run this attempt ------------------
# Table deploy/route-table.yaml; pool usage and qualifications from deploy/route-sources.yaml.
# Every decision goes to $ROOT/route-log.jsonl (created in fixed mode); each attempt gets a
# manifest ($ROOT/.route/<folder>/<role>.<n>.attempt.json) so the router can check which model ran.
TABLE=$HIVE_DEPLOY_DIR/route-table.yaml
SOURCES=$HIVE_DEPLOY_DIR/route-sources.yaml
RLOG=$ROOT/route-log.jsonl
hr() { uv run -q --frozen --project "$HIVE_ROUTE_DIR" hive-route "$@"; }
[ -f "$RLOG" ] || hr mode fixed "$TABLE" --log "$RLOG" >/dev/null
# Earlier attempts' reported models against their routes: logs drift, demotes the route.
hr observe "$RLOG" "$ROOT/.route/*/*.attempt.json" --sources "$SOURCES" >&2 || true

# Attempt numbers count this role's earlier outputs, whatever harness wrote them.
if [ "$ROLE" = worker ]; then KIND=work; PREFIX=worker; OLD="worker-*.jsonl worker-*.log"
else KIND=review; PREFIX=review; OLD="codex-*.log review-*.jsonl review-*.log"; fi
n=$( (ls $OLD 2>/dev/null || true) | wc -l)
ATTEMPT=$TASK.$PREFIX.$n
REASON=${ROUTE_REASON:-new}; [ "$n" -gt 0 ] && [ -z "${ROUTE_REASON:-}" ] && REASON=restart

# This role's earlier attempts on the task, with their failure classes where known.
# Route state lives outside the agent's folder, so the agent doesn't edit what steers it.
RS=$ROOT/.route/$(basename "$DIR"); mkdir -p "$RS"
HIST=$RS/route-history.jsonl
[ -f "$HIST" ] || { [ -f "$DIR/route-history.jsonl" ] && cp "$DIR/route-history.jsonl" "$HIST"; touch "$HIST"; }
# A capacity failure holds its pool for this task until ROUTE_LIMITED_UNTIL (the provider's
# reset, if known) or for ROUTE_CAPACITY_HOLD seconds (default 3600): "out of credits" has no
# reset time, and without one the router would pick the same pool again. Tagged once, so a
# relaunch that the router makes wait doesn't push the hold back.
if [ -n "${ROUTE_LAST_CLASS:-}" ] && [ -s "$HIST" ] && ! tail -n 1 "$HIST" | jq -e .class >/dev/null; then
  LU=${ROUTE_LIMITED_UNTIL:-$(date -u -d "+${ROUTE_CAPACITY_HOLD:-3600} seconds" +%Y-%m-%dT%H:%M:%SZ)}
  { head -n -1 "$HIST"; tail -n 1 "$HIST" | jq -c --arg c "$ROUTE_LAST_CLASS" --arg lu "$LU" \
      '. + {class: $c} + (if $c == "capacity" then {limited_until: $lu} else {} end)'; } > "$HIST.tmp"
  mv "$HIST.tmp" "$HIST"
fi
HISTORY=$(jq -s -c '[.[] | select(.class) | {attempt, route_id, tier, pool, class, limited_until} | with_entries(select(.value != null))]' "$HIST")

OVR=$HIVE_CONFIG_DIR/route-overrides.json
if [ -z "${ROUTE_OVERRIDE:-}" ] && [ "$ROLE" = worker ] && [ -s "$OVR" ]; then
  TJ=$(HIVE_URL=$HIVE_URL HIVE_ID=$HIVE_ID HIVE_KEY_FILE=$KEY hive task "$TASK" 2>/dev/null)
  GOAL=$(jq -r '.task.goal // empty' <<<"$TJ") PROJ=$(jq -r '.task.project // empty' <<<"$TJ")
  ROUTE_OVERRIDE=$(jq -c --arg t "$TASK" --arg g "$GOAL" --arg p "$PROJ" \
    '.tasks[$t] // .goals[$g] // .projects[$p] // empty' "$OVR")
  [ -z "$ROUTE_OVERRIDE" ] || echo "operator override: $ROUTE_OVERRIDE"
fi

AUTHOR=null
if [ "$ROLE" = reviewer ]; then
  # The author is the task's latest worker attempt; before routing, the fixed work route.
  WEV=$(jq -c --arg t "$TASK" 'select(.type == "route.decided") | .data
    | select(.decision.task == $t and .decision.decision == "route" and (.decision.attempt | contains(".worker.")))' "$RLOG" | tail -1)
  WDEC=$(jq -c '.decision // empty' <<<"${WEV:-{\}}")
  # Without ROUTE_FACTS, the review inherits the facts supplied for the work.
  [ -n "${ROUTE_FACTS:-}" ] || ROUTE_FACTS=$(jq -c '.request.facts // {} | del(.kind)' <<<"${WEV:-{\}}")
  AUTHOR=$(uv run -q --frozen --project "$HIVE_ROUTE_DIR" python -c '
import json, sys
from hiveroute.table import load_table
t = load_table(sys.argv[1])
d = json.loads(sys.argv[2]) if sys.argv[2] else {}
rid = d.get("route_id") or t.data["fixed"]["work"]
print(json.dumps({"family": t.routes[rid]["family"], "tier": d.get("tier") or t.routes[rid]["tier"]}))' \
    "$TABLE" "$WDEC")
fi
# A high-stakes order asks for a higher review tier: "Review tier: strong" in the order file.
if [ "$ROLE" = reviewer ] && [ -z "${ROUTE_HINT:-}" ]; then
  ORDERS=$(grep -o "projects/[^ )\`]*/orders/[^ )\`]*\.md" KICKOFF.md | sort -u | sed "s#^#$DIR/workspace/#" || true)   # a kickoff may name no order
  RT=$(grep -h -o -i -E '^Review tier: *(light|standard|strong)' $ORDERS /dev/null 2>/dev/null \
       | head -1 | sed -E 's/.*: *//' | tr 'A-Z' 'a-z' || true)   # no such line: no hint
  [ -n "$RT" ] && ROUTE_HINT=$(jq -nc --arg t "$RT" '{tier: $t, reason: "the order asks for this review tier"}')
fi
# A work order states the task's facts on a line of its own, e.g.
#   Route facts: specification=explicit verification=independent scope=few consequence=reversible leverage=0
# (any fact may be `unknown`). ROUTE_FACTS in the environment wins (restarts pass it). A new
# task without either is refused, so no task runs on the strong default because its facts were
# forgotten; ROUTE_FACTS=none launches it without facts on purpose.
if [ "$ROLE" = worker ] && [ -z "${ROUTE_FACTS:-}" ]; then
  ORDERS=$(grep -o "projects/[^ )\`]*/orders/[^ )\`]*\.md" KICKOFF.md | sort -u | sed "s#^#$DIR/workspace/#" || true)   # a kickoff may name no order
  FL=$(grep -h -i -E '^Route facts:' $ORDERS /dev/null 2>/dev/null | head -1 | sed -E 's/^[^:]*: *//' || true)
  if [ -n "$FL" ]; then
    ROUTE_FACTS=$(python3 - "$FL" <<'EOF'
import json, sys
ok = {"specification": ("explicit", "partial", "goal_only"), "verification": ("independent", "weak", "none"),
      "scope": ("single", "few", "many"), "consequence": ("reversible", "costly")}
facts = {}
for item in sys.argv[1].replace(",", " ").split():
    k, _, v = item.partition("=")
    if v == "unknown" and (k in ok or k == "leverage"):
        continue
    if k in ok and v in ok[k]:
        facts[k] = v
    elif k == "leverage" and v.isdigit():
        facts[k] = int(v)
    else:
        sys.exit(f"Route facts: bad item {item!r}")
print(json.dumps(facts))
EOF
    ) || { echo "fix the order's Route facts line" >&2; exit 2; }
  elif [ "$REASON" = new ]; then
    echo "no route facts: add a 'Route facts:' line to the order (any fact may be unknown)," >&2
    echo "or set ROUTE_FACTS (ROUTE_FACTS=none to launch without facts)" >&2
    exit 2
  fi
fi
[ "${ROUTE_FACTS:-}" = none ] && ROUTE_FACTS='{}'
# The harnesses this actor can start, from the credentials it holds (hive-route rev 15, RT2), so the
# router never picks one it can't launch: Claude Code with the shared token; Codex only with a login
# of its own (the actor's OS user, else the operator's). E.g. when the Claude pool passes its soft
# threshold, a worker without a Codex login stays on Claude instead of failing every launch.
CAN=()
if grep -q '[^[:space:]]' "$HIVE_CONFIG_DIR/claude-oauth-token" 2>/dev/null; then
  mapfile -t CAN < <(grep -o 'harness: *claude-code[A-Za-z0-9_-]*' "$TABLE" | sed 's/harness: *//' | sort -u)
fi
AU0=hive-${ACTOR//./-}
if id "$AU0" >/dev/null 2>&1 && [ "$RUNTIME" = container ]; then
  sudo -n -u "$AU0" /usr/local/bin/hive-agent-podman unshare sh -c 'test -s "$HOME/.codex/auth.json"' 2>/dev/null && CAN+=(codex)
elif [ -s "$HOME/.codex/auth.json" ]; then
  CAN+=(codex)
fi
HARNESSES=$(printf '%s\n' "${CAN[@]}" | jq -R . | jq -s -c 'map(select(length > 0))')
# runtime: where the attempt runs, so the router's evidence from before and after Phase E
# (containers, a separate OS user) stays apart. Today agents run on the host as the operator's user.
# writer: who stated the facts (the order's author, cos, unless ROUTE_WRITER says otherwise), for
# the reader's disagreement report (hive-route ROUTING §4.8).
REQ=$(jq -n --arg t "$TASK" --arg a "$ATTEMPT" --arg r "$REASON" --arg k "$KIND" --arg rt "$RUNTIME" \
  --arg w "${ROUTE_WRITER:-cos}" \
  --argjson facts "${ROUTE_FACTS:-{\}}" --argjson hint "${ROUTE_HINT:-null}" \
  --argjson author "$AUTHOR" --argjson history "$HISTORY" --argjson override "${ROUTE_OVERRIDE:-null}" \
  --argjson harnesses "$HARNESSES" \
  '{task: $t, attempt: $a, reason: $r, runtime: $rt, writer: $w, facts: ({kind: $k} + $facts), tools_needed: true,
    harnesses: $harnesses}
   + (if $hint then {hint: $hint} else {} end) + (if $author then {author: $author} else {} end)
   + (if $override then {override: $override} else {} end)
   + (if ($history | length) > 0 then {history: $history} else {} end)')
# The task's text for the scorer and the reader: the kickoff and the order files it names.
{ cat KICKOFF.md; for f in $(grep -o "$DIR/workspace/[^ )\`]*/orders/[^ )\`]*\.md" KICKOFF.md | sort -u); do
    [ -f "$f" ] && { echo; echo "--- $f"; cat "$f"; }; done; } > route-task.md
RC=0; DEC=$(printf '%s' "$REQ" | hr decide "$TABLE" - --sources "$SOURCES" --log "$RLOG" --task-text route-task.md) || RC=$?
# The operator's standing review fallback (route-overrides.json `reviews`): when the router can't
# route a review now (wait or no_route, e.g. the other family is out of credits), take that route.
if [ "$RC" -ne 0 ] && [ "$ROLE" = reviewer ] && [ -z "${ROUTE_OVERRIDE:-}" ] && [ -s "$OVR" ] \
    && FB=$(jq -c '.reviews // empty' "$OVR") && [ -n "$FB" ]; then
  echo "router: $(jq -r .decision <<<"$DEC"); operator review fallback: $FB" >&2
  REQ=$(jq -c --argjson o "$FB" '. + {override: $o}' <<<"$REQ")
  RC=0; DEC=$(printf '%s' "$REQ" | hr decide "$TABLE" - --sources "$SOURCES" --log "$RLOG" --task-text route-task.md) || RC=$?
fi
# Summaries of new log entries go to the record (amendment A1) as the router's actor, in the
# background, once that actor is registered; output in $ROOT/route-record.log. Decisions carry
# their runtime (A4): until the operator has run deploy/apply-policy.sh for spec-v1.0-a4, the
# record refuses them and the sync waits at that entry, losing nothing.
RKEY=$HIVE_CONFIG_DIR/agents/router.key
# Only the deployment's own log is ever synced (a copy of this block run on a scratch log once
# posted test entries to the record).
if [ "$RLOG" = "$ROOT/route-log.jsonl" ] && [ -f "$RKEY" ] && HIVE_URL=$HIVE_URL HIVE_ID=$HIVE_ID HIVE_KEY_FILE=$RKEY hive actors 2>/dev/null \
    | jq -e 'any(.[]; .id == "router")' >/dev/null 2>&1; then
  ( HIVE_URL=$HIVE_URL HIVE_ID=$HIVE_ID HIVE_KEY_FILE=$RKEY HIVE_VIA=hive-route:router \
      nohup uv run -q --frozen --project "$HIVE_ROUTE_DIR" hive-route record --with-runtime "$RLOG" \
      >> "$ROOT/route-record.log" 2>&1 & )
fi
[ "$RC" -eq 0 ] || {
  echo "router: no route for this attempt" >&2
  printf '%s\n' "$DEC" | jq -c '{decision, wait_until, reasons: [.reasons[] | .rule + ": " + .note], rejected}' >&2
  exit 3; }
HARNESS=$(jq -r .harness <<<"$DEC") MODEL=$(jq -r .model <<<"$DEC") EFFORT=$(jq -r '.effort // empty' <<<"$DEC")
AGENT_MODEL=$MODEL   # the model itself, before a via_gateway route swaps MODEL for its alias (record A7, below)
echo "route: $(jq -r '"\(.route_id) (\(.model)\(if .effort then ", " + .effort else "" end)), tier \(.tier), mode \(.mode)"' <<<"$DEC")"
jq -c '{attempt, route_id, tier, pool}' <<<"$DEC" >> "$HIST"

# ---- skills (One Hive R4): the hive's registered skills for this role and harness ---------------------------
# Loaded into the folder on every attempt, so a restart gets the version registered now (hive-skills). The worker
# contract and its scripts are the hive-worker skill; WORKER-CONTRACT.md, review-wait.py and result-refs.sh in the
# folder point into it. Kept with the attempt ($RS/<role>.<n>.skills.json). A refusal stops the launch.
SKILLS=$(HIVE_SKILLS_REGISTRY=${HIVE_SKILLS_REGISTRY:-$HIVE_DEPLOY_DIR/skills.json} \
         "$RUNTIME_DIR/load-skills.sh" "$DIR" "$ROLE" "$HARNESS") || { echo "skills refused; not launching" >&2; exit 3; }
echo "skills: $(jq -r '[.skills[].name] | join(", ")' <<<"$SKILLS")$(jq -r 'if .set_digest then " (set " + .set_digest[7:19] + ")" else " (unregistered)" end' <<<"$SKILLS")"

# The record's SPEC §6.2: an actor re-declares when its configuration changes. When the
# router picks a different harness or model than the actor's current declaration, or the attempt
# runs in a different sandbox, the launcher re-declares it, signed with the actor's own key,
# before the attempt starts.
ROUTE_DESC=$(jq -r '"\(.route_id): \(.model)\(if .effort then " (" + .effort + ")" else "" end)"' <<<"$DEC")
case "$RUNTIME" in
  host) SANDBOX="none (operator user)" ;;
  container) id "hive-${ACTOR//./-}" >/dev/null 2>&1 \
      && SANDBOX="rootless container, OS user hive-${ACTOR//./-}; only record, model gateway and sshd reachable on the host" \
      || SANDBOX="rootless container, operator user" ;;
esac
CUR=$(HIVE_URL=$HIVE_URL HIVE_ID=$HIVE_ID HIVE_KEY_FILE=$KEY hive actors 2>/dev/null \
  | jq -c --arg a "$ACTOR" '.[] | select(.id == $a) | .declaration' 2>/dev/null || true)
if [ -n "$CUR" ] && [ "$(jq -r '.harness + "|" + .model_route + "|" + .sandbox' <<<"$CUR")" != "$HARNESS|$ROUTE_DESC|$SANDBOX" ]; then
  NEWDECL=$(jq -c --arg a "$ACTOR" --arg h "$HARNESS" --arg m "$ROUTE_DESC" --arg s "$SANDBOX" \
    '{actor_id: $a, declaration: (. + {harness: $h, model_route: $m, sandbox: $s})}' <<<"$CUR")
  HIVE_URL=$HIVE_URL HIVE_ID=$HIVE_ID HIVE_KEY_FILE=$KEY HIVE_VIA=launcher:$ACTOR \
    hive emit actor.declared --data "$NEWDECL" >/dev/null 2>&1 \
    && echo "declared: $ACTOR now $HARNESS, $ROUTE_DESC" \
    || echo "warning: couldn't re-declare $ACTOR as $HARNESS, $ROUTE_DESC" >&2
fi

# An attempt on a metered route (pay per call) gets its own gateway budget, attempt:<id>, so the
# pool's per-attempt limit stops it running over (the router only decides whether it fits).
AB=$(printf '%s' "$DEC" | hr attempt-budget "$TABLE" -)
if [ -n "$AB" ]; then
  GWMASTER=$(sed -n 's/^HIVE_GATEWAY_KEY=//p' "$HIVE_CONFIG_DIR/gateway.env")
  curl -s -m 20 -X POST http://127.0.0.1:4000/tag/new -H "Authorization: Bearer $GWMASTER" \
    -H 'Content-Type: application/json' -d "$AB" | jq -e '.tag // .message' >/dev/null 2>&1 \
    && echo "budget: $(jq -r '.name + " $" + (.max_budget|tostring)' <<<"$AB")" \
    || { echo "couldn't create the attempt's gateway budget; not launching" >&2; exit 3; }
  unset GWMASTER
fi

# Output names: worker-<n>.jsonl for Claude workers and codex-<n>.log for Codex reviewers,
# as before routing; otherwise <role>-<n>.<jsonl|log>.
case "$ROLE:$HARNESS" in
  worker:claude-code) OUT=$DIR/worker-$n.jsonl ;;
  reviewer:codex)     OUT=$DIR/codex-$n.log ;;
  *:claude-code*)     OUT=$DIR/$PREFIX-$n.jsonl ;;
  *)                  OUT=$DIR/$PREFIX-$n.log ;;
esac
printf '%s' "$DEC" | hr manifest - --cwd "$DIR" --output "$OUT" > "$RS/$PREFIX.$n.attempt.json"
printf '%s\n' "$SKILLS" > "$RS/$PREFIX.$n.skills.json"

# Subagents (hive-route §4.9): cheaper routes in the same pool the worker may hand subtasks to.
# One Claude Code agent file each, written fresh for every attempt (the route's may change).
rm -f "$DIR"/.claude/agents/route-*.md
SUBS=$(jq -c '.subagents // [] | .[]' <<<"$DEC")
if [ -n "$SUBS" ]; then
  mkdir -p "$DIR/.claude/agents"
  while read -r s; do
    SID=$(jq -r .route_id <<<"$s") SMODEL=$(jq -r .model <<<"$s")
    cat > "$DIR/.claude/agents/route-$SID.md" <<AGENT
---
name: $SID
description: A cheaper model ($SMODEL) for well-specified subtasks with a clear check, e.g. finding and reading code, running tests and summarizing failures, or a mechanical edit you have fully described. Not for design decisions or judging results.
model: $SMODEL
---
Do exactly the subtask you are given, in this task's folder. Don't commit, push or post to the record. Report what you did and what you found, briefly and precisely, with file paths and command output where they matter.
AGENT
  done <<<"$SUBS"
  cat >> KICKOFF.md <<KICK

## Subagents

To save the task's model for the parts that need it, you may hand well-specified subtasks to these subagents (the Agent tool, by name): $(jq -r '[.subagents[] | "\(.route_id) (\(.model))"] | join(", ")' <<<"$DEC"). Good uses: finding and reading code, running tests and summarizing failures, a mechanical edit you have fully described. Keep planning, design decisions and judging results yourself; you remain responsible for the result.
KICK
  echo "subagents: $(jq -r '[.subagents[].route_id] | join(", ")' <<<"$DEC")"
fi

# Record A7 (hive-record 1.5.1): `hive emit` names the model that wrote a question, report, result or review, from
# the attempt's Claude Code stream-json log (the message that ran it), else the model the harness was started with.
MODELENV=(HIVE_MODEL="$AGENT_MODEL")
case "$HARNESS" in claude-code*) MODELENV+=(HIVE_MODEL_STREAM="$OUT") ;; esac

# ---- the attempt's own tools (task-tools/), first on its PATH through hive.env ------------------------------------
# `hive` attaches the cost of this actor's attempts since its last report to task.reported, task.result_posted and
# review.recorded (record Part II's ext.cost: tokens and wall-clock time from the harness's logs, hive_cost.py); it
# reads which attempts are whose from .hive-task/attempts.jsonl. A worker on Claude Code also gets the notes the chief
# of staff or the operator leave on its task (task.noted, record A8) through a hook (notes-hook.py), at the start of
# its session and after its tool calls. Copied fresh at every launch, so a restart runs the current version.
TT=$DIR/.hive-task
mkdir -p "$TT/bin"
cp "$RUNTIME_DIR/task-tools/hive" "$RUNTIME_DIR/task-tools/hive_cost.py" "$RUNTIME_DIR/task-tools/auto_cause.py" \
   "$RUNTIME_DIR/task-tools/notes-hook.py" "$RUNTIME_DIR/task-tools/review-finish.sh" "$TT/bin/"
chmod 0755 "$TT/bin/hive" "$TT/bin/notes-hook.py" "$TT/bin/review-finish.sh"
# A reviewer on Claude Code runs through review-finish.sh: a session that ends without a verdict on the record is
# resumed once and asked to record the verdict it reached, instead of the whole review being redone.
FINISH=(); [ "$ROLE" = reviewer ] && FINISH=("$TT/bin/review-finish.sh" "$OUT")
jq -nc --arg a "$ACTOR" --arg r "$ROLE" --arg h "$HARNESS" --arg o "$OUT" --arg n "$ATTEMPT" --argjson s "$(date +%s)" \
  '{actor: $a, role: $r, harness: $h, output: $o, attempt: $n, started: $s}' >> "$TT/attempts.jsonl"
if [ "$ROLE" = worker ]; then
  case "$HARNESS" in claude-code*)
    mkdir -p "$DIR/.claude"
    python3 - "$DIR/.claude/settings.json" "$TT/bin/notes-hook.py" <<'EOF'
import json, shlex, sys
path, hook = sys.argv[1], sys.argv[2]
try:
    s = json.load(open(path))
except (OSError, ValueError):
    s = {}
s = s if isinstance(s, dict) else {}
hooks = s.get("hooks") if isinstance(s.get("hooks"), dict) else {}
mine = {"type": "command", "command": "python3 " + shlex.quote(hook), "timeout": 45}
for event, extra in (("SessionStart", {}), ("PostToolUse", {"matcher": "*"})):
    hooks[event] = [g for g in hooks.get(event) or [] if hook not in json.dumps(g)] + [{**extra, "hooks": [mine]}]
s["hooks"] = hooks
json.dump(s, open(path, "w"), indent=2)
EOF
    ;;
  esac
fi

cat > "$DIR/hive.env" <<EOF
export HIVE_URL=http://$H:$HP HIVE_ID=$HIVE_ID HIVE_KEY_FILE=$KEY HIVE_VIA=$HARNESS:$ACTOR
export HIVE_ACTOR=$ACTOR HIVE_TASK=$TASK HIVE_TASK_DIR=$DIR
export HIVEPIN_REPOSITORY_REGISTRY_PATH=$DIR/registry.json
export PATH=$TT/bin:$LOCAL_BIN:\$PATH
export $(printf '%q ' "${MODELENV[@]}")
EOF

# ---- launch ---------------------------------------------------------------------------
# Reviews are capped at 90 minutes; work is not.
CAP=(); [ "$ROLE" = reviewer ] && CAP=(timeout --kill-after=30s 90m)
# A via_gateway route (e.g. SingularityCompute) goes through the hive gateway (deploy/gateway-up.sh),
# asking for the route's alias, its route_id.
GW=(); GWENV=()
if [ "$(jq -r '.via_gateway // false' <<<"$DEC")" = true ]; then
  GWURL=http://$H:4000
  # The worker key only calls models; the gateway's master key never reaches an agent.
  HIVE_GATEWAY_KEY=$(sed -n 's/^HIVE_WORKER_KEY=//p' "$HIVE_CONFIG_DIR/gateway.env")
  MODEL=$(jq -r .route_id <<<"$DEC")
  case "$HARNESS" in
    # Spend in the gateway is tagged by task and attempt, as well as by pool, tier and route.
    claude-code|claude-code-allowlist) GWENV=(ANTHROPIC_BASE_URL="$GWURL" ANTHROPIC_AUTH_TOKEN="$HIVE_GATEWAY_KEY" ANTHROPIC_API_KEY=
                        ANTHROPIC_CUSTOM_HEADERS="x-litellm-tags: task:$TASK,attempt:$ATTEMPT") ;;
    codex) GWENV=(HIVE_GATEWAY_KEY="$HIVE_GATEWAY_KEY")
           GW=(-c 'model_providers.hivegw.name="hive gateway"' -c "model_providers.hivegw.base_url=\"$GWURL/v1\""
               -c "model_providers.hivegw.http_headers={\"x-litellm-tags\"=\"task:$TASK,attempt:$ATTEMPT\"}"
               -c 'model_providers.hivegw.env_key="HIVE_GATEWAY_KEY"' -c 'model_providers.hivegw.wire_api="responses"'
               -c 'model_provider="hivegw"') ;;
  esac
fi
ALLOWLIST=$HIVE_DEPLOY_DIR/review-allowlist.json
if [ "$RUNTIME" = host ]; then
  RUN=(env "${GWENV[@]}" "${MODELENV[@]}" "${CAP[@]}")
  WSDIR=(--add-dir "$HIVE_WORKSPACE_REPO")   # codex: the workspace remote
else
  A=$HIVE_CONFIG_DIR/agents
  CNAME=hive-$(tr . - <<<"$ATTEMPT")
  # The actor's own OS user (agent-users.sh; SPEC §6.6), when it exists: its rootless Podman
  # runs the container, so an escape lands as that unprivileged user. Otherwise the operator's.
  AU=hive-${ACTOR//./-}
  if id "$AU" >/dev/null 2>&1; then
    P=(sudo -n -u "$AU" /usr/local/bin/hive-agent-podman)
    # The image, copied into the user's storage when it differs from the operator's build.
    WANT=$(podman image inspect --format '{{.Id}}' localhost/1hive-agent:latest)
    if [ "$("${P[@]}" image inspect --format '{{.Id}}' localhost/1hive-agent:latest 2>/dev/null)" != "$WANT" ]; then
      echo "copying the agent image to $AU"
      podman save localhost/1hive-agent:latest | "${P[@]}" load -q >/dev/null
    fi
    # Only this task's folder: the user may enter and change it; what it creates stays the operator's too.
    # Files the agent created are its own (and already carry the default ACL): skip those.
    setfacl -R -m "u:$AU:rwX,d:u:$AU:rwX,d:u:$USER:rwX" "$DIR" 2>/dev/null || true
  else
    P=(podman)
  fi
  # Keys and settings reach the container as the user's Podman secrets, read-only, never as host
  # paths it could read itself. Recreated at each launch, so a rotated key takes effect.
  # Named per attempt, so attempts running at once don't share one; those of ended attempts go.
  RUNNING=$("${P[@]}" ps --format '{{.Names}}')
  for old in $("${P[@]}" secret ls --format '{{.Name}}' | grep '^hive-' || true); do
    grep -qxF "${old%.*}" <<<"$RUNNING" || "${P[@]}" secret rm "$old" >/dev/null 2>&1 || true
  done
  SEC=()
  secret() {   # secret <name> <file> <podman --secret options after the name>
    "${P[@]}" secret rm "$CNAME.$1" >/dev/null 2>&1 || true
    # Piped: sudo (use_pty) doesn't pass a redirected file through as stdin.
    cat "$2" | "${P[@]}" secret create "$CNAME.$1" - >/dev/null
    SEC+=(--secret "$CNAME.$1,$3")
  }
  secret key "$KEY" "type=mount,target=$KEY,mode=0400"
  secret ssh "$A/$ACTOR.ssh" "type=mount,target=/root/.ssh/id_ed25519,mode=0400"
  secret known-hosts "$A/known_hosts" "type=mount,target=/root/.ssh/known_hosts,mode=0444"
  secret allowlist "$ALLOWLIST" "type=mount,target=$ALLOWLIST,mode=0444"
  # Clones' remotes are the bare repositories' host paths; in the container, git reaches them
  # over SSH as this actor (git/hive-git-shell, whose pre-receive hook limits its pushes).
  # The task folder's files belong to the operator's user, which the container doesn't map.
  # The registry's fetch URLs are file:// URLs of the same paths (hive-pin checks publication there), so
  # they take the same route; without it every pin minted in a container failed REMOTE_UNAVAILABLE (as cos.sh).
  CENV=(-e GIT_CONFIG_COUNT=3 -e "GIT_CONFIG_KEY_0=url.ssh://$USER@$H$HIVE_REPOS_DIR/.insteadOf"
        -e "GIT_CONFIG_VALUE_0=$HIVE_REPOS_DIR/" -e GIT_CONFIG_KEY_1=safe.directory -e 'GIT_CONFIG_VALUE_1=*'
        -e "GIT_CONFIG_KEY_2=url.ssh://$USER@$H$HIVE_REPOS_DIR/.insteadOf" -e "GIT_CONFIG_VALUE_2=file://$HIVE_REPOS_DIR/"
        -e "GIT_AUTHOR_NAME=$ACTOR" -e "GIT_AUTHOR_EMAIL=$ACTOR@1-hive.invalid"
        -e "GIT_COMMITTER_NAME=$ACTOR" -e "GIT_COMMITTER_EMAIL=$ACTOR@1-hive.invalid")
  for kv in "${GWENV[@]}" "${MODELENV[@]}"; do CENV+=(-e "$kv"); done
  CRED=()
  case "$HARNESS" in
    claude-code*)
      # A long-lived token (`claude setup-token`), not the operator's own login, whose refresh
      # would race the host's.
      [ "${#GWENV[@]}" -eq 0 ] && secret claude-token "$HIVE_CONFIG_DIR/claude-oauth-token" \
        "type=env,target=CLAUDE_CODE_OAUTH_TOKEN" ;;
    codex)
      if [ "${P[0]}" = sudo ]; then
        # The actor user's own Codex login (deploy/README.md), never the operator's.
        "${P[@]}" unshare sh -c 'test -s "$HOME/.codex/auth.json"' \
          || { echo "$AU has no Codex login: see deploy/README.md, 'Container runtime'" >&2
               sed -i '$d' "$HIST"; exit 3; }   # never launched: not an attempt
        CRED=(-v "/var/lib/1hive-agents/$AU/.codex:/root/.codex")
      else
        CRED=(-v "$HOME/.codex:/root/.codex")   # the operator's login, refreshed in place
      fi ;;
  esac
  # The host's GPU, when the hive asks for it: deploy/gpu (or HIVE_TASK_GPU) names the devices, e.g.
  # `all`, passed in through the NVIDIA container toolkit's CDI spec (`nvidia-ctk cdi generate`):
  # device nodes, driver libraries and nvidia-smi. With no spec on the host, it launches without one.
  GPU=(); GPUSEL=${HIVE_TASK_GPU:-$(tr -d '[:space:]' < "$HIVE_DEPLOY_DIR/gpu" 2>/dev/null)}
  if [ -n "$GPUSEL" ] && [ "$GPUSEL" != off ]; then
    if ! grep -qsE 'kind"?: *"?nvidia\.com/gpu' /etc/cdi/*.yaml /etc/cdi/*.json /var/run/cdi/*.yaml /var/run/cdi/*.json; then
      echo "warning: the hive asks for the GPU ($GPUSEL) but the host has no NVIDIA CDI spec in /etc/cdi or /var/run/cdi (nvidia-ctk cdi generate): launching without it" >&2
    elif command -v nvidia-smi >/dev/null && ! GPUERR=$(timeout 20 nvidia-smi -L 2>&1); then
      # A broken driver (e.g. unattended-upgrades put new userspace over the loaded kernel module: "Driver/library
      # version mismatch", nvidia-persistenced stopped) makes crun refuse the container, and every attempt dies at
      # launch with no output. Launch without the GPU instead and say why; a reboot brings it back.
      echo "warning: the hive asks for the GPU ($GPUSEL) but the host's NVIDIA driver doesn't work (nvidia-smi: $(echo "$GPUERR" | head -1)): launching without it until it is fixed (usually a reboot)" >&2
    else
      GPU=(--device "nvidia.com/gpu=$GPUSEL")
    fi
  fi
  CAPC=(); [ "$ROLE" = reviewer ] && CAPC=(--timeout 5400)
  RUN=("${P[@]}" run --rm -i --name "$CNAME" --init "${CAPC[@]}"   # -i: codex reads its prompt on stdin
       # No route to the host's loopback (its Postgres, everything else): only the record, model
       # gateway and sshd, through agent-ports.py's sockets, relayed by the image's hive-entry.
       # keep-groups: the agent user's group `hive` opens the sockets' directory.
       --network slirp4netns -v "$ROOT/.ports:/run/hive-ports:ro" --group-add keep-groups
       --device /dev/fuse --device /dev/net/tun "${GPU[@]}"
       # Capabilities over the container's own namespaces only (rootless: nothing beyond its user
       # on the host). Nested Podman needs them for bridge networks (netavark enters the netns it
       # creates), e.g. mtg-player's human-play sandbox (cp-1-quickstart).
       --cap-add NET_ADMIN --cap-add NET_RAW --cap-add SYS_ADMIN
       --security-opt label=disable --security-opt seccomp=unconfined --security-opt 'unmask=/proc/*'
       -v "$DIR:$DIR" "${IMNT[@]}" -w "$DIR" "${SEC[@]}" "${CRED[@]}" "${CENV[@]}" localhost/1hive-agent:latest)
  WSDIR=()
  # The supervisor stops it by name, as its user ("-" for the operator's).
  echo "$([ "${P[0]}" = sudo ] && echo "$AU" || echo -) $CNAME" > "$RS/$PREFIX.$n.container"
fi
case "$HARNESS" in
  claude-code)
    # Print mode, not --bg: nothing can wait on a permission prompt overnight.
    # A refused action is returned to the agent, which takes another route.
    nohup "${RUN[@]}" "${FINISH[@]}" claude -p --model "$MODEL" ${EFFORT:+--effort "$EFFORT"} --permission-mode auto \
      --output-format stream-json --verbose "$(cat KICKOFF.md)" > "$OUT" 2> "${OUT%.*}.err" &
    echo "$!" > "$RS/$PREFIX.$n.pid"   # the supervisor finds the attempt's process here
    echo "pid:$! log $OUT ($RUNTIME)" ;;
  claude-code-allowlist)
    # No model judges this route's actions (its own model would, in auto mode): a fixed allow list,
    # everything else denied (deploy/review-allowlist.json; table v14).
    nohup "${RUN[@]}" "${FINISH[@]}" claude -p --model "$MODEL" ${EFFORT:+--effort "$EFFORT"} --permission-mode dontAsk \
      --settings "$ALLOWLIST" \
      --output-format stream-json --verbose "$(cat KICKOFF.md)" > "$OUT" 2> "${OUT%.*}.err" &
    echo "$!" > "$RS/$PREFIX.$n.pid"
    echo "pid:$! log $OUT ($RUNTIME)" ;;
  codex)
    # The prompt is piped, not redirected: see the secrets above.
    cat KICKOFF.md | nohup "${RUN[@]}" codex exec --approve-for-me --skip-git-repo-check --cd "$DIR" "${GW[@]}" \
      -m "$MODEL" ${EFFORT:+-c model_reasoning_effort="$EFFORT"} \
      "${WSDIR[@]}" --output-last-message "$DIR/codex-last-message.md" \
      - > "$OUT" 2>&1 &
    echo "$!" > "$RS/$PREFIX.$n.pid"   # the supervisor finds the attempt's process here
    echo "codex pid $! log $OUT ($RUNTIME)" ;;
  *) echo "router chose harness $HARNESS, which this launcher can't start" >&2; exit 3 ;;
esac
