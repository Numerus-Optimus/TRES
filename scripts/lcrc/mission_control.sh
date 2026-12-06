#!/bin/sh
# Mission Control on a cluster, for one person: your own helper on a login node (as you, with your
# own token), reached through your own ssh connection and a port on your own machine
# (plans/frontend.md, "Collaborators"). Run it on your workstation or laptop:
#
#   scripts/lcrc/mission_control.sh CHECKOUT [POOLS_DIR] [HOST] [PORT]
#
#   CHECKOUT   the TRES checkout on the cluster, e.g. /lcrc/project/<project>/tres/TRES (a shared,
#              group-readable one, or your own clone)
#   POOLS_DIR  the folder of pools to show, e.g. /lcrc/project/<project>/tres/pools (pools shared
#              with your group are read and changed as yours)
#   HOST       your ssh host for the cluster, an alias with a ControlMaster (default: improv)
#   PORT       the port on this machine your browser uses (default: 8800)
#
# Open the connection first, in another terminal (`ssh improv`); this script never logs in. It
# starts the helper there if it is not running (--ensure: it stays, and exits after a day without
# a request), forwards PORT to its socket, and prints the link. Never shares anyone's token.
set -eu
CHECKOUT=${1:?give the TRES checkout on the cluster}
POOLS=${2:-}
HOST=${3:-improv}
PORT=${4:-8800}
if ! ssh -O check "$HOST" 2>/dev/null; then
  echo "no open ssh connection to $HOST: run \`ssh $HOST\` in another terminal first" >&2
  exit 1
fi
extra=""
[ -n "$POOLS" ] && extra="--pools-dir '$POOLS' --new-pools-dir '$POOLS'"   # new pools go there too (shared with the group)
SETUP=${TRES_REMOTE_SETUP:-module load miniforge3/25.3.0}                  # how the cluster's python3 is found
out=$(ssh -o BatchMode=yes "$HOST" "bash -lc \"cd '$CHECKOUT' && $SETUP && \
  python3 -m tres.ui.serve --socket --ensure --json --no-llm --public-port $PORT $extra\"")
line=$(printf '%s\n' "$out" | tail -1)
sock=$(printf '%s' "$line" | python3 -c 'import json,sys; print(json.load(sys.stdin)["socket"])')
token=$(printf '%s' "$line" | python3 -c 'import json,sys; print(json.load(sys.stdin)["token"])')
ssh -O cancel -L "$PORT:$sock" "$HOST" 2>/dev/null || true
ssh -O forward -L "$PORT:$sock" "$HOST"
echo "Mission Control on $HOST: http://127.0.0.1:$PORT/?token=$token"
echo "(the helper there exits after a day without a request; \`ssh -O cancel -L $PORT:$sock $HOST\` closes the forward)"
