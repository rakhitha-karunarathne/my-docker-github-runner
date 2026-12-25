# Plan: ARM64 support and several independent dispatchers

**Status: built (phases 1 to 6), not rolled out.** Nothing has run on a real ARM64 board, or on
two machines yet. Section 11 lists what was tried. Setup:
[multi-machine-setup.md](multi-machine-setup.md). Built differently from the plan below:

- The clean-up is done by the agent itself, once a day if `CLEANUP_KEEP_HOURS` is set, and
  from the dashboard. There is no script or systemd timer.
- `deploy-agent.cmd` stays, as a line that calls `deploy.cmd`, for hosts whose scripts use it.
- There is also `TEMP_WARN_CELSIUS`, and the warnings are in the dashboard on every platform.

## 1. Goal

Let the system run on x64 or ARM64, on Windows or Linux, and let several independent
dispatchers serve the same repos. **Everything that differs between installations is a
setting.** The code knows nothing about a particular board, machine or operating system.
With no new settings, a single machine still takes the same jobs as today.

The first use, and the example throughout this plan: add a cluster of 6 Orange Pi boards
(Armbian, each booting from its own 1 TB SSD) with its own dispatcher, independent of the
Windows one. Both serve the same repos:

- Backend jobs run on either side. The cluster gets first pick.
- Android jobs always run on Windows.
- If one side is down, the other still takes the backend jobs.
- Every host is run the same way, by an agent, and is watched and managed in its
  dispatcher's web UI.

Not goals: Android builds on ARM, or one dashboard for both systems.

### Settings

All are in `.env`, so each installation has its own.

| Setting | Default | Meaning | New? |
|---|---|---|---|
| `COMPOSE_PROFILES` | `dispatcher,agent` | What this machine runs: either one, or both | Yes |
| `RUNNER_LABELS`, `REQUIRED_LABEL` | x64, `local-docker` | Which jobs this dispatcher takes | No |
| `RUNNER_NAME_PREFIX` | `ldr` | Whose runner it is; unique per dispatcher | No |
| `CLAIM_DELAY_SECONDS` | `0` (off) | How long to leave a queued job to other dispatchers | Yes |
| `CLAIM_NOW_LABELS` | empty | Jobs with one of these labels skip the delay | Yes |
| `INSTALL_ANDROID` | `auto` | Android SDK in the runner image: `auto` (x64 only), `true` or `false` | Yes |
| `ANDROID_PACKAGES` | as today | Which SDK packages; today only a build argument | Moved to `.env` |
| `CLEANUP_KEEP_HOURS` | `0` (off) | Linux clean-up: remove unused images and build cache older than this | Yes |
| `DISK_WARN_PERCENT` | `85` | Linux clean-up: warn above this disk use | Yes |

Two ready-made files show complete configurations: `examples/env/windows-x64.env` and
`examples/env/linux-arm64-cluster.env`. An invalid value stops the dispatcher at start with a
message that names the setting.

Labels belong to a dispatcher, not to a host, so all hosts of one dispatcher must suit the
same jobs. Different platforms therefore get a dispatcher each. Labels per host would allow
one dispatcher for mixed hosts, but that is a larger change and not part of this plan.

## 2. Layout: a dispatcher, and an agent on every host

Today the dispatcher starts runners on its own machine itself, and through agents elsewhere.
That is two ways of doing the same thing. Instead:

- **The dispatcher only decides.** It talks to GitHub, chooses a host for each job, and
  serves the web UI and the agents. It starts no containers and no longer gets the Docker
  socket.
- **The agent runs the jobs.** It is the existing small service: it calls the dispatcher,
  starts and stops runners, and has no GitHub tokens or web page. Every host that runs jobs
  has one, including the dispatcher's own machine.

| Board | `COMPOSE_PROFILES` | Runs |
|---|---|---|
| `opi1` | `dispatcher,agent` | Dispatcher, agent, caching proxy, Docker Hub mirror |
| `opi2` to `opi6` | `agent` | Agent, caching proxy, Docker Hub mirror |

So the cluster has **1 dispatcher and 6 agents on 6 boards, and all 6 run jobs**. The
dispatcher can move to another machine later without changing how any board runs jobs.
The Windows laptop becomes `dispatcher,agent` and the Dell stays `agent`.

What this costs:

- A job on the dispatcher's machine starts up to 5 s later (`AGENT_SYNC_SECONDS`).
- If a dispatcher is down for more than 300 s, its hosts stop their running jobs, because
  nothing confirms any more that the repos are private. This now includes its own machine.
- Jobs on `opi1` can still get at the GitHub tokens. Jobs may use their board's Docker, and
  through it can read any file on that board. Only a dispatcher on a machine without an agent
  avoids this.

## 3. Which side takes a job

Routing is per job, by labels. In the example:

| | Windows | Orange Pi |
|---|---|---|
| `RUNNER_LABELS` | `self-hosted,linux,x64,local-docker` (unchanged) | `self-hosted,linux,arm64,local-docker` |
| `REQUIRED_LABEL` | `local-docker` (unchanged) | `local-docker` |
| `RUNNER_NAME_PREFIX` | `ldr` (unchanged) | `opi` |

```yaml
jobs:
  backend:                                        # either side
    runs-on: [self-hosted, local-docker]
  android:                                        # Windows only
    runs-on: [self-hosted, local-docker, x64]
```

**Before the cluster serves a repo, add `x64` to its Android jobs** and to any other job
that needs x64. Without it, the cluster would take them and they would fail.

- The two prefixes must differ, and neither may start with the other plus `-` (so not
  `ldr-arm`): each dispatcher deletes idle runners with its own prefix that it doesn't know.
- All six boards use the same `RUNNER_NAME_PREFIX` and `CACHE_VOLUME_PREFIX` (`opi`).
- Give the cluster its own token, limited to the repos that are ready for it. Tokens of one
  GitHub user share an hourly request limit, so this also saves requests.

### Keeping the dispatchers from competing

GitHub gives each job to only one runner, so a job never runs twice. But without a code
change both dispatchers start a runner for the same job, and the spare one holds a slot
until it gets another job or is removed after 15 idle minutes.

Any dispatcher can therefore be told to wait. The one without a delay gets first pick; with
more than two, give each a different delay. In the example only Windows sets one:

```
CLAIM_DELAY_SECONDS=120
CLAIM_NOW_LABELS=x64
```

The wait counts from when the dispatcher first sees the queued job. After it, the dispatcher
starts a runner only if the job is still queued and no other dispatcher has an idle online
runner that fits it. So here the cluster normally takes backend jobs, and Windows
takes them when the cluster is full or down, about 2 minutes later. The dispatchers need no
connection to each other. A rare spare runner is still possible and harmless.

One effect remains: a Windows runner started for an Android job also fits backend jobs, so
GitHub may give it one. The Android job then waits for the next runner.

## 4. Phase 1: images build on ARM64

Only `runner/Dockerfile` needs a change:

1. Replace the fixed `java-21-openjdk-amd64` path with a link that is right on both
   architectures.
2. Install the Android SDK depending on `INSTALL_ANDROID`. `auto` means only on x64, because
   Google's Linux build tools are x64 programs. `false` also gives x64 hosts without Android
   jobs a smaller image. `true` on ARM64 fails the build with a clear message. Keep
   `/opt/android-sdk` as an empty folder owned by `runner`, because a cache volume is mounted
   there.
3. With the default settings, the x64 image must stay the same apart from the Java link.

Add a CI job that builds the three images on a GitHub-hosted ARM64 runner, so ARM support
doesn't break unnoticed.

**Done when** the images build natively on ARM64, `java`, `docker` and `docker compose` run
in the runner image, and the x64 image still has a working `sdkmanager`.

## 5. Phase 2: an agent on every host

1. Remove the dispatcher's own path for local runners: starting, cleaning up, the watchdog's
   local part, its cache calls and its image check. All of it already exists for agents.
2. One `docker-compose.yml` with the profiles `dispatcher` and `agent`. The caching proxy and
   the mirror belong to `agent`. `docker-compose.agent.yml` goes away.
3. On a machine with both, the agent is added automatically at the first start, and reaches
   the dispatcher inside Docker's network. A single machine needs no extra setup.
4. Migration: the machine keeps its `HOST_NAME`, prefix and saved max runners, so its cache
   volumes are reused and the new agent takes over runners that are still working.

This changes the working Windows setup, so pause new jobs and let running ones finish before
deploying it, and update the Dell at the same time.

**Done when** the unit tests pass, the dispatcher works without the Docker socket, and the
laptop and the Dell run jobs as before.

## 6. Phase 3: deploying on Linux

The deploy scripts only run on Windows. Add `deploy.sh`, and make `deploy.cmd` and `deploy.sh`
do the same for either profile. `deploy-agent.cmd` then goes away.

Add the two example `.env` files, and a Linux section to `multi-machine-setup.md`.
Differences from Windows:

- The dashboard listens on `127.0.0.1` of `opi1`. Open it through SSH:
  `ssh -L 8081:localhost:8080 <user>@opi1`, then `http://localhost:8081`.
- Set `AGENT_PUBLISH` to `opi1`'s LAN address. Ports that Docker publishes bypass `ufw`, so
  a `ufw` rule doesn't protect this one. The connection itself needs a key per board.
- Give `opi1` a fixed address, and use it in the other agents' `DISPATCHER_URL`.

**Done when** a fresh Armbian board goes from `git clone` to online with one script and its
`.env` and secrets.

## 7. Phase 4: monitor and manage everything in the web UI

| | Today | Added |
|---|---|---|
| **See** | Online or offline, runners, jobs, cache | Memory, CPU load, disk use, temperature, software version, recent agent and runner logs |
| **Alerts** | Host offline | Disk nearly full, too hot, wrong version, no runner image |
| **Do** | Max runners, drain, kill a runner, cache settings and clean-up | Add or remove a host, give it a new key, set memory and CPUs per host, clean up Docker, restart the agent |

- Everything goes through the agent's existing connection, so agents still open no ports.
- An agent runs only a fixed list of actions, never commands sent to it.
- Only owners can change things, as now. Logs are for owners too, as they can hold private
  data.
- An agent with the wrong version is refused, but the UI shows it as "needs update" instead
  of only "offline".

**Not in the web UI:** the first installation of a board, Armbian updates, and updating this
software. For the last, a script on `opi1` updates all boards over SSH, one at a time. An
"update" button is possible later, if the images are published to a registry: an agent then
only has to pull them.

**Done when** each item in the table works for a host on another machine, and all agents
speak the new version.

## 8. Phase 5: keep Docker from filling a boot disk

This applies to any Linux host whose Docker storage is on its boot disk. The sizes are for a
1 TB SSD. A full disk would stop the board, not just its jobs. Today only the proxy cache has a size
limit. The Docker Hub mirror only expires images by age, and per-repo caches, job images and
build cache grow without limit. So the limit has to be around all of Docker:

1. **Hard limit.** Put Docker's storage on its own 800 GB filesystem, which leaves about
   100 GB for the system. Use a separate partition when installing a board from scratch, or
   an 800 GB disk image file mounted at start on a board already in use. Both Docker's
   `data-root` and containerd's `root` must be on it: recent Docker versions may keep
   images in containerd's folder. Docker must not start if it isn't mounted.
2. **Proxy cache:** `PROXY_CACHE_MB=204800` (200 GB).
3. **Weekly clean-up**, an optional script and systemd timer: unused images and build cache
   older than `CLEANUP_KEEP_HOURS` (168 on the boards). It must skip `gh-runner:latest`, which no container uses between jobs, so a plain
   `docker image prune -a` would delete it and the board would stop taking jobs. Give that
   image a label and exclude it.
4. **Warning** when Docker's filesystem is over `DISK_WARN_PERCENT` full. Per-repo caches are not deleted
   automatically; remove them by hand if this appears.

**Done when** filling Docker's storage on a test board fails the job but leaves the system
and SSH working, and the clean-up leaves the runner image in place.

## 9. Phase 6: the claim delay

Add the two settings from section 3 to `handle_repo` in the dispatcher, with unit tests for:
a job inside and past the delay, a job with a label in `CLAIM_NOW_LABELS`, a job taken by the other side in
the meantime, and an idle runner of the other side. Show "waiting for the other dispatcher"
as the job's phase in the dashboard. Correct `multi-machine-setup.md`, which says never to
run two dispatchers for the same repos.

**Done when** the tests pass, and with the default settings the existing tests pass unchanged.

## 10. Phase 7: roll out

1. **One board.** Set up `opi1`, with dispatcher and agent, and one small repo. Check:
   - the proxy's log says `gateway: on`. If the board's kernel lacks a needed firewall
     feature, jobs still run, but Maven and similar tools bypass the cache;
   - `docker info` has no `No memory limit support` warning, or memory limits do nothing;
   - checkout, a `setup-*` action, a service container and a Docker build all work.
2. **Both dispatchers on one repo.** Check that the Android job goes to Windows, that the
   backend job goes to the cluster without a spare runner on Windows, that Windows takes it
   when the cluster is paused, and that neither side deletes the other's runners.
3. **A second agent**, `opi2`. Unplug it during a job, and check that new jobs go to `opi1`.
4. **The other four boards**, then move repos over one at a time.

The boards are Orange Pi 5 with 16 GB of memory and 8 cores (4 fast, 4 slow). Start with **2
runners per board**, so 12 in the cluster, with `RUNNER_MEMORY=6g` and `RUNNER_CPUS=4`. That
leaves about 4 GB for the system, agent and proxy. Containers that a job starts itself, such
as a test database, are not covered by the runner's limit, so watch memory in the web UI
before allowing more.

Every update goes to all six boards: a dispatcher refuses agents that speak another version.

**Check in each repo before the cluster serves it:**

- Android and other x64-only jobs ask for `x64`.
- `actions/cache` keys include `runner.arch`, if they hold compiled files. Otherwise the two
  architectures restore each other's files.
- Service containers and job containers have ARM64 images.
- Downloaded tools and native packages have ARM64 versions.
- Jobs that build images for x64 servers ask for `x64`: images built on the boards are
  ARM64, and building x64 images on the boards needs slow emulation.

## 11. What was tried

- **Images on emulated ARM64:** all three build. In the runner image, Java, Docker, Buildx and
  Compose run, and there is no Android SDK. The dispatcher's unit tests pass on it. The
  proxy image was built but not run.
- **x64 runner image:** builds, and `sdkmanager` works.
- **A separate test stack** on one x64 machine, with a fake GitHub and a fake runner image: the
  dispatcher without Docker access and an agent on the same machine, plus a second agent with
  its own (nested) Docker. Tried: starting on both hosts, limits per host, the claim delay and
  `CLAIM_NOW_LABELS`, a dispatcher restart during jobs, a repo turning public, force kill, logs,
  clean-up, agent restart, an agent with another version, and adding and removing hosts in the
  dashboard.
- **Updating an installation of the previous version**, in the same test stack: a running job went
  on, the saved max runners was kept, and new jobs started.
- **Deploy scripts:** run with a stand-in for the `docker` command, not for real.
- **Not tried:** a real ARM64 board, real GitHub jobs with this version, two dispatchers on one
  repo, `limit-docker-disk.sh` and `update-hosts.sh` (only their syntax was checked),
  and temperature.

## 12. Open questions

- Is 2 minutes the right wait before Windows takes a backend job?
