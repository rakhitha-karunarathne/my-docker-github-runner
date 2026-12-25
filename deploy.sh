#!/usr/bin/env bash
# Deploys this machine's part of the runner system on Linux: builds the images, starts or
# updates the containers, and waits until they work. What runs here is COMPOSE_PROFILES in
# .env: "dispatcher,agent", "agent" or "dispatcher". Setup: README.md, and for several
# machines docs/multi-machine-setup.md. The Windows version is deploy.cmd.
#
#   ./deploy.sh              build and start
#   ./deploy.sh --no-cache   extra arguments are passed to "docker compose build"
#
# Before deploying over running jobs, pause new jobs (or drain this host) in the dashboard
# and wait for the running jobs to finish.
set -euo pipefail
cd "$(dirname "$0")"
say() { echo "[deploy] $*"; }
fail() { say "$*" >&2; exit 1; }

command -v docker >/dev/null || fail "Docker is not installed or not on PATH."
docker info >/dev/null 2>&1 || fail "Can't reach Docker. Is it running, and may this user use it?"
docker compose version >/dev/null 2>&1 || fail "The Docker Compose plugin is missing."

if [ ! -f .env ]; then
  say "No .env found: copying .env.example to .env"
  cp .env.example .env
fi
# Last value of a setting in .env, without a Windows line end
setting() { sed -n "s/^$1=//p" .env | tail -n 1 | tr -d '\r'; }

if ! grep -q '^COMPOSE_PROFILES=' .env; then
  case "$(setting DISPATCHER_URL)" in
    https://*) profiles=agent ;;
    *) profiles=dispatcher,agent ;;
  esac
  printf '\n# What this machine runs (added by deploy.sh)\nCOMPOSE_PROFILES=%s\n' "$profiles" >> .env
  say "Added COMPOSE_PROFILES=$profiles to .env"
fi
profiles="$(setting COMPOSE_PROFILES)"
export COMPOSE_PROFILES="$profiles"
has() { case ",${profiles// /}," in *",$1,"*) return 0 ;; *) return 1 ;; esac; }
has dispatcher || has agent || fail "COMPOSE_PROFILES in .env must be dispatcher,agent or agent or dispatcher."

# On a first install the dashboard can be opened from other computers, so that whoever
# installs this reaches it. Owners can switch that off in the dashboard settings; with
# DASHBOARD_PUBLISH=127.0.0.1 the port isn't published for other computers at all. An
# existing install (it has dashboard users) keeps what it had: localhost only, unless set.
if has dispatcher && ! grep -q '^DASHBOARD_PUBLISH=' .env; then
  if [ -s secrets/dashboard/users.txt ]; then
    say "The dashboard stays on this machine only. For other computers too: DASHBOARD_PUBLISH=0.0.0.0 in .env"
  else
    printf '\n# Dashboard for other computers too (added by deploy.sh); owners can switch it off\nDASHBOARD_PUBLISH=0.0.0.0\n' >> .env
    say "Added DASHBOARD_PUBLISH=0.0.0.0 to .env: other computers can open the dashboard"
  fi
fi

mkdir -p secrets/tokens secrets/dashboard secrets/agent
if has dispatcher; then
  ls secrets/tokens/*.txt >/dev/null 2>&1 ||
    fail "No token files in secrets/tokens. Add one, for example secrets/tokens/<your-username>.txt"
  [ -z "$(setting DISPATCHER_URL)" ] ||
    fail "This machine runs the dispatcher, so leave DISPATCHER_URL empty in .env."
else
  case "$(setting DISPATCHER_URL)" in https://*) ;; *)
    fail "Set DISPATCHER_URL=https://<dispatcher machine>:8443 in .env" ;; esac
  case "$(setting HOST_NAME)" in ""|local)
    fail "Set HOST_NAME in .env to this host's id, as added in the dispatcher's dashboard." ;; esac
  [ -s secrets/agent/agent.key ] || fail "Missing secrets/agent/agent.key: the key shown when the host was added."
  [ -s secrets/agent/dispatcher.crt ] || fail "Missing secrets/agent/dispatcher.crt: the certificate shown when the host was added."
fi

say "Building images. The first runner image build takes a while."
images=(dispatcher)
if has agent; then images+=(proxy runner-image); fi
docker compose build "$@" "${images[@]}"
if has agent; then
  base="$(setting RUNNER_IMAGE)"
  for name in $(setting RUNNER_IMAGES | tr ',' ' '); do
    [ -f "images/$name/Dockerfile" ] || fail "RUNNER_IMAGES in .env lists $name, but there is no images/$name/Dockerfile"
    say "Building the $name runner image..."
    docker build --build-arg "BASE=${base:-gh-runner:latest}" -t "gh-runner-$name:latest" "images/$name"
  done
fi

say "Starting ($profiles)..."
docker compose up -d --remove-orphans

# "up -d" can leave a container on the previous image after a rebuild.
refresh() {
  local cid built running
  cid="$(docker compose ps -q "$1")"
  [ -n "$cid" ] || return 0
  running="$(docker inspect --format '{{.Image}}' "$cid")"
  built="$(docker image inspect --format '{{.Id}}' "$2")"
  [ "$running" = "$built" ] && return 0
  say "$1 is on an older image: recreating it"
  docker compose up -d --no-deps --force-recreate "$1"
}
if has dispatcher; then refresh dispatcher gh-runner-dispatcher:latest; fi
if has agent; then refresh agent gh-runner-dispatcher:latest; refresh proxy gh-runner-proxy:latest; fi

wait_for() {  # wait_for <service> <what> <python test>
  say "Waiting for $2..."
  local i
  for i in $(seq 60); do
    docker compose exec -T "$1" python -c "$3" >/dev/null 2>&1 && return 0
    sleep 2
  done
  say "It isn't ready after 2 minutes. Last log lines:"
  docker compose logs --tail 40 "$1"
  return 1
}
port="$(setting DASHBOARD_PORT)"; port="${port:-8080}"
if has dispatcher; then
  wait_for dispatcher "the dashboard" "import urllib.request as u; u.urlopen('http://localhost:$port/healthz', timeout=5)"
fi
if has agent; then
  wait_for agent "the agent to reach the dispatcher" \
    "import os,sys,time; sys.exit(time.time() - os.path.getmtime('/tmp/ldr-agent-ok') > 60)"
fi
docker compose ps
echo
if has dispatcher; then
  case "$(setting DASHBOARD_PUBLISH)" in
    ""|127.0.0.1|localhost|::1)
      say "Done. Dashboard: http://localhost:$port (on this machine only; from another one:"
      say "ssh -L 8081:localhost:$port $(id -un)@$(hostname), then http://localhost:8081)" ;;
    0.0.0.0|::)
      # This machine's address on the network of its default route
      ip="$(ip -4 route get 1.1.1.1 2>/dev/null | sed -n 's/.* src \([0-9.]*\).*/\1/p' | head -n 1)"
      say "Done. Dashboard: http://${ip:-<this machine>}:$port (and http://localhost:$port here)" ;;
    *) say "Done. Dashboard: http://$(setting DASHBOARD_PUBLISH):$port" ;;
  esac
  say "Owners can switch access from other computers off in the dashboard settings."
else
  say "Done. This host shows as online in the dispatcher's dashboard."
fi
