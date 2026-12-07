#!/bin/bash
# Ephemeral JIT runner: registers for exactly one job in one repo, then exits.
set -euo pipefail
if [ -z "${JIT_CONFIG:-}" ]; then
  echo "JIT_CONFIG is not set; this container must be started by the dispatcher." >&2
  exit 1
fi
cfg="$JIT_CONFIG"
unset JIT_CONFIG   # don't leak it into job steps
exec /home/runner/run.sh --jitconfig "$cfg"
