# Task: move this repo's GitHub Actions CI onto my local Docker self-hosted runner

You are a coding agent working in a single git repository. If you can run
shell commands, use them for the checks below. If you can't, ask me to run them
and paste the output; never guess. Change its existing GitHub Actions
workflows so the Linux jobs run on my local self-hosted runner instead of
GitHub-hosted runners. Keep the change minimal, reversible, and reviewable.

**If this repo was migrated before** (its jobs already use the `USE_GITHUB_RUNNER`
expression), keep what is right and only bring it up to date: go through every section,
compare, and change what differs. Section 6 (runner images) is new.

## Hard rules (stop if any fail)
1. **Private repos only.** First run `gh repo view --json visibility -q .visibility`
   If `gh` isn't available, ask me for the repo's visibility. If the result is anything other than `PRIVATE`,
   **stop and make no changes**. My runner refuses public repos, and a self-hosted
   runner on a public repo is a security risk.
2. Don't change workflow triggers, secrets, environment names, permissions
   blocks, deploy targets, or job logic beyond what this task needs.
3. Don't commit or push unless I ask. Show me the diff and a summary.
4. Only touch files under `.github/workflows/` (and `.github/actions/` composite
   actions if they hard-code a runner), plus the agent instruction files and the
   one policy workflow described in section 5. Don't add any other files. In particular, a
   runner Dockerfile (section 6) goes in your answer, never in this repo.

## About the runner
- Workflows select it with the labels `[self-hosted, local-docker]`.
  x64 runners have exactly the labels `self-hosted, linux, x64, local-docker`. There may
  also be ARM64 runners, with `arm64` instead of `x64`.
  A job is picked up only if its `runs-on` labels include `local-docker`
  **and** use only labels of one of these, plus at most one job type label (section 6).
- Without `x64` or `arm64`, a job can run on **either**. Add `x64` to a job that needs it:
  `[self-hosted, local-docker, x64]`. That is every Android build, every job that builds
  Docker images for x64 servers, and any job using tools or images that have no ARM64
  version. If you're not sure a job works on ARM64, add `x64`.
- Each job gets a fresh, ephemeral container (one job, then destroyed), so
  there's no state between jobs or runs, **except downloads**: `~/.gradle`,
  the tool cache (`~/_work/_tool`, used by `actions/setup-*`), `~/.cache`,
  `~/.npm`, `~/.m2` and `/opt/android-sdk` are persistent Docker volumes, kept
  per repo and per concurrent runner slot. JDKs, Gradle and dependencies are
  usually already there.
- OS: **Ubuntu 24.04**, x64 or ARM64. User `runner` with passwordless `sudo`.
- Preinstalled: `git`, `curl`, `jq`, `unzip`, `python3`, `docker` CLI with
  **buildx** and **compose** (talking to the host Docker engine), OpenJDK 21,
  and, on x64 only, the **Android SDK** (`ANDROID_HOME=/opt/android-sdk`, licenses accepted,
  platform-tools, `platforms;android-37.0`, `build-tools;37.0.0`).
- **Not** preinstalled, unlike `ubuntu-latest`: node/npm, other JDK versions, dotnet, go,
  gcc/make/build-essential, wget, zip, browsers, cloud CLIs (aws/az/gcloud),
  kubectl, helm, etc.
- Docker is the **host's** Docker engine via the mounted socket:
  - `docker build`, `docker run`, `docker compose up`, `docker/build-push-action`,
    and `docker/setup-buildx-action` work.
  - **Job-level `container:` and `services:` are NOT reliable**, because of
    host path mapping. Don't use them.
  - Containers a job starts keep running after the job unless removed, so
    always clean up.
  - Use `localhost` only from inside the same container network. To reach a
    container you started from the job's shell, publish a port and connect to
    `host.docker.internal:<port>`, or run the client in the same Docker network.
    On GitHub-hosted runners the same port is on `localhost`, so choose the host
    with `${{ vars.USE_GITHUB_RUNNER == 'true' && 'localhost' || 'host.docker.internal' }}`.

## What to change

### 1. `runs-on`: local by default, with a GitHub fallback switch
For every job that currently uses `ubuntu-latest` / `ubuntu-24.04` /
`ubuntu-22.04` (or a matrix that resolves to them), replace `runs-on` with:

```yaml
runs-on: ${{ vars.USE_GITHUB_RUNNER == 'true' && 'ubuntu-latest' || fromJSON('["self-hosted","local-docker"]') }}
```

(Keep the original Ubuntu version in the fallback if it wasn't `ubuntu-latest`.)

Jobs run on my **local runner by default**; no setup is needed. Only if I set
the repository variable `USE_GITHUB_RUNNER=true` (Settings → Secrets and
variables → Actions → Variables) do they fall back to GitHub-hosted runners,
for example when my machine is off for a while. No code change is needed either way.

**Leave these on GitHub-hosted runners, unchanged:**
- macOS / Windows jobs, ARM (`*-arm`) jobs, GPU or large runners
- jobs that already use other self-hosted labels
- matrix entries for non-Linux OSes (only switch the Linux entries; if a matrix
  mixes OSes, apply the expression to the Linux value inside the matrix
  or restructure minimally)

### 2. Add the toolchains the job relied on
Because the image is minimal, add the official setup actions where the job
used a preinstalled tool. Pin them to the major versions the repo already uses
elsewhere, or current majors:
- Node: `actions/setup-node@v4` (respect `.nvmrc` / `.node-version` / `engines`)
- Python: `actions/setup-python@v5` (needed for a specific version or pip caching)
- Java: `actions/setup-java@v4` (`distribution: temurin`)
- .NET: `actions/setup-dotnet@v4`; Go: `actions/setup-go@v5`
- pnpm/yarn: `pnpm/action-setup` / `corepack enable` after setup-node
- Native build tools: add a step
  `sudo apt-get update && sudo apt-get install -y --no-install-recommends build-essential <others>`
  (only the packages actually needed: `make`, `gcc`, `zip`, `wget`, `libpq-dev`, …)
- Browsers / Playwright: `npx playwright install --with-deps <browser>`
- Cloud CLIs: use the vendor's setup action, or run them in their official Docker image.

Add these setup steps **unconditionally**, not only for the local runner. They're harmless (fast no-ops or quick installs) on
`ubuntu-latest`, which keeps the workflow identical in both modes.

### 3. Replace `services:` and `container:`
- **`services:`** (postgres, redis, mysql, etc.): remove the block and add
  explicit steps instead:
  ```yaml
  - name: Start services
    run: |
      name=pg-${{ github.run_id }}-${{ github.job }}
      docker run -d --name "$name" -e POSTGRES_PASSWORD=postgres -p 5432 postgres:16
      for i in $(seq 1 60); do docker exec "$name" pg_isready -U postgres && break; sleep 1; done
      echo "PGPORT=$(docker port "$name" 5432 | head -1 | awk -F: '{print $NF}')" >> "$GITHUB_ENV"
      # local runner = job is inside a container -> reach the host; GitHub-hosted = localhost
      echo "PGHOST=${{ vars.USE_GITHUB_RUNNER == 'true' && 'localhost' || 'host.docker.internal' }}" >> "$GITHUB_ENV"
  ...
  - name: Stop services
    if: always()
    run: docker rm -f pg-${{ github.run_id }}-${{ github.job }} || true
  ```
  Use a **random host port (`-p PORT`, no host part)** and unique container names that include
  `github.run_id`/`github.job`, because several jobs share one Docker host. Point
  the app at the exported host/port. If the repo has a `docker-compose.yml`
  for tests, prefer `docker compose -p ci-${{ github.run_id }}-${{ github.job }} up -d --wait`
  and `docker compose ... down -v` in an `if: always()` step.
- **`container:`**: remove it. Either install the needed tools with setup
  actions, or wrap the commands in
  `docker run --rm -v "$PWD":/w -w /w <image> <cmd>`.
  Note: under host-socket Docker, a `-v "$PWD":/w` bind mount refers to a path on
  the host, which doesn't contain the checkout. Prefer
  `docker build` with a Dockerfile `COPY`, or `docker cp` the sources in. If
  that's too invasive, leave that job on GitHub-hosted runners and tell me why.

  This also matters for services: anything mounting files from the workspace
  into a container (`-v ./config:/etc/x`) won't see the files. Use `docker cp`
  or bake them into an image.

### 3b. Mobile / Android repos
- **Runs locally:** Gradle builds (`assemble*`, `bundle*`), unit tests
  (`test*`), lint, detekt/ktlint, signing, and uploads (Play / Firebase App Distribution).
  The local image, like `ubuntu-latest`, has the **Android SDK** preinstalled
  (`ANDROID_HOME` is set, licenses accepted), so `android-actions/setup-android`
  is not needed. Gradle downloads any other platform or build-tools it needs.
  Still pin the JDK and set up Gradle, unconditionally:
  ```yaml
  - uses: actions/setup-java@v4
    with: { distribution: temurin, java-version: '17' }   # match the project's AGP/Gradle requirement; no `cache: gradle`
  - uses: gradle/actions/setup-gradle@v4
    with:
      # The local runner keeps ~/.gradle on a persistent volume; restoring
      # GitHub's cache there only re-downloads it (minutes over a home line).
      cache-disabled: ${{ runner.environment == 'self-hosted' }}
  ```
  If the project needs NDK or CMake, install them with
  `sdkmanager "ndk;<ver>" "cmake;<ver>"` in a step.
- **Android emulator jobs** (`reactivecircus/android-emulator-runner`, `connectedAndroidTest`,
  instrumented or UI tests on an emulator) run locally only in the **`android-emulator`** image
  (section 6). **Ask me first whether it is built on my runners.** It has Android 10 (API 29), 14 (34),
  15 (35) and 16 (36), x64, without Google Play services. A full example with both kinds of steps is in
  `use-android-images.md`, next to this file; ask me for it if you can't read it.
  - Locally, one step boots the emulator, and it stays up for the next steps:
    `start-emulator 35`. It replaces `reactivecircus/android-emulator-runner`, and the step that
    sets udev rules for KVM, which fails in the local container. Keep both for GitHub-hosted runs with
    `if: runner.environment == 'github-hosted'`; the emulator action then runs its `script:`, and
    the local steps get `if: runner.environment == 'self-hosted'`.
  - Only one such job runs at a time per host. So if one job mixes a long build and emulator
    tests, consider a build job (`android`) that passes the APKs with
    `actions/upload-artifact` / `download-artifact`.
  - Without that image, or if the tests need another Android version or Google Play services, keep
    the job on `ubuntu-latest`, marked `# runner: github-hosted (Android emulator needs KVM)`.
- **iOS / anything on `macos-*`:** stays on GitHub-hosted (the local runner is Linux).
- **React Native / Flutter / Expo:** additionally use `actions/setup-node@v4`
  (plus the package manager), or `subosito/flutter-action@v2`; Android parts as above.
- **Memory:** the Docker host has about 13.6 GB RAM and 8 CPUs, shared by up to 4
  concurrent jobs. Keep Gradle in check with
  `env: GRADLE_OPTS: "-Dorg.gradle.daemon=false -Dorg.gradle.workers.max=2"`,
  and don't raise `org.gradle.jvmargs` above `-Xmx3g` for CI.
- **Signing secrets:** unchanged. Decode the keystore into `$RUNNER_TEMP`, never
  into the repo, and never print it.

### 4. Other gotchas to check and fix
- **Caching:** on the local runner the download folders above are already
  persistent, and restoring them from GitHub's cache service downloads them
  again on every job (minutes over a home connection). So, on the local runner:
  - `gradle/actions/setup-gradle`: `cache-disabled: ${{ runner.environment == 'self-hosted' }}`.
  - `actions/setup-java`: no `cache:` input (setup-gradle covers Gradle).
  - `actions/setup-node` / `setup-python` / `setup-go` `cache:` inputs and
    `actions/cache` steps for `~/.gradle`, `~/.npm`, `~/.cache/*`, `~/.m2`:
    gate them with `if: runner.environment != 'self-hosted'`, or for a
    `cache:` input use an expression that is empty on self-hosted.
  - Put `${{ runner.arch }}` in the key of every `actions/cache` step that stays, or x64 and
    ARM64 runners restore each other's compiled files.
  - Keep `actions/cache` for project folders (e.g. `node_modules`, build
    outputs) only if they are small; they too restore at home-connection speed.
- **Docker layer cache:** `cache-from: type=gha` / `cache-to: type=gha,mode=max`
  in `docker/build-push-action` works; local layer cache also persists on the host, but each
  of my hosts has its own. Downloads inside a build (`RUN npm ci`, `RUN mvn ...`) don't go through my
  caching proxy, so only layers save them: the Dockerfile should copy the dependency files and
  install before it copies the rest of the code. If one doesn't, suggest that in your answer
  instead of changing it.
- **Disk-cleanup steps** written for GitHub runners (e.g. deleting
  `/usr/share/dotnet`, `/opt/ghc`, the "free disk space" actions): remove them or
  gate them with `if: ${{ vars.USE_GITHUB_RUNNER == 'true' }}`. They would
  fail or touch nothing useful.
- **Hard-coded paths** like `/home/runner/work/...` or `$HOME/.cache` assumptions:
  use `${{ github.workspace }}` / `$RUNNER_TEMP` instead.
- **`timeout-minutes`:** keep them; add one (e.g. 60) to jobs that have none, so
  a stuck local job can't block the runner forever.
- **Concurrency:** builds share one Docker host, so don't use fixed container
  names or fixed host ports anywhere in steps.
- **Secrets:** unchanged. Never echo them; the runner is local but logs still go to GitHub.

### 5. Make local the default for all future CI work
So that any job or workflow added later (by me or by any AI agent) also runs
locally unless I say otherwise, set up both of these:

**a) A persistent instruction for coding agents.** Create `AGENTS.md` in the repo
root, or append this section to it if it exists (don't duplicate it if already
present, but replace an older version of it). Use this text exactly:

````markdown
## CI runner policy (always follow)
- Every **new or modified Linux job** in `.github/workflows/` (or reusable workflow /
  composite action) must use this `runs-on`, unless the user explicitly asks otherwise:
  ```yaml
  runs-on: ${{ vars.USE_GITHUB_RUNNER == 'true' && 'ubuntu-latest' || fromJSON('["self-hosted","local-docker"]') }}
  ```
  One job type label may be added to the list: `frontend` (headless Chromium), `backend`
  (Maven, C compiler), `android` (every Android build) or `android-emulator` (only tests on an
  Android emulator: `start-emulator 29`, `34`, `35` or `36`, then the tests). Ask the user first whether that
  image is built on the runners; a job whose label has no image waits forever.
  Don't use a bare `ubuntu-latest` / `ubuntu-XX.04`.
- Use a GitHub-hosted runner only if the user explicitly asks for one, or the job
  needs macOS / Windows / ARM / GPU / an Android emulator that the `android-emulator` image can't provide.
  Then mark the line with a trailing comment
  `# runner: github-hosted (<reason>)` so the policy check allows it.
- Android builds and unit tests DO run locally, with `android` in `runs-on` (or `x64`, if that image isn't built): the Android SDK is preinstalled there
  (`ANDROID_HOME`); add `actions/setup-java` and `gradle/actions/setup-gradle`
  with `cache-disabled: ${{ runner.environment == 'self-hosted' }}` (the local
  runner keeps `~/.gradle`, the tool cache, `~/.cache`, `~/.npm`, `~/.m2` and
  the Android SDK on persistent per-repo volumes; don't restore those from
  GitHub's cache there).
- Local runner facts: ephemeral Ubuntu 24.04 container, x64 or ARM64 (add the label `x64` to
  `runs-on` for jobs that need it); preinstalled only git, curl, jq, unzip, python3,
  docker + buildx + compose, OpenJDK 21 and, on x64, the Android SDK; passwordless sudo.
  Add `actions/setup-*` or `apt-get` steps for anything else (unconditionally).
  The repo may have its own runner image with more tools, but it is set up in the runner project,
  so keep these steps: they are quick when the tools are there.
- Docker is the host engine: no job-level `services:` or `container:`. Start
  containers with `docker run` / `docker compose` steps using random host ports
  (`-p PORT`), unique names containing `${{ github.run_id }}-${{ github.job }}`,
  an `if: always()` cleanup step, and host
  `${{ vars.USE_GITHUB_RUNNER == 'true' && 'localhost' || 'host.docker.internal' }}`.
- Always set `timeout-minutes` on jobs.
- Jobs run locally by default. Setting the repo variable `USE_GITHUB_RUNNER=true`
  sends them to GitHub-hosted runners instead.
- The local runner only serves **private** repos. If this repo is ever made
  public, local jobs are refused and just wait in the queue (by design);
  set `USE_GITHUB_RUNNER=true` if CI should keep working.
````

Then make sure every agent picks it up:
- `CLAUDE.md` (Claude Code): if it exists, add a line `@AGENTS.md` (an import)
  unless it already references AGENTS.md; if it doesn't exist, create it
  containing just `@AGENTS.md`.
- If the repo has other agent instruction files (e.g. `GROK.md`,
  `.github/copilot-instructions.md`, `.cursorrules`, `.cursor/rules/*`), add a
  one-line pointer: `Follow the "CI runner policy" in AGENTS.md.`
- If you (the agent running this prompt) natively read a different instructions
  file than these, add the same one-line pointer there too, and tell me which file.

**b) An automated guard** so a non-compliant job can't slip in unnoticed. Add
exactly this workflow as `.github/workflows/runner-policy.yml`:

```yaml
name: runner-policy
on:
  pull_request:
    paths: ['.github/workflows/**']
  push:
    paths: ['.github/workflows/**']
jobs:
  check:
    runs-on: ${{ vars.USE_GITHUB_RUNNER == 'true' && 'ubuntu-latest' || fromJSON('["self-hosted","local-docker"]') }}
    timeout-minutes: 5
    steps:
      - uses: actions/checkout@v4
      - name: Linux jobs must default to the local runner
        run: |
          bad=$(grep -nE 'ubuntu-(latest|[0-9]{2}\.[0-9]{2})' .github/workflows/*.yml .github/workflows/*.yaml 2>/dev/null \
                | grep -v 'workflows/runner-policy.yml:' \
                | grep -v 'USE_GITHUB_RUNNER' \
                | grep -v '# runner: github-hosted' || true)
          if [ -n "$bad" ]; then
            echo "::error::GitHub-hosted Ubuntu runner used without the local-runner switch:"
            echo "$bad"
            echo "Use the USE_GITHUB_RUNNER runs-on expression from AGENTS.md, or append '# runner: github-hosted (<reason>)' to opt out."
            exit 1
          fi
```

Make sure every workflow in the repo passes this check after your changes:
run the same `grep` pipeline locally, or reason through each match. Any line
that must stay GitHub-hosted (including matrix `os:` entries) gets the
`# runner: github-hosted (<reason>)` comment.

### 6. Runner images: job types and an image for this repo
Every job can run in the **standard image** described above. That stays the default: a job
without a job type label in a repo without its own image keeps working exactly as before.
Use another image only where it saves real time.

**Job types.** One extra label picks an image that has more tools:

| Label | Adds to the standard image | Use it for |
|---|---|---|
| `frontend` | the system libraries Chromium needs | jobs that run Playwright or another headless Chromium |
| `backend` | Maven, `gcc`, `g++`, `make` | jobs that use `mvn` without a wrapper, or compile C code (cgo, native modules) |
| `android` | nothing, but only runs where the Android SDK is | every Android build |
| `android-emulator` | an emulator with Android 10, 14, 15 and 16, and KVM | tests on an emulator, and nothing else: one runs at a time per host |

```yaml
runs-on: ${{ vars.USE_GITHUB_RUNNER == 'true' && 'ubuntu-latest' || fromJSON('["self-hosted","local-docker","frontend"]') }}
```

- **Before you use a label, ask me whether that image is built on my runners** (the dashboard
  lists them under **images**). A job whose label has no image waits forever.
- At most one of them per job. A plain Node, Gradle or Docker job needs none.
- `android` or `android-emulator` replaces `x64` on Android jobs. Jobs building Docker images for x64 keep `x64`,
  which can be combined with a job type.
- Keep the steps that install the same tools (`npx playwright install --with-deps chromium`,
  `apt-get install ...`). They finish quickly when everything is there, and the job still works on
  GitHub-hosted runners and in the standard image.
- Keep `actions/setup-node`, `setup-java` and so on: their downloads are already cached.

**An image for this repo.** Suggest one only if jobs spend a noticeable time in each run (say
over 30 seconds) installing the same things, and no job type covers them. Look for `apt-get
install`, tool downloads with `curl`, `pip install` of command-line tools, and similar. Check the
step times of a recent run (`gh run view <id> --json jobs`) instead of guessing. If nothing
qualifies, say so and stop here; most repos don't need one.

The Dockerfile belongs to my **runner project**, not to this repo, because building it runs
commands on my Docker host. So don't add it here. Give it to me in your answer, in this form:

```dockerfile
# images/<name>/Dockerfile in the runner project. <What it adds, and for which jobs.>
ARG BASE=gh-runner:latest
FROM ${BASE}
USER root
RUN set -eux; \
    apt-get update; \
    DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends <packages>; \
    rm -rf /var/lib/apt/lists/*
USER runner
# Leave this out if the jobs build Android apps.
LABEL ldr.skip-caches="android-sdk"
```

- `<name>`: this repo's name in lowercase, or `<repo>-<job type>` for one job type only. Only
  letters, digits, `-`, `_` and dots, at most 40 characters.
- It must build on the standard image (`ARG BASE` and `FROM ${BASE}`), end with `USER runner`,
  and not change `ENTRYPOINT`, `CMD` or `WORKDIR`.
- To extend a job type's image, use `FROM gh-runner-backend:latest` instead of the first two
  lines, and say that `backend` must come before it in `RUNNER_IMAGES`.
- It must build on x64 and ARM64, or say that it is only for x64. Pin the versions of tools
  you download, and check their checksums.
- No secrets, tokens, source code or project dependencies in it. Dependencies belong in the
  caches, which are persistent already.
- Nothing in the folders under persistent volumes (`~/.gradle`, `~/_work/_tool`, `~/.cache`,
  `~/.npm`, `~/.m2`): an existing volume hides what the image has there.
  Install tools in a system folder such as `/usr/local`. The caches themselves keep working with
  this image, and are shared with the repo's jobs that use other images.

With it, tell me these steps, filled in:
1. Save it as `images/<name>/Dockerfile` in the runner project.
2. Add `<name>` to `RUNNER_IMAGES` in `.env` on each host that should take these jobs, and
   deploy those hosts.
3. In the dashboard under **images**, add the rule: repo `<owner>/<repo>`, job type `<type>` or
   empty for jobs without a type, image `<name>`.

This repo's workflows need **no change** for that. Keep their install steps, so they work before
the image exists and on GitHub-hosted runners.

## Output
1. The visibility check result.
2. A table: workflow file → job → old `runs-on` → new `runs-on` / "kept on
   GitHub" + reason.
3. Every added or removed step, grouped by job, with a one-line reason.
4. The full diff.
5. What I need to do: any required repo settings, and anything you weren't
   sure about. (No variable is needed for local runs.)
6. A short manual test plan: trigger the workflow as-is (local runner, check
   `docker ps` for an `ldr-...` container), then optionally with
   `USE_GITHUB_RUNNER=true` (GitHub runner), and what to look for.
7. Which agent instruction files you created or changed, and the result of the
   runner-policy check against the current workflows.
8. Runner images (section 6): the job type label of each job and why, or that none is needed.
   If an own image is worth it: the Dockerfile, the three steps filled in, and the
   time per run it should save. If not, one line saying so.


commit, pr, merge