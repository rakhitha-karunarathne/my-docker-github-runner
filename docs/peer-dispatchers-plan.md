# Plan: peer dispatchers on several machines

**Status: alternative considered, not chosen.** The chosen design is approach A in the
[multi-machine plan](multi-machine-plan.md): one dispatcher on the laptop, with an agent
on each Docker host. This document is kept as the alternative it was compared with
(section 5 there). Nothing here is implemented or tested. For what exists, see
[architecture.md](architecture.md) and [requirements.md](requirements.md).

## 1. Goals

- Run the whole system on several Windows machines with Docker Desktop: first this
  laptop, then the Dell.
- Each machine runs its own dispatcher and runners, with its own runner limit.
- The machines share the load: a queued job is picked up by whichever machine has a
  free slot.
- Still start one runner per queued job, not one per machine.
- If one machine is off or broken, the others carry on without it.
- Keep the private-only protection (R-PRIV-1 to R-PRIV-6) as strong as today.

Not goals: moving a running job to another machine, or one dashboard for all machines
(section 7).

## 2. Idea

Each machine runs today's complete stack: dispatcher, caching proxy, Docker Hub mirror
and runners. The machines never talk to each other. **They coordinate through GitHub**,
which already knows every queued job and every registered runner.

```mermaid
flowchart LR
  GH[GitHub API<br/>queued jobs, registered runners]
  subgraph laptop[Laptop]
    D1[Dispatcher<br/>limit 3] --> R1[Runners]
    R1 --> P1[Caching proxy]
  end
  subgraph dell[Dell]
    D2[Dispatcher<br/>limit 4] --> R2[Runners]
    R2 --> P2[Caching proxy]
  end
  D1 <-->|poll, register, list runners| GH
  D2 <-->|poll, register, list runners| GH
```

This needs no network connection, port, certificate or shared storage between the
machines, and no leader. A machine joins by starting the stack, and leaves by stopping it.

| Option | Coordination | Main cost |
|---|---|---|
| **Peers through GitHub (this plan)** | GitHub's lists of jobs and runners | A rare spare runner when two machines start one at the same moment |
| One dispatcher with agents ([approach A, chosen](multi-machine-plan.md)) | A connection from each agent to the dispatcher | A protected connection to build; the dispatcher's machine is a single point of failure |
| Peers talking to each other | Messages or a vote between dispatchers | Most to build and test |

## 3. What changes in the dispatcher

### 3.1 Names: whose runner is it?

Today every runner is named `ldr-<repo>-<random>`, and each dispatcher treats every idle
`ldr-…` runner without a local container as an orphan and deletes it (`handle_repo`).
Two machines with these names would delete each other's runners.

Each machine gets its own id, and runner names include it:

| Setting | Laptop | Dell | Meaning |
|---|---|---|---|
| `RUNNER_NAME_PREFIX` | `ldr` | `ldr` | Shared by all machines: identifies this system's runners |
| `MACHINE_ID` (new) | `laptop` | `dell` | Unique per machine |
| `MAX_RUNNERS` | `3` | `4` | This machine's limit, also changeable in its dashboard |

Runner names become `ldr-<machine>-<repo>-<random>`. A dispatcher then:

- **counts** all `ldr-…` runners, from every machine, when deciding whether a job still
  needs a runner, and
- **cleans up** only `ldr-<its own id>-…` runners. It never deletes another machine's
  registrations.

Docker labels, container names and cache volumes are per machine already, because each
machine has its own Docker engine.

### 3.2 Deciding to start a runner

Today: `need = min(queued jobs − idle runners, free slots)`, where idle runners are the
ones with a container on this machine.

With peers, for each repo with queued jobs:

1. **Count runners of every machine.** A runner counts as available if GitHub reports it
   not busy and it is either online, or registered recently enough to still be starting
   (first seen less than `RUNNER_START_GRACE_SECONDS` ago, about 120). A runner that
   stays offline past that, for example on a machine that has died, no longer counts, so
   it can't hold up jobs.
2. **Respect labels.** A runner counts for a job only if it has all the job's labels
   (section 5).
3. **Start what is missing**, up to this machine's free slots, as today.

### 3.3 Two machines starting at once

Both machines may see the same queued job in the same moment. To keep that to one runner,
a dispatcher checks after registering, before starting the container:

1. Register the runner with GitHub (this already happens before the container starts).
2. List the repo's runners again. This list now includes its own new runner and any
   runner another machine registered before it.
3. Count the available runners registered before its own (lower runner ids). If they
   already cover the queued jobs, delete its own registration and start nothing.

The later of two simultaneous registrations always sees the earlier one, so it is the one
that backs off. If both slip through anyway (for example if GitHub's list lags), the
result is one spare idle runner, which the existing idle clean-up removes. Correctness
does not depend on this check: GitHub gives each job to only one runner.

This relies on runner ids increasing in registration order. That is to be confirmed in
phase 0. If it doesn't hold, registration time recorded by the dispatchers can be used
instead.

It costs one more GitHub request per runner started.

### 3.4 Which machine takes the job

Whichever machine polls first takes the job, so load spreads by itself. To prefer a
machine, for example the faster Dell:

- `CLAIM_DELAY_SECONDS` (new, default 0): how long a machine waits after first seeing a
  queued job before starting a runner for it. With 0 on the Dell and 20 on the laptop,
  the Dell takes jobs while it has free slots, and the laptop takes the rest.
- A machine that is full or paused simply leaves jobs to the others.

Two machines also find new jobs sooner: their polls aren't in step, so a job is seen up
to twice as fast.

### 3.5 Everything else stays per machine

| Part | Behaviour with peers |
|---|---|
| Watchdog (R-PRIV-4, R-PRIV-5) | Each machine checks its own runners and kills them if a repo stops being private. No machine depends on another. |
| Private-only checks (R-PRIV-1 to R-PRIV-3) | Unchanged: each dispatcher re-checks a repo before registering a runner. |
| Idle and finished runner clean-up | Unchanged: each machine removes its own. |
| Pause, limits, memory and CPU | Per machine, from its own dashboard. |
| Caching proxy, gateway, Docker Hub mirror | Per machine, as today. Each machine downloads a file once. |
| Users, sign-in, dashboard | Per machine (section 7). |

## 4. GitHub tokens and API use

- Give each machine its own fine-grained token, so one can be revoked without stopping
  the other. Tokens of the same owner share that owner's rate limit, so two machines
  use about twice as many requests.
- Most polls are answered with "not modified" (HTTP 304), which doesn't use up the rate
  limit (R-POLL-4). The extra requests are the job and runner lists of repos with queued
  jobs, and one list per runner started.
- The dashboard already shows each token's remaining requests, so the effect can be
  watched after the second machine starts.

## 5. Different machines for different jobs (optional)

Each machine sets its own `RUNNER_LABELS`. The existing label rule (R-RUN-2) then decides
which machine may take a job: a dispatcher only starts runners for jobs whose labels are
all among its own.

| Machine | `RUNNER_LABELS` | Takes |
|---|---|---|
| Laptop | `self-hosted,linux,x64,local-docker` | Jobs asking for `local-docker` |
| Dell | `self-hosted,linux,x64,local-docker,fast` | Those, plus jobs asking for `[local-docker, fast]` |

A workflow can then send heavy jobs, such as Android builds, to the Dell with
`runs-on: [self-hosted, local-docker, fast]`. A job that asks only for `local-docker` can
still go to either machine.

## 6. Setting up the second machine (Windows, Docker Desktop)

1. Install Docker Desktop and clone this repository.
2. Copy `.env` from the first machine, then set `MACHINE_ID`, `MAX_RUNNERS` and, if
   wanted, `RUNNER_LABELS` and `CLAIM_DELAY_SECONDS`.
3. Put this machine's token in `secrets/tokens/<owner>.txt`.
4. In Docker Desktop's settings, set Docker's disk limit, so Docker can't fill the boot
   drive. The runner image alone is about 3.6 GB.
5. Lower `PROXY_CACHE_MB` to fit that limit (the default is 128 GB).
6. Point Docker at the local Docker Hub mirror (`registry-mirrors` in Docker Engine
   settings), as on the first machine.
7. Run `deploy.cmd`. It builds the images on this machine and starts the stack.

On the Dell, the proxy cache stays inside Docker's disk. Folders on Windows drives can be
mounted into containers, but are much slower than Docker's own disk.

## 7. Dashboard and users

Each machine keeps its own dashboard on `127.0.0.1`, its own users and its own settings.

- **Jobs** come from GitHub, so every dashboard shows all queued and running jobs,
  whichever machine runs them. The runner name shows which machine that is.
- **Runner containers, force kill and the cache page** cover only that machine.
- **A combined dashboard** would need the machines to talk to each other, so it is left
  out of this plan.

## 8. Phases

| Phase | Work | Done when |
|---|---|---|
| 0 | Confirm on GitHub: runner ids increase in registration order; how soon a new JIT runner appears in the list; how long an unused JIT registration stays | The assumptions in section 3 hold, or the design is adjusted |
| 1 | `MACHINE_ID` in runner names; clean up only own runners; count runners of all machines, with the start grace time | Two machines run side by side without deleting each other's runners |
| 2 | Back-off check after registering; `CLAIM_DELAY_SECONDS` | Two machines seeing the same job start one runner, in repeated tests |
| 3 | Dashboard shows each runner's machine; setup guide for an extra machine; tests | The Dell runs jobs next to the laptop |
| 4 | Optional per-machine labels, documented in the setup guide | Heavy jobs can be sent to the Dell |

**Tests to add** (faked GitHub, as today): two dispatchers on one fake GitHub seeing the
same queued job; a peer's runner that is starting, online or long offline; a peer's
runner never deleted; labels deciding which machine counts.

**Failure tests on real machines**: switch one machine off while jobs run and are
queued; disconnect its network; restart its dispatcher; run both with very different
limits.

## 9. Other designs

[multi-machine-plan.md](multi-machine-plan.md) describes two other designs, and approach A
there was chosen:

- **A, one dispatcher with an agent on each machine.** One place decides, so starting
  exactly one runner is simple. But it needs a protected connection between the machines,
  and nothing new starts while the dispatcher's machine is down.
- **B, Docker Swarm.** It adds automatic failover of a single dispatcher, but needs three
  Linux manager machines and doesn't work with Docker Desktop.

Peers through GitHub fit two Windows machines with Docker Desktop best: each machine is
set up as today, works alone, and no new connection or cluster software is needed. They
give up a single dashboard for all machines, and allow a rare spare runner.

## 10. Open questions

1. Should the Dell be preferred for all jobs (claim delay), or only for jobs labelled
   for it?
2. One token per machine, or the same token on both?
3. How large should Docker's disk on the Dell be, given its 256 GB boot SSD?
