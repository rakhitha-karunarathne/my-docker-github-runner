# Plan: one dispatcher, agents on several machines

**Status: approach A is built** (phases 1 to 4, with the gaps listed under "Built so
far" in section 6). Since then, the dispatcher's own machine has an agent too, and
`docker-compose.agent.yml` is part of `docker-compose.yml`: see [arm64-plan.md](arm64-plan.md).
The text below describes the earlier design. It is covered by unit tests and was tried with real Docker and a real
HTTPS connection on one machine, but **not yet on two machines**. Approach B is not
built. Setup: [multi-machine-setup.md](multi-machine-setup.md).

**Decision:** one dispatcher, on the laptop, manages any number of Docker hosts. An agent
runs on each other host, and each host has its own runner limit. On the dispatcher's own
machine the dispatcher starts runners itself, without a separate agent. The
first two hosts are the laptop and the Dell, both Windows with Docker Desktop
(section 3.4).

Three designs were compared:

- **Approach A, standalone (chosen):** one dispatcher and an agent on each machine, all
  started with `docker compose`. No cluster software.
- **Approach B, Docker Swarm:** the same dispatcher and agents run as Swarm services,
  and Swarm moves the dispatcher to another machine if its machine fails.
- **Peer dispatchers:** a dispatcher on every machine, coordinating through GitHub only.
  Described in [peer-dispatchers-plan.md](peer-dispatchers-plan.md) and compared in
  section 5.

A was chosen because one place decides and sees every host, and the agents it needs are
also the base of B. B adds automatic failover of the dispatcher, and can be added later
without redoing the agents (section 6).

## 1. Goals

- Run CI jobs on several machines.
- Still start only one runner per CI job.
- Keep the private-only protection (R-PRIV-1 to R-PRIV-6) at least as strong as today.
- Keep the single-machine setup as simple as it is now.

Not a goal: saving a job whose machine dies. That job fails and must be re-run.

## 2. Design shared by both approaches

One dispatcher decides. An agent on each machine runs the containers. The agent is
needed either way, because a dispatcher controls only the Docker engine of the machine
it runs on.

| | Dispatcher (one) | Agent (one per machine) |
|---|---|---|
| Does | Polls GitHub, checks repos are private, registers runners, picks a machine, serves the dashboard | Starts, watches, removes and kills runner containers on its machine |
| Holds | GitHub tokens, users, settings | Its own key only |
| Talks to | GitHub | The dispatcher and its local Docker engine |

### 2.1 Handing over a job

```mermaid
sequenceDiagram
  participant G as GitHub API
  participant D as Dispatcher
  participant A as Agent
  participant R as Runner

  A->>D: report containers, free slots, health
  D->>G: poll queued jobs
  Note over D: pick a machine with a free slot
  D->>G: check the repo is still private
  D->>G: register a one-time runner
  A->>D: next report
  D-->>A: start command with the JIT configuration
  A->>R: start the container
  A->>D: confirm
  R->>G: take one job, run it, exit
```

- Agents always make the connection, every few seconds, so they need no open port.
- The agent runs the container-starting part of today's `Dispatcher.spawn`. Values that
  differ per machine are found there: the proxy's address, the Docker socket's group id
  and the free cache slot.
- If the agent doesn't confirm in time, the dispatcher deletes that registration and may
  try another machine. A late start is harmless, because the deleted registration can no
  longer take a job.
- Runners are plain containers in both approaches. Swarm must not manage them, because
  it could restart a CI job.

**One runner per job** holds because one dispatcher registers runners, and GitHub gives
each job to only one runner.

**Orphan cleanup.** `Dispatcher.handle_repo` deletes idle registrations that have no
*local* container. It must look at the containers of all agents instead. After a start,
it must wait until every known agent has reported, or has been silent long enough to
have killed its runners (section 2.2).

### 2.2 Private-only watchdog

The dispatcher keeps checking the visibility of repos with live runners and sends the
result to the agents. An agent kills its runners for a repo if:

- the repo is no longer private, or
- it has had no fresh confirmation for `WATCHDOG_FAIL_CLOSED_SECONDS` (300 by default).

So losing the dispatcher fails closed, but **a dispatcher that is down for longer than
that also kills running jobs**. Raising the limit gives more time, and leaves runners
unchecked for longer.

If the agent itself dies, nothing on that machine enforces this. Docker restarts the
agent, and it must check its existing runners before accepting work.

### 2.3 Where jobs run

- Limits apply per machine as well as in total.
- **A host that disappears** gets no more work. When its agent hasn't reported for a
  short time, the dispatcher treats the host as gone, and starts runners for queued jobs
  on any other host with a free slot, including the dispatcher's own machine. Its runners
  stop counting as available, so they can't hold queued jobs up. A runner handed to it
  but never confirmed is deleted and started elsewhere (section 2.1). Jobs already
  running there fail and must be re-run. When the host comes back, its agent first
  checks and cleans up its old runners, then gets work again.
- Prefer a machine that already has the repo's cache volumes.
- Machines can be drained: no new jobs, and running ones finish.
- Runners all carry the same labels, so all machines must suit them (Linux x64 today).
- Jobs of one workflow can land on different machines. A workflow that builds an image
  in one job and uses it in another must push it to a registry.

### 2.4 Cache

Each machine runs its own caching proxy and Docker Hub mirror, as today. Each machine
downloads a file once. The dashboard's cache page reaches each machine's cache through
its agent, because the cache API is a local Unix socket.

One shared cache was considered and rejected:

- Squid can't store its cache in a database, and two Squids can't share a cache folder.
- The proxy is the runners' network gateway, on a bridge network that exists only
  within one machine. If a shared proxy stopped, every running job would lose its network.
- One Squid serves hits at about 10 MB/s, which would limit all machines together.

## 3. Approach A: standalone

### 3.1 Architecture

```mermaid
flowchart LR
  GH[GitHub API]
  subgraph m0[Dispatcher machine]
    D[Dispatcher] --- F[(Local files:<br/>tokens, users, settings)]
  end
  subgraph m1[Machine 1]
    A1[Agent] --> R1[Runners]
    R1 --> P1[Caching proxy]
  end
  subgraph m2[Machine 2]
    A2[Agent] --> R2[Runners]
    R2 --> P2[Caching proxy]
  end
  D -->|poll jobs, register runners| GH
  A1 -->|HTTPS, own key| D
  A2 -->|HTTPS, own key| D
```

Each machine is an ordinary Docker host. The machines know nothing about each other;
each agent knows only the dispatcher's address.

### 3.2 Design

**Starting it.** On one machine, dispatcher and agent run together with the same steps
as today. For each extra machine, a second compose file starts the agent, proxy and
mirror. It needs the dispatcher's address, its certificate and an agent key.

**State** stays in local files (`secrets/`), as today. Lockout and two-factor replay
checks stay in memory, because there is only ever one dispatcher.

**Connection.** It can start containers on every machine, so it must be protected:

- HTTPS, with agents trusting only the dispatcher's own certificate.
- A separate key per agent, which can be revoked without affecting the others. A job can
  read its machine's agent key through the Docker socket, so a key must allow only that
  agent's own reports and commands.
- A port of its own, reachable from the local network or a VPN only.

**Dashboard** stays on `127.0.0.1` (R-SEC-8). The agent port serves no dashboard pages.

**Where jobs run.** Preferably not on the dispatcher's machine: a job there can read the
GitHub tokens through the Docker socket, as it already can today.

**Versions.** Machines are updated one by one, so the dispatcher must refuse agents of an
incompatible version with a clear message. Images are built on each machine or pulled
from a registry.

### 3.3 If the dispatcher's machine fails

No new jobs start until the dispatcher runs again. Queued jobs wait at GitHub, and
running jobs carry on until the watchdog limit (section 2.2).

Moving it is manual: restore `.env`, `secrets/` and the agent certificate and keys on
another machine, start it, and point the agents' address (preferably a DNS name) to it.
This needs a backup of those files, which contain secrets.

Never run two dispatchers for the same repos with the same `RUNNER_NAME_PREFIX`: they
would delete each other's idle runners.

### 3.4 Chosen setup: the laptop and the Dell

| | Laptop | Dell |
|---|---|---|
| Runs | Dispatcher, agent, proxy, mirror, runners | Agent, proxy, mirror, runners |
| Hardware | i5-8250U, 20 GB (14 GB for Docker), SSD | i7-6700, 16 GB, 256 GB SSD, 500 GB hard disk |
| Runner limit | Set per host in the dashboard, starting from the agent's `.env` | Same |
| Docker | Docker Desktop on Windows | Docker Desktop on Windows |

**Runner limits** become per host. The dashboard shows each host with its own maximum
runners, memory and CPUs, and owners change them there (R-SET-1 to R-SET-5, now per
host). A host's `.env` supplies its defaults. A total limit across hosts stays optional.

**Jobs on the laptop.** Jobs there can read the GitHub tokens through the Docker socket,
as they can today. Running jobs on the laptop keeps that risk, and is accepted for now.
Setting the laptop's limit to 0 removes it.

**The laptop is the dispatcher, so it must stay awake and reachable:**

- Set Windows not to sleep while plugged in, and closing the lid to do nothing. When the
  laptop sleeps, no new jobs start on any host, and running jobs on the Dell are killed
  after the watchdog limit (section 2.2).
- The Dell finds the laptop by name, not IP address, because the laptop's address can
  change. Both must be on the same local network, or on a VPN.
- Docker Desktop publishes the agent port on every network interface. Allow it in the
  laptop's Windows firewall for the private network profile only, and preferably for the
  Dell's address only.
- Choose Windows Update's active hours so updates don't restart the laptop during CI.

**The Dell:**

- Docker Desktop runs only while a user is signed in. Set it to start at sign-in, and
  have the Dell sign in automatically after a restart, or it runs no jobs after updates.
- Put a disk limit on Docker Desktop's disk, so it can't fill the 256 GB boot SSD. Lower
  `PROXY_CACHE_MB` (128 GB by default) to fit inside that limit. Folders on the hard disk
  could be mounted into containers, but on Windows they are much slower than Docker's own
  disk.
- It is the faster machine for CPU-heavy builds. Preferring it for jobs, or for jobs with
  a label such as `fast` (section 2.3), is a dashboard setting.

**Adding another host later** means installing Docker Desktop, starting the agent's
compose file with the laptop's address, its certificate and a new agent key, and setting
the host's limit in the dashboard.

### 3.5 Pros and cons

| Pros | Cons |
|---|---|
| Least to build and run; same tools as today | The dispatcher is a single point of failure, and moving it is manual |
| Works from two machines up, or on one | An outage longer than the watchdog limit kills running jobs |
| Docker Desktop and Docker Engine should both work | Each machine is set up and updated by hand |
| No shared storage, registry or database needed | We must build and look after the protected connection: certificate and keys |
| Dashboard stays private to one machine | Dispatcher files need a backup |
| A job can take over its own machine, not the others | |

## 4. Approach B: Docker Swarm

### 4.1 Architecture

```mermaid
flowchart LR
  GH[GitHub API]
  subgraph managers[Manager nodes, three]
    D[Dispatcher<br/>one replica]
    M2[Manager 2<br/>standby node]
    M3[Manager 3<br/>standby node]
  end
  S[(Shared state:<br/>users, settings)]
  subgraph w1[Worker node 1]
    A1[Agent] --> R1[Runners]
    R1 --> P1[Caching proxy]
  end
  subgraph w2[Worker node 2]
    A2[Agent] --> R2[Runners]
    R2 --> P2[Caching proxy]
  end
  D --- S
  D -->|poll jobs, register runners| GH
  A1 -->|encrypted overlay network| D
  A2 -->|encrypted overlay network| D
  D -.->|Swarm restarts it here if its node fails| M2
```

The dispatcher runs as a service with **one replica**, restricted to manager nodes. If it
or its node dies, Swarm starts a new one on another manager. No standby dispatchers run,
so we need no leader election of our own.

### 4.2 Design

**Services.** A stack file defines both. The agent is a global service, so Swarm starts
one on every worker, including workers added later.

```yaml
services:
  dispatcher:
    image: <registry>/gh-runner-dispatcher
    deploy:
      replicas: 1
      placement:
        constraints: [node.role == manager]
      update_config:
        order: stop-first   # never two during an update
  agent:
    image: <registry>/gh-runner-agent
    deploy:
      mode: global
      placement:
        constraints: [node.role == worker]
```

**State must follow the dispatcher:**

| State | On Swarm |
|---|---|
| GitHub tokens, agent key | Swarm secrets |
| Users, runner settings, `jwt.key` | Shared store: existing shared storage, a database, or Swarm's own config objects |
| Lockout, two-factor replay | Shared store, or reset on failover; a used code must never be accepted again (R-SEC-6) |
| Runners and jobs | Rebuilt from agent reports and GitHub |
| Recent jobs, security events | May be lost on failover; events stay in the logs |

A store on a single machine would become the new single point of failure. If the store is
missing or unreadable, the dispatcher must refuse to start. Otherwise it would see no
users and create the default `admin` account again.

**Majority check.** A manager cut off from the network can keep its old dispatcher running
while Swarm starts a new one. Before starting runners or deleting registrations, the
dispatcher checks that its manager is still part of a working majority, and does nothing
if it isn't. If two still overlap briefly, the usual cost is a spare idle runner.

**Connection.** Agents reach the dispatcher by service name over an encrypted overlay
network, so no port is opened and no address changes on failover. Agents still need a
key, because other containers could be attached to that network.

**Dashboard.** Swarm sends the published port to wherever the dispatcher runs. It can't
publish on `127.0.0.1` only (R-SEC-8), so the dashboard needs HTTPS or a firewall in
front, `DASHBOARD_COOKIE_SECURE=true`, and no default `admin`/`admin` password.

**Where jobs run.** Workers only. Jobs get their node's Docker socket, and on a manager
that means control of the whole swarm and its secrets.

**Deployment.**

- `docker stack deploy` doesn't build images, so all images go to a registry first.
- It ignores `container_name`, which the dispatcher uses to find the proxy. Find it by
  label instead.
- The proxy uses the default bridge network, `NET_ADMIN` and a sysctl. If a Swarm service
  can't provide that, the agent starts the proxy as a plain container.
- Use three managers: two tolerate no failures. Use Linux nodes with Docker Engine;
  Docker Desktop isn't suitable for a multi-node swarm.

### 4.3 If the dispatcher's machine fails

Swarm starts the dispatcher on another manager. This is a cold start, expected to take
seconds to about a minute (to be measured). Running jobs carry on, provided failover is
faster than the watchdog limit. Queued jobs wait at GitHub.

If a majority of managers is lost, dispatching stops, and running jobs are killed at the
watchdog limit.

### 4.4 Pros and cons

| Pros | Cons |
|---|---|
| The dispatcher recovers without anyone acting | Needs three managers, plus workers for the jobs |
| Short outages, so running jobs should survive them | Needs shared state, an image registry and a majority check |
| Agents are started and updated on every worker automatically | More to learn, run and debug: quorum, overlay networks, stack files |
| Secrets, overlay encryption and service names are built in | Linux with Docker Engine only |
| One command deploys everything | The dashboard is open to the network unless protected |
| | A job that reaches a manager controls the whole swarm |

## 5. Comparison

| | A: standalone | B: Docker Swarm |
|---|---|---|
| Dispatcher fails | Docker restarts its container; same data | Swarm restarts it; same data if the store is shared |
| Dispatcher's machine fails | Manual move from a backup | Automatic, about a minute expected |
| Job machine fails | Its jobs fail; other machines carry on | Same |
| Running jobs during an outage | Killed if it lasts longer than the watchdog limit | Should survive a failover |
| Fewest machines | One | Three managers and one worker, with jobs kept off managers |
| Operating systems | Any Docker host running Linux containers | Linux with Docker Engine |
| Dispatcher state | Local files, as today | Shared store and Swarm secrets |
| Agent connection | Own HTTPS port, certificate and keys | Overlay network and a key |
| Adding a machine | Start a compose file with a new key | Join it to the swarm |
| Updates | Machine by machine | Rolling, from one command |
| Image registry | Optional | Required |
| Dashboard | On `127.0.0.1` | Needs HTTPS or a firewall |
| Worst case of a malicious job | Takes over its machine | Same on a worker; the whole swarm on a manager |
| Agents, watchdog, cache, job handover | Section 2 | Section 2 |
| Extra work beyond section 2 | Certificate and keys, setup and move guides | Shared state, majority check, stack file, registry, dashboard protection |

**Choose A** if a person can restart or move the dispatcher when its machine fails, if
there are fewer than four machines, or if any of them runs Docker Desktop.

**Choose B** if CI must recover unattended, and three Linux machines are available as
managers besides the workers.

**Peer dispatchers** ([peer-dispatchers-plan.md](peer-dispatchers-plan.md)) were also
considered: a full dispatcher on every machine, coordinating only through GitHub. They
need no connection between machines, and each machine works on its own. They were not
chosen because each machine has its own dashboard and users, two machines can now and
then start one spare runner for the same job, and per-host limits, preferences and
draining are easier to manage from one dispatcher that sees every host.

## 6. Phases

| Phase | Approach | Work | Done when |
|---|---|---|---|
| 1 | Both | Split the dispatcher into a part that decides and a part that runs containers, still in one process | One machine works as it does today |
| 2 | Both | Agent program, protected connection, local watchdog, orphan cleanup across machines | One dispatcher runs jobs on two machines |
| 3 | Both | Machine choice, per-machine limits, drain, and the dashboard and cache page per machine | Everything can be managed from the dashboard |
| 4 | A | Compose file and setup guide for extra machines, backup and move guide | Tests pass for: agent dies, machine lost, connection cut, dispatcher restarted, dispatcher moved |
| 5 | B, only if needed | Try the assumptions below on a test swarm, then shared state, majority check, stack file, registry, dashboard protection | Tests pass for: dispatcher killed, its node cut off, a worker lost, the manager majority lost |

To keep B possible, phases 1 to 3 should put users and settings behind one small storage
interface, and keep the agent's connection settings (address, certificate, key) in
configuration.

**Built so far (approach A):**

- Phases 1 and 2: the container-starting part (`start_runner`) is shared by the
  dispatcher and the agent (`dispatcher.py agent`). The connection is HTTPS with a
  pinned certificate and a key per host (`add-host`). The agent confirms starts, and
  fails closed by itself. Orphan cleanup, idle cleanup and the watchdog cover every host.
- Phase 3: host choice (cache first, then free slots), a runner limit per host, drain,
  and the hosts table in the dashboard.
- Phase 4: `docker-compose.agent.yml`, `deploy-agent.cmd`, the setup, backup and move
  guide. The failure cases (agent gone, host lost, connection cut, start not confirmed,
  dispatcher gone) are unit tests, not tests on two machines.

Differences from the plan, and what is not built:

- The dispatcher's own machine runs no separate agent: the dispatcher starts runners
  there itself, as before. Its limit is the `max_runners` setting.
- Memory and CPUs per runner stay one setting for all hosts; only the runner limit is
  per host. There is no total limit across hosts, and no preference by job label.
- Users and settings are not behind a storage interface yet (needed only for B).

To check before phase 5:

- How long Swarm takes to replace the dispatcher when its container, or its node, fails.
- That a cut-off manager can reliably tell it has lost the majority.
- Whether the proxy can run as a Swarm service with its current network setup.

## 7. Open questions

1. How long may the dispatcher be down before running jobs are killed?
2. Approach A: are all machines on one local network, or is a VPN needed?
3. Approach A: should images be built on each machine or pulled from a registry?
4. Approach B: where do users and settings live?
