# Local Docker GitHub runner: private repos only

Runs GitHub Actions jobs from **your private repos** (and your orgs' private repos)
on Docker Desktop. **Public repos are never served.** GitHub-hosted runners stay
the default: only jobs that opt in with the `local-docker` label run here.

```
dispatcher (always on)                       gh-runner (one per job, short-lived)
  ├─ lists private repos per token              JIT-registered to ONE private repo
  ├─ finds queued jobs labelled local-docker    runs one job, exits, gets removed
  ├─ re-checks visibility, then starts runner   uses host Docker via docker.sock
  ├─ watchdog: kills runners if a repo stops
  │  being private
  └─ dashboard: http://localhost:8080
```

## 1. Create the access tokens (one per owner)

GitHub fine-grained tokens are scoped to **one owner**. Create one for your user
account, plus one for each org whose private repos you want to run.

GitHub → **Settings → Developer settings → Personal access tokens → Fine-grained tokens → Generate new token**

| Field | Value |
|---|---|
| Token name | `local-docker-runner-<owner>` |
| Expiration | 90 days to 1 year (set a reminder to rotate it) |
| Resource owner | your user, or the org |
| Repository access | **All repositories** (see "Stricter option" below) |
| Repository permissions → **Administration** | **Read and write** (needed to register runners) |
| Repository permissions → **Actions** | **Read-only** (needed to see queued jobs) |
| Repository permissions → Metadata | Read-only (added automatically) |
| Everything else | No access |

Prefilled link, which you can edit for each owner (if GitHub ignores the
parameters, set the fields by hand):

```
https://github.com/settings/personal-access-tokens/new?name=local-docker-runner&target_name=<OWNER>&expires_in=90&administration=write&actions=read
```

Save each token in its own file, named after the **owner**:

```
secrets/tokens/<your-username>.txt
secrets/tokens/<org-name>.txt
```

**Org tokens:** an org owner may need to allow and approve fine-grained tokens
(Org settings → Personal access tokens). The org must also allow repository-level
self-hosted runners (Org settings → Actions → Runners).

**Not covered:** repos owned by *other people* where you are only a collaborator.
You aren't an admin there, so you can't register runners.

**Stricter option:** choose **Only select repositories** and pick only your
private repos. The token then can't touch public repos at all, but you must add
each new private repo to the token yourself.

The token stays inside the dispatcher container. Runner containers only receive
a one-time JIT registration, never the token.

## 2. Configure and start

```powershell
copy .env.example .env
```

```powershell
docker compose --profile build-only build
```

```powershell
docker compose up -d
```

```powershell
docker compose logs -f dispatcher
```

You should see `PRIVATE-ONLY: <owner>: N private repos served, M non-private skipped`.

## Dashboard

Open **http://localhost:8080**. The dispatcher serves it, and it shows:
- active jobs grouped by owner → project, with status (running, runner starting,
  waiting for free slot, queued on GitHub-hosted), branch, runner and elapsed time
- runner slot usage, the local queue, API budget per token
- runner containers, recently finished local jobs, and security events
  (refused or killed runners)

**Force kill** (local running jobs and runner containers): stops that runner
container immediately, after a confirmation warning. GitHub then marks the job
**failed** with a generic "runner lost communication / shutdown" message. It
doesn't say who stopped it, and containers the job started itself keep running.
For a clean "Canceled by you" record, use GitHub's **Cancel workflow** button
(the "open ↗" link) instead. Kills are listed under Security events.

Apart from force kill it's read-only, and it's published on `127.0.0.1` only.
The kill action also needs a per-process token that only the dashboard page
itself can read, plus a same-origin check, so other websites open in your
browser can't trigger it. Requests with any other `Host`
header are rejected. It reuses the dispatcher's polling, so it costs no extra
GitHub API calls (except one lookup per finished local job). Change the port with
`DASHBOARD_PORT` in `.env`.

## How polling works

Polling only makes outgoing calls, so nothing on your PC is exposed.
- **One request per repo** per poll: the newest runs, with every unfinished run
  inspected. Unchanged answers (HTTP 304) don't count against the rate limit.
- **Adaptive:** a repo is *active* while it has unfinished runs, and for
  `HOT_HOLD_SECONDS` (30 min) after its last activity or push. Active repos are
  polled every `POLL_SECONDS` (15s), quiet repos every `IDLE_POLL_SECONDS` (2 min).
  A scheduled or manual workflow in a quiet repo may therefore wait up to ~2 min
  for a runner.

## Tests

```powershell
docker run --rm -v "${PWD}/dispatcher:/app" -w /app gh-runner-dispatcher:latest python -m unittest discover -s tests -t . -v
```

They need no network and no Docker daemon (GitHub and Docker are faked). CI
runs them on every push and PR.

## 3. Use it in a workflow (private repos only)

```yaml
jobs:
  build:
    runs-on: [self-hosted, local-docker]
```

Jobs using `ubuntu-latest` etc. keep running on GitHub. A job that uses only
`self-hosted`, without `local-docker`, is **not** picked up. Test workflow:
[examples/local-docker-test.yml](examples/local-docker-test.yml).

To move existing CI over (local by default, with a `USE_GITHUB_RUNNER=true`
fallback), give an AI coding agent one of the prompts in [prompts/](prompts/):
`migrate-ci-to-local-runner.md` for one repo, or
`migrate-workspace-ci-to-local-runner.md` for a folder of repos.

The runner image is GitHub's official `actions-runner` with docker, buildx and
compose. It has far fewer tools preinstalled than `ubuntu-latest`, so use
`actions/setup-*` actions or run steps inside Docker images.

## Private-only protection

1. **Listing:** a repo is served only if `private == true` and
   `visibility == "private"`. Public, internal, or unknown visibility is skipped.
2. **Before every runner:** visibility is re-checked live, without the cache.
   Not private, or an error → no runner.
3. **Per-repo registration:** runners are never registered at org level, so
   GitHub can't route a public repo's job to them.
4. **Watchdog for running jobs:** every `WATCHDOG_SECONDS` (20s), each repo that
   has a live runner is re-checked. If it is no longer private, has been
   deleted or transferred, or its visibility can't be verified for
   `WATCHDOG_FAIL_CLOSED_SECONDS` (300s), its runner containers are **killed
   immediately** and their registrations deleted. If the watchdog itself crashes,
   the dispatcher kills all runners and exits.
   It only checks repos with a live runner, and uses conditional (ETag)
   requests. GitHub still evaluates every request against the live repo, but
   an "unchanged" (304) answer doesn't count toward the rate limit, so the
   watchdog costs nearly nothing.
5. A built-in self-test of the private-only rule runs at startup; the
   dispatcher refuses to start if it fails.

What the watchdog can and can't do:
- It stops the job **on your machine** within about 20s. GitHub then marks the job
  failed once the runner stops responding. It doesn't call "cancel run",
  because that would need Actions **write** permission.
- Containers that a job started on the host Docker itself (for example
  `docker run -d ...` in a step) aren't children of the runner, so they aren't
  killed automatically. Check `docker ps` after such an event.
- **Making a repo public also makes its past Actions logs public.** Make sure
  logs never print secrets before you flip a repo to public.

## Security notes

- Runners get the host Docker socket. That is root-equivalent on the Docker
  Desktop VM, so only trusted (your private) code should run here, and that is
  what this setup enforces.
- Leave *"Run workflows from fork pull requests"* **off** in private repos.
- Job-level `container:` / `services:` may not work with the host-socket
  approach (path mapping). Plain `docker build` / `docker run` steps work.
- The dashboard has no login (force kill is protected by a same-origin token). It's bound to `127.0.0.1`, so don't change the
  port mapping to `0.0.0.0` unless you add authentication in front of it.

## Troubleshooting

| Symptom | Fix |
|---|---|
| `runner image gh-runner:latest not found` | `docker compose --profile build-only build` |
| Job stays queued | It needs the `local-docker` label, the repo must be private, and that owner needs a token file. Check the dashboard and dispatcher logs. |
| `403` when registering runner | The token lacks Administration: write, or the org blocks repo-level runners / hasn't approved the token. |
| Rate limited | Raise `POLL_SECONDS`; unchanged polls use ETags and don't count against the limit. |
| `permission denied` on docker.sock inside a job | The socket's group changed: restart the dispatcher (it reads the gid at startup). |

Stop everything:

```powershell
docker compose down
```

Running runner containers are labelled `gh-dispatcher=ldr`. To remove them:

```powershell
docker ps -aq --filter label=gh-dispatcher=ldr | ForEach-Object { docker rm -f $_ }
```
