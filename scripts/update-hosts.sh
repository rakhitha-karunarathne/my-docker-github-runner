#!/usr/bin/env bash
# Updates this repository on several Linux hosts over SSH, one after the other, and deploys
# each. Run it on the dispatcher's machine after updating that one with "git pull" and
# "./deploy.sh": agents of another version are refused until they are updated too.
#
#   scripts/update-hosts.sh opi2 opi3 opi4
#   REMOTE_DIR=/srv/runner scripts/update-hosts.sh pi@opi2
#
# First pause new jobs in the dashboard and wait for the running ones to finish.
# Each host needs SSH access with a key, git, and this repository in REMOTE_DIR
# (default: this folder's path here).
set -uo pipefail
[ $# -gt 0 ] || { sed -n '2,12s/^# \{0,1\}//p' "$0"; exit 2; }
dir="${REMOTE_DIR:-$(cd "$(dirname "$0")/.." && pwd)}"
failed=()
for host in "$@"; do
  echo "==> $host"
  # -n: ssh must not read this script's input
  if ! ssh -n -o BatchMode=yes "$host" "cd $(printf %q "$dir") && git pull --ff-only && bash deploy.sh"; then
    echo "==> $host FAILED" >&2
    failed+=("$host")
  fi
done
if [ ${#failed[@]} -gt 0 ]; then
  echo "Not updated: ${failed[*]}" >&2
  exit 1
fi
echo "All hosts updated."
