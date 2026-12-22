#!/usr/bin/env bash
# The chief of staff in its own container, or as its own Unix user (HIVE_CONTAINER_RUNTIME=none, below)
# (1-hive PLAN, Phase E item 4; docs/chief-of-staff.md).
#
#   cos.sh run      the container, in the foreground: cos's Claude Code session in tmux
#                   (the 1-hive-cos user service runs this)
#   cos.sh attach   the operator's terminal on that session (`op cos`; detach: Ctrl-b d)
#   cos.sh chat     one message on stdin, cos's reply on stdout (the Telegram bridge's --chat-cmd).
#                   A separate, continuing conversation in /cos/chat, sharing the same record and files.
#   cos.sh stop
#
# The container runs as OS user hive-cos (agent-users.sh). It holds only:
# - cos's record key and git key, and the Claude token, as Podman secrets;
# - ~/work/1hive/cos, mounted at /cos: its workspace clone, its Claude Code state, and
#   CLAUDE.md (docs/chief-of-staff.md);
# - the record, model gateway and sshd, through agent-ports.py's sockets.
# The registry's file:// fetch URLs reach the host's repositories over sshd, as cos's git does
# (hive-pin refuses a user name in a registry URL, so git rewrites them instead).
# Its MCP server `hive` is hive-mcp.py, installed in the image.
set -euo pipefail
source "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/paths.sh"
U=hive-cos NAME=cos
# HIVE_CONTAINER_RUNTIME=podman (1-hive: the agent user's rootless Podman, keys as secrets), docker
# (plain docker as this user, keys bind-mounted read-only, the Claude token from an env file), or none:
# no container, cos's session runs as the calling user (a Unix user of its own, e.g. `cos` on vm2),
# with its keys in COS_KEY_DIR and its MCP server on COS_MCP_PYTHON (a Python with mcp>=2,<3).
RT=${HIVE_CONTAINER_RUNTIME:-podman}
if [ "$RT" = docker ]; then P=(docker); else P=(sudo -n -u "$U" /usr/local/bin/hive-agent-podman); fi
D=${COS_DIR:-$HIVE_WORK_DIR/cos} A=${COS_KEY_DIR:-$HIVE_CONFIG_DIR/agents}
MODEL=${COS_MODEL:-claude-opus-5-5}
GIT_USER=${COS_GIT_USER:-$USER}   # the host user cos's git reaches over sshd (vm2: hive, whose shell is git-shell)
CLAUDE="claude --model $MODEL --permission-mode auto --mcp-config /cos/mcp.json"
CLAUDE_P=$CLAUDE   # headless calls (chat); setup may route them through claude-failover.sh

setup() {
  [ "$RT" != podman ] || id "$U" >/dev/null 2>&1 || { echo "no OS user $U: sudo $RUNTIME_DIR/agent-users.sh cos" >&2; exit 2; }
  mkdir -p "$D/chat" "$D/.claude-state" "$D/followups"
  # Files to send in a chat reply ([[file: /cos/outbox/…]]): the bridge reads them here (hive-bridge HIVE_COS_OUTBOX).
  # Without a container, cos's folder may be private to it and the hive sets its own outbox (proto-hive: up.sh).
  [ "$RT" = none ] || mkdir -p "$D/outbox"
  [ -d "$D/workspace/.git" ] || git clone -q "$HIVE_WORKSPACE_REPO" "$D/workspace"
  cp "${COS_ROLE_DOC:-$RUNTIME_DIR/docs/chief-of-staff.md}" "$D/CLAUDE.md"   # the role: 1-hive's, or e.g. docs/chief-of-staff-proto-hive.md
  if [ "$RT" = none ]; then
    printf '{"mcpServers": {"hive": {"command": "%s", "args": ["%s"]}}}\n' "$COS_MCP_PYTHON" "$RUNTIME_DIR/hive-mcp.py" > "$D/mcp.json"
    jq --arg ws "$D/workspace" '.repositories.workspace.local_path = $ws' "$HIVE_DEPLOY_DIR/registry.json" > "$D/registry.json"
    CLAUDE="claude --model $MODEL --permission-mode auto --mcp-config $D/mcp.json"
    export HIVE_KEY_FILE=$A/cos.key HIVE_VIA=claude-code:cos HIVEPIN_REPOSITORY_REGISTRY_PATH=$D/registry.json \
      HIVEPIN_CACHE_DIRECTORY=$D/.pincache CLAUDE_CONFIG_DIR=$D/.claude-state TZ=${COS_TZ:-CST6} DISABLE_AUTOUPDATER=1 \
      GIT_AUTHOR_NAME=cos GIT_AUTHOR_EMAIL=cos@$HIVE_ID.invalid GIT_COMMITTER_NAME=cos GIT_COMMITTER_EMAIL=cos@$HIVE_ID.invalid
    # Claude's credential: a token file, and/or claude.env (KEY=value lines, e.g. ANTHROPIC_BASE_URL and
    # ANTHROPIC_AUTH_TOKEN for a gateway that holds the account's login).
    if [ -s "$A/claude-oauth-token" ]; then CLAUDE_CODE_OAUTH_TOKEN=$(cat "$A/claude-oauth-token"); export CLAUDE_CODE_OAUTH_TOKEN; fi
    # More accounts (claude-oauth-token.2, .3, ...: in order of preference): headless calls (chat) move to the next
    # when one is at its usage limit (claude-failover.sh), and the session (run) starts on the first that isn't limited.
    TF="$A/claude-oauth-token"
    for n in 2 3 4 5 6 7 8 9; do [ -s "$A/claude-oauth-token.$n" ] && TF="$TF $A/claude-oauth-token.$n"; done
    if [ "$TF" != "$A/claude-oauth-token" ]; then
      export CLAUDE_TOKEN_FILES="$TF" CLAUDE_FAILOVER_STATE=$D/.claude-failover
      CLAUDE_CODE_OAUTH_TOKEN=$(tr -d '[:space:]' < "$("$RUNTIME_DIR/claude-failover.sh" --pick)"); export CLAUDE_CODE_OAUTH_TOKEN
    fi
    # One account or more, chat goes through claude-failover.sh: it reports the model that answered (cos.sh chat).
    CLAUDE_P="$RUNTIME_DIR/claude-failover.sh --model $MODEL --permission-mode auto --mcp-config $D/mcp.json"
    if [ -s "$A/claude.env" ]; then set -a; . "$A/claude.env"; set +a; fi
    return
  fi
  printf '%s\n' '{"mcpServers": {"hive": {"command": "/opt/hive-mcp/venv/bin/python", "args": ["/opt/hive-mcp/hive-mcp.py"]}}}' > "$D/mcp.json"
  jq '.repositories.workspace.local_path = "/cos/workspace"' "$HIVE_DEPLOY_DIR/registry.json" > "$D/registry.json"
  # Files cos created are its own (and already carry the default ACL): skip those.
  setfacl -R -m "u:$U:rwX,d:u:$U:rwX,d:u:$USER:rwX" "$D" 2>/dev/null || true
  if [ "$RT" = docker ]; then
    # Docker has no secrets outside swarm: mount the key files read-only, pass the token from an env file.
    CREDS=(-v "$A/cos.key:/keys/cos.key:ro" -v "$A/cos.ssh:/root/.ssh/id_ed25519:ro"
           -v "$A/known_hosts:/root/.ssh/known_hosts:ro" --env-file "$D/.claude-token.env")
    ( umask 077; printf 'CLAUDE_CODE_OAUTH_TOKEN=%s\n' "$(cat "$HIVE_CONFIG_DIR/claude-oauth-token")" > "$D/.claude-token.env" )
    NET=(--add-host host.docker.internal:host-gateway)
    return
  fi
  local want; want=$(podman image inspect --format '{{.Id}}' localhost/1hive-agent:latest)
  if [ "$("${P[@]}" image inspect --format '{{.Id}}' localhost/1hive-agent:latest 2>/dev/null)" != "$want" ]; then
    podman save localhost/1hive-agent:latest | "${P[@]}" load -q >/dev/null
  fi
  secret() {   # piped: sudo (use_pty) doesn't pass a redirected file through as stdin
    "${P[@]}" secret rm "cos.$1" >/dev/null 2>&1 || true
    cat "$2" | "${P[@]}" secret create "cos.$1" - >/dev/null
  }
  secret key "$A/cos.key"
  secret ssh "$A/cos.ssh"
  secret known-hosts "$A/known_hosts"
  secret claude-token "$HIVE_CONFIG_DIR/claude-oauth-token"
  CREDS=(--secret "cos.key,type=mount,target=/keys/cos.key,mode=0400"
         --secret "cos.ssh,type=mount,target=/root/.ssh/id_ed25519,mode=0400"
         --secret "cos.known-hosts,type=mount,target=/root/.ssh/known_hosts,mode=0444"
         --secret "cos.claude-token,type=env,target=CLAUDE_CODE_OAUTH_TOKEN")
  NET=(--network slirp4netns --group-add keep-groups)
}

case "${1:-}" in
  run)
    setup
    if [ "$RT" = none ]; then
      # The session runs in $D/main, not $D: without a container, $D is usually cos's home folder, and Claude Code
      # keeps "trust this folder" for a home folder only for that session, so every restart (a reboot) left the
      # session stuck at the question. A subfolder's answer is kept (once, in CLAUDE_CONFIG_DIR); the role
      # ($D/CLAUDE.md) still applies there, as it does to chat in $D/chat.
      mkdir -p "$D/main"; cd "$D/main"; tmux kill-session -t cos 2>/dev/null || true
      tmux new-session -d -s cos -x 200 -y 50 -c "$D/main" "$CLAUDE --continue || $CLAUDE"
      exec bash -c 'while tmux has-session -t cos 2>/dev/null; do sleep 15; done'
    fi
    "${P[@]}" rm -f "$NAME" >/dev/null 2>&1 || true
    # One Hive R3: the Atomspace view, read-only, when the host keeps one (hive-atoms tail into $HIVE_WORK_DIR/.atoms).
    ATOMS=(); [ -f "$HIVE_WORK_DIR/.atoms/manifest.json" ] && ATOMS=(-v "$HIVE_WORK_DIR/.atoms:/hive/atoms:ro" -e HIVE_ATOMS_TREE=/hive/atoms)
    exec "${P[@]}" run --rm --name "$NAME" --init "${NET[@]}" \
      -v "$HIVE_WORK_DIR/.ports:/run/hive-ports:ro" "${ATOMS[@]}" \
      -v "$D:/cos" -w /cos "${CREDS[@]}" \
      -e HIVE_URL=http://127.0.0.1:8470 -e "HIVE_ID=$HIVE_ID" -e HIVE_KEY_FILE=/keys/cos.key \
      -e HIVE_VIA=claude-code:cos -e HIVEPIN_REPOSITORY_REGISTRY_PATH=/cos/registry.json \
      -e CLAUDE_CONFIG_DIR=/cos/.claude-state -e "TZ=${COS_TZ:-CST6}" \
      -e GIT_CONFIG_COUNT=3 -e "GIT_CONFIG_KEY_0=url.ssh://$GIT_USER@127.0.0.1$HIVE_REPOS_DIR/.insteadOf" \
      -e "GIT_CONFIG_VALUE_0=$HIVE_REPOS_DIR/" -e GIT_CONFIG_KEY_1=safe.directory -e 'GIT_CONFIG_VALUE_1=*' \
      -e "GIT_CONFIG_KEY_2=url.ssh://$GIT_USER@127.0.0.1$HIVE_REPOS_DIR/.insteadOf" \
      -e "GIT_CONFIG_VALUE_2=file://$HIVE_REPOS_DIR/" \
      -e GIT_AUTHOR_NAME=cos -e "GIT_AUTHOR_EMAIL=cos@$HIVE_ID.invalid" \
      -e GIT_COMMITTER_NAME=cos -e "GIT_COMMITTER_EMAIL=cos@$HIVE_ID.invalid" \
      localhost/1hive-agent:latest bash -c \
      "tmux new-session -d -s cos -x 200 -y 50 -c /cos '$CLAUDE --continue || $CLAUDE'
       while tmux has-session -t cos 2>/dev/null; do sleep 15; done" ;;
  attach)
    [ "$RT" = none ] && exec tmux attach -t cos
    exec "${P[@]}" exec -it "$NAME" tmux attach -t cos ;;
  chat)
    msg=$(cat)
    [ -n "$msg" ] || exit 0
    if [ "$RT" = none ]; then setup >/dev/null; cd "$D/chat"; P=(env); fi
    # Continue the chat conversation; the first message starts it. A turn is stopped
    # inside the container after 15 minutes (killing the host side leaves it running),
    # and a stopped turn isn't retried as a new conversation.
    # The reply's first line is "[[model: <model>]]" when the call said which model wrote it (claude-result.py);
    # the Telegram bridge shows it as "[<model>]" and `op chat` prints it as is.
    T="timeout -k 10 900"
    tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
    ask() {   # $@: extra claude args; the reply's text on stdout, the model in $tmp/model
      local rc=0
      if [ "$RT" = none ]; then   # claude-failover.sh parses and writes the model
        printf '%s' "$msg" | CLAUDE_FAILOVER_MODEL_FILE=$tmp/model "${P[@]}" $T $CLAUDE_P -p "$@" 2>/dev/null || rc=$?
        return $rc
      fi
      printf '%s' "$msg" | "${P[@]}" exec -i -w /cos/chat "$NAME" $T $CLAUDE_P -p "$@" \
        --output-format stream-json --verbose > "$tmp/raw" 2>/dev/null || rc=$?
      python3 "$RUNTIME_DIR/claude-result.py" "$tmp/raw" --model-file "$tmp/model" || true
      return $rc
    }
    rc=0
    ask --continue > "$tmp/reply" || rc=$?
    if [ "$rc" = 124 ] || [ "$rc" = 137 ]; then
      rm -f "$tmp/model"; echo "(stopped after 15 minutes without a reply)" > "$tmp/reply"
    elif [ "$rc" != 0 ]; then
      rm -f "$tmp/model"; ask > "$tmp/reply" || true
    fi
    [ -s "$tmp/model" ] && printf '[[model: %s]]\n' "$(head -1 "$tmp/model")"
    cat "$tmp/reply" ;;
  stop)
    [ "$RT" = none ] && exec tmux kill-session -t cos
    "${P[@]}" stop -t 10 "$NAME" ;;
  *) sed -n '2,10p' "$0" >&2; exit 2 ;;
esac
