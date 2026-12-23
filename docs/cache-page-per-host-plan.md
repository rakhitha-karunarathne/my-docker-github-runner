# Plan: the cache page for every host

Status: built. Part of [multi-machine-plan.md](multi-machine-plan.md), where "the cache
page shows only the dispatcher's machine" was listed as a gap. Besides the plan, the
Docker hosts table links each host's caching proxy to its cache page.

## Goal

The dashboard's cache page (`/cache`) shows and manages the download cache of any
host, not only the laptop's: what it holds, what it has saved, its size limit and
file types, and cleanup. A host picker at the top chooses the host.

## Why not open a port on the Dell

The cache API is a Unix socket inside the proxy's volume, with no network port and no
sign-in of its own. Only the dispatcher and the proxy mount it. Publishing it on the
Dell would need its own sign-in, a TLS certificate, a firewall rule on the Dell and a
second address for the dispatcher to know. The agent already has a signed-in,
certificate-pinned connection to the dispatcher, so the requests go over that
instead, and the Dell still accepts no incoming connections.

## How it works

```
browser ── GET /api/cache/status?host=dell ──> dispatcher
dispatcher: queue a "cache" command for dell, wait for its answer (up to 20 s)
agent on dell ── sync ──> dispatcher        (gets the command, within 5 s)
agent: call the proxy's socket locally, in a worker thread
agent ── sync, at once ──> dispatcher       (carries the answer)
dispatcher ── answer ──> browser
```

1. **Dashboard.** `/api/cache/*` takes an optional `host` (a host id from
   `agents.json`, or the dispatcher's own `HOST_NAME`). Without it, or with the
   dispatcher's own host, nothing changes: the call goes to the local socket as today.
   An unknown host is a 400. A host that is offline is a 503: "dell is offline".
2. **Dispatcher.** `Agents.cache_request(hid, method, path, body)` adds
   `{"type": "cache", "id": <random>, "method", "path", "body"}` to the host's command
   queue and waits on an event for the answer with that id. At most 4 waiting requests
   per host; more get a 429 "try again". After 20 s it answers 504 "dell is taking too
   long", and a late answer is dropped. Cleanup waits up to 600 s, as on the laptop.
3. **Agent.** A `cache` command runs in a worker thread, one at a time, so a long
   cleanup never holds up syncs (a host that misses syncs for 30 s counts as offline).
   It calls the same `cache_api()` the dispatcher uses, against its own proxy's
   socket. The answer goes into the next report as
   `"cache_results": [{"id", "status", "body"}]`, and the agent syncs at once instead
   of after 5 s. Answers over 1 MB are replaced by a 502.
4. **Allow-list on the agent.** Only these calls run; anything else is answered 403:
   `GET /v1/status`, `GET /v1/entries?...`, `GET /v1/settings`, `PUT /v1/settings`,
   `POST /v1/cleanup`. The cache manager already checks query strings and bodies.
5. **Roles.** Unchanged: anyone signed in can view, only owners can change settings or
   clean up. The dispatcher checks this before queueing; the agent trusts the
   dispatcher, as it does for start and kill.
6. **Compose.** `docker-compose.agent.yml` mounts `proxy-api:/run/ldr-cache` into the
   agent, as `docker-compose.yml` does for the dispatcher.
7. **Cache page.** A host picker, shown only when there is more than one host, keeps
   the choice in the URL (`/cache?host=dell`) and adds `host` to every API call. The
   title says whose cache it is. Offline or slow hosts show the message from the
   dispatcher. Answers can take a few seconds, so the page shows "asking dell..."
   while it waits.
8. **Log and events.** Settings changes and cleanups on another host are logged and
   added to the dashboard's events with the host's name, as on the laptop.
9. **Protocol version.** `AGENT_PROTOCOL` goes from 1 to 2. Laptop and Dell update
   together (the 409 check refuses a mix); the Dell gets it through `update-dell.cmd`.

## Not in this

- The Docker Hub mirror's size per host. The mirror has no API for it; this could come
  later as a number in the agent's report.
- Moving cached files between hosts. Each host keeps its own cache, as planned.

## Tests

- Dispatcher: a request for the local host goes to the socket; for a remote host it is
  queued, answered from the next report, and times out with 504; an unknown host is
  400, an offline host 503, a 5th waiting request 429; viewers can't change settings
  or clean up on any host; a late or unknown answer id is ignored.
- Agent: allowed calls run against the socket and report their answer; others get
  403; a slow call doesn't delay the next sync; an answer over 1 MB becomes 502; it
  syncs at once after an answer.
- Cache page: the picker appears only with several hosts, and `host` is sent on every
  call.
- On the two machines: open `/cache?host=dell`, change the size limit, run a dry-run
  cleanup, and check the Dell's `cache-status.cmd` shows the same numbers.

## Rollout

Same as other changes: pause or drain the laptop and wait for its jobs, deploy, then
drain the Dell, run `update-dell.cmd` and `setup-dell.cmd`, and take new jobs again.
`cache-status.cmd` on the share can stay as a local check.
