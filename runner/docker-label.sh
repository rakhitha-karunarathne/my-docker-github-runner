#!/bin/bash
# Installed as /usr/local/bin/docker, in front of the real docker command. It labels the
# containers and networks a job makes with the runner they belong to (its container id, which
# is the hostname), so the agent can remove them once that runner is gone, however it ended.
# Everything else is passed on unchanged. Compose needs no label: see job_leftovers in
# dispatcher.py.
real=/usr/bin/docker
id="$(cat /etc/hostname 2>/dev/null)"
[[ "$id" =~ ^[0-9a-f]{12}$ ]] || exec "$real" "$@"

args=("$@")
n=$#
i=0
# Skip docker's global options, to find the command
skip_options() {
  while [ "$i" -lt "$n" ]; do
    case "${args[$i]}" in
      --config|-c|--context|-H|--host|-l|--log-level|--tlscacert|--tlscert|--tlskey) i=$((i + 2)) ;;
      -*) i=$((i + 1)) ;;
      *) return ;;
    esac
  done
}
skip_options
at=
case "${args[$i]:-}" in
  run|create) at=$((i + 1)) ;;
  container) case "${args[$((i + 1))]:-}" in run|create) at=$((i + 2)) ;; esac ;;
  network) case "${args[$((i + 1))]:-}" in create) at=$((i + 2)) ;; esac ;;
esac
[ -n "$at" ] || exec "$real" "$@"
exec "$real" "${args[@]:0:$at}" --label "gh-dispatcher.job-of=$id" "${args[@]:$at}"
