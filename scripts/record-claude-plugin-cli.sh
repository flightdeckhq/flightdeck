#!/usr/bin/env bash
# Prints what a real Claude Code answers to the commands `flightdeck
# connect` runs, to bring the two stand-ins (scripts/fake-claude.sh and
# internal/connect/fakeclaude) up to date with a new version:
#
#   plugin/tests/tools/claude-sandbox.sh <claude binary> -- "$PWD/scripts/record-claude-plugin-cli.sh"
#
# It installs, configures and removes the released plugin, so it runs only
# in the throwaway configuration directory of claude-sandbox.sh and refuses
# to start anywhere else. No model is called and no session is sent; the
# marketplace is cloned from GitHub. For every command it prints the
# arguments, the exit status, stdout and stderr, with the sandbox's
# directory written as $SANDBOX.
#
# Exit status 2: not in the sandbox, nothing ran. Otherwise 0, whatever the
# commands answered: a refusal by an older version is a recording too.
set -u

marketplace=flightdeckhq/flightdeck
plugin=flightdeck@flightdeck-plugins
# Values no server accepts, saved in the sandbox and removed with it.
server=https://flightdeck.example.com
token=ftd_00000000000000000000000000000000

# claude-sandbox.sh puts its copy at <sandbox>/bin/claude and the
# configuration at <sandbox>/config: the one layout in which the `claude`
# on PATH and the configuration it changes are both throwaway.
claude=$(command -v claude) || claude=""
config=${CLAUDE_CONFIG_DIR:-}
sandbox=${config%/config}
if [ -z "$sandbox" ] || [ "$config" != "$sandbox/config" ] || [ "$claude" != "$sandbox/bin/claude" ] || [ "${HOME:-}" != "$sandbox/home" ]; then
  echo "record-claude-plugin-cli: run this through plugin/tests/tools/claude-sandbox.sh; see the README beside it" >&2
  exit 2
fi

answer=$(mktemp -d "$sandbox/work/answer.XXXXXX") || exit 2

# show FILE: its content, indented, without the sandbox's own path.
show() {
  local line
  while IFS= read -r line || [ -n "$line" ]; do
    printf '    %s\n' "${line//"$sandbox"/\$SANDBOX}"
  done <"$1"
}

heading() { printf '\n## %s\n' "$1"; }

# record STDIN ARGS...: runs `claude ARGS...` and prints what it answered.
# An empty STDIN is no input at all, as the connector gives none.
record() {
  local stdin=$1 status=0
  shift
  if [ -n "$stdin" ]; then
    printf '%s' "$stdin" | claude "$@" >"$answer/stdout" 2>"$answer/stderr" || status=$?
  else
    claude "$@" >"$answer/stdout" 2>"$answer/stderr" </dev/null || status=$?
  fi
  printf '\n$ claude %s\n' "$*"
  [ -z "$stdin" ] || printf '  stdin: %s\n' "$stdin"
  printf '  exit status: %s\n  stdout:\n' "$status"
  show "$answer/stdout"
  printf '  stderr:\n'
  show "$answer/stderr"
}

heading "The version and the check"
record "" --version
record "" plugin configure --help
record "" plugin marketplace add --help

heading "Nothing declared, nothing installed"
record "" plugin list --json
record "" plugin marketplace list --json
record "" plugin install "$plugin" --scope user --json
record "" plugin configure "$plugin" --json
record "{\"server\":\"$server\"}" plugin configure "$plugin" --values-stdin --json
record "" plugin uninstall "$plugin" --scope user --json

heading "A marketplace that cannot be cloned"
record "" plugin marketplace add "$marketplace-does-not-exist" --json

heading "A connect"
record "" plugin marketplace add "$marketplace" --json
record "" plugin marketplace list --json
record "" plugin install "$plugin" --scope user --json
record "" plugin list --json
record "" plugin configure "$plugin" --json
record "{\"server\":\"$server\",\"token\":\"$token\"}" plugin configure "$plugin" --values-stdin --json
record "" plugin configure "$plugin" --json

heading "An empty token, and an empty server"
record '{"server":"http://localhost:4100","token":""}' plugin configure "$plugin" --values-stdin --json
record "" plugin configure "$plugin" --json
record '{"server":""}' plugin configure "$plugin" --values-stdin --json
record "" plugin configure "$plugin" --json

heading "The enforcement option"
record '{"enforcement":"true"}' plugin configure "$plugin" --values-stdin --json
record "" plugin configure "$plugin" --json
record '{"enforcement":"false"}' plugin configure "$plugin" --values-stdin --json
record "" plugin configure "$plugin" --json
record '{"no-such-option":"true"}' plugin configure "$plugin" --values-stdin --json

heading "Turned off, then on"
record "" plugin enable "$plugin"
record "" plugin disable "$plugin"
record "" plugin list --json
record "" plugin enable "$plugin"

heading "A disconnect"
record "" plugin uninstall "$plugin" --scope user --json
record "" plugin list --json
record "" plugin marketplace list --json

# Last, because it leaves a trace in the settings of the sandbox.
heading "Turning on a plugin that is not installed"
record "" plugin enable "$plugin"

rm -rf -- "$answer"
