#!/usr/bin/env bash
# claude-sandbox.sh [--server <url> --token <token>] <claude binary> -- <command...>
#
# Runs a command with a copied Claude Code that cannot touch the user's
# own: a throwaway home and configuration directory, no update, none of
# the caller's Claude Code, Flightdeck or OpenTelemetry settings, and a
# Flightdeck server that is always set and never the one on port 4000.
# README.md beside this file explains the rules. Linux and macOS.
#
# The command runs in an empty scratch directory with `claude` on PATH,
# so it names files by absolute path. Its exit status is the script's. The
# scratch directory is deleted at the end.
#
# Exit status 2: the script refused to start, and ran nothing.
set -u

# The port of the Flightdeck a developer uses for real (the default of
# `flightdeck`, and of the plugin when no server is configured).
REAL_FLIGHTDECK_PORT=4000
# How long to wait, after the command, for processes it left behind: the
# plugin's detached SessionEnd worker reads the transcript from the
# scratch directory and stops by itself after 20 seconds plus one request.
LEFTOVER_WAIT_SECONDS=30

refuse() {
  echo "claude-sandbox: $*" >&2
  exit 2
}

usage="usage: claude-sandbox.sh [--server <url> --token <token>] <claude binary> -- <command...>"
server=""
token=""
binary=""
while [ $# -gt 0 ]; do
  case "$1" in
    --server) [ $# -ge 2 ] || refuse "$usage"; server=$2; shift 2 ;;
    --token) [ $# -ge 2 ] || refuse "$usage"; token=$2; shift 2 ;;
    --) shift; break ;;
    -*) refuse "unknown option $1; $usage" ;;
    *) [ -z "$binary" ] || refuse "$usage"; binary=$1; shift ;;
  esac
done
if [ -z "$binary" ] || [ $# -eq 0 ]; then refuse "$usage"; fi
[ -f "$binary" ] || refuse "no such file: $binary"
# A Windows executable started from WSL runs under the Windows user's own
# account and settings, whatever HOME says here.
[ "$(head -c 2 -- "$binary" | tr -d '\0')" != "MZ" ] || refuse "$binary is a Windows executable; this script never runs one"
if [ -n "$server" ] && [ -z "$token" ]; then refuse "--server needs --token"; fi
if [ -n "$token" ] && [ -z "$server" ]; then refuse "--token needs --server"; fi

node=$(node -p process.execPath) || refuse "Node.js is needed on PATH"

# With no server configured the plugin reports to localhost:4000 with
# prompt capture on. So there is always one: by default a port that was
# just opened and closed again, where nothing listens.
if [ -z "$server" ]; then
  port=$("$node" -e 'const s = require("node:net").createServer().listen(0, "127.0.0.1", () => { console.log(s.address().port); s.close(); })') || refuse "no free port found"
  server="http://127.0.0.1:$port"
  token="sandbox-no-server"
fi
# Read the port as the plugin will: with the URL parser of Node.js.
port=$("$node" -e '
  const url = new URL(process.argv[1]);
  if (!/^https?:$/.test(url.protocol)) throw new Error();
  console.log(url.port || "default");
' -- "$server" 2>/dev/null) || refuse "the server is not an http(s) URL"
[ "$port" != "$REAL_FLIGHTDECK_PORT" ] || refuse "port $REAL_FLIGHTDECK_PORT is your real Flightdeck; name another server"

scratch=$(mktemp -d "${TMPDIR:-/tmp}/claude-sandbox.XXXXXX") || refuse "cannot create a scratch directory"
scratch=$(cd "$scratch" && pwd -P) || refuse "cannot open the scratch directory"

# Whether a process started inside the sandbox is still running: each has
# the scratch directory as HOME in its environment, which `ps e` prints.
# This shell has not, and matches in the shell so no `grep` finds itself.
leftovers() {
  case "$(ps axeww 2>/dev/null)" in
    *"HOME=$scratch/home"*) return 0 ;;
    *) return 1 ;;
  esac
}

cleanup() {
  waited=0
  while leftovers; do
    if [ "$waited" -ge "$LEFTOVER_WAIT_SECONDS" ]; then
      echo "claude-sandbox: a process of the sandbox is still running; $scratch is left in place" >&2
      return
    fi
    sleep 1
    waited=$((waited + 1))
  done
  rm -rf -- "$scratch"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

mkdir "$scratch/bin" "$scratch/home" "$scratch/config" "$scratch/work"
cp -- "$binary" "$scratch/bin/claude" || refuse "cannot copy $binary"
# Node.js by its real path: a version manager's shim looks in HOME.
ln -s "$node" "$scratch/bin/node"

(
  # XDG_*_HOME and ANTHROPIC_CLAUDE_SESSION_ID would lead back out too:
  # the first name directories of the real home, the last one is a session
  # id the plugin adopts. BASH_ENV and ENV name a file that a shell started
  # in here would run, which can set any of these again.
  # ANTHROPIC_API_KEY stays; `claude -p` uses it.
  for name in $(compgen -e); do
    case "$name" in
      CLAUDE* | FLIGHTDECK_* | OTEL_* | XDG_*_HOME | ANTHROPIC_CLAUDE_SESSION_ID | BASH_ENV | ENV) unset "$name" ;;
    esac
  done
  export HOME="$scratch/home"
  export CLAUDE_CONFIG_DIR="$scratch/config"
  export DISABLE_UPDATES=1
  # These two win over the options a plugin installed in here saved.
  export FLIGHTDECK_SERVER="$server"
  export FLIGHTDECK_TOKEN="$token"
  export PATH="$scratch/bin:$PATH"
  cd "$scratch/work" || exit 2
  found=$(command -v claude)
  [ "$found" = "$scratch/bin/claude" ] || refuse "claude is '$found' here, not the copy; is $binary executable?"
  "$@"
)
