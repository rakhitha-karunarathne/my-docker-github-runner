# Local Docker GitHub runner: private repos only

Runs GitHub Actions jobs from **your private repos** (and your orgs' private repos)
on your own machines with Docker: Windows, macOS or Linux, x64 or ARM64. **Public repos are never served.** GitHub-hosted runners stay
the default: only jobs that opt in with the `local-docker` label run here.

```
dispatcher (always on)                       agent (always on, on every Docker host)
  ├─ lists private repos per token              ├─ syncs with the dispatcher every 5 s
  ├─ finds queued jobs labelled local-docker    ├─ starts and stops the runners there
  ├─ re-checks visibility, picks a host         └─ reports the host's health
  ├─ watchdog: has runners killed if a repo   gh-runner (one per job, short-lived)
  │  stops being private                        JIT-registered to ONE private repo
  └─ dashboard: http://localhost:8080           runs one job, exits, gets removed
```

On a single machine, all of it runs there and needs no extra setup.

Design docs: [requirements](docs/requirements.md) and [architecture](docs/architecture.md).
Several machines, a cluster of ARM64 boards, or several dispatchers for the same repos:
[multi-machine-setup.md](docs/multi-machine-setup.md). For a cluster of ARM64 boards, start with
[orange-pi-setup.md](docs/orange-pi-setup.md).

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

The dispatcher never passes the token on: runner containers and the agents on other hosts only
receive a one-time JIT registration.

### Keep tokens and keys safe

- **Never commit them.** This repository may be public. Git ignores `.env` and everything in
  `secrets/`; don't force-add those files, and don't put a token in a Dockerfile under
  `images/`, a workflow, an issue or an AI chat.
- **They are plain text.** Anyone who can read `secrets/tokens/` can use the tokens. Don't share,
  sync or zip the project folder with its `secrets/` and `.env` in it. On Linux, run
  `chmod 600 secrets/tokens/*.txt`.
- **Tokens belong only on the dispatcher's machine.** The other hosts need just their own agent
  key, which works only with your dispatcher.
- **Jobs on the dispatcher's machine could read them.** Jobs can use Docker there, and with it reach
  any file on that machine. The token isn't handed to them, but a malicious workflow or dependency
  could get it. To rule that out, run no jobs there: set its max runners to 0, or use
  `COMPOSE_PROFILES=dispatcher`.
- **Give each dispatcher its own tokens**, limited to the repos it serves, so you can revoke one
  without stopping the other.
- **If a token may have leaked**, revoke it on GitHub at once (Settings → Developer settings →
  Personal access tokens), then put a new one in the file. Deleting it from a commit isn't enough.
  For an agent key, use **manage** > **New key** in the dashboard.

## 2. Configure and start

`deploy.cmd` (Windows) or `deploy.sh` (Linux) does all of this section in one go: it
creates `.env` from `.env.example` if it is missing, builds the images, starts the
containers and waits until they work. Run it again to deploy a change (pause new
jobs first, see below).

```powershell
.\deploy.cmd
```

Or step by step:

```powershell
copy .env.example .env
```

```powershell
docker compose build dispatcher proxy runner-image
```

```powershell
docker compose up -d
```

```powershell
docker compose logs -f dispatcher
```

What runs on a machine is `COMPOSE_PROFILES` in its `.env`: `dispatcher,agent` for a single
machine, `agent` for a further one. All settings are explained in `.env.example`, and
[examples/env/](examples/env/) has complete configurations for different setups.

You should see `PRIVATE-ONLY: <owner>: N private repos served, M non-private skipped`.

Then open http://localhost:8080, sign in as `admin` / `admin`, and choose your own
password straight away (see [Dashboard sign-in](#dashboard-sign-in)).

## Dashboard

Open **http://localhost:8080** and sign in (see [Dashboard sign-in](#dashboard-sign-in)).
The dispatcher serves it, and it shows:
- active jobs grouped by owner → project, with status (running, runner starting,
  waiting for free slot, queued on GitHub-hosted), branch, runner and elapsed time
- runner slot usage, the local queue, API budget per token
- the Docker hosts, with their CPU, memory, disk use and temperature (see
  [Docker hosts](#docker-hosts))
- runner containers, recently finished local jobs, and security events
  (refused or killed runners)

**Force kill** (local running jobs and runner containers): stops that runner
container within seconds, after a confirmation warning. GitHub then marks the job
**failed** with a generic "runner lost communication / shutdown" message. It
doesn't say who stopped it. The agent then removes the containers the job started
itself (see [Containers that jobs start](#containers-that-jobs-start)).
For a clean "Canceled by you" record, use GitHub's **Cancel workflow** button
(the "open ↗" link) instead. Kills are listed under Security events.

Users can otherwise only look; owners can also change settings and manage hosts. Whether
other computers can open it is a setting (see "Reaching it from elsewhere" below). Every action also needs a per-session token that only the dashboard page
itself can read, plus a same-origin check, so other websites open in your
browser can't trigger it. Requests with any other `Host`
header are rejected. It reuses the dispatcher's polling, so it costs no extra
GitHub API calls (except one lookup per finished local job). Change the port with
`DASHBOARD_PORT` in `.env`.

### Dashboard sign-in

Every page except `/healthz` (used by Docker's health check) needs a username
and password, plus a 6-digit authenticator code for users who turned on
two-factor sign-in (TOTP).

**Default owner.** There is always an **owner** called `admin`. On the first start the
dispatcher creates it with the password `admin`. If it goes missing later, it is created
again with a random password, saved in `secrets/dashboard/admin-password.txt` (readable by
its owner only), never the known default. An existing account is left as it is. It can't
be removed or made a normal user, in the dashboard or with the commands, so the dashboard
can always be managed. A forgotten password is reset with `add-user admin`. You can change
the name and first password with `DASHBOARD_DEFAULT_OWNER` and
`DASHBOARD_DEFAULT_PASSWORD` in `.env`. Sign in at http://localhost:8080 right
away: you must choose a new password (at least 8 characters) before anything
else works. Until you do, anyone who can open the dashboard can take the account,
so do it first.

**Everyone changes their first password.** Every new user starts with a
temporary password and must choose their own at the first sign-in. That covers
the default owner, users an owner adds in the dashboard, and passwords set with
the `add-user` command. The same goes for a password an owner resets.

**Roles**
- **Owner:** everything a user can do, plus the **users** button. It adds users,
  makes a user an owner (or an owner a normal user), resets passwords, turns off
  someone's two-factor sign-in (for example after they lose their phone), and
  removes users. There is always at least one owner, and owners can't remove
  themselves. Owners also get the **settings** button: see
  [Runner settings](#runner-settings).
- **User:** sees the dashboard, can force-kill runners, and manages their own
  account.

**Your own account** (buttons at the top right):
- **change password:** asks for the current password. Your other browsers are
  signed out.
- **two-factor:** shows a setup key, plus an `otpauth://` link, for any
  authenticator app (Google Authenticator, 1Password, Authy, ...). You turn it on
  with your password and a code from the app. To turn it off you need your
  password and a current code. Each code works only once.

**How sign-in works.** Signing in gives the browser a signed token (a JWT, HS256)
in a cookie that page scripts can't read and other sites can't send. The server
keeps no session list.
- A token lasts `DASHBOARD_TOKEN_HOURS` (default 12) and survives dispatcher
  restarts.
- Each token carries a fingerprint of the user's password hash. So changing or
  resetting a password, or removing the user, stops all their tokens at once.
  Role changes apply at once too.
- **sign out** removes the token from that browser only. Because nothing is
  stored on the server, a copied token keeps working until it expires. To end
  everyone's sign-ins at once, delete `secrets/dashboard/jwt.key` and restart
  the dispatcher.
- After 5 failed attempts for a username within 15 minutes, that username is
  locked for the rest of the 15 minutes. Wrong names share one such limit. The
  error never says whether the username, password or code was wrong. These
  counters are the only sign-in state kept in memory.

**Files** (in `secrets/dashboard/`, git-ignored; keep them as private as your
tokens):
- `users.txt`: one line per user. It holds the username, a salted **scrypt**
  hash of the password (never the password itself), and the TOTP secret, role
  and "must change password" flag where they apply. Owners edit it from the
  dashboard, so the dispatcher mounts the folder writable. It's re-read on every
  request.
- `jwt.key`: the token signing key, created on first start.

**Commands** (for recovery, or if you don't want to use the dashboard). Run them
from the repo folder; they change `secrets/dashboard/users.txt`:

```powershell
docker run --rm -it -v "${PWD}/secrets/dashboard:/run/secrets/dashboard" gh-runner-dispatcher:latest python /app/dispatcher.py list-users
```

Swap `list-users` for:
- `add-user <name>`: add a user, or set a new password for an existing one. The
  password is temporary either way. The first user in an empty file becomes the
  owner.
- `set-role <name> owner|user`: make someone an owner, for example if no owner
  is left.
- `enable-totp <name>` / `disable-totp <name>`: turn two-factor sign-in on or off
  for a user.
- `remove-user <name>`: delete a user.

**Reaching it from elsewhere.** On **Linux**, `deploy.sh` publishes the dashboard for
other computers too (it adds `DASHBOARD_PUBLISH=0.0.0.0` to `.env` when the line is
missing), so whoever installs it opens `http://<machine's address>:8080` from their own
computer; `deploy.sh` prints the address. On **Windows**, it is on `127.0.0.1` only unless you set
`DASHBOARD_PUBLISH` yourself.

Owners switch access from other computers on and off in the dashboard (**settings** >
*Allow opening the dashboard from other computers*), without a restart. When it is off,
requests from other computers get a 403, and only the machine itself (or an SSH tunnel to
it) can open the dashboard. If you switch it off from another computer, turn it back on
on the machine with:

```
docker compose exec dispatcher python /app/dispatcher.py external-access on
```

`DASHBOARD_EXTERNAL=false` in `.env` makes off the default. `DASHBOARD_PUBLISH=127.0.0.1`
doesn't publish the port for other computers at all, whatever the switch says. The check
uses the address a request comes from: Docker forwards connections from other computers
with their own address, and connections on the machine from its gateway. Containers on the
machine count as the machine; jobs can already use the Docker socket, so that gives them
nothing more. Where Docker forwards every connection itself (Docker Desktop, rootless
Docker), all of them come from the gateway, so the switch can't tell other computers
apart: there, keep the dashboard to this machine with `DASHBOARD_PUBLISH=127.0.0.1`.
`deploy.sh` publishes it for other computers only on a first install; an existing one
keeps localhost only until you set `DASHBOARD_PUBLISH`.

The dashboard answers to `localhost` and IP addresses. For a host name such as
`http://opi1:8080`, add `opi1:8080` (or `opi1` for any port) to `DASHBOARD_ALLOWED_HOSTS`.

Over plain HTTP, passwords and the sign-in cookie cross the network unencrypted, so only
allow it on a network you trust, and change the default owner's password first: until
then, anyone there can take the account. For more than that, put the dashboard behind an
HTTPS proxy: set `DASHBOARD_ALLOWED_HOSTS` to the proxy's host name and
`DASHBOARD_COOKIE_SECURE=true`.

Force kills and user changes are logged with the username that made them.

### Runner settings

Owners can change these in the dashboard (**settings**) without a restart:

| Setting | Default from `.env` | Values |
|---|---|---|
| Memory per runner | `RUNNER_MEMORY` | a size such as `512m` or `4g` (at least `6m`), or empty for no limit |
| CPUs per runner | `RUNNER_CPUS` | a number such as `2` or `1.5`, or empty for no limit |

- The values in `.env` are the defaults. A value changed in the dashboard
  overrides its default, and **Reset all to defaults** goes back to `.env`.
- Changes apply to runners started afterwards. Runners already running keep the
  limits they started with.
- Overrides are saved in `secrets/dashboard/settings.json`. Delete that file to
  go back to the `.env` values.
- They apply on every host, unless a host has its own values (next section).

### Docker hosts

The **Docker hosts** table shows every machine that runs jobs, this one included: whether it
is online, its runners, CPU load, memory, Docker disk use, temperature (where the system
reports it) and caching proxy. The dashboard warns when a host is offline, needs an update,
has a Docker that doesn't answer, has no runner image at all, has a processor that doesn't fit `RUNNER_LABELS`, is hotter than
`TEMP_WARN_CELSIUS` (80), or has a Docker disk fuller than `DISK_WARN_PERCENT` (85).

The **Runner containers** table shows how far each runner is: the stage of a start and how long
it takes, or the job and its current step. A slow start is left alone for up to
`START_MAX_SECONDS` (15 minutes); see [how it behaves](docs/multi-machine-setup.md#how-it-behaves).

Owners can:

- set each host's **max runners** (0 starts none there). `MAX_RUNNERS` is only the first
  value for this machine. Lowering it never stops a running job;
- **drain** a host before maintenance: it takes no new jobs, and running ones finish;
- **add host**: shows the key, certificate and settings for a new machine;
- **manage** a host:
  - its own memory and CPU limits per runner;
  - the last log lines of its agent, proxy, mirror or a runner;
  - **Docker clean-up**: deletes **every** image that no container uses and build cache, if
    older than the age you give, including those of other projects on that machine. It keeps this
    system's own images, all containers and all volumes, and only runs while no job does.
    `CLEANUP_KEEP_HOURS` in the host's `.env` does the same once a day (off by default);
  - restart its agent, give it a new key, or remove it.

### Pausing new jobs (for deploys)

Before deploying a change, an owner clicks **pause new jobs** in the dashboard
header. While paused:

- No new runners start, so queued jobs wait on GitHub. Jobs already running
  finish normally.
- A runner that is up but hasn't taken a job within a minute is removed.
- A banner shows how many runners are still running, and says when none are
  left and it's safe to deploy.
- The pause is saved in `secrets/dashboard/settings.json`, so it stays on if
  the dispatcher restarts during the deploy. Click **resume new jobs** when
  you're done; queued jobs are then picked up.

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
docker run --rm -v "${PWD}/proxy:/app" -w /app gh-runner-dispatcher:latest python -m unittest discover -s tests -t . -v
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
`self-hosted`, without `local-docker`, is **not** picked up. Add `x64` or `arm64` if a job needs
that processor. Test workflow:
[examples/local-docker-test.yml](examples/local-docker-test.yml).

To move existing CI over (local by default, with a `USE_GITHUB_RUNNER=true`
fallback), give an AI coding agent one of the prompts in [prompts/](prompts/):
`migrate-ci-to-local-runner.md` for one repo, or
`migrate-workspace-ci-to-local-runner.md` for a folder of repos. For a repo with an Android app,
`use-android-images.md` covers builds and emulator tests.

The runner image is GitHub's official `actions-runner` with docker, buildx and
compose, plus a JDK 21 and the Android SDK (`ANDROID_HOME=/opt/android-sdk`,
licenses accepted, `platform-tools`, `platforms;android-37.0`,
`build-tools;37.0.0`). Gradle installs any other SDK package a project needs.
To change the preinstalled packages, set `ANDROID_PACKAGES` in `.env` and deploy again.

Google's Android build tools exist only for x64, so images built on ARM64 machines have no
Android SDK, and Android jobs can't run there. `INSTALL_ANDROID=false` leaves it out on x64
too, which makes the image a good deal smaller.

It still has far fewer tools preinstalled than `ubuntu-latest`, so use
`actions/setup-*` actions or run steps inside Docker images.

A job reaches the ports of containers it starts itself (`docker run -p`, Testcontainers) at
`host.docker.internal`, on every host. Docker Desktop has that name built in; on Docker Engine
(Linux), the agent maps it to the bridge's gateway when it starts the runner. The name goes
around the caching proxy. For Testcontainers, set `TESTCONTAINERS_HOST_OVERRIDE=host.docker.internal`.

### Runner images

Every job uses the **standard image** above, unless you choose otherwise. There are two ways, and
a repo that uses neither works exactly as if this feature didn't exist.

**By job type:** one extra label in `runs-on` picks the image of that name:

```yaml
runs-on: [self-hosted, local-docker, frontend]
```

| Label | Adds to the standard image |
|---|---|
| `frontend` | the system libraries Chromium needs, for Playwright and similar |
| `backend` | Maven, `gcc`, `g++`, `make` |
| `android` | nothing, but only hosts that have the Android SDK should offer it |
| `android-emulator` | an Android emulator with Android 10, 14, 15 and 16, for tests on a device; needs KVM, see [below](#android-emulator-tests) |

**By repo:** in the dashboard, under **images**, owners choose an image for a repo's jobs of one
type, or for its jobs without a type. The workflows don't change.

Each image is a folder here, `images/<name>/Dockerfile`, built on top of the standard one. To add
one for a repo:

1. Create `images/shop/Dockerfile`. [images/backend/Dockerfile](images/backend/Dockerfile) is a
   good start. The label `ldr.skip-caches="android-sdk"` skips copying the Android SDK to a
   cache volume, which makes a repo's first job start much sooner. Leave it out for Android jobs.
2. Add the name to `RUNNER_IMAGES` in `.env` on each host that should take these jobs, for
   example `RUNNER_IMAGES=frontend,backend,shop`, and deploy. They are built in this order, so an
   image can also build on an earlier one (`FROM gh-runner-backend:latest`).
3. In the dashboard under **images**, add the rule: repo `me/shop`, job type empty, image `shop`.

The prompts in [prompts/](prompts/) have an AI agent find out which labels a repo's jobs
should get, and write the Dockerfile if the repo is worth its own image.

- A job only goes to hosts that have its image. If no online host has it, the dashboard shows
  **no online host has the ... image**, and the job waits. A label that nothing has an image for
  shows **no image for its labels**.
- A host can do without the standard image if it has another one. It then takes only jobs for the
  images it has, and the dashboard shows, for example, **only android jobs** next to its state. The deploy
  scripts always build the standard image, because the others build on it. To keep a host to its
  others, remove it there after each deploy: `docker rmi gh-runner:latest`.
- A job may have only one job type label.
- If a repo has its own image for jobs without a type, give either all of its jobs a type or none.
  GitHub can hand a job without a type to a free runner of any type.
- **Add a job type label to a workflow only after every dispatcher that serves the repo has
  this version.** An older one ignores such jobs.
- The images live here and not in the job repos, because building one runs its commands on the
  Docker host, outside the checks that jobs get.

**Caching keeps working** with any of these images:

| Cache | With another image than the standard one |
|---|---|
| Gradle, Maven, npm, `~/.cache`, tools from `actions/setup-*` | The same volumes, shared by all images of a repo |
| Caching proxy | The same: the standard image's entrypoint sets it up |
| Android SDK | A volume per image, because it starts as a copy of the image's SDK. Not mounted with `ldr.skip-caches="android-sdk"` |

Two things would break it:

- **Not building on the standard image**, or replacing its `ENTRYPOINT`: the proxy's setup is lost, and the
  runner may not start at all.
- **Installing something into a cached folder** (`~/.gradle`, `~/.m2`, `~/.npm`, `~/.cache`,
  `~/_work/_tool`): the cache volume hides it. Install tools in a system folder such as `/usr/local`.

**What an image can ask for** with labels in its Dockerfile, besides `ldr.skip-caches`:

| Label | Its runners |
|---|---|
| `ldr.kvm="true"` | get `/dev/kvm`. Only hosts where KVM works offer the image |
| `ldr.min-memory="8g"`, `ldr.min-cpus="4"` | get at least this much where runners are limited. Without a limit nothing changes |
| `ldr.max-runners="1"` | run only this many at a time on one host. Other jobs still use the host's other slots |
| `ldr.no-gateway="true"` | aren't routed through the caching proxy; tools still use it through the proxy variables |

### Android emulator tests

Jobs with the label `android-emulator` can boot an Android emulator. The image has Android 10
(API 29), 14 (34), 15 (35) and 16 (36), each with a ready virtual device, so nothing is downloaded
or set up per job:

```yaml
jobs:
  device-tests:
    runs-on: [self-hosted, local-docker, android-emulator]
    strategy:
      matrix: { api: [34, 35] }
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-java@v4
        with: { distribution: temurin, java-version: '21' }
      - run: start-emulator ${{ matrix.api }}
      - run: ./gradlew connectedDebugAndroidTest
```

`start-emulator` waits until Android and its home screen are up, turns off animations and the
"isn't responding" dialogs (they would cover the app under test), and leaves the emulator running
for the next steps. The emulator's log is `$RUNNER_TEMP/emulator-<api>.log`.

To offer it on a host, add `android-emulator` to `RUNNER_IMAGES` in its `.env` and deploy.

- **The host needs KVM**, so an x64 processor with virtualization turned on. On Docker Desktop that
  works through WSL's nested virtualization (Windows 11). The agent loads the KVM module itself, also after a restart
  of Docker, and checks that it works. Where it doesn't, the image isn't offered, and the
  agent's log says why; it checks again every 10 minutes.
- **The host needs a reasonably fast processor.** The agent checks that KVM works, not how fast it is.
  Android boots in about a minute on a suitable host. On an old laptop it took over 5 minutes, and its
  simulated SIM still wasn't ready a minute later. Leave `android-emulator` out of `RUNNER_IMAGES` on such a host.
- **One at a time per host**, with at least 8 GB of memory and 4 CPUs, also if runners are limited
  to less.
- **Security:** `/dev/kvm` gives a job more of the host's kernel to attack. Jobs already have the
  host's Docker socket, so this changes little, but run only code you trust.
- Plain Android (no Google Play services). For those, set `EMULATOR_TARGET=google_apis` in
  [images/android-emulator/Dockerfile](images/android-emulator/Dockerfile). For another version, add
  a line `RUN add-android-device <api>` there. Each version is a layer of its own of about 2 GB.
- The SDK isn't a cache volume here, so SDK packages that the image lacks are downloaded by every
  job, usually from the caching proxy.

### Dockerfiles that jobs build

A Dockerfile in a job's own repo, built with `docker build` in a step, is something else and needs no
setup here. For its caching:

- Docker's layer cache stays on the host, and each host has its own. The first build on each host is
  slower, and a [Docker clean-up](#docker-hosts) deletes older layers.
- Docker Hub base images come from the [Docker Hub mirror](#docker-hub-mirror), on hosts whose Docker is set to use it.
- Downloads inside the build, such as `RUN npm ci`, use neither the caching proxy nor the cache
  volumes. Only the layer cache saves them, so copy the dependency files and install first, and
  copy the rest of the code after that.

### Persistent download caches

Runner containers are thrown away after each job, but what tools download is
not. The agent mounts Docker volumes on the places tools download to:

| Volume name part | Mounted at | Holds |
|---|---|---|
| `gradle` | `~/.gradle` | Gradle dependencies and wrapper distributions |
| `tools` | `~/_work/_tool` (the runner's tool cache) | JDKs, Node, Python, Go from `actions/setup-*` |
| `cache` | `~/.cache` | pip, go-build, yarn, uv and others |
| `npm` | `~/.npm` | npm |
| `m2` | `~/.m2` | Maven |
| `android-sdk` | `/opt/android-sdk` | SDK packages Gradle installs (NDK, platforms, ...) |

Volumes are kept **per repo**, so one repo's jobs can't change what another
repo's jobs run, and **per runner slot**, because Gradle and the tool cache
can't be shared safely by two jobs at once. A runner takes the lowest slot no
other live runner of its repo holds; volume names are
`ldr-<owner>_<repo>-<part>-<slot>`. After a slot's first job, downloads are
already in place. Disk use grows with repos × concurrent jobs per repo.

Restoring the same things from GitHub's cache would download them again on
every job (minutes over a home connection), so turn that off on this runner:

```yaml
- uses: actions/setup-java@v4
  with:
    distribution: temurin
    java-version: '17'
    # no `cache: gradle` here; setup-gradle handles Gradle
- uses: gradle/actions/setup-gradle@v4
  with:
    cache-disabled: ${{ runner.environment == 'self-hosted' }}
```

For `setup-node` / `setup-python` `cache:` inputs or `actions/cache` steps on
these folders, add `if: runner.environment != 'self-hosted'` or drop them.

`android-sdk` starts as a copy of the image's SDK (other images than the standard one have their own copy). After rebuilding the image
with other `ANDROID_PACKAGES`, delete the volumes so they pick it up. To delete
all cache volumes, or one repo's, while no runner is running:

```powershell
docker volume ls -q --filter name=ldr- | Where-Object { $_ -notmatch '^ldr-(proxy|registry)-' } | ForEach-Object { docker volume rm $_ }
```

```powershell
docker volume ls -q --filter name=ldr-<owner>_<repo>- | ForEach-Object { docker volume rm $_ }
```

Set `CACHE_VOLUMES=false` in `.env` to turn this off.

### Caching proxy

The volumes above are per repo and per slot, so each starts empty and fills
itself. The `proxy` service (Squid) sits in front of all of them: runners send
their HTTP and HTTPS traffic through it, so a file is downloaded from the
internet **once** and every later job, in any repo, gets it from this machine.
Several jobs asking for the same file at the same time share one upstream
download, and a download a job gives up on is still finished into the cache.
That makes slow or flaky downloads much rarer and keeps you from being throttled
by Maven Central, Gradle, npm, GitHub releases and the like.

**What is cached is up to the upstream server.** Its `Cache-Control` and `Expires`
headers are always followed: `no-store` and `private` responses are never stored,
and a file is served from here only as long as the server allows (about a year for
npm, crates.io and nodejs.org; 24 hours for Google's Maven repository and NuGet).
Only when a server doesn't say how long, these times apply:

| Files | Kept for |
|---|---|
| Maven Central and GitHub release files (JDKs, Gradle distributions, many tools), and the file extensions you list | 90 days to a year |
| Version lists (`maven-metadata.xml`, apt indexes) | always checked upstream |
| Everything else | a fifth of the time since it last changed, at most 3 days |

GitHub release files are cached without their per-request signature. Expired files
are deleted every hour. When the cache reaches its maximum size, the files that
haven't been used for longest are deleted first.

**Cache management.** The dashboard's **cache** page (with a picker when
there are several Docker hosts) shows the disk space used, how
much download was saved, and every cached file with its size, when it was
downloaded, how long it is valid, how often and when it was last used. Owners can
also change there:

| Setting | Default from `.env` | Notes |
|---|---|---|
| Maximum disk space | `PROXY_CACHE_MB` (131072 = 128 GB) | Lowering it deletes the least recently used files right away |
| File extensions to keep longer | `PROXY_CACHE_EXTENSIONS` (empty) | One comma-separated list, e.g. `zip,tar.gz`. Never overrides what the server says |

and delete all files downloaded more than a number of days ago. Changing a setting
makes the proxy refuse new connections for about half a second; downloads in
progress go on. Use counts start when this version is first deployed.

GitHub's own services (`*.github.com`, `*.actions.githubusercontent.com`,
`*.blob.core.windows.net`, `ghcr.io`) pass through untouched and uncached:
the runner's connection to GitHub, checkout, artifacts and the Actions cache.

**How it works.** HTTPS can only be cached if the proxy can read it, so the
proxy decrypts it with its own certificate authority (CA), created on its first
start and kept in the `ldr-proxy-ca` volume. It still checks each real
server's certificate. At start, a runner gets the proxy's address and its CA
certificate (volume `ldr-proxy-cert`, read-only) from the agent, and
`runner/entrypoint.sh`:

- adds the CA to the system store and the system Java store;
- sets `HTTP(S)_PROXY`/`NO_PROXY` (GitHub and local addresses go direct);
- points `NODE_EXTRA_CA_CERTS`, `SSL_CERT_FILE`, `REQUESTS_CA_BUNDLE`,
  `PIP_CERT` and `CURL_CA_BUNDLE` at the right files;
- gives every JVM (Gradle, any JDK from `setup-java`) the trust store and proxy
  through `JAVA_TOOL_OPTIONS`. Java prints `Picked up JAVA_TOOL_OPTIONS: ...`
  once per JVM because of this.
- sets the proxy for `apt`, which runs under `sudo`.

**Tools that ignore the proxy settings** (Maven, for one) are covered too: the
proxy is also the runners' default gateway. Right after a runner starts, the
agent points its default route at the proxy, using a short-lived helper
container, and the runner waits for that before taking the job. In the proxy:

- TCP ports 80 and 443 are redirected into Squid, with the same caching rules.
  There Squid ignores the client's own `Cache-Control`, because Maven asks for
  `no-store` on every request;
- DNS lookups (port 53) are answered by a small DNS cache in the proxy, which
  Squid uses too. GitHub gives each lookup a different address, and Squid refuses
  an HTTPS connection to an address it didn't get for that host itself;
- everything else (ssh, databases, ...) is forwarded unchanged, except
  HTTP/3 (UDP 443), which is refused so that clients fall back to TCP;
- connections to the gateway address itself are passed on to the Docker host, so
  jobs that look for published ports there still find them.

Turn this off with `PROXY_GATEWAY=false` or `CACHE_PROXY_GATEWAY=false` in `.env`.

If the proxy isn't running, runners start without it and jobs download
directly. A runner that already started depends on it, though: stopping or
recreating the proxy breaks the network of running jobs, so wait for them to
finish first. The cache is the `ldr-proxy-cache` volume (`PROXY_CACHE_MB`, default
128 GB); its statistics and changed settings are in `ldr-proxy-state`.

Not covered: containers a job starts with `docker`. They have their own network
and connect directly; their image pulls go through the registry mirror below. A
tool with its own built-in CA list rejects the proxy's certificates. Such a
tool's host, or one that wants a client certificate, can be added to
`PROXY_NO_BUMP` in `.env`. Watch what's served from cache with
`docker logs -f ldr-proxy` (`TCP_HIT`/`TCP_MEM_HIT` = from cache,
`TCP_REFRESH_UNMODIFIED` = checked upstream, unchanged, from cache; `TCP_MISS` =
downloaded). Query strings are left out, as they can hold signed tokens.

### Containers that jobs start

Jobs use the host's Docker, so a container they start isn't part of the runner. When the
runner is gone (the job ended, was cancelled or was killed), its host's agent removes what
the job left behind:

- Containers from `docker run` and `docker create`, service containers, and networks from
  `docker network create`. The runner's `docker` command labels them with their runner
  (`gh-dispatcher.job-of`).
- Compose projects in the job's work folder, once no runner that was there when they
  started is left. On a busy host that can take until the jobs running next to it end.

Anonymous volumes go with their container; named volumes are never removed. These containers stay:

- with the restart policy `always` or `unless-stopped`, so a job can deploy something;
- with the label `ldr.keep=true`, such as `docker run -d --label ldr.keep=true ...`;
- made in another way than the `docker` command, for example by a program that talks to
  Docker itself, or by `docker buildx`. Testcontainers removes its own.

Containers left behind before a host got this version have no label. Remove those by hand once.

### Docker Hub mirror

Image pulls (`services:`, `container:`, Testcontainers, `docker run` in a step)
are done by Docker on this machine, not inside the runner. The
`registry-mirror` service is a pull-through cache of Docker Hub on
`127.0.0.1:5000`: an image is fetched from Docker Hub once and later pulls get
the local copy (volume `ldr-registry-cache`, kept for `REGISTRY_MIRROR_TTL`).
Turn it on in Docker Desktop under **Settings → Docker Engine** (on Linux: in
`/etc/docker/daemon.json`) by adding

```json
"registry-mirrors": ["http://localhost:5000"]
```

then **Apply & restart** (Linux: `sudo systemctl restart docker`). Only Docker Hub images use it; `ghcr.io`, `mcr.microsoft.com`
and other registries are pulled directly. If the mirror is down, Docker falls
back to Docker Hub.

### Where the caches are stored

All volumes live inside Docker's own disk. With Docker Desktop on Windows that
is `%LOCALAPPDATA%\Docker\wsl\disk\docker_data.vhdx` by default. To keep it on
another drive, change **Settings → Resources → Advanced → Disk image location**;
Docker moves its images, containers and volumes there.

On Linux it is `/var/lib/docker` and `/var/lib/containerd`, usually on the disk the machine
boots from. `sudo scripts/limit-docker-disk.sh <GB>` gives Docker its own fixed amount of
that disk, so that jobs can't fill it (see
[multi-machine-setup.md](docs/multi-machine-setup.md#linux-hosts)).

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
   the dispatcher has all runners killed and exits. Each agent also kills a runner by itself
   when nothing confirmed its repo as private for that long, for example because the
   dispatcher is down.
   It only checks repos with a live runner, and uses conditional (ETag)
   requests. GitHub still evaluates every request against the live repo, but
   an "unchanged" (304) answer doesn't count toward the rate limit, so the
   watchdog costs nearly nothing.
5. A built-in self-test of the private-only rule runs at startup; the
   dispatcher refuses to start if it fails.

What the watchdog can and can't do:
- It stops the job **on your machine** within about 25s. GitHub then marks the job
  failed once the runner stops responding. It doesn't call "cancel run",
  because that would need Actions **write** permission.
- Containers that a job started on the host Docker itself (for example
  `docker run -d ...` in a step) are removed by the agent once the runner is gone,
  with the exceptions under [Containers that jobs start](#containers-that-jobs-start).
  Check `docker ps` after such an event.
- **Making a repo public also makes its past Actions logs public.** Make sure
  logs never print secrets before you flip a repo to public.

## Security notes

- Runners get the host Docker socket. That is root-equivalent on the Docker
  Desktop VM, and on a Linux host on the whole machine, so only trusted (your private) code should run here, and that is
  what this setup enforces.
- Leave *"Run workflows from fork pull requests"* **off** in private repos.
- Job-level `container:` / `services:` may not work with the host-socket
  approach (path mapping). Plain `docker build` / `docker run` steps work.
- The dashboard needs a sign-in (see [Dashboard sign-in](#dashboard-sign-in)). On Linux
  other computers can open it by default, over plain HTTP: change the default owner's
  password first, and switch that off in the settings on a network you don't trust (see
  "Reaching it from elsewhere").

## Troubleshooting

| Symptom | Fix |
|---|---|
| `runner image gh-runner:latest not found` | `docker compose build runner-image` |
| Job stays queued | It needs the `local-docker` label, the repo must be private, and that owner needs a token file. Check the dashboard and dispatcher logs. |
| `403` when registering runner | The token lacks Administration: write, or the org blocks repo-level runners / hasn't approved the token. |
| Host "needs update", or "Host opi1 runs another version of this software. Update it." | The host's agent runs other code than the dispatcher. It still gets jobs; the warning only says so. Often this follows a restart of only the dispatcher: the agent shares its image, but keeps running the old code until it is restarted too. Restart it when the host is idle, without stopping jobs: see [Updating](docs/multi-machine-setup.md#3-updating). |
| `java.net.UnknownHostException: host.docker.internal`, or Testcontainers "Could not connect to Ryuk" | The runner was started by an agent older than this fix, on Docker Engine (Linux). Update the host's agent. Check inside a job with `getent hosts host.docker.internal`. |
| Dashboard doesn't start: port 8080 is in use | Something else on the machine uses the port (Dozzle does, for example). Set `DASHBOARD_PORT`, such as `8090`, and deploy again. |
| "Access from other computers is turned off" | An owner switched off dashboard access from other computers. Open it on the dispatcher's machine or through an SSH tunnel, or run `docker compose exec dispatcher python /app/dispatcher.py external-access on` there. |
| Forgot the `admin` password | `docker compose exec dispatcher python /app/dispatcher.py add-user admin` sets a new one, which must be changed at the next sign-in. |
| "wrong processor" | The host is ARM64 and `RUNNER_LABELS` says `x64`, or the other way round. |
| Rate limited | Raise `POLL_SECONDS`; unchanged polls use ETags and don't count against the limit. |
| `permission denied` on docker.sock inside a job | The socket's group changed: restart the agent (it reads the gid at startup). |

Stop everything:

```powershell
docker compose down
```

Running runner containers are labelled `gh-dispatcher=ldr`. To remove them:

```powershell
docker ps -aq --filter label=gh-dispatcher=ldr | ForEach-Object { docker rm -f $_ }
```
