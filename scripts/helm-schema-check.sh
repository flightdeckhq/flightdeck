#!/usr/bin/env bash
# Checks one rendered file of the Helm chart against the Kubernetes
# schemas with kubeconform, strictly (an unknown field fails), and tries
# again when the only thing that went wrong is a schema download.
#
# kubeconform fetches each schema from raw.githubusercontent.com the
# first time it needs it and keeps it in the cache directory, so another
# try only asks for what is still missing. A resource that is invalid,
# a schema that does not exist and every other failure end the check at
# once; a schema that still cannot be fetched after the last try fails
# it too. Nothing is ever skipped.
#
# Usage: scripts/helm-schema-check.sh <kubernetes version> <cache dir> <file>
# Exit code: 0 when every resource is valid, else kubeconform's own.
# scripts/helm-chart-test.sh calls it for every render.
set -euo pipefail

if [ $# -ne 3 ]; then
  echo "usage: $0 <kubernetes version> <cache dir> <file>" >&2
  exit 2
fi
version="$1" cache="$2" file="$3"

# How often a file is checked before a failed download counts, and the
# seconds between two tries. kubeconform already asks three times within
# about three seconds, which covers a dropped connection; three pauses
# of 15 s outlast a hiccup of the host of most of a minute, and leave
# most of the CI job's ten minutes when the host is really down.
readonly SCHEMA_CHECK_ATTEMPTS=4
readonly SCHEMA_RETRY_PAUSE_SECONDS=15

# What kubeconform prints for a resource whose schema did not arrive: no
# connection or a server error after its own tries, another HTTP status,
# and a body that broke off. A schema the host does not have (404) reads
# "could not find schema" and is not among them.
readonly DOWNLOAD_ERROR=' failed validation: (failed downloading schema at|error while downloading schema at|failed parsing schema from) https?://'

# only_downloads_failed <output>: at least one line reports a failed
# download, and no line reports anything else.
only_downloads_failed() {
  local problems
  problems="$(grep -v '^Summary: ' <<<"$1" || true)"
  grep -Eq -- "$DOWNLOAD_ERROR" <<<"$problems" && ! grep -Evq -- "$DOWNLOAD_ERROR" <<<"$problems"
}

attempt=1
while true; do
  rc=0
  out="$(kubeconform -strict -summary -cache "$cache" -kubernetes-version "$version" "$file" 2>&1)" || rc=$?
  [ "$rc" -ne 0 ] || exit 0
  printf '%s\n' "$out" >&2
  only_downloads_failed "$out" || exit "$rc"
  if [ "$attempt" -ge "$SCHEMA_CHECK_ATTEMPTS" ]; then
    echo "a schema could not be downloaded in $SCHEMA_CHECK_ATTEMPTS tries" >&2
    exit "$rc"
  fi
  echo "only schema downloads failed (try $attempt of $SCHEMA_CHECK_ATTEMPTS), trying again in ${SCHEMA_RETRY_PAUSE_SECONDS}s" >&2
  sleep "$SCHEMA_RETRY_PAUSE_SECONDS"
  attempt=$((attempt + 1))
done
