# Plan: running jobs on several machines

**Status: planned, not built.** Nothing here is implemented or tested. Today the
system runs on one machine; see [architecture.md](architecture.md) and
[requirements.md](requirements.md) for what exists.

## 1. Goals

- Run CI jobs on several machines, each with its own ordinary Docker engine.
- Still start only one runner per CI job.
- Keep the private-only protection (R-PRIV-1 to R-PRIV-6) at least as strong as today.
- Keep the single-machine setup as simple as it is now.

Not goals:

- Automatic failover of the dispatcher (section 3).
- Saving a job whose machine dies. That job fails and must be re-run.

## 2. Design

One dispatcher decides. An agent on each machine runs the containers. Both are
started with `docker compose`; there is no Swarm or other cluster software.

```mermaid
flowchart LR
  GH[GitHub API]
  D[Dispatcher<br/>jobs, tokens, dashboard]
  subgraph m1[Machine 1]
    A1[Agent] --> R1[Runners]
    R1 --> P1[Caching proxy]
  end
  subgraph m2[Machine 2]
    A2[Agent] --> R2[Runners]
    R2 --> P2[Caching proxy]
  end
  D -->|poll jobs, register runners| GH
  A1 -->|report, get work| D
  A2 -->|report, get work| D
```

| | Dispatcher (one) | Agent (one per machine) |
|---|---|---|
| Does | Polls GitHub, checks repos are private, registers runners, picks a machine, serves the dashboard | Starts, watches, removes and kills runner containers on its machine |
| Holds | GitHub tokens, users, settings | Its own agent key only |
| Talks to | GitHub | The dispatcher and its local Docker engine |

### 2.1 Handing over a job

1. The agent calls the dispatcher every few seconds. It reports its containers, free
   slots and health.
2. The dispatcher finds a queued job, picks a machine with a free slot, re-checks
   that the repo is private and registers a runner with GitHub.
3. The agent's next call returns a start command with the one-time JIT configuration.
4. The agent runs the container-starting part of today's `Dispatcher.spawn`. Values
   that differ per machine are found there: the proxy's address, the Docker socket's
   group id and the free cache slot.
5. The agent confirms. If it doesn't in time, the dispatcher deletes that
   registration and may try another machine. A late start is harmless, because the
   deleted registration can no longer take a job.

Agents always make the connection, so they need no open port.

**One runner per job** holds because only the dispatcher registers runners, and
GitHub gives each job to only one runner.

**Orphan cleanup.** `Dispatcher.handle_repo` deletes idle registrations that have no
*local* container. It must look at the containers of all agents instead. After a
restart, it must wait until every known agent has reported, or has been silent long
enough to have killed its runners (section 2.2).

### 2.2 Private-only watchdog

The dispatcher keeps checking the visibility of repos with live runners and sends the
result to the agents. An agent kills its runners for a repo if:

- the repo is no longer private, or
- it has had no fresh confirmation for `WATCHDOG_FAIL_CLOSED_SECONDS` (300 by default).

So losing the dispatcher fails closed, but **a dispatcher that is down for longer than
that also kills running jobs**. Raising the limit gives more time for restarts, and
leaves runners unchecked for longer.

If the agent itself dies, nothing on that machine enforces this. Docker restarts the
agent, and it must check its existing runners before accepting work.

### 2.3 Connection between agents and dispatcher

This connection can start containers on every machine, so it must be protected:

- HTTPS, with agents trusting only the dispatcher's own certificate.
- A separate key per agent, which can be revoked without affecting the others.
- A port of its own, reachable from the local network or a VPN only. The dashboard
  stays on `127.0.0.1` (R-SEC-8), and the agent port serves no dashboard pages.
- Jobs must not be able to act as an agent. A job has its machine's Docker socket, so
  it can read that machine's agent key. The key must therefore allow only that
  agent's own reports and commands.

### 2.4 Where jobs run

- Limits apply per machine as well as in total.
- Prefer a machine that already has the repo's cache volumes.
- "Drain" a machine from the dashboard: it gets no new jobs and finishes running ones.
- Runners all carry the same labels, so all machines must suit them (Linux x64 today).
- Jobs of one workflow can land on different machines. A workflow that builds an image
  in one job and uses it in another must push it to a registry.
- Preferably, run no jobs on the dispatcher's machine. A job there can read the
  GitHub tokens through the Docker socket, as it already can today.

### 2.5 Cache

Each machine runs its own caching proxy and Docker Hub mirror, as today. No database
or shared storage is needed. Each machine downloads a file once.

One shared cache was considered. Squid can't store its cache in a database, and two
Squids can't share one cache folder. The proxy is also the runners' network gateway on
a bridge network that exists only within one machine.

The dashboard's cache page reaches each machine's cache through its agent, because the
cache API is a local Unix socket.

### 2.6 Setup

- **One machine:** dispatcher and agent run together, with the same steps as today.
- **More machines:** a second compose file starts the agent, proxy and mirror. It needs
  the dispatcher's address, its certificate and an agent key.
- Images are built on each machine, or pulled from a registry.
- Docker Desktop and Docker Engine should both work, because each machine is an
  ordinary Docker host.
- The dispatcher must refuse agents of an incompatible version, with a clear message.

## 3. If the dispatcher's machine fails

No new jobs start until the dispatcher runs again. Queued jobs wait at GitHub, and
running jobs carry on until the watchdog limit in section 2.2.

To move it, restore `.env`, `secrets/` and the agent certificate and keys on another
machine, start it there, and point the agents' address (preferably a DNS name) to it.
Keep a backup of those files; they contain secrets.

Never run two dispatchers for the same repos with the same `RUNNER_NAME_PREFIX`: they
would delete each other's idle runners.

## 4. Phases

| Phase | Work | Done when |
|---|---|---|
| 1 | Split the dispatcher into a part that decides and a part that runs containers, still in one process | One machine works as it does today |
| 2 | Agent program, protected connection, local watchdog, orphan cleanup across machines | One dispatcher runs jobs on two machines |
| 3 | Machine choice, per-machine limits, drain, and the dashboard and cache page per machine | Everything can be managed from the dashboard |
| 4 | Compose file and setup guide for extra machines, backup and move guide, failure tests | Tests pass for: agent dies, machine lost, connection cut, dispatcher restarted, dispatcher moved |

## 5. Alternative considered: Docker Swarm

The first idea was a dispatcher run as a Swarm service with one replica, which Swarm
would restart on another manager node.

- **It would add** automatic failover of the dispatcher.
- **It would still need** the agents, because a dispatcher controls only its own
  machine's Docker engine.
- **It would also need** three manager machines, shared storage for users and settings,
  an image registry, a check for managers cut off from the others, and a way to protect
  the dashboard, because Swarm can't publish a port on `127.0.0.1` only.

The agents here don't depend on how the dispatcher is run, so automatic failover can be
added later without redoing them.

## 6. Open questions

1. How long may the dispatcher be down before running jobs are killed?
2. Are all machines on one local network, or is a VPN needed?
3. Should images be built on each machine or pulled from a registry?
