# Running jobs on several machines

One **dispatcher** decides where each job runs, and an **agent** on every Docker host starts
and stops the runners there. The dispatcher's own machine has an agent too, which the
dispatcher sets up by itself. Everything is watched and managed in the dispatcher's
dashboard. A machine's role is `COMPOSE_PROFILES` in its `.env`:

| `COMPOSE_PROFILES` | Runs |
|---|---|
| `dispatcher,agent` | The dispatcher, and jobs. The main machine |
| `agent` | Jobs, for a dispatcher elsewhere |
| `dispatcher` | Only the dispatcher: no jobs here, so no job can get at the GitHub tokens |

```
 main machine (dispatcher,agent)             each other machine (agent)
 ├─ dispatcher: polls GitHub, decides ◄────── agent: syncs every 5 s over HTTPS,
 │  where each job runs, dashboard      ▲     starts and stops runners there
 ├─ agent ──────────────────────────────┘    ├─ runners
 ├─ runners                                  ├─ caching proxy, Docker Hub mirror
 ├─ caching proxy, Docker Hub mirror         └─ no GitHub tokens, no dashboard
 └─ GitHub tokens
```

All hosts of one dispatcher get the same kinds of jobs, so they need the same processor type.
Different platforms, such as x64 Windows machines and ARM64 boards, each get their own
dispatcher; both can serve the same repos (section 5).

The examples use a **laptop** as the main machine and a **Dell** as another host, both
Windows with Docker Desktop. For Linux, see also [Linux hosts](#linux-hosts).

## How it behaves

- **Where a job runs.** For each queued job, the dispatcher picks a host with a free
  slot and the job's [runner image](../README.md#runner-images). The least loaded host (share of its
  slots in use) comes first, so a host with 4 slots gets twice as many jobs as one with 2. Between
  equally loaded hosts, one that already holds the repo's download cache comes first. The first
  job of a repo on each host starts slower, while its caches fill.
- **Handing over a job.** The dispatcher registers the runner at GitHub and sends the
  agent the start command, with the runner's one-time JIT config. The agent starts it
  and reports how far it is at every sync. The dispatcher waits while a start is reported, up to
  `START_MAX_SECONDS` (15 minutes). It gives up earlier if the start isn't reported for
  `START_CONFIRM_SECONDS` (120 s) or the host goes offline. Then the job starts again, on
  another host if one is free, and the first host is told to clean up.
- **A host that disappears** (asleep, off, network cut, Docker stopped). After
  `AGENT_OFFLINE_SECONDS` (30 s) without a sync, the host gets no work, and its runners
  stop counting. Queued jobs start on the other hosts, including the dispatcher's own
  machine. Jobs that were running there fail and must be re-run. When
  the host is back, it removes the runners whose jobs were moved.
- **Private-only, on every host.** The dispatcher's watchdog checks every repo with a
  runner on any host, every 20 s, and has the agent kill runners of a repo that is no
  longer private. Each agent also stops its runners by itself when their repo hasn't
  been confirmed private for `WATCHDOG_FAIL_CLOSED_SECONDS` (300 s), for example because
  it can't reach the dispatcher.
- **Idle runners** are removed after `IDLE_TIMEOUT_SECONDS`.
- **Pause** (dashboard header) stops new jobs on every host. **Drain** stops new jobs on
  one host: its running jobs finish.
- **Memory and CPUs per runner** (dashboard settings) apply on every host that has no
  values of its own (Docker hosts, **manage**).
- **If the dispatcher is down** for more than 300 s, every host stops its running jobs, its
  own machine included, because nothing confirms any more that their repos are private.
- **Each host's download cache** is on the dashboard's cache page: pick the host at the
  top, or click the caching proxy's "on" in the Docker hosts table. A page for another
  host takes a few seconds, because its agent answers at its next sync.

## 1. The dispatcher's machine (laptop)

1. In `.env`:

   ```
   COMPOSE_PROFILES=dispatcher,agent
   HOST_NAME=laptop
   AGENT_PUBLISH=0.0.0.0
   ```

   `HOST_NAME` is the name the dashboard shows for this machine. `AGENT_PUBLISH=0.0.0.0`
   publishes the port the agents call (8443, or `AGENT_PUBLISH_PORT`) on every network
   interface, so the next step limits who can reach it.

2. Allow the port in the Windows firewall for the private network profile only, and
   only from the Dell's address. In PowerShell as administrator:

   ```powershell
   New-NetFirewallRule -DisplayName "Local runners: agents" -Direction Inbound -Protocol TCP -LocalPort 8443 -Profile Private -RemoteAddress 192.168.1.20 -Action Allow
   ```

   Replace `192.168.1.20` with the Dell's address. Check that Windows treats your home
   network as **Private** (Settings > Network & internet).

3. Keep the laptop awake and reachable: set it not to sleep while plugged in, and
   closing the lid to do nothing. Set Windows Update's active hours to cover the hours
   CI runs. When the laptop sleeps, no new jobs start on any host, and the Dell's
   running jobs are stopped after 300 s.

4. Deploy as usual with `deploy.cmd`. The dispatcher creates its certificate for the
   agents in `secrets\dashboard\agent-tls.crt` on the first start.

5. In the dashboard, under **Docker hosts**, click **add host**. Give it an id (`dell`:
   lowercase letters, digits and `-`) and its runner limit. The dialog then shows a key, a
   certificate and the lines for the Dell's `.env`. The key is shown only once; **manage** >
   **New key** makes another, and the old one stops working at once.

The same from the command line, for example over SSH:

```powershell
docker compose exec dispatcher python /app/dispatcher.py add-host dell 2
```

Other commands: `list-hosts`, and `remove-host dell` (its agent is refused from then on,
and its runners stop within 300 s).

## 2. Each other host (Dell)

1. Install Docker Desktop. In its settings:
   - **Start Docker Desktop when you sign in.** Docker Desktop runs only while a user is
     signed in, so also have Windows sign in automatically after a restart, or the
     host runs no jobs after updates.
   - **Resources > Disk usage limit**, so Docker's disk can't fill the boot SSD.
2. Copy this repository to the Dell, for example with `git clone`.
3. Create `secrets\agent\` and put two files in it:
   - `agent.key`: the key from the dialog.
   - `dispatcher.crt`: the certificate from the dialog, or a copy of the laptop's
     `secrets\dashboard\agent-tls.crt`.

   The key is a secret: copy it over a private channel and don't commit it.
   `secrets/` is git-ignored.
4. Copy `.env.example` to `.env` and set:

   ```
   COMPOSE_PROFILES=agent
   HOST_NAME=dell
   DISPATCHER_URL=https://laptop:8443
   PROXY_CACHE_MB=40960
   ```

   `HOST_NAME` must be the id the host was added with. In `DISPATCHER_URL`, use a name for
   the laptop that the Dell's containers can resolve (see Troubleshooting); a DHCP
   reservation in the router plus the IP address also works. Keep the proxy cache size
   inside Docker Desktop's disk limit. `RUNNER_NAME_PREFIX` and
   `CACHE_VOLUME_PREFIX` must be the same as on the laptop. `RUNNER_IMAGE`, `CACHE_VOLUMES` and the `CACHE_PROXY*` and `PROXY_*` settings apply on this host
   too; the runner limit, memory and CPUs come from the dispatcher.
5. Run `deploy.cmd`. It builds the images, starts the agent, the caching proxy
   and the Docker Hub mirror, and waits until the agent has reached the dispatcher.
6. In the laptop's dashboard, the **Docker hosts** table now shows `dell` online.
   Owners set each host's **max runners** there, and **drain** a host before
   maintenance.

To use the Docker Hub mirror on the Dell, add `"registry-mirrors": ["http://localhost:5000"]`
to its Docker Engine settings, as on the laptop (see the README).

### Linux hosts

The steps are the same, with `bash deploy.sh` instead of `deploy.cmd`. For a cluster from scratch, follow
[orange-pi-setup.md](orange-pi-setup.md). It needs Docker Engine with
the Compose plugin. x64 and ARM64 both work; the images are built on the machine itself.

- **Port:** set `AGENT_PUBLISH` to the main machine's LAN address, give it a fixed address
  (a DHCP reservation), and use that in the other hosts' `DISPATCHER_URL`. Ports published by
  Docker bypass `ufw`, so a `ufw` rule doesn't protect this one. Callers need a host's key.
- **Dashboard:** other computers open it at `http://<main machine>:8080`, which `deploy.sh`
  prints. Owners can switch that off in the dashboard settings; then open it through SSH,
  at `http://localhost:8081`:

  ```
  ssh -L 8081:localhost:8080 <user>@<main machine>
  ```

  See "Reaching it from elsewhere" in the README.

- **Disk:** if Docker's storage is on the disk the machine boots from, a full disk stops the
  whole machine. Before the first deploy, or later while no jobs run, give Docker a fixed
  part of it. For 800 GB of a 1 TB disk:

  ```
  sudo scripts/limit-docker-disk.sh 800
  ```

  The script explains what it changes. A separate partition for `/var/lib/docker` and
  `/var/lib/containerd` does the same on a machine you install from scratch. Also keep
  `PROXY_CACHE_MB` well inside that size, and set `CLEANUP_KEEP_HOURS` (for example `168`) on
  machines used only for this, so that old images are deleted every day.
- **Check** `docker info` for `No memory limit support`: with that warning, the memory limit per
  runner does nothing. Check the proxy's log for `gateway: on`: without it, jobs run, but
  Maven and other tools that ignore proxy settings aren't cached.
- **Disk and memory use, load and temperature** of each host are in the dashboard.

A complete example for a cluster of ARM64 boards is in
[examples/env/linux-arm64-cluster.env](../examples/env/linux-arm64-cluster.env).

## 3. Updating

- **The Dell:** drain it in the dashboard, wait for its running jobs, run
  `deploy.cmd`, then click **take new jobs**. A host without git gets the code
  through a shared folder instead: `update-dell.cmd` on the laptop copies the committed
  code to `\\192.168.1.77\git-hub-runner-workspace\my-docker-github-runner` (or the
  folder given as its argument), keeping that host's `.env` and `secrets\`.
- **SSH from the laptop to the Dell (optional):** with the OpenSSH server running on the
  Dell, run `scripts\setup-ssh-key.ps1 -User <account on the Dell>` on the laptop (add
  `-Address` if the Dell isn't `192.168.1.77`). It asks for the Windows password once,
  then `ssh dell` logs in with a key.
- **The laptop:** pause new jobs as before deploying. While the dispatcher restarts,
  runners on the Dell keep going; they are stopped only if the dispatcher stays away
  longer than 300 s.

- **Several Linux hosts at once:** pause new jobs, wait for the running ones, update the main
  machine with `git pull` and `./deploy.sh`, then run there:

  ```
  scripts/update-hosts.sh opi2 opi3 opi4
  ```

  It logs in to each host with SSH, one after the other, and does the same.

Update all hosts to the same version of this repository. A dispatcher refuses an agent that
speaks another version, and the dashboard shows that host as **needs update**.

- **Only the dispatcher, without stopping jobs.** For a change to the dispatcher alone (the
  dashboard, choosing hosts), rebuild and restart just that container on the main machine.
  Runners and agents keep going:

  ```
  docker compose build dispatcher
  docker compose up -d --no-deps dispatcher
  ```

  The agents share the dispatcher's image, but keep running the code they started with. The
  dashboard then says the host *runs another version of this software*. They still get jobs.
  Restart them when idle (next point). Changes to how runners are started (for example
  `host.docker.internal`) only apply once the agent is restarted.
- **Restart a host when idle.** **Drain** the host in the dashboard, so it takes no new jobs
  and its running ones finish. When it shows no runners, restart its containers, then click
  **take new jobs**. For the agent alone:

  ```
  docker compose up -d --no-deps agent
  ```

  An agent that stops leaves its runners running, and picks them up again when it starts. So
  restarting an agent over running jobs doesn't stop them. Only a start that is under way at
  that moment is lost, and the dispatcher starts that job again. Draining first avoids even that.

**Coming from a version without `COMPOSE_PROFILES`:** pause new jobs, wait for the running ones
to finish, and deploy every host. The deploy script adds the setting to `.env` by itself.
The main machine keeps its name, max runners, users and caches; the jobs there are now
started by an agent container. `docker-compose.agent.yml` is gone, and
`deploy-agent.cmd` just calls `deploy.cmd`.

## 4. Backup and moving the dispatcher

The dispatcher's state is in files on its machine: `.env`, `secrets\tokens\`, and
`secrets\dashboard\` (users, settings, `agents.json` with the hosts and their key
hashes, and `agent-tls.crt` and `agent-tls.key`). Back these up somewhere private:
they hold secrets.

To move the dispatcher to another machine: stop it, restore those files there, deploy,
and change `DISPATCHER_URL` on each agent host. The agents keep working with the same
keys and certificate. Don't run the old and the new one at the same time.

## 5. Several dispatchers for the same repos

Independent dispatchers, each with its own hosts, tokens and dashboard, can serve the same
repos. They need no connection to each other. Jobs choose with their labels. For example, an
x64 Windows setup next to a cluster of ARM64 boards:

| | Windows | Cluster |
|---|---|---|
| `RUNNER_LABELS` | `self-hosted,linux,x64,local-docker` | `self-hosted,linux,arm64,local-docker` |
| `RUNNER_NAME_PREFIX`, `CACHE_VOLUME_PREFIX` | `ldr` | `opi` |
| `CLAIM_DELAY_SECONDS` | `120` | `0` |
| `CLAIM_NOW_LABELS` | `x64,android,android-emulator` | |
| `RUNNER_IMAGES` | `frontend,backend,android,android-emulator` | `frontend,backend` |

```yaml
jobs:
  backend:                                        # either side; the cluster first
    runs-on: [self-hosted, local-docker]
  android:                                        # only on Windows
    runs-on: [self-hosted, local-docker, android]
```

- **Runner images:** a job type that only one side has an image for runs only there. Repo rules are
  per dispatcher, so add a repo's rule in both dashboards, or the other side uses its own choice.
- **`RUNNER_IMAGES` is per host**, also between the hosts of one dispatcher. To run a job type on one
  host only, list its image only there. For example, only a host with a fast enough processor lists
  `android-emulator`. While that host is full or offline, those jobs wait.
- **Different prefixes, always.** Each dispatcher deletes idle runners that carry its prefix and
  that it doesn't know. So neither prefix may be the other one plus `-` and more
  (not `ldr` and `ldr-arm`). All hosts of one dispatcher share its prefix.
- **`CLAIM_DELAY_SECONDS`** leaves a queued job to the other dispatchers for that long. After it,
  this one starts a runner only if the job is still queued and no idle runner of
  another dispatcher fits it. The one without a delay gets first pick, and the other takes over
  when that one is full or down. With three or more, give each its own delay. Jobs with one of
  the `CLAIM_NOW_LABELS` don't wait.
- GitHub gives each job to one runner only, so no job runs twice. Without a delay, though, both
  sides start a runner for the same job, and the spare one holds a slot until it is idle for
  `IDLE_TIMEOUT_SECONDS`.
- A runner started for an `x64` job also fits jobs without that label, and GitHub may give it
  one of those. The `x64` job then waits for the next runner.
- **Tokens:** give each dispatcher its own, limited to the repos it should serve. Tokens of one
  GitHub user share one hourly request limit.

**Before ARM64 machines serve a repo**, check that:

- Android jobs ask for `android`, and others that need x64 for `x64`;
- `actions/cache` keys contain `${{ runner.arch }}` if they hold compiled files;
- images that jobs run, and tools they download, exist for ARM64;
- jobs that build images for x64 servers ask for `x64`.

## 6. Security

- The agents' port serves only the agent sync over HTTPS: no dashboard pages. The
  dashboard stays on `127.0.0.1`.
- Each agent trusts only the dispatcher's own certificate (pinned: the exact
  certificate in `dispatcher.crt`), so it never sends its key to anything else.
- Each host has its own key. The dispatcher stores only its SHA-256 hash, and a key
  only lets its holder sync as that one host.
- The agent never sees GitHub tokens. It gets one JIT config per runner it starts.
- Jobs can reach the Docker socket of their host, as on the dispatcher's machine. A job
  on the Dell can therefore read that host's agent key and see the other runners
  there, but not the GitHub tokens, which exist only on the laptop. A job on the laptop
  can read the tokens. To rule that out, set the laptop's max runners to 0, or use
  `COMPOSE_PROFILES=dispatcher` there.
- An agent does only a fixed list of things: start and stop runners, cache calls, its logs,
  the Docker clean-up and restarting itself. It never runs commands that it is sent. Only owners
  can ask for these, and see logs.

## 7. Troubleshooting

- **The host stays "not connected yet".** On the Dell, run
  `docker compose logs agent`.
  - `can't reach the dispatcher`: check the name in `DISPATCHER_URL`, the laptop's
    firewall rule, and `AGENT_PUBLISH` on the laptop.
  - `HTTP 401`: the key or `HOST_NAME` isn't the one the host was added with.
  - `HTTP 409`: the agent and the dispatcher are different versions; update both.
  - `certificate is not the one in AGENT_CERT_FILE`: copy the laptop's
    `agent-tls.crt` again.
- **Can the Dell's containers resolve the laptop's name?**

  ```powershell
  docker run --rm gh-runner-dispatcher:latest python -c "import socket; print(socket.gethostbyname('laptop'))"
  ```

  If not, try `laptop.local` or the name your router gives it, or use a DHCP
  reservation and the IP address.
- **"host dell was still starting a runner after 15 minutes"**, "didn't confirm a start" or "lost
  track of a start" in the dashboard's events: the job was started again and the runner is
  cleaned up on that host. Check the agent's log. For very slow disks, raise
  `START_MAX_SECONDS`.
- **"Docker doesn't answer"** for a host: Docker is there but too busy, usually with large
  images or new cache volumes. The host gets jobs again by itself. If it stays, restart Docker.
- **"no runner image"** for a host: it has neither the standard image nor one of its `RUNNER_IMAGES`.
  Build them there with `deploy.cmd`.
- **"only ... jobs"** next to a host's state: the standard image is missing there, so it only takes jobs
  for the images named. If you didn't intend that, run `deploy.cmd` there.
- **"runs another version of this software"** for a host: see "Only the dispatcher, without
  stopping jobs" in [Updating](#3-updating).
- **Jobs can't resolve `host.docker.internal`** (Testcontainers: "Could not connect to Ryuk"):
  the host's agent predates the mapping it adds on Docker Engine. Update and restart the agent.
- **A host that was removed, or added a moment ago, isn't seen:** fixed. The dispatcher reads
  `agents.json` again when the file is replaced, not only when its time stamp changes. Before,
  two saves in the same tick (for example `add-host` and `remove-host` straight after each other)
  could leave the dispatcher on the old list, so a removed host was still accepted.
