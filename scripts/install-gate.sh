#!/usr/bin/env bash
# The from-scratch install gate's checks: an installed `flightdeck` (or a
# container running it), started with no database configured, serves
# health, prints its token, names a SQLite database in its start-up
# block, refuses a request without that token, accepts one sensor-shaped
# event, lists the session, serves the dashboard, and still serves that
# session after a stop and a restart on the same data. The install-gate
# workflow runs this on every leg after installing through the channel
# under test, and CI runs it against the binary and the image it builds;
# it runs anywhere bash, curl and od exist: Linux, macOS and the Git
# Bash of a Windows runner. scripts/test-install-gate.sh checks the
# script itself, against fake binaries that fail in the ways the gate
# exists to catch.
#
# Usage:
#   scripts/install-gate.sh run <listen> <binary> [flag...]
#       Starts <binary> --listen <listen> --data-dir <fresh temp dir>
#       [flag...] with its output in a log, checks it, stops it with
#       SIGINT and requires a clean exit within GATE_STOP_TIMEOUT (a
#       binary that has to be killed fails the gate; on Windows, where
#       Git Bash cannot deliver a console Ctrl+C to a native process, it
#       ends the process outright, see GATE_STOP_SIGNAL), then starts it
#       again on the same data dir and requires the session to be
#       served still. The binary's own settings are removed from its
#       environment (FLIGHTDECK_DATABASE_URL and the others it reads),
#       so the database is its default, a SQLite file in that data dir,
#       and nothing the caller's shell exports can supply one. The one
#       other database is named as a flag:
#       `--database-url postgres://…` with GATE_EXPECT_DATABASE=Postgres.
#   scripts/install-gate.sh check <base-url> <log-command...>
#       Checks a server somebody else started (a container, a service):
#       the start-up block is read from the output of <log-command>, for
#       example `docker logs flightdeck`. With GATE_STATE_FILE set, the
#       token and the session's id are kept there for `kept`.
#   scripts/install-gate.sh kept <base-url> [log-command...]
#       After the caller stopped that server and started it again on the
#       same data: the session `check` recorded in GATE_STATE_FILE is
#       still served with the same token. <log-command> is shown when it
#       is not.
#
# Environment:
#   GATE_EXPECT_VERSION   when set, `<binary> --version` must print
#                         "flightdeck <this>" (run mode only)
#   GATE_EXPECT_DATABASE  the backend the start-up block must name:
#                         SQLite (the default) or Postgres
#   GATE_STATE_FILE       where `check` writes, and `kept` reads, the
#                         token and the session id (created 0600)
#   GATE_READY_TIMEOUT    seconds to wait for /ingest/health (default 90:
#                         a first start creates the database, a SQLite
#                         file or the schema of an empty Postgres
#                         database, applies the migrations and starts
#                         JetStream; a cold runner takes seconds, a
#                         Windows runner on a cold disk longer)
#   GATE_STORE_TIMEOUT    seconds for the posted session to appear in the
#                         API (default 30; the embedded bus delivers in
#                         milliseconds, the bound turns a hang into a failure)
#   GATE_STOP_SIGNAL      the signal run mode stops the binary with:
#                         INT (Ctrl+C) by default; KILL under Git Bash,
#                         whose kill -INT a native Windows process
#                         ignores, so the restart then checks what a
#                         killed process left
#   GATE_STOP_TIMEOUT     seconds the binary gets to exit after SIGINT
#                         (default 75: its shutdown is two steps of at
#                         most 30 seconds each, the HTTP drain and the
#                         services' stop, then it closes the database
#                         and the bus; a process still there after that
#                         is not going to stop by itself)
set -euo pipefail

READY_TIMEOUT="${GATE_READY_TIMEOUT:-90}"
STORE_TIMEOUT="${GATE_STORE_TIMEOUT:-30}"
EXPECT_DATABASE="${GATE_EXPECT_DATABASE:-SQLite}"
# How long one HTTP request may take. The binary binds its port before
# it opens and migrates the database, so a start that wedges there
# accepts the connection and never answers; without a bound one curl
# would wait for ever and no timeout above would be reached. Every
# request here answers in milliseconds; five seconds is slack for a
# loaded runner.
REQUEST_TIMEOUT_SECS=5
CURL=(curl --max-time "$REQUEST_TIMEOUT_SECS")
# How long the binary gets to exit after SIGINT, and a server the
# caller stopped to release its port (the header has the reason for the
# default). Past it, run mode kills the process and fails.
STOP_TIMEOUT_SECS="${GATE_STOP_TIMEOUT:-75}"
# The signal that stops the binary. Git Bash cannot deliver a console
# Ctrl+C to a native Windows process: its kill -INT is ignored, and the
# process would only end at the timeout, killed. There the binary is
# ended outright at once, as a closed window or a crash ends it.
if [[ "${OSTYPE:-}" == msys* || "${OSTYPE:-}" == cygwin* ]]; then
  STOP_SIGNAL="${GATE_STOP_SIGNAL:-KILL}"
else
  STOP_SIGNAL="${GATE_STOP_SIGNAL:-INT}"
fi
case "$STOP_SIGNAL" in
  INT | KILL) ;;
  *) echo "install-gate: GATE_STOP_SIGNAL must be INT or KILL, not $STOP_SIGNAL" >&2; exit 1 ;;
esac
# How long the binary gets to exit when the gate has already failed and
# is only cleaning up: long enough for a healthy binary to close its
# files, so the data dir can be removed; a wedged one is killed after it.
CLEANUP_STOP_SECS=10
# How often a stopping process is looked at.
STOP_POLL_SECS=0.2

# The session the checks posted, for the restart check.
GATE_SID=""

say() { printf '== %s\n' "$*"; }
die() { printf 'install-gate: %s\n' "$*" >&2; exit 1; }

case "$EXPECT_DATABASE" in
  SQLite | Postgres) ;;
  *) die "GATE_EXPECT_DATABASE is '$EXPECT_DATABASE', want SQLite or Postgres" ;;
esac

# uuid prints a random version-4 UUID with od on /dev/urandom, which
# every bash the gate runs under has (Git Bash included); /proc, uuidgen
# and python are not all present on every runner.
uuid() {
  local hex
  hex="$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n')"
  printf '%s-%s-4%s-%x%s-%s\n' \
    "${hex:0:8}" "${hex:8:4}" "${hex:13:3}" "$(( (0x${hex:16:1} & 0x3) | 0x8 ))" "${hex:17:3}" "${hex:20:12}"
}

# token_from reads the first start-up block's Token line: `tok_dev` on a
# loopback listen, the minted `ftd_...` token on any other (a later
# start prints only the token's first characters, so the first block is
# the one that carries it). Under GitHub Actions the token is masked in
# the job log before anything prints it.
token_from() {
  local token
  # One sed that reads its input to the end, and the first line taken
  # in the shell: a `sed | head -n 1`, or a sed that quits at the first
  # match, closes a pipe on its writer, which under pipefail fails the
  # caller with status 141 when the output is larger than a pipe buffer.
  token="$(sed -n 's/^[[:space:]]*Token[[:space:]]\{1,\}\([A-Za-z0-9_]\{1,\}\).*/\1/p')"
  token="${token%%$'\n'*}"
  if [[ -n "$token" && -n "${GITHUB_ACTIONS:-}" ]]; then
    printf '::add-mask::%s\n' "$token" >&2
  fi
  printf '%s\n' "$token"
}

# startup_checks reads the server's output on stdin: the start-up block
# names the expected backend, and the data dir draws no warning (the
# binary warns when its data dir is wider than 0700; a directory it
# created, or the image's /data, never is).
startup_checks() {
  local out line warning
  out="$(cat)"
  line="$(grep -E '^[[:space:]]*Database[[:space:]]' <<<"$out" || true)"
  line="${line%%$'\n'*}"
  [[ -n "$line" ]] || die "no Database line in the start-up block"
  grep -qE "\($EXPECT_DATABASE\)[[:space:]]*\$" <<<"$line" || die "the start-up block names '${line#"${line%%[![:space:]]*}"}', want a $EXPECT_DATABASE database"
  warning="$(grep 'should be 0700' <<<"$out" || true)"
  if [[ -n "$warning" ]]; then
    die "the server warns that its data dir is wider than 0700: ${warning%%$'\n'*}"
  fi
  say "database: $EXPECT_DATABASE"
}

# wait_ready BASE [ALIVE-CMD [STARTED-CMD]]: until STARTED-CMD succeeds
# and BASE answers, or ALIVE-CMD fails, or the time is up.
wait_ready() {
  local base="$1" alive_cmd="${2:-true}" started_cmd="${3:-true}" deadline
  # A deadline, not a count of attempts: one attempt can itself take
  # REQUEST_TIMEOUT_SECS.
  deadline=$((SECONDS + READY_TIMEOUT))
  until eval "$started_cmd" && "${CURL[@]}" -sf -o /dev/null "$base/ingest/health"; do
    eval "$alive_cmd" || return 1
    ((SECONDS < deadline)) || return 1
    sleep 1
  done
}

# run_started OFFSET: whether the binary's output since byte OFFSET of
# RUN_LOG holds the end of its start-up block. The binary binds its
# listener before anything else and prints the block just before it
# serves, so the block in its own output says the port is its own: an
# answer on the port alone could be a server that took it while this
# binary was still loading, and that binary exits on the busy address
# only afterwards. The output is read whole before it is searched (a
# pipe into grep -q fails under pipefail when grep stops early).
run_started() {
  local out
  out="$(tail -c +"$(($1 + 1))" "$RUN_LOG" 2>/dev/null)" || return 1
  grep -q '^Press Ctrl+C to stop' <<<"$out"
}

# expect_401 WHAT CURL-ARG... requires the request to be answered 401.
expect_401() {
  local what="$1" code; shift
  code="$("${CURL[@]}" -s -o /dev/null -w '%{http_code}' "$@")" || die "$what: the request failed"
  [[ "$code" == "401" ]] || die "$what answered $code, want 401"
}

# checks BASE TOKEN runs the HTTP checks against a ready server and
# leaves the posted session's id in GATE_SID.
checks() {
  local base="$1" token="$2" sid aid now resp body deadline
  "${CURL[@]}" -sf "$base/api/health" >/dev/null || die "no /api/health"
  say "health ok"

  # Were authentication to break open, every check below would still
  # pass: the token would simply not be needed. So the two services
  # must refuse a request with no token and one with a wrong token.
  say "requests without the token are refused"
  expect_401 "GET /api/v1/sessions with no token" "$base/api/v1/sessions"
  expect_401 "GET /api/v1/sessions with a wrong token" -H "Authorization: Bearer ${token}x" "$base/api/v1/sessions"
  expect_401 "POST /ingest/v1/events with no token" -X POST -H 'Content-Type: application/json' -d '{}' "$base/ingest/v1/events"
  expect_401 "POST /ingest/v1/events with a wrong token" -X POST -H "Authorization: Bearer ${token}x" -H 'Content-Type: application/json' -d '{}' "$base/ingest/v1/events"

  say "dashboard"
  # Each body is captured before it is searched: a `curl | grep -q`
  # under pipefail fails when grep exits before curl finishes writing.
  body="$("${CURL[@]}" -sf "$base/")" || die "GET / failed"
  grep -q '<title>Flightdeck</title>' <<<"$body" || die "GET / is not the dashboard"
  body="$("${CURL[@]}" -sf "$base/runtime-config.json")" || die "GET /runtime-config.json failed"
  grep -q "\"access_token\":\"$token\"" <<<"$body" || die "/runtime-config.json does not carry the printed token"

  say "one sensor-shaped event"
  sid="$(uuid)"; aid="$(uuid)"
  now="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  resp="$("${CURL[@]}" -sf -X POST "$base/ingest/v1/events" \
    -H "Authorization: Bearer $token" -H 'Content-Type: application/json' \
    -d "{\"session_id\":\"$sid\",\"agent_id\":\"$aid\",\"agent_name\":\"install-gate\",\"agent_type\":\"coding\",\"client_type\":\"flightdeck_sensor\",\"user\":\"gate\",\"hostname\":\"gate-host\",\"flavor\":\"install-gate\",\"event_type\":\"session_start\",\"host\":\"gate-host\",\"sensor_version\":\"0.0.0\",\"capture_prompts\":false,\"timestamp\":\"$now\",\"context\":{}}")" \
    || die "POST /ingest/v1/events failed"
  printf '   ingest answered: %s\n' "$resp"

  body=""
  deadline=$((SECONDS + STORE_TIMEOUT))
  while :; do
    body="$("${CURL[@]}" -sf -H "Authorization: Bearer $token" "$base/api/v1/sessions/$sid" || true)"
    if grep -q "\"session_id\":\"$sid\"" <<<"$body"; then break; fi
    ((SECONDS < deadline)) || die "session $sid not served within ${STORE_TIMEOUT}s"
    sleep 1
  done
  body="$("${CURL[@]}" -sf -H "Authorization: Bearer $token" "$base/api/v1/sessions")" || die "GET /api/v1/sessions failed"
  grep -q "$sid" <<<"$body" || die "GET /api/v1/sessions does not list $sid"
  say "session $sid stored and listed"
  GATE_SID="$sid"
}

# still_served BASE TOKEN SID: after a restart on the same data, the
# session stored before the stop is served to the same token.
still_served() {
  local base="$1" token="$2" sid="$3" body
  body="$("${CURL[@]}" -sf -H "Authorization: Bearer $token" "$base/api/v1/sessions/$sid")" \
    || die "after the restart, GET /api/v1/sessions/$sid failed: the session or the token did not survive"
  grep -q "\"session_id\":\"$sid\"" <<<"$body" || die "after the restart, session $sid is not served"
  body="$("${CURL[@]}" -sf -H "Authorization: Bearer $token" "$base/api/v1/sessions")" || die "after the restart, GET /api/v1/sessions failed"
  grep -q "$sid" <<<"$body" || die "after the restart, GET /api/v1/sessions does not list $sid"
  say "session $sid still served after the restart"
}

# Run mode's server: RUN_PID is the binary, RUN_LOG its output (both
# starts append to it), RUN_WORK the temp dir that holds the log and the
# data dir.
RUN_PID=""
RUN_LOG=""
RUN_WORK=""

# STOP_STATUS is the exit status of the process stop_process last saw
# end by itself.
STOP_STATUS=0

# stop_process PID GRACE-SECS sends STOP_SIGNAL (SIGINT unless the
# platform cannot deliver it) and waits for the process to
# end, looking at it rather than blocking in `wait`: a binary that
# ignores the signal would otherwise hold the gate for ever. Returns 0
# when the process ended by itself (its status in STOP_STATUS), 1 when
# it was still there after GRACE-SECS and was killed.
stop_process() {
  local pid="$1" grace="$2" deadline
  kill -"$STOP_SIGNAL" "$pid" 2>/dev/null || true
  deadline=$((SECONDS + grace))
  while kill -0 "$pid" 2>/dev/null; do
    if ((SECONDS >= deadline)); then
      kill -KILL "$pid" 2>/dev/null || true
      wait "$pid" 2>/dev/null || true
      return 1
    fi
    sleep "$STOP_POLL_SECS"
  done
  STOP_STATUS=0
  wait "$pid" 2>/dev/null || STOP_STATUS=$?
  return 0
}

# show_run_log prints the binary's output; the token's mask is
# registered before the log is shown.
show_run_log() {
  token_from <"$RUN_LOG" >/dev/null || true
  cat "$RUN_LOG" >&2 || true
}

# run_teardown ends the binary if it is still running and removes the
# temp dir. Nothing here can fail the run: a process that needs killing
# is only cleanup at this point, and a file a killed process still
# holds (Windows keeps the handle of flightdeck.db or the lock file
# for a moment) must not turn a passed gate into a failed one.
run_teardown() {
  if [[ -n "$RUN_PID" ]]; then
    stop_process "$RUN_PID" "$CLEANUP_STOP_SECS" || true
    RUN_PID=""
  fi
  if [[ -n "$RUN_WORK" ]]; then
    rm -rf "$RUN_WORK" 2>/dev/null || true
    RUN_WORK=""
  fi
}

# run_on_exit is the EXIT trap: it cleans up and leaves with the status
# the script was exiting with, whatever the cleanup's own commands did.
run_on_exit() {
  local status=$?
  set +e
  run_teardown
  exit "$status"
}

# run_start BASE BINARY ARG... starts the binary and waits for it.
run_start() {
  local base="$1"; shift
  # The port must be free: a server already on it would answer the
  # readiness probe in the binary's place.
  if "${CURL[@]}" -s -o /dev/null "$base/ingest/health"; then
    die "something already answers on $base; the gate needs the port for the binary it starts"
  fi
  # The log is appended to by the restart: only what this start writes
  # counts.
  local offset=0
  [[ ! -f "$RUN_LOG" ]] || offset="$(wc -c <"$RUN_LOG")"
  offset="${offset//[[:space:]]/}"
  "$@" >>"$RUN_LOG" 2>&1 &
  RUN_PID=$!
  if wait_ready "$base" "kill -0 $RUN_PID 2>/dev/null" "run_started $offset" && kill -0 "$RUN_PID" 2>/dev/null; then
    return 0
  fi
  # A binary that has exited while something answers on its port lost
  # the port to that something; the checks would run against it.
  if ! kill -0 "$RUN_PID" 2>/dev/null && "${CURL[@]}" -s -o /dev/null "$base/ingest/health"; then
    show_run_log
    die "$base answers, but the binary started here has exited: something else is on that port"
  fi
  printf 'flightdeck is not ready after %ss; its output:\n' "$READY_TIMEOUT" >&2
  show_run_log
  die "not ready"
}

run_stop() {
  if ! stop_process "$RUN_PID" "$STOP_TIMEOUT_SECS"; then
    RUN_PID=""
    show_run_log
    die "flightdeck was still running ${STOP_TIMEOUT_SECS}s after SIGINT and had to be killed"
  fi
  RUN_PID=""
  if ((STOP_STATUS == 0)); then
    say "exited 0"
  elif [[ "$STOP_SIGNAL" == KILL ]]; then
    # Ended outright (Git Bash cannot deliver a console Ctrl+C to a
    # native process): the exit status is the kill's, not the binary's.
    # The restart below starts from what a killed process left, which
    # the binary must recover from.
    say "ended outright (SIGKILL; the exit status is not the binary's)"
  else
    show_run_log
    die "flightdeck exited $STOP_STATUS on SIGINT"
  fi
}

mode_run() {
  local listen="$1" bin="$2"; shift 2
  local base="http://$listen" token
  [[ -n "${GATE_EXPECT_VERSION:-}" ]] && {
    local printed
    printed="$("$bin" --version)"
    [[ "$printed" == "flightdeck $GATE_EXPECT_VERSION" ]] || die "--version printed '$printed', want 'flightdeck $GATE_EXPECT_VERSION'"
    say "version $printed"
  }
  # The binary reads its settings from the environment too. The gate's
  # claim is a start with nothing configured, so nothing a runner or a
  # developer's shell exports reaches it; unset here rather than through
  # `env -u`, so the background job's PID stays the binary's own.
  unset FLIGHTDECK_DATABASE_URL FLIGHTDECK_DATA_DIR FLIGHTDECK_LISTEN \
    FLIGHTDECK_NATS_URL FLIGHTDECK_DOMAIN FLIGHTDECK_METRICS FLIGHTDECK_OTLP_CONTENT
  RUN_WORK="$(mktemp -d)"
  RUN_LOG="$RUN_WORK/flightdeck.log"
  trap run_on_exit EXIT
  local cmd=("$bin" --listen "$listen" --data-dir "$RUN_WORK/data" "$@")

  say "starting $bin on $listen (data dir $RUN_WORK/data)"
  run_start "$base" "${cmd[@]}"
  token="$(token_from <"$RUN_LOG")"
  [[ -n "$token" ]] || { show_run_log; die "no Token line in the start-up block"; }
  say "token from the start-up block: ${token:0:8}…"
  startup_checks <"$RUN_LOG"
  if [[ "$EXPECT_DATABASE" == SQLite ]]; then
    [[ -f "$RUN_WORK/data/flightdeck.db" ]] || { ls -la "$RUN_WORK/data" >&2 || true; die "no flightdeck.db in the data dir"; }
  fi
  checks "$base" "$token"

  say "clean shutdown"
  run_stop

  say "restart on the same data dir"
  run_start "$base" "${cmd[@]}"
  still_served "$base" "$token" "$GATE_SID"
  run_stop

  trap - EXIT
  run_teardown
  echo "GATE OK ($EXPECT_DATABASE)"
}

mode_check() {
  local base="$1"; shift
  local token
  say "waiting for $base"
  # The mask is registered from the logs before they are ever shown.
  show_logs() { eval "$*" 2>&1 | token_from >/dev/null || true; eval "$*" >&2 || true; }
  wait_ready "$base" || { show_logs "$@"; die "not ready after ${READY_TIMEOUT}s"; }
  token="$(eval "$*" 2>&1 | token_from)"
  [[ -n "$token" ]] || { show_logs "$@"; die "no Token line in the output of: $*"; }
  say "token from the start-up block: ${token:0:8}…"
  eval "$*" 2>&1 | startup_checks
  checks "$base" "$token"
  if [[ -n "${GATE_STATE_FILE:-}" ]]; then
    # The token is the server's secret: the file is the caller's alone.
    (umask 077 && printf '%s\n%s\n' "$token" "$GATE_SID" >"$GATE_STATE_FILE")
  fi
  echo "GATE OK ($EXPECT_DATABASE)"
}

mode_kept() {
  local base="$1"; shift
  local token sid
  [[ -n "${GATE_STATE_FILE:-}" && -r "${GATE_STATE_FILE:-}" ]] || die "kept needs GATE_STATE_FILE, written by a check run"
  { IFS= read -r token && IFS= read -r sid; } <"$GATE_STATE_FILE" || die "$GATE_STATE_FILE does not hold a token and a session id"
  [[ -n "$token" && -n "$sid" ]] || die "$GATE_STATE_FILE does not hold a token and a session id"
  if [[ -n "${GITHUB_ACTIONS:-}" ]]; then printf '::add-mask::%s\n' "$token" >&2; fi
  say "waiting for $base"
  if ! wait_ready "$base"; then
    if [[ $# -gt 0 ]]; then eval "$*" >&2 || true; fi
    die "not ready after ${READY_TIMEOUT}s"
  fi
  if ! (still_served "$base" "$token" "$sid"); then
    if [[ $# -gt 0 ]]; then eval "$*" >&2 || true; fi
    exit 1
  fi
  echo "GATE OK (restart)"
}

# mode_down BASE waits until nothing answers on BASE: the caller stopped
# the server and is about to start it again on the same port.
mode_down() {
  local base="$1" deadline
  deadline=$((SECONDS + STOP_TIMEOUT_SECS))
  while "${CURL[@]}" -s -o /dev/null "$base/ingest/health"; do
    ((SECONDS < deadline)) || die "$base still answers ${STOP_TIMEOUT_SECS}s after the stop"
    sleep 1
  done
  say "$base is down"
}

usage="usage: $0 run <listen> <binary> [flag...] | check <base-url> <log-command...> | kept <base-url> [log-command...] | down <base-url>"
case "${1:-}" in
  run) [[ $# -ge 3 ]] || die "$usage"; shift; mode_run "$@" ;;
  check) [[ $# -ge 3 ]] || die "$usage"; shift; mode_check "$@" ;;
  kept) [[ $# -ge 2 ]] || die "$usage"; shift; mode_kept "$@" ;;
  down) [[ $# -eq 2 ]] || die "$usage"; shift; mode_down "$@" ;;
  *) die "$usage" ;;
esac
