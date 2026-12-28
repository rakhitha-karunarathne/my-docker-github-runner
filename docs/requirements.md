# Requirements

What the local Docker GitHub runner must do, and the limits it works within.
For how it is built, see [architecture.md](architecture.md). For setup, see the
[README](../README.md).

Requirement IDs (`R-…`) are stable, so tests, code reviews and later changes can
refer to them.

## 1. Purpose

Run GitHub Actions jobs from the owner's **private** repositories on their own
machines with Docker, instead of on GitHub-hosted runners. Jobs opt in
with a label. Everything else keeps running on GitHub. Public repositories must
never be able to run code on the machine.

### Users

| Who | Needs |
|---|---|
| **Repo owner** (one person, or an org's admins) | Cheaper or faster CI for private repos, using the local machine. |
| **Dashboard owner** | Sees what is running, stops runaway jobs, manages who can use the dashboard. |
| **Dashboard user** | Sees what is running and stops runaway jobs. |

## 2. Functional requirements

### Running jobs

| ID | Requirement |
|---|---|
| R-RUN-1 | Serve queued jobs from every **private** repo of each owner (user or org) that has a token in `secrets/tokens/<owner>.txt`. |
| R-RUN-2 | Pick up a job only if its `runs-on` labels include the required label (`local-docker` by default) **and** all its labels are among the runner's labels. Jobs labelled only `self-hosted`, or with GitHub-hosted labels, are left alone. |
| R-RUN-3 | Give each job its own short-lived runner container, registered with a **just-in-time (JIT)** configuration to **one repository**. It runs one job and is then removed. |
| R-RUN-4 | Never let a runner container see the GitHub token. Runner containers receive only the one-time JIT configuration, and the entrypoint removes it from the environment before job steps run. |
| R-RUN-5 | Limit concurrent runner containers across all repos to each host's max runners (R-HOST-3). Jobs beyond that wait locally ("waiting for free slot"). 0 starts no new runners. |
| R-RUN-6 | Let jobs use Docker (`docker build`, `docker run`, buildx, compose) through the host Docker socket. |
| R-RUN-7 | Clean up: remove finished runner containers and their registrations. Remove runners that sat idle for `IDLE_TIMEOUT_SECONDS`, and registrations whose container is gone. |
| R-RUN-8 | Optional per-runner memory and CPU limits (R-SET-1). |

| R-RUN-10 | A job can use another runner image, chosen by a job type label in `runs-on` or by a rule for its repo. A repo with neither gets the standard image, labels and caches, unchanged. Images are defined in this project, never in a job repo, and an agent starts only images from its own list. |
| R-RUN-11 | Jobs can test on an Android emulator (`android-emulator`), on hosts where KVM works. Only runners of an image that asks for it get `/dev/kvm`, and a host runs one of them at a time. |
| R-RUN-9 | Several independent dispatchers can serve the same repos without a connection between them. Each can leave a queued job to the others for a configurable time, except jobs with configurable labels. |

### Docker hosts

| ID | Requirement |
|---|---|
| R-HOST-1 | Runners are started and stopped only by an agent, on every Docker host alike, also on the dispatcher's machine. The dispatcher has no access to Docker. |
| R-HOST-2 | Agents open no port, have no GitHub tokens, authenticate with a key per host, accept only the dispatcher's own certificate, and do only a fixed list of actions. |
| R-HOST-3 | Every host is monitored and managed in the dashboard: state, runners, CPU, memory, disk, temperature, version and logs; max runners (0–64), limits per runner, drain, clean-up, restart, add, new key, remove. Only owners can change hosts or see logs. |
| R-HOST-4 | The Docker clean-up never runs while a job does, and never deletes this system's own images, containers or volumes. |
| R-HOST-5 | What differs between installations (platform, labels, roles, limits, delays, Android) is a setting, not code. |
| R-HOST-7 | Jobs are spread over the hosts by load: the host with the smallest share of its slots in use comes first. A download cache only decides between equally loaded hosts. |
| R-HOST-6 | An agent reports the progress of starting and running jobs at every contact. The dispatcher waits for a start that makes progress. When a job is moved to another host, the first host removes everything the start left there, also if it was offline at that moment. |

### Runner settings

| ID | Requirement |
|---|---|
| R-SET-1 | Two runner settings: memory per runner (a Docker size of at least 6m, or no limit) and CPUs per runner (a positive number, or no limit). |
| R-SET-2 | The configuration file (`.env`: `RUNNER_MEMORY`, `RUNNER_CPUS`) supplies the **defaults**; a host can have its own values. |
| R-SET-3 | Owners can override each setting in the dashboard, and reset any of them to its default. Only owners can see or change them. |
| R-SET-4 | Changes need no restart. They apply only to runners started afterwards; running runners keep their limits and are never stopped by a change. |
| R-SET-5 | Validate every change before saving; save nothing if any value is invalid. Ignore an invalid or unreadable saved value and use the default. Record each change as a security event. |

### Caching proxy

| ID | Requirement |
|---|---|
| R-CACHE-1 | Follow upstream cache headers. Never store `no-store` or `private` responses; serve a file without checking upstream only as long as the server allows. |
| R-CACHE-2 | Use lifetimes of our own only when the server gives none: at least 90 days for Maven Central, GitHub release files and the file extensions the owner lists (one comma-separated list, empty by default). |
| R-CACHE-3 | Limit the disk space used (128 GB by default). When full, delete the least recently used files first. |
| R-CACHE-4 | Delete expired files every hour. |
| R-CACHE-5 | The proxy offers a REST API: list cached files (URL, size, when downloaded, valid until, times used, last requested, KB of download saved), disk space used, view and change the maximum size and the extension list, and delete files downloaded more than X days ago. |
| R-CACHE-6 | Only the agent on the same host can reach that API; runners and the host's network can't. Jobs can't remove cached files or read the proxy's reports through the proxy. |
| R-CACHE-7 | The dashboard has a cache management page for all of this. Every signed-in user can view it; only owners can change settings or delete files. Record each change as a security event. |
| R-CACHE-8 | Don't show query strings of cached URLs or log them to the container's output; they can hold signed tokens. |

### Private-only protection

| ID | Requirement |
|---|---|
| R-PRIV-1 | A repo counts as private only if GitHub reports **both** `private == true` **and** `visibility == "private"`. Anything else (public, internal, missing fields, wrong types, errors) counts as **not** private (fail closed). |
| R-PRIV-2 | Before registering every runner, re-check the repo's visibility live, bypassing caches. If it isn't private, or the check fails, start no runner and log a security event. |
| R-PRIV-3 | Register runners at **repository** level only, never organization level, so GitHub can't route another repo's job to them. |
| R-PRIV-4 | A watchdog re-checks every repo that has a live runner every `WATCHDOG_SECONDS`. If the repo stops being private, is deleted or transferred, or can't be verified for `WATCHDOG_FAIL_CLOSED_SECONDS`, kill its runners and delete their registrations. |
| R-PRIV-5 | If the watchdog thread dies, have all runners killed and exit (fail closed). An agent kills a runner itself when its repo wasn't confirmed private for `WATCHDOG_FAIL_CLOSED_SECONDS`. |
| R-PRIV-6 | Self-test the private-only rule at startup, and refuse to start if it fails. |

### Polling and GitHub API use

| ID | Requirement |
|---|---|
| R-POLL-1 | Use only outgoing HTTPS calls to GitHub. Accept no incoming connections from GitHub (no webhooks). |
| R-POLL-2 | Make one "list runs" request per repo per poll, inspecting jobs of unfinished runs only. |
| R-POLL-3 | Poll adaptively. Repos with unfinished runs, or with activity or a push within `HOT_HOLD_SECONDS`, are polled every `POLL_SECONDS`. Quiet repos are polled every `IDLE_POLL_SECONDS`. |
| R-POLL-4 | Use conditional requests (ETags) so unchanged answers (HTTP 304) don't use rate limit. Back off per token when rate-limited. |
| R-POLL-5 | Re-list each owner's repos every `REPO_REFRESH_SECONDS`. If listing fails, keep the previous list. |

### Dashboard: monitoring and actions

| ID | Requirement |
|---|---|
| R-DASH-1 | Serve a web dashboard from the dispatcher. It shows active jobs by owner and project (with status, branch, runner and elapsed time), runner slot use, the local queue, API budget per token, runner containers, recently finished local jobs and security events. |
| R-DASH-2 | Reuse the dispatcher's polling data. The dashboard makes no extra GitHub calls, except one lookup per finished local job. |
| R-DASH-3 | **Force kill:** stop a running local runner container immediately, after a warning that explains GitHub will mark the job failed. Only containers this dispatcher started can be killed. Record each kill, with the user who did it, as a security event. |

### Dashboard: sign-in and accounts

| ID | Requirement |
|---|---|
| R-AUTH-1 | Every page and API needs a sign-in, except `/healthz` (Docker health check) and the sign-in page itself. |
| R-AUTH-2 | Sign in with a username and password. Users who turned on two-factor sign-in also need a 6-digit **TOTP** code (RFC 6238, works with standard authenticator apps). |
| R-AUTH-3 | Sign-in is **stateless**: the server issues a signed **JWT** (HS256) and keeps no session list. Tokens expire after `DASHBOARD_TOKEN_HOURS` and survive dispatcher restarts. |
| R-AUTH-4 | Changing or resetting a user's password, or removing the user, must invalidate all of that user's existing tokens immediately. |
| R-AUTH-5 | **Default owner:** an owner called `admin` (configurable) always exists. At every start, create it if it is missing: with the default password (`admin`, configurable) when there are no users yet, else with a random one saved for the host's admin only, never a known one. Leave an existing account as it is. It can't be removed or made a normal user. |
| R-AUTH-6 | **Every first password is temporary.** New users (seeded, added by an owner, or added with the command) and reset users must choose their own password at the next sign-in. Until they do, the server allows only changing the password and signing out. |
| R-AUTH-7 | Two roles. **Owner:** everything a user can do, plus add users, change roles, reset passwords, turn off a user's two-factor sign-in, and remove users. **User:** dashboard and force kill, plus their own account. |
| R-AUTH-8 | At least one owner must always exist. Owners can't remove themselves. |
| R-AUTH-9 | Owners add and reset users in the dashboard. The server generates a random temporary password and shows it to the owner once. |
| R-AUTH-10 | Every user can change their own password (needs the current one) and turn their own two-factor sign-in on (needs password + a code from the new secret) or off (needs password + a current code). |
| R-AUTH-11 | Lockout: after 5 failed attempts for a username within 15 minutes, refuse that username for the rest of the 15 minutes. Unknown usernames share one counter. Failed re-checks of a user's own password count too. |
| R-AUTH-12 | Error messages must not reveal whether the username, password or code was wrong. |
| R-AUTH-13 | Command-line user management for recovery: `add-user`, `remove-user`, `set-role`, `enable-totp`, `disable-totp`, `list-users`. |

## 3. Security requirements

| ID | Requirement |
|---|---|
| R-SEC-1 | Store passwords only as salted **scrypt** hashes. Never store or log a password. |
| R-SEC-2 | Keep user data and the token signing key in `secrets/dashboard/`, which git ignores. |
| R-SEC-3 | Put the sign-in token in a cookie with `HttpOnly`, `SameSite=Strict` and `Path=/`, plus `Secure` when `DASHBOARD_COOKIE_SECURE=true` (HTTPS proxy). |
| R-SEC-4 | Accept only HS256 tokens signed with the server key, with an expiry and the expected purpose (`use`). Reject `alg: none` and any other algorithm. |
| R-SEC-5 | Every state-changing request needs a CSRF token derived from the sign-in token, plus a same-origin check. Reject requests whose `Host` header isn't an allowed host (blocks DNS rebinding). |
| R-SEC-6 | Each TOTP code (time step) is accepted at most once per user. |
| R-SEC-7 | Send restrictive response headers on all pages: CSP (`default-src 'none'`, `frame-ancestors 'none'`, `form-action 'self'`), `X-Frame-Options: DENY`, `nosniff`, `no-store`, `Referrer-Policy: same-origin`. |
| R-SEC-8 | Owners decide whether other computers may open the dashboard, with a setting they change in the dashboard (default `DASHBOARD_EXTERNAL`, on). While it is off, refuse every request that doesn't come from the machine itself. `DASHBOARD_PUBLISH=127.0.0.1` keeps the port off the network entirely, also where Docker forwards every connection from its gateway (Docker Desktop, rootless), so the switch can't tell computers apart. An upgrade never opens a dashboard to the network by itself. |
| R-SEC-9 | Record security-relevant actions (refused or killed runners, force kills, user and two-factor changes) as dashboard security events and in the logs. |

## 4. Non-functional requirements

| ID | Requirement |
|---|---|
| R-NF-1 | **Platform:** Docker Desktop (Windows, macOS) or Docker Engine (Linux), on x64 or ARM64, run with `docker compose`. Android builds need x64. |
| R-NF-2 | **Few dependencies:** the dispatcher uses Python's standard library plus `requests` and `docker`. Sign-in (scrypt, HMAC, TOTP, JWT) adds no dependencies. |
| R-NF-3 | **Tests:** unit tests run with no network and no Docker daemon (GitHub and Docker are faked), and CI runs them on every push and pull request. |
| R-NF-4 | **Resilience:** a failed cycle or API error is logged and retried on the next cycle. User changes need no restart. |
| R-NF-5 | **Low API cost:** polling cost scales with the number of active repos, not total repos (R-POLL-2 to R-POLL-4). |

## 5. Out of scope and known limits

- **Repos where the owner is only a collaborator:** they can't register runners there, so these repos aren't served.
- **Public repositories:** never served, by design.
- **Webhooks:** not used, so a job in a quiet repo can wait up to `IDLE_POLL_SECONDS` for a runner.
- **Containers a job starts itself** (`docker run -d`, compose) are removed by the agent after their runner is gone, not by the kill itself. Those made without the `docker` command (buildx, programs that use the Docker API) aren't recognized.
- **Job-level `container:` / `services:`** may not work with the host-socket approach.
- **Signing out** removes the token only in that browser. A copied token stays valid until it expires. Deleting `jwt.key` and restarting ends everyone's sign-ins.
- **One dashboard per dispatcher:** sign-in lockout and TOTP replay counters are in memory, and the users file is local. Runners can run on several Docker hosts through agents ([multi-machine-setup.md](multi-machine-setup.md)), but a dispatcher has no standby. Hosts of one dispatcher all serve the same labels.
- **TOTP setup** shows a setup key and an `otpauth://` link, not a QR code.
- **Plain HTTP:** the dashboard serves only HTTP. For remote access, put an HTTPS proxy in front.
