# Running jobs on several Docker hosts

One dispatcher, on one machine, starts runners on its own Docker host and on any
number of other Docker hosts. Each other host runs an **agent**: a small program that
starts and stops runner containers there when the dispatcher asks. Each host has its own
runner limit. The design is in [multi-machine-plan.md](multi-machine-plan.md).

The example below uses the setup the plan chose: the dispatcher on the **laptop**, an
agent on the **Dell**, both Windows with Docker Desktop.

```
 laptop (dispatcher)                         Dell (agent)
 ├─ dispatcher: polls GitHub, decides ◄────── agent: syncs every 5 s over HTTPS,
 │  where each job runs, dashboard            starts and stops runners here
 ├─ runners (limit: MAX_RUNNERS)             ├─ runners (limit: set in the dashboard)
 ├─ caching proxy, Docker Hub mirror         ├─ caching proxy, Docker Hub mirror
 └─ GitHub tokens                            └─ no GitHub tokens, no dashboard
```

## How it behaves

- **Where a job runs.** For each queued job, the dispatcher picks a host with a free
  slot. A host that already holds the repo's download cache comes first, then the host
  with the most free slots.
- **Handing over a job.** The dispatcher registers the runner at GitHub and sends the
  agent the start command, with the runner's one-time JIT config. The agent starts it
  and confirms. If it doesn't confirm within `START_CONFIRM_SECONDS` (120 s), the
  dispatcher deletes the registration, and the job starts on another host.
- **A host that disappears** (asleep, off, network cut, Docker stopped). After
  `AGENT_OFFLINE_SECONDS` (30 s) without a sync, the host gets no work, and its runners
  stop counting. Queued jobs start on the other hosts, including the dispatcher's own
  machine. Jobs that were running there fail and must be re-run.
- **Private-only, on every host.** The dispatcher's watchdog checks every repo with a
  runner on any host, every 20 s, and has the agent kill runners of a repo that is no
  longer private. Each agent also stops its runners by itself when their repo hasn't
  been confirmed private for `WATCHDOG_FAIL_CLOSED_SECONDS` (300 s), for example because
  it can't reach the dispatcher.
- **Idle runners** on other hosts are removed after `IDLE_TIMEOUT_SECONDS`, as on the
  dispatcher's machine.
- **Pause** (dashboard header) stops new jobs on every host. **Drain** stops new jobs on
  one other host: its running jobs finish.
- **Memory and CPUs per runner** (dashboard settings) apply to runners on every host.
- **Each host's download cache** is on the dashboard's cache page: pick the host at the
  top, or click the caching proxy's "on" in the Docker hosts table. A page for another
  host takes a few seconds, because its agent answers at its next sync.

## 1. The dispatcher's machine (laptop)

1. In `.env`:

   ```
   HOST_NAME=laptop
   AGENT_PORT=8443
   AGENT_PUBLISH=0.0.0.0
   ```

   `HOST_NAME` is the name the dashboard shows for this machine. `AGENT_PORT=8443` opens
   the port the agents call. `AGENT_PUBLISH=0.0.0.0` publishes it on every network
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

5. Add the Dell. This prints a key once:

   ```powershell
   docker compose exec dispatcher python /app/dispatcher.py add-host dell 2
   ```

   `dell` is the host's id (lowercase letters, digits and `-`); `2` is its runner limit,
   which you can change later in the dashboard. Running `add-host` again for the same
   host gives it a new key, and the old one stops working at once.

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
   - `agent.key`: the key that `add-host` printed.
   - `dispatcher.crt`: a copy of the laptop's `secrets\dashboard\agent-tls.crt`.

   The key is a secret: copy it over a private channel and don't commit it.
   `secrets/` is git-ignored.
4. Copy `.env.example` to `.env` and set:

   ```
   HOST_NAME=dell
   DISPATCHER_URL=https://laptop:8443
   PROXY_CACHE_MB=40960
   ```

   `HOST_NAME` must be the id given to `add-host`. In `DISPATCHER_URL`, use a name for
   the laptop that the Dell's containers can resolve (see Troubleshooting); a DHCP
   reservation in the router plus the IP address also works. Keep the proxy cache size
   inside Docker Desktop's disk limit. `RUNNER_NAME_PREFIX`, `RUNNER_IMAGE`,
   `CACHE_VOLUMES` and the `CACHE_PROXY*` and `PROXY_*` settings apply on this host
   too; the runner limit, memory and CPUs come from the dispatcher.
5. Run `deploy-agent.cmd`. It builds the images, starts the agent, the caching proxy
   and the Docker Hub mirror, and waits until the agent has reached the dispatcher.
6. In the laptop's dashboard, the **Docker hosts** table now shows `dell` online.
   Owners set each host's **max runners** there, and **drain** a host before
   maintenance.

To use the Docker Hub mirror on the Dell, add `"registry-mirrors": ["http://localhost:5000"]`
to its Docker Engine settings, as on the laptop (see the README).

## 3. Updating

- **The Dell:** drain it in the dashboard, wait for its running jobs, run
  `deploy-agent.cmd`, then click **take new jobs**. A host without git gets the code
  through a shared folder instead: `update-dell.cmd` on the laptop copies the committed
  code to `\\192.168.1.77\git-hub-runner-workspace\my-docker-github-runner` (or the
  folder given as its argument), keeping that host's `.env` and `secrets\`.
- **The laptop:** pause new jobs as before deploying. While the dispatcher restarts,
  runners on the Dell keep going; they are stopped only if the dispatcher stays away
  longer than 300 s.

Update both to the same version of this repository. A dispatcher refuses an agent that
speaks another version: the agent's log then says to update both.

## 4. Backup and moving the dispatcher

The dispatcher's state is in files on its machine: `.env`, `secrets\tokens\`, and
`secrets\dashboard\` (users, settings, `agents.json` with the hosts and their key
hashes, and `agent-tls.crt` and `agent-tls.key`). Back these up somewhere private:
they hold secrets.

To move the dispatcher to another machine: stop it, restore those files there, deploy,
and change `DISPATCHER_URL` on each agent host. The agents keep working with the same
keys and certificate. Never run two dispatchers for the same repos.

## 5. Security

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
  can read the tokens, as before; set the laptop's limit to 0 to run no jobs there.

## 6. Troubleshooting

- **The host stays "not connected yet".** On the Dell, run
  `docker compose -f docker-compose.agent.yml logs agent`.
  - `can't reach the dispatcher`: check the name in `DISPATCHER_URL`, the laptop's
    firewall rule, and that `AGENT_PORT=8443` is set on the laptop.
  - `HTTP 401`: the key or `HOST_NAME` doesn't match `add-host`.
  - `HTTP 409`: the agent and the dispatcher are different versions; update both.
  - `certificate is not the one in AGENT_CERT_FILE`: copy the laptop's
    `agent-tls.crt` again.
- **Can the Dell's containers resolve the laptop's name?**

  ```powershell
  docker run --rm gh-runner-dispatcher:latest python -c "import socket; print(socket.gethostbyname('laptop'))"
  ```

  If not, try `laptop.local` or the name your router gives it, or use a DHCP
  reservation and the IP address.
- **"host dell did not start runner … in time"** in the dashboard's events: the agent
  didn't confirm the start; the job was started elsewhere. Check the agent's log.
- **"no runner image"** for a host: build it there with `deploy-agent.cmd`.
