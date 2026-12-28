#!/usr/bin/env bash
# Self-test of scripts/helm-schema-check.sh, against a stand-in
# kubeconform that answers each call as the test says and a stand-in
# sleep that records the pause and returns at once: a failed schema
# download is tried again and a check that then passes passes, a schema
# that never arrives fails after the last try, and an invalid resource,
# a missing schema or any other failure ends the check on the first.
# The last case runs scripts/helm-chart-test.sh itself, with the real
# helm, and expects a schema that never arrives to fail it.
#
# Usage: scripts/test-helm-schema-check.sh   (CI runs it in the Helm job)
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CHECK="$ROOT/scripts/helm-schema-check.sh"

work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
export FAKE_DIR="$work/fake"
mkdir -p "$work/bin"

# The stand-in's n-th call prints $FAKE_DIR/<n>.out and exits with the
# code in <n>.rc; calls past the last answer repeat it.
cat >"$work/bin/kubeconform" <<'FAKE'
#!/usr/bin/env bash
set -euo pipefail
if [ "${1:-}" = -v ]; then echo stand-in; exit 0; fi
echo "$*" >>"$FAKE_DIR/calls"
n="$(wc -l <"$FAKE_DIR/calls")"
while [ ! -e "$FAKE_DIR/$n.rc" ]; do n=$((n - 1)); done
cat "$FAKE_DIR/$n.out"
exit "$(cat "$FAKE_DIR/$n.rc")"
FAKE
cat >"$work/bin/sleep" <<'FAKE'
#!/usr/bin/env bash
echo "$*" >>"$FAKE_DIR/pauses"
FAKE
chmod +x "$work/bin/kubeconform" "$work/bin/sleep"
export PATH="$work/bin:$PATH"

# What kubeconform v0.8.0 prints, one resource a line.
URL=https://raw.githubusercontent.com/yannh/kubernetes-json-schema/master/v1.31.0-standalone-strict
UNREACHABLE="r.yaml - Role r failed validation: failed downloading schema at $URL/role-rbac-v1.json: Get \"$URL/role-rbac-v1.json\": GET $URL/role-rbac-v1.json giving up after 3 attempt(s)"
HTTP_STATUS="r.yaml - Role r failed validation: error while downloading schema at $URL/role-rbac-v1.json - received HTTP status 403"
BROKEN_OFF="r.yaml - Role r failed validation: failed parsing schema from $URL/role-rbac-v1.json: unexpected EOF"
INVALID="r.yaml - ConfigMap c is invalid: problem validating schema. Check JSON formatting: jsonschema validation failed with '$URL/configmap-v1.json#' - at '': additional properties 'bogus' not allowed"
NO_SCHEMA="r.yaml - Rolle r failed validation: could not find schema for Rolle"
SUMMARY="Summary: 9 resources found in 1 file - Valid: 8, Invalid: 0, Errors: 1, Skipped: 0"

status=0
fail() { echo "FAIL: $1" >&2; status=1; }

# begin: forgets the answers and the calls of the case before.
begin() {
  rm -rf "$FAKE_DIR"
  mkdir -p "$FAKE_DIR"
  : >"$FAKE_DIR/calls"
  : >"$FAKE_DIR/pauses"
  answers=0
}

# answer <rc> [line...]: the stand-in's next answer.
answer() {
  answers=$((answers + 1))
  echo "$1" >"$FAKE_DIR/$answers.rc"
  shift
  printf '%s\n' "$@" >"$FAKE_DIR/$answers.out"
}

# expect <rc> <calls> <description>: runs the check and compares its exit
# code, the calls it made, and the pauses, one between every two calls.
expect() {
  local want="$1" want_calls="$2" what="$3" rc=0 calls pauses
  timeout 60 "$CHECK" 1.31.0 "$work/cache" r.yaml >"$work/out" 2>&1 || rc=$?
  calls="$(wc -l <"$FAKE_DIR/calls")"
  pauses="$(grep -cx 15 "$FAKE_DIR/pauses" || true)"
  if [ "$rc" -ne "$want" ] || [ "$calls" -ne "$want_calls" ] || [ "$pauses" -ne $((want_calls - 1)) ]; then
    fail "$what: exit $rc, $calls calls, $pauses pauses of 15 s; want exit $want, $want_calls calls"
    sed 's/^/    /' "$work/out" >&2
  else
    echo "ok: $what (exit $rc, $calls calls)"
  fi
}

begin
answer 0 "$SUMMARY"
expect 0 1 "a valid file is checked once"
grep -qx -- "-strict -summary -cache $work/cache -kubernetes-version 1.31.0 r.yaml" "$FAKE_DIR/calls" ||
  fail "kubeconform was called with: $(cat "$FAKE_DIR/calls")"

for error in "$UNREACHABLE" "$HTTP_STATUS" "$BROKEN_OFF"; do
  begin
  answer 1 "$error" "$SUMMARY"
  answer 0 "$SUMMARY"
  expect 0 2 "one failed download, then valid: ${error#*validation: }"
done

begin
answer 1 "$UNREACHABLE" "$HTTP_STATUS" "$SUMMARY"
answer 1 "$UNREACHABLE" "$SUMMARY"
answer 1 "$UNREACHABLE" "$SUMMARY"
answer 0 "$SUMMARY"
expect 0 4 "three failed downloads, then valid"

begin
answer 1 "$UNREACHABLE" "$SUMMARY"
expect 1 4 "a schema that never arrives fails"
grep -q 'a schema could not be downloaded in 4 tries' "$work/out" || fail "the failure does not say why"
grep -qF -- "$UNREACHABLE" "$work/out" || fail "the failure does not name the schema"

begin
answer 1 "$INVALID" "$SUMMARY"
expect 1 1 "an invalid resource fails at once"

begin
answer 1 "$UNREACHABLE" "$INVALID" "$SUMMARY"
expect 1 1 "an invalid resource beside a failed download fails at once"

begin
answer 1 "$UNREACHABLE" "$SUMMARY"
answer 1 "$INVALID" "$SUMMARY"
expect 1 2 "a resource the retry finds invalid fails"

begin
answer 1 "$NO_SCHEMA" "$SUMMARY"
expect 1 1 "a kind without a schema fails at once"

begin
answer 2 "flag provided but not defined: -x"
expect 2 1 "another failure keeps its exit code"

begin
answer 1 "$SUMMARY"
expect 1 1 "a failure that names no resource fails at once"

begin
answer 1 "$UNREACHABLE" "$SUMMARY"
rc=0
KUBECONFORM_CACHE="$work/cache" timeout 300 "$ROOT/scripts/helm-chart-test.sh" >"$work/out" 2>&1 || rc=$?
if [ "$rc" -eq 1 ] && [ "$(wc -l <"$FAKE_DIR/calls")" -eq 4 ] &&
  grep -q '^FAIL: default: kubeconform (Kubernetes 1.31.0)$' "$work/out"; then
  echo "ok: the chart test fails when a schema never arrives"
else
  fail "the chart test with a schema that never arrives: exit $rc, want 1 after 4 calls"
  tail -20 "$work/out" | sed 's/^/    /' >&2
fi

exit "$status"
