# Architecture

How the local Docker GitHub runner is built. For what it must do, see
[requirements.md](requirements.md) (the `R-…` IDs below refer to it). For
setup, see the [README](../README.md).

## 1. Overview

Two kinds of containers run on the host's Docker Desktop:

- **dispatcher:** always on. A single Python process that polls GitHub, starts
  runners, guards the private-only rule and serves the dashboard.
- **gh-runner:** one per job, short-lived. GitHub's official runner image
  plus docker compose, a JDK and the Android SDK, registered just in time to one private repo. It runs one job and exits.

```mermaid
flowchart LR
  subgraph GitHub
    API[(REST API)]
    Actions[Actions job queue]
  end

  subgraph Host["Host: Docker Desktop"]
    subgraph Disp["dispatcher container"]
      Main[main loop<br/>poll + spawn + reap]
      WD[watchdog thread]
      Web[dashboard HTTP server<br/>thread pool]
    end
    R1[gh-runner<br/>job A]
    R2[gh-runner<br/>job B]
    Proxy[proxy<br/>Squid cache]
    Mirror[registry-mirror<br/>127.0.0.1:5000]
    Sock[/var/run/docker.sock/]
    Tok[(secrets/tokens/*.txt<br/>read-only)]
    Dash[(secrets/dashboard/<br/>users.txt, jwt.key)]
  end

  Browser[Browser<br/>127.0.0.1:8080] --> Web
  Main -- HTTPS, outgoing only --> API
  WD -- HTTPS --> API
  Main -- start / kill --> Sock
  WD -- kill --> Sock
  Web -- force kill --> Sock
  Sock --- R1 & R2
  R1 & R2 -- long poll --> Actions
  R1 & R2 -- all traffic<br/>(default gateway) --> Proxy
  Proxy -- cache misses --> Internet[(Maven, Gradle, npm,<br/>GitHub releases, ...)]
  Sock -. image pulls .-> Mirror
  Mirror -- cache misses --> Hub[(Docker Hub)]
  Main --- Tok
  Web --- Dash
```

Nothing listens for GitHub: the dispatcher only makes outgoing calls (R-POLL-1).
The dashboard port is published on `127.0.0.1` only (R-SEC-8).

## 2. Repository layout

| Path | What it is |
|---|---|
| `dispatcher/dispatcher.py` | The whole dispatcher: GitHub client, dispatch loop, watchdog, dashboard server, sign-in, user and host commands, and the agent for other Docker hosts (`dispatcher.py agent`). |
| `dispatcher/web/index.html` | The dashboard: one static page with inline CSS and JS that polls `/api/status`. |
| `dispatcher/web/cache.html` | The cache management page, built the same way. |
| `dispatcher/web/login.html` | The sign-in page; the server fills in its message. |
| `dispatcher/tests/test_dispatcher.py`, `test_hosts.py` | Unit tests; GitHub and Docker are faked. `test_hosts.py` covers other hosts, the agent and its HTTPS connection. |
| `runner/Dockerfile`, `runner/entrypoint.sh` | The runner image: `actions-runner` plus docker compose, JDK 21 and the Android SDK in `/opt/android-sdk`; the entrypoint starts `run.sh --jitconfig`. |
| `proxy/` | The caching proxy image: Squid with OpenSSL, its config, an entrypoint that creates its CA and sets up the gateway rules, the store-ID helper for GitHub release assets, and the cache manager (`cache_manager.py`: statistics, hourly clean-up, settings, API). |
| `docker-compose.yml` | The dispatcher, the caching proxy, the Docker Hub mirror (`registry:3`), and the build-only runner image. |
| `docker-compose.agent.yml`, `deploy-agent.cmd` | For another Docker host: the agent, its own caching proxy and mirror, and the runner image. |
| `secrets/tokens/<owner>.txt` | Fine-grained GitHub tokens, one per owner (git-ignored). |
| `secrets/dashboard/` | `users.txt`, `jwt.key`, `settings.json`, `agents.json` and the agents' certificate (git-ignored, created at runtime). |
| `secrets/agent/` | On another Docker host: `agent.key` and `dispatcher.crt` (git-ignored). |

## 3. Dispatcher process

One process with three kinds of threads:

| Thread | Does | Cadence |
|---|---|---|
| Main loop (`Dispatcher.cycle`) | refresh repo list → reap → poll due repos → spawn runners → track finished jobs → build dashboard snapshot | every `POLL_SECONDS` |
| Watchdog (`watchdog`) | re-checks visibility of repos with live runners; kills runners on failure | every `WATCHDOG_SECONDS` |
| Dashboard (`ThreadingHTTPServer`) | serves pages and the JSON API; one thread per request | on request |
| Agents (`serve_agents`, only with `AGENT_PORT`) | HTTPS sync with the agents on other Docker hosts; one thread per request | each agent every `AGENT_SYNC_SECONDS` |

Each thread has its own `GitHub` clients and Docker client; they share no HTTP
sessions. They exchange data through a few thread-safe hand-offs:

- `Dispatcher.snapshot`: the main loop builds a new dict each cycle and swaps it
  in; the dashboard only reads it.
- `EVENTS`: a bounded deque of security events (`appendleft` is thread-safe).
- `Dispatcher.pending_deletes`: the dashboard queues the runner registrations
  of force-killed containers; the main loop deletes them on GitHub.
- `Dispatcher.agents` (`Agents`, behind a lock): what each other host last reported,
  the commands waiting for it, and when each repo was last confirmed private.

If the watchdog thread dies, the main loop kills every runner and exits with
code 3 (R-PRIV-5).

### 3.1 Startup

1. Run the private-only rule self-test, and exit if it fails (R-PRIV-6).
2. Load tokens from `TOKENS_DIR`; exit if there are none.
3. Check the runner image exists, and check each token authenticates.
4. Start the watchdog thread.
5. Start the dashboard: load or create `jwt.key`, and seed the default owner if
   there are no users (R-AUTH-5).
6. Enter the main loop.

### 3.2 Dispatching a job

```mermaid
sequenceDiagram
  participant M as Main loop
  participant G as GitHub API
  participant D as Docker
  participant R as gh-runner

  M->>G: GET /repos/{r}/actions/runs?per_page=50 (ETag)
  G-->>M: 304 or runs
  M->>G: GET .../runs/{id}/jobs (unfinished runs only, ETag)
  Note over M: jobs whose labels include local-docker<br/>and fit the runner labels (R-RUN-2)
  M->>G: GET /repos/{r}/actions/runners
  Note over M: delete orphan registrations, count idle runners,<br/>need = min(queued − idle, max_runners() − active)
  M->>G: GET /repos/{r} (no-cache): live visibility check (R-PRIV-2)
  alt not private or error
    M-->>M: refuse, log a security event, drop the repo
  else private
    M->>G: POST .../runners/generate-jitconfig (repo level, R-PRIV-3)
    G-->>M: runner id + encoded JIT config
    M->>D: run gh-runner, env JIT_CONFIG, labels, docker.sock
    D->>R: start
    R->>G: take the one job, run it, exit (ephemeral)
  end
  M->>D: reap: remove exited containers
  M->>G: DELETE runner registration
```

- **Runner names** are `ldr-<repo>-<random>`. Containers carry labels
  `gh-dispatcher=<prefix>`, plus the owner, repo, runner id and creation time.
  Everything the dispatcher manages is found by these labels.
- **The token** stays in the dispatcher. The runner gets only `JIT_CONFIG`, which
  `entrypoint.sh` unsets before `exec run.sh` (R-RUN-4).
- **Docker access:** the runner mounts the host socket and gets the socket's
  group id, which the dispatcher reads at startup (R-RUN-6).
- **Caching proxy:** if the `<prefix>-proxy` container is running, the runner
  gets `LDR_PROXY=http://<its bridge IP>:3128` and the proxy's CA certificate
  (volume `<prefix>-proxy-cert` on `/etc/ldr-proxy`, read-only). The entrypoint
  trusts the CA, sets the proxy variables and `JAVA_TOOL_OPTIONS`, and unsets
  `LDR_PROXY`. If the proxy isn't running, or setting it up fails, the job runs
  without it.
- **Gateway:** if the proxy reports its gateway rules are in place
  (`/run/ldr-gateway` exists in it), the runner also gets `LDR_GATEWAY=<proxy IP>`.
  After starting it, the dispatcher runs a short-lived helper (the proxy's image,
  `NET_ADMIN`, in the runner's network) that makes the proxy the default route.
  The entrypoint waits up to 30 s for that route. The proxy redirects TCP 80/443
  into Squid's intercept ports (3129/3130) and DNS into its own cache (dnsmasq,
  which Squid uses too), and forwards the rest. If setting the route fails, the
  runner keeps Docker's normal route.
- **Reap** (each cycle): it removes exited, dead and stuck "created" containers
  and deletes their registrations. It removes runners still idle after
  `IDLE_TIMEOUT_SECONDS`, and processes `pending_deletes` (R-RUN-7).

### 3.3 Polling and API budget

- **One "list runs" request per repo per poll.** Job lists are fetched only for
  runs that aren't `completed` (R-POLL-2).
- **ETags:** the `GitHub` client caches ETags and bodies per URL. 304 answers
  don't count against the rate limit (R-POLL-4).
- **Hot and idle repos:** a repo is hot while it has unfinished runs or jobs,
  and for `HOT_HOLD_SECONDS` after its last activity or push. Hot repos are due
  every `POLL_SECONDS`; idle ones every `IDLE_POLL_SECONDS` (R-POLL-3).
- **Rate limits:** a 403 or 429 with `retry-after` or `remaining: 0` blocks that
  token's client until reset. The cycle skips the rest of that owner's repos.

### 3.4 Watchdog

Every `WATCHDOG_SECONDS` the watchdog:

1. Lists live runner containers, on this machine and as the other hosts' agents last
   reported them, and groups them by repo.
2. Checks each repo with a conditional `GET /repos/{r}`. GitHub evaluates the
   ETag against the live repo, and a 304 costs no rate limit.
3. Decides with `watchdog_verdict`:
   - Private: keep its runners.
   - Not private, 404 or 410: kill them.
   - Errors: keep them for up to `WATCHDOG_FAIL_CLOSED_SECONDS`, then kill them.

   Killing a repo's runners also deletes their registrations and logs a critical
   security event (R-PRIV-4). Runners on other hosts are killed by their agent at its
   next sync; a repo that passes is confirmed to the agents.

### 3.5 Other Docker hosts

The dispatcher can start runners on other Docker hosts, each running an agent
(`dispatcher.py agent`, from `docker-compose.agent.yml`). Setup:
[multi-machine-setup.md](multi-machine-setup.md); design:
[multi-machine-plan.md](multi-machine-plan.md).

- **Choosing a host** (`Dispatcher.pick_host`): any host with a free slot (this
  machine: the `max_runners` setting; others: their limit in `agents.json`, minus
  running and starting runners), skipping offline, drained and imageless hosts. A host
  holding the repo's cache volumes comes first, then the one with the most free slots.
- **Starting** (`spawn`): the dispatcher checks the repo is private and registers the
  JIT runner, as for this machine, then queues a start command for that host. The agent
  runs `start_runner`, the same function the dispatcher uses here, so cache slots, the
  caching proxy and the gateway are resolved on the host that runs the runner.
- **Sync** (`POST /agent/v1/sync`, HTTPS, every `AGENT_SYNC_SECONDS`): the agent sends
  its runner containers, cache volume names, health, start results and removed
  runners. It gets its commands (start, kill), and for each of its repos how long ago
  it was confirmed private, and which are revoked.
- **Cache page for another host** (`Agents.cache_request`): a dashboard cache call with
  `?host=<id>` is queued as a `cache` command for that host and waits for its answer
  (up to `CACHE_RELAY_SECONDS`, 630 s for a cleanup; at most
  `CACHE_RELAY_MAX_WAITING` per host). The agent runs it in a worker thread against
  its own proxy's socket (`agent_cache_call`, allow-listed to the five calls the page
  uses) and sends the answer with an immediate sync, in `cache_results`.
- **Confirmation**: a start not seen in a report within `START_CONFIRM_SECONDS` is
  given up: its registration is deleted, so the job starts elsewhere.
- **Offline hosts** (no sync for `AGENT_OFFLINE_SECONDS`) get no work, and their
  runners don't count, so idle registrations are deleted as orphans.
- **The agent's own watchdog** kills a runner whose repo is revoked, or hasn't been
  confirmed private for `WATCHDOG_FAIL_CLOSED_SECONDS`, also when the dispatcher can't
  be reached.
- **Security**: the agent pins the dispatcher's self-signed certificate
  (`agent-tls.crt`); each host has its own key, stored as a SHA-256 hash in
  `agents.json`. The agent has no GitHub tokens.

## 4. Dashboard

### 4.1 Endpoints

| Method | Path | Sign-in | Notes |
|---|---|---|---|
| GET | `/healthz` | no | 200 if the watchdog is alive and the snapshot is fresh; used by the compose health check |
| GET | `/login` | no | sign-in page; redirects to `/` if already signed in |
| POST | `/login` | no | form post; sets the token cookie and redirects (303) |
| GET | `/`, `/index.html` | yes | dashboard page; redirects to `/login` if signed out |
| GET | `/cache` | yes | cache management page |
| GET | `/api/status` | yes | snapshot + `user`, `role`, `totp`, `must_change_password`, `csrf`; only the account fields while a password change is pending |
| GET | `/api/users` | owner | list of users (no hashes or secrets) |
| POST | `/logout` | yes | clears the cookie |
| POST | `/api/password` | yes | `{current, new}`; reissues this browser's token |
| POST | `/api/totp/start` | yes | returns a setup key, an `otpauth://` link and a signed setup token |
| POST | `/api/totp/enable` | yes | `{password, code, setup}` |
| POST | `/api/totp/disable` | yes | `{password, code}` |
| POST | `/api/users` | owner | `{action: add\|reset\|role\|totp_off\|remove, user, role}` |
| POST | `/api/kill` | yes | `{container}`, force-kill one runner |
| GET | `/api/settings` | owner | runner settings: value, default and whether it is overridden |
| POST | `/api/settings` | owner | `{max_runners, runner_memory, runner_cpus, paused}`; `null` resets one to its default |
| GET | `/api/cache/status`, `/api/cache/entries`, `/api/cache/settings` | yes | passed on to the proxy's `GET /v1/...` (below); 503 if the proxy is off |
| POST | `/api/cache/settings` | owner | passed on to `PUT /v1/settings` |
| POST | `/api/cache/cleanup` | owner | passed on to `POST /v1/cleanup` |

Each `/api/cache/...` call takes `?host=<id>` for another host's cache, passed on
through its agent (section 3.5): 400 for an unknown host, 503 if it is offline, 429 if
it has too many calls waiting, 504 if it doesn't answer in time.

The proxy's own API (JSON over the Unix socket `/run/ldr-cache/api.sock`, no sign-in;
only the dispatcher can reach it):

| Method | Path | What |
|---|---|---|
| GET | `/v1/status` | disk space used, maximum, its default, free disk space, number of files, total uses and bytes saved, last clean-up |
| GET | `/v1/entries?q=&sort=&order=&offset=&limit=` | cached files: `url`, `size`, `downloaded`, `valid_until`, `times_used`, `last_requested`, `saved_kb` |
| GET, PUT | `/v1/settings` | `max_mb` and `extensions` (one comma-separated string); `null` resets one to its default |
| POST | `/v1/cleanup` | `{older_than_days, dry_run}`: deletes files downloaded before that, or only counts them |

Every request first passes a **Host allow-list** check (localhost and
`DASHBOARD_ALLOWED_HOSTS`). Every POST also passes an **Origin** check. Signed-in
POSTs need the **CSRF token** in `X-CSRF-Token`, and JSON POSTs need
`Content-Type: application/json` and a body of at most 4 KiB (R-SEC-5).

### 4.2 Sign-in and tokens

```mermaid
sequenceDiagram
  participant B as Browser
  participant S as Dashboard server
  participant F as users.txt

  B->>S: POST /login (username, password, code)
  S->>F: load users
  Note over S: lockout check → scrypt verify (a dummy hash for unknown names)<br/>→ TOTP code, if the user has TOTP, unused step
  S-->>B: 303 / + Set-Cookie: ldr_token=JWT (HttpOnly, SameSite=Strict)
  B->>S: GET /api/status (cookie)
  S->>F: load users
  Note over S: verify the JWT signature, alg, use and exp →<br/>user exists → pwv matches the current hash
  S-->>B: snapshot + csrf + role + must_change_password
  B->>S: POST /api/kill (cookie + X-CSRF-Token)
```

**Token format:** a JWT with header `{"alg":"HS256","typ":"JWT"}` and these claims:

| Claim | Meaning |
|---|---|
| `use` | `login` (a TOTP setup token has `totp-setup`, so neither can stand in for the other) |
| `sub` | username |
| `pwv` | first 16 hex characters of SHA-256 over the user's stored password hash |
| `iat`, `exp` | issued and expiry time; lifetime `DASHBOARD_TOKEN_HOURS` |
| `jti` | random id; the CSRF token is `HMAC(key, "csrf:" + jti)` |

**Revocation without sessions (R-AUTH-4):** every request re-reads `users.txt`.
A token is valid only while its user exists and `pwv` matches the current
password hash. So a password change or reset (here or with the commands) or a
removal ends that user's tokens at once. Roles and the "must change password"
flag are also read from the file on each request, so they apply at once too.
After a user changes their own password, the server issues that browser a new
token.

**Signing key:** 32 random bytes in `secrets/dashboard/jwt.key`, created on
first start. If it can't be saved, an in-memory key is used and everyone is
signed out on restart. Deleting it signs everyone out.

**In-memory state (`LoginGuard`):** failed-attempt timestamps per username,
with one shared bucket for unknown names (R-AUTH-11), and the last TOTP step
used per user (R-SEC-6). This is the only sign-in state held on the server; it
resets on restart.

**Two-factor setup is stateless as well.** `/api/totp/start` returns the secret
inside a 10-minute signed `totp-setup` token. The user's secret is written to
`users.txt` only when `/api/totp/enable` receives that token back with a valid
code and the password.

### 4.3 Forced password change

Users with `must_change` (the seeded owner, new or reset users, and passwords
set with the command) can call only `/api/status` (account fields only),
`/api/password` and `/logout`. Everything else returns 403. The page opens a
change-password dialog that can't be dismissed (R-AUTH-6).

### 4.4 User management

All changes go through `update_users(change)`, which holds `USERS_LOCK`, loads
the file, applies the change and writes it back atomically (temp file +
`os.replace`, mode 600). The owner check and the last-owner rules run inside
that lock, against the file's current contents (R-AUTH-7, R-AUTH-8). If the
file can't be written (for example a read-only mount), the change fails with a
message that points to the commands.

### 4.5 Runner settings

`max_runners`, `runner_memory` and `runner_cpus` come from the environment as
defaults. Owners override them through `/api/settings`. The overrides are saved
to `secrets/dashboard/settings.json` (`DASHBOARD_SETTINGS_FILE`) under
`SETTINGS_LOCK`, with an atomic write.

- **No restart:** `setting(key)` re-reads the file each time. `handle_repo` uses
  `max_runners()` for capacity, and `spawn` uses `runner_limits()` for Docker's
  `mem_limit` and `nano_cpus`.
- **Running runners are untouched:** a change affects only runners started
  after it, and lowering the max never stops a running job (R-SET-4).
- **Pause:** `paused` (default `false`) stops `handle_repo` from starting
  runners; queued local jobs show phase `paused`. While paused, `reap` removes
  runners that have been up `PAUSED_IDLE_SECONDS` (60s) without taking a job, so
  nothing new starts. Busy runners are never stopped. "Reset all to defaults"
  leaves the pause alone, and `/api/status` reports it as `paused`.
- **Validation:** all changes are checked before anything is saved. A value
  that is invalid or unreadable in the file is ignored, and the default is used
  (R-SET-5).

### 4.6 Front end

`index.html` is a single page with no framework or external assets; the CSP
allows `'self'` only. It polls `/api/status` every 3 s and renders the
snapshot. It holds the CSRF token in memory and sends it on POSTs. On a 401 it
goes to `/login?e=expired`. Account actions are `<dialog>` elements: change
password, two-factor and users (owners only). The page can't read the token
cookie.

## 5. Data and storage

| Data | Where | Notes |
|---|---|---|
| GitHub tokens | `secrets/tokens/<owner>.txt`, mounted read-only | Never passed to runners. |
| Users | `secrets/dashboard/users.txt`, mounted read-write | `name:scrypt$N$r$p$salt$hash[:totp=BASE32][:role=owner][:change=1]`, one line per user. scrypt N=2^14, r=8, p=1, a 16-byte salt, a 32-byte key. |
| Token signing key | `secrets/dashboard/jwt.key` | Base64 of 32 random bytes. |
| Runner setting overrides | `secrets/dashboard/settings.json` | Only the settings changed in the dashboard; the rest use `.env`. |
| Other Docker hosts | `secrets/dashboard/agents.json` | Per host: SHA-256 of its key, max runners, drain. Written by `add-host` and the dashboard. |
| Agents' TLS certificate and key | `secrets/dashboard/agent-tls.crt`, `agent-tls.key` | Self-signed, made on first start, valid 10 years. Agents pin the certificate. |
| On an agent host | `secrets/agent/agent.key`, `dispatcher.crt`, mounted read-only | Its key and the pinned certificate. |
| Repo list, job state, ETag cache, recent jobs | dispatcher memory | Rebuilt after a restart. |
| Security events | memory, the last 50 | Also written to the dispatcher log. |
| Download caches of repo *r*, runner slot *n* | Docker volumes `<CACHE_VOLUME_PREFIX>-<owner>_<repo>-<part>-<n>` on `~/.gradle`, `~/_work/_tool`, `~/.cache`, `~/.npm`, `~/.m2`, `/opt/android-sdk` | Persist between jobs. A runner takes the lowest slot no other container of its repo holds (label `gh-dispatcher.cache-slot`), so two live runners never share one, and repos never share caches. |

| Shared download cache | Docker volume `<RUNNER_NAME_PREFIX>-proxy-cache` (Squid `ufs` store) | All repos. Up to the maximum size (`PROXY_CACHE_MB` or the dashboard's override); the least recently used files go first when full, expired ones every hour. |
| Cache statistics and settings | Docker volume `<prefix>-proxy-state`: `stats.db` (SQLite), `settings.json` (overrides), `managed.conf` (generated Squid config), `access.log` (read and rotated by the cache manager) | Persist across restarts. Counts of a file go when it is deleted; the totals stay. |
| Cache API socket | Docker volume `<prefix>-proxy-api` (`api.sock`) | Mounted only into the proxy and the dispatcher. |
| Proxy CA | `<prefix>-proxy-ca` (key and certificate), `<prefix>-proxy-cert` (certificate only, mounted read-only into runners) | Created on the proxy's first start; valid 10 years. Delete both volumes to make a new one. |
| Docker Hub images | Docker volume `<prefix>-registry-cache` | Kept for `REGISTRY_MIRROR_TTL` after they were fetched. |

Runner containers keep no other state; each is removed after its job.

## 6. Security model

| Threat | Mitigation |
|---|---|
| Public repo runs code on the host | Private-only listing, a live re-check before each runner, repo-level JIT registration, the watchdog, and a fail-closed self-test (R-PRIV-1 to R-PRIV-6). |
| Job steals the GitHub token | The token stays in the dispatcher; the runner gets a single-use JIT config, removed from its environment. |
| Malicious website in the user's browser | Host allow-list (DNS rebinding), Origin check, `SameSite=Strict` cookie, CSRF token, no CORS headers, `frame-ancestors 'none'`. |
| Password guessing | scrypt hashing, lockout per username, the same error for every failure, optional TOTP. |
| Token forgery or confusion | HS256 only, a fixed header, the `use` claim, expiry, a password-version binding. |
| Stolen token | Tokens expire; a password change or reset revokes all of a user's tokens; deleting `jwt.key` revokes all tokens. |
| Default credentials | The seeded owner must change the password before anything else works; the dashboard listens on `127.0.0.1` only. |

**Trust boundary:** runner containers get the host Docker socket, which is
root-equivalent on the Docker Desktop VM. Only trusted private code should run;
the private-only rule exists to keep it that way.

**Caching proxy:** runners trust the proxy's CA, so whoever holds its key
(`ldr-proxy-ca` volume) can read and change the runners' HTTPS traffic other
than GitHub's own. Anyone with the Docker socket, including every job, could
already read that volume; the key never goes into a runner. The proxy's cache
is shared by all repos: it holds only what upstream servers sent, keyed by URL,
so a job can't place its own content under another URL. Responses
marked `private` or `no-store`, and answers to requests with credentials that the
server doesn't mark as shareable, aren't stored, so they never reach another
repo's job. The cache API has no network port: it is a Unix socket in a volume
only the proxy and the dispatcher mount.
The proxy has `NET_ADMIN`, which covers only its own network namespace. Runners
don't get it.

## 7. Configuration

All settings come from environment variables (see `.env.example`):

- **Runners:** `RUNNER_LABELS`, `REQUIRED_LABEL`, `MAX_RUNNERS`, `RUNNER_IMAGE`,
  `RUNNER_NAME_PREFIX`, `RUNNER_MEMORY`, `RUNNER_CPUS`, `IDLE_TIMEOUT_SECONDS`,
  `CACHE_VOLUMES`, `CACHE_VOLUME_PREFIX`, `CACHE_PROXY`,
  `CACHE_PROXY_GATEWAY`.
- **Caching proxy and mirror (compose services):** `PROXY_CACHE_MB`,
  `PROXY_CACHE_EXTENSIONS` (defaults that owners can override on the cache page),
  `PROXY_MEMORY_CACHE_MB`, `PROXY_NO_BUMP`, `PROXY_GATEWAY`, `REGISTRY_MIRROR_PORT`,
  `REGISTRY_MIRROR_TTL`.
  `MAX_RUNNERS`, `RUNNER_MEMORY` and `RUNNER_CPUS` are defaults that owners can
  override at runtime (section 4.5).
- **Polling:** `POLL_SECONDS`, `IDLE_POLL_SECONDS`, `HOT_HOLD_SECONDS`,
  `REPO_REFRESH_SECONDS`.
- **Watchdog:** `WATCHDOG_SECONDS`, `WATCHDOG_FAIL_CLOSED_SECONDS`.
- **Dashboard:** `DASHBOARD_PORT`, `DASHBOARD_ALLOWED_HOSTS`,
  `DASHBOARD_TOKEN_HOURS`, `DASHBOARD_COOKIE_SECURE`, `DASHBOARD_DEFAULT_OWNER`,
  `DASHBOARD_DEFAULT_PASSWORD`, `DASHBOARD_USERS_FILE`, `DASHBOARD_JWT_KEY_FILE`.

## 8. Testing

`proxy/tests/` covers the cache manager with faked Squid files and logs.
`dispatcher/tests/test_dispatcher.py` uses `unittest` with fake GitHub and
Docker objects, so it needs no network or daemon (R-NF-3). It covers:

- the private-only rule, the label filter, watchdog verdicts and fail-closed
  timing
- dispatch: capacity, idle runners, orphan registrations, and the
  refuse-before-register path
- adaptive polling and finished-job tracking
- force kill
- sign-in pieces: scrypt, RFC 6238 TOTP test vectors, JWT tampering,
  `alg: none` and HS512 rejection, expiry and `use`, revocation by
  password version, CSRF per token, key-file handling
- lockout, TOTP replay, the default owner seed, user management guards and the
  commands
- end-to-end HTTP through a real `ThreadingHTTPServer`: redirects, cookie
  flags, Host and Origin checks, the forced password change, owner-only APIs,
  two-factor setup and force kill

CI (`.github/workflows/tests.yml`) runs the suite on GitHub-hosted runners for
every push to `main` and every pull request.

## 9. Design decisions

| Decision | Why | Trade-off |
|---|---|---|
| Polling, not webhooks | No inbound port or tunnel to the PC | Up to `IDLE_POLL_SECONDS` delay for quiet repos |
| JIT, per-repo, ephemeral runners | One job per clean container; no long-lived registration; the token never reaches the job | A container start per job |
| Cache volumes per repo and runner slot | Jobs skip re-downloading tools and dependencies; repos can't poison each other's caches; Gradle locks and the tool cache can't be shared between containers | Disk grows with repos × concurrent jobs per repo |
| One shared caching proxy (Squid, TLS bump) in front of all runners | A file is fetched upstream once for all repos and slots; concurrent requests share one fetch; fewer failed downloads and no throttling | Runners must trust the proxy's CA; containers jobs start bypass it; one Squid process serves hits at about 10 MB/s on this machine |
| Upstream cache headers are always followed; our own lifetimes only fill gaps | Nothing is kept longer than its server allows, and private responses aren't shared | Files with short lifetimes (Google Maven: 24 h) are downloaded again, because expired ones are deleted hourly |
| A cache manager beside Squid, reading Squid's files and log | Squid stays a standard build; if the manager fails, caching goes on. (Squid's own object report never finishes in 6.14.) | Usage counts only what the log shows; changing a setting reloads Squid, which refuses new connections for about half a second |
| Cache API on a Unix socket | Runners share the proxy's network, so any port would be reachable from jobs | Only containers on the same Docker host can use it |
| The proxy is also the runners' default gateway | Tools that ignore proxy variables (Maven) are cached without per-tool setup | Running jobs lose their network if the proxy stops; the proxy needs `NET_ADMIN`; Squid refuses HTTPS connections to an address it didn't get for that host, so jobs and Squid share one DNS cache (dnsmasq in the proxy) |
| Docker Hub pull-through mirror | Image pulls by the host's Docker, which the proxy can't see, are cached too | Needs `registry-mirrors` in Docker's engine settings; Docker Hub images only |
| Host Docker socket | Jobs can build and run images with no nested Docker | Root-equivalent on the VM; limited to private repos |
| Single Python file, stdlib HTTP server | Small, easy to audit, few dependencies | Not built for many dashboard users or high load |
| Stateless JWT sign-in | No session store; survives restarts | Signing out doesn't revoke a copied token before it expires |
| `pwv` claim + re-reading `users.txt` | Immediate revocation on password changes and removals without sessions | One small file read per request |
| Users in a flat file | Easy to back up and recover with commands; no database | One dispatcher instance only |
| Default `admin`/`admin` owner with a forced change | Works on first start with no setup step | Anyone who can reach the port before the first sign-in can take the account |
